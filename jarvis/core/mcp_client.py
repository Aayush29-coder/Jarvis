"""
mcp_client.py — Dynamic Model Context Protocol (MCP) client plugin for Jarvis.

Reads server definitions from DATA_DIR / "mcp_servers.json" (auto-creating
{"servers": {}} if missing), connects on demand over stdio (with
CREATE_NO_WINDOW on Windows) or Streamable HTTP, and exposes `list_mcp_tools`
and `call_mcp_tool` to Jarvis.
"""

import asyncio
from contextlib import AsyncExitStack
import json
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional

import httpx
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from jarvis.core.paths import DATA_DIR

CREATE_NO_WINDOW = 0x08000000
MCP_SERVERS_PATH: Path = DATA_DIR / "mcp_servers.json"


def ensure_mcp_config(config_path: Path = MCP_SERVERS_PATH) -> Dict[str, Any]:
    """Load mcp_servers.json, creating an empty {'servers': {}} file if absent."""
    if not config_path.exists():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        default_data: Dict[str, Any] = {"servers": {}}
        config_path.write_text(json.dumps(default_data, indent=2), encoding="utf-8")
        return default_data

    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("servers"), dict):
            return data
    except Exception:
        pass
    return {"servers": {}}


class _WindowlessPopen(subprocess.Popen):
    """subprocess.Popen wrapper that enforces CREATE_NO_WINDOW on Windows."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if sys.platform == "win32":
            kwargs["creationflags"] = int(kwargs.get("creationflags", 0)) | CREATE_NO_WINDOW
        super().__init__(*args, **kwargs)


class MCPClientManager:
    """Async manager that connects to configured MCP servers on demand."""

    def __init__(self, config_path: Path = MCP_SERVERS_PATH) -> None:
        self.config_path = config_path
        self._sessions: Dict[str, ClientSession] = {}
        self._stacks: Dict[str, AsyncExitStack] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            ready = threading.Event()
            holder: Dict[str, asyncio.AbstractEventLoop] = {}

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                holder["loop"] = loop
                ready.set()
                loop.run_forever()

            t = threading.Thread(target=_runner, daemon=True, name="mcp-client-loop")
            t.start()
            ready.wait(timeout=5.0)
            self._loop = holder["loop"]
            self._thread = t
            return self._loop

    def run_coro(self, coro: Any, timeout: float = 30.0) -> Any:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def get_servers_config(self) -> Dict[str, Dict[str, Any]]:
        data = ensure_mcp_config(self.config_path)
        servers = data.get("servers", {})
        return {k: v for k, v in servers.items() if isinstance(v, dict) and not v.get("disabled")}

    async def _connect_server(self, server_name: str, cfg: Dict[str, Any]) -> ClientSession:
        if server_name in self._sessions:
            return self._sessions[server_name]

        stack = AsyncExitStack()
        try:
            url = str(cfg.get("url", "")).strip()
            command = str(cfg.get("command", "")).strip()

            if url:
                headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else None
                http_client = (
                    await stack.enter_async_context(httpx.AsyncClient(headers=headers, timeout=30.0))
                    if headers
                    else None
                )
                read_stream, write_stream, _ = await stack.enter_async_context(
                    streamable_http_client(url, http_client=http_client)
                )
            elif command:
                args = [str(a) for a in (cfg.get("args") or [])]
                env = cfg.get("env") if isinstance(cfg.get("env"), dict) else None
                cwd = cfg.get("cwd") or None
                params = StdioServerParameters(command=command, args=args, env=env, cwd=cwd)

                orig_popen = subprocess.Popen
                if sys.platform == "win32":
                    subprocess.Popen = _WindowlessPopen  # type: ignore[assignment]
                try:
                    read_stream, write_stream = await stack.enter_async_context(stdio_client(params))
                finally:
                    subprocess.Popen = orig_popen  # type: ignore[assignment]
            else:
                raise ValueError(f"MCP server '{server_name}' must define 'command' or 'url'.")

            session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
            await session.initialize()
            self._stacks[server_name] = stack
            self._sessions[server_name] = session
            return session
        except Exception:
            await stack.aclose()
            raise

    async def list_all_tools(self) -> Dict[str, Any]:
        servers_cfg = self.get_servers_config()
        if not servers_cfg:
            return {"servers": {}, "message": "No MCP servers configured in mcp_servers.json."}

        out: Dict[str, Any] = {}
        for name, cfg in servers_cfg.items():
            try:
                session = await self._connect_server(name, cfg)
                resp = await session.list_tools()
                tools_list = [
                    {
                        "name": t.name,
                        "description": (t.description or "").strip(),
                    }
                    for t in getattr(resp, "tools", [])
                ]
                out[name] = {"status": "connected", "tools": tools_list}
            except Exception as exc:
                out[name] = {"status": "error", "error": str(exc), "tools": []}
        return {"servers": out}

    async def call_tool(
        self, server_name: str, tool_name: str, arguments: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        servers_cfg = self.get_servers_config()
        if server_name not in servers_cfg:
            return {"error": f"Unknown MCP server '{server_name}'."}

        try:
            session = await self._connect_server(server_name, servers_cfg[server_name])
            result = await session.call_tool(tool_name, arguments=arguments or {})
            texts: List[str] = []
            for item in getattr(result, "content", []) or []:
                text = getattr(item, "text", None)
                if text is not None:
                    texts.append(str(text))
                else:
                    texts.append(str(item))
            output: Dict[str, Any] = {
                "ok": not bool(getattr(result, "isError", False)),
                "server": server_name,
                "tool": tool_name,
                "output": "\n".join(texts).strip(),
            }
            structured = getattr(result, "structuredContent", None)
            if structured is not None:
                output["structured"] = structured
            return output
        except Exception as exc:
            # Drop stale session so next call can reconnect cleanly
            stack = self._stacks.pop(server_name, None)
            self._sessions.pop(server_name, None)
            if stack is not None:
                try:
                    await stack.aclose()
                except Exception:
                    pass
            return {"ok": False, "error": f"MCP call failed: {exc}"}


_DEFAULT_MANAGER = MCPClientManager()


def list_mcp_tools() -> Dict[str, Any]:
    """List all configured MCP servers and their available tool names and descriptions."""
    servers_cfg = _DEFAULT_MANAGER.get_servers_config()
    if not servers_cfg:
        return {"servers": {}, "message": "No MCP servers configured in mcp_servers.json."}
    return _DEFAULT_MANAGER.run_coro(_DEFAULT_MANAGER.list_all_tools(), timeout=30.0)


def call_mcp_tool(
    server_name: str,
    tool_name: str,
    arguments: Optional[dict] = None,
) -> Dict[str, Any]:
    """Execute a tool on a configured MCP server and return its structured text output."""
    parsed_args: Dict[str, Any] = {}
    if isinstance(arguments, dict):
        parsed_args = arguments
    elif isinstance(arguments, str) and arguments.strip():
        try:
            loaded = json.loads(arguments)
            if isinstance(loaded, dict):
                parsed_args = loaded
        except Exception:
            return {"ok": False, "error": "Invalid JSON string for 'arguments'."}

    return _DEFAULT_MANAGER.run_coro(
        _DEFAULT_MANAGER.call_tool(server_name, tool_name, parsed_args),
        timeout=60.0,
    )


def register_tools(jarvis: Any) -> List[Any]:
    """Initialize mcp_servers.json and register MCP client tools on JarvisCore."""
    ensure_mcp_config()
    return [list_mcp_tools, call_mcp_tool]
