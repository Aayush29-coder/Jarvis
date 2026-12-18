"""Playwright-MCP stdio browser control adapter for Jarvis TaskEngine (Phase 2).

Targets the installed ``mcp`` v2.x SDK (``mcp.Client`` + ``mcp.client.stdio.stdio_client``
+ ``mcp.StdioServerParameters``; verified against ``mcp==2.3.0``).

Key guarantees:
  - Spawns ``@playwright/mcp@latest --isolated --no-webmcp`` (optional ``--headless``)
    over stdio via ``shutil.which("npx")`` (resolving ``npx.cmd`` on Windows).
  - Enforces ``CREATE_NO_WINDOW`` on Windows (both directly via ``mcp 2.3.0``'s
    ``create_windows_process`` and its Job Object ``KILL_ON_JOB_CLOSE`` teardown).
  - Lazy-starts the MCP server only on the first validated browser tool invocation,
    keeps one managed session per ``PlaywrightMCPManager``, and guarantees clean,
    idempotent teardown on ``close()``, task completion, error, or Ctrl+C.
  - Strictly blocks ``browser_run_code_unsafe``, ``browser_evaluate``, and any
    ``webmcp_*`` tools from being exposed or invoked.
  - Rejects non-``http``/``https`` URL schemes (e.g., ``file://``, ``javascript:``,
    ``data:``) before even starting the browser subprocess.
  - Truncates accessibility snapshots to ``max_chars=12000`` by default so Free
    Tier TPM limits are never exceeded.
"""

from __future__ import annotations

import asyncio
import atexit
from contextlib import AsyncExitStack
import os
from pathlib import Path
import shutil
import sys
import threading
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, TextIO, Tuple
from urllib.parse import urlsplit
import weakref

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from jarvis.core import paths
from jarvis.security.secrets_manager import redact_secrets

DEFAULT_PLAYWRIGHT_MCP_PACKAGE = "@playwright/mcp@latest"
DEFAULT_MAX_SNAPSHOT_CHARS = 12_000
MAX_SNAPSHOT_CHARS_LIMIT = 50_000
DEFAULT_CONNECT_TIMEOUT_S = 60.0
DEFAULT_CALL_TIMEOUT_S = 45.0
DEFAULT_CLOSE_TIMEOUT_S = 10.0

BROWSER_SAFE_READ_TOOLS: Tuple[str, ...] = (
    "browser_navigate",
    "browser_snapshot",
    "browser_navigate_back",
    "browser_wait_for",
    "browser_close",
)
BROWSER_MUTATION_TOOLS: Tuple[str, ...] = (
    "browser_click",
    "browser_type",
    "browser_press_key",
)
BROWSER_TOOL_NAMES: Tuple[str, ...] = BROWSER_SAFE_READ_TOOLS + BROWSER_MUTATION_TOOLS

BLOCKED_BROWSER_TOOL_NAMES: frozenset[str] = frozenset({
    "browser_run_code_unsafe",
    "browser_evaluate",
})
BLOCKED_BROWSER_TOOL_PREFIXES: Tuple[str, ...] = ("webmcp_",)

_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})

# Weak-ref registry so unclosed managers are cleaned up on interpreter exit without leaking references.
_ACTIVE_MANAGERS: "weakref.WeakSet[PlaywrightMCPManager]" = weakref.WeakSet()
_ACTIVE_LOCK = threading.Lock()


def _cleanup_active_managers() -> None:
    with _ACTIVE_LOCK:
        managers = list(_ACTIVE_MANAGERS)
    for mgr in managers:
        try:
            mgr.close()
        except Exception:
            pass


atexit.register(_cleanup_active_managers)


def is_blocked_browser_tool(tool_name: str) -> bool:
    """Return True if a browser MCP tool name is explicitly forbidden."""
    norm = str(tool_name or "").strip().lower()
    if not norm:
        return True
    if norm in BLOCKED_BROWSER_TOOL_NAMES:
        return True
    return any(norm.startswith(prefix) for prefix in BLOCKED_BROWSER_TOOL_PREFIXES)


def filter_allowed_browser_tools(tool_names: Sequence[str]) -> List[str]:
    """Return only tool names that are not in the blocked set/prefix list."""
    return [name for name in tool_names if not is_blocked_browser_tool(name)]


def validate_navigation_url(raw_url: str) -> Tuple[bool, str]:
    """Validate that a navigation URL uses strictly ``http`` or ``https`` with a host."""
    url = str(raw_url or "").strip()
    if not url:
        return False, "URL must not be empty."
    if any(ch in url for ch in ("\x00", "\r", "\n")):
        return False, "URL contains forbidden control characters."
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_URL_SCHEMES:
        shown = scheme or "(missing)"
        return (
            False,
            f"Blocked URL scheme '{shown}': only http:// and https:// URLs are allowed.",
        )
    if not parsed.netloc:
        return False, f"Invalid URL '{url}': missing hostname."
    return True, url


def resolve_npx_executable() -> str:
    """Locate ``npx`` (preferring ``npx.cmd`` on Windows) or raise ``FileNotFoundError``."""
    if sys.platform == "win32":
        found = shutil.which("npx.cmd") or shutil.which("npx")
        if found:
            path_obj = Path(found)
            if not path_obj.suffix:
                cmd_sibling = path_obj.with_suffix(".cmd")
                if cmd_sibling.exists():
                    return str(cmd_sibling)
            return found
    else:
        found = shutil.which("npx")
        if found:
            return found
    raise FileNotFoundError(
        "Could not find 'npx' on PATH. Install Node.js (with npm/npx) to enable Playwright-MCP."
    )


def build_playwright_mcp_args(
    *,
    headless: bool = False,
    package: str = DEFAULT_PLAYWRIGHT_MCP_PACKAGE,
    output_dir: Optional[str | Path] = None,
    extra_args: Optional[Sequence[str]] = None,
) -> List[str]:
    """Build stdio launch arguments for ``@playwright/mcp`` with safety flags enforced."""
    args: List[str] = [str(package or DEFAULT_PLAYWRIGHT_MCP_PACKAGE).strip(), "--isolated", "--no-webmcp"]
    if headless:
        args.append("--headless")
    if output_dir is not None and str(output_dir).strip():
        args.extend(["--output-dir", str(output_dir)])
    if extra_args:
        for item in extra_args:
            val = str(item).strip()
            if val and val not in args:
                args.append(val)
    return args


def _extract_tool_input_properties(tool_obj: Any) -> Dict[str, Any]:
    """Read ``input_schema['properties']`` (or ``inputSchema``) from an MCP Tool object."""
    schema = getattr(tool_obj, "input_schema", None)
    if schema is None:
        schema = getattr(tool_obj, "inputSchema", None)
    if isinstance(schema, Mapping):
        props = schema.get("properties")
        if isinstance(props, Mapping):
            return dict(props)
    return {}


def adapt_browser_tool_args(
    tool_name: str,
    args: Mapping[str, Any],
    schema_props: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Dynamically map Jarvis wrapper args to the live Playwright-MCP tool schema.

    Handles both newer ``target``-based schemas and legacy ``ref``-based schemas
    without hardcoding a single ``@playwright/mcp`` version.
    """
    raw = dict(args or {})
    if not schema_props:
        return raw

    props = set(schema_props.keys())
    name = str(tool_name or "").strip()

    if name in ("browser_click", "browser_type"):
        out: Dict[str, Any] = {}
        if "target" in props and "ref" not in props:
            target_val = raw.get("target")
            if target_val is None or not str(target_val).strip():
                target_val = raw.get("ref")
            if target_val is not None:
                out["target"] = target_val
        elif "ref" in props:
            ref_val = raw.get("ref")
            if ref_val is None or not str(ref_val).strip():
                ref_val = raw.get("target")
            if ref_val is not None:
                out["ref"] = ref_val
        elif "target" in props:
            target_val = raw.get("target") or raw.get("ref")
            if target_val is not None:
                out["target"] = target_val

        if "element" in props and raw.get("element") is not None and str(raw.get("element")).strip():
            out["element"] = raw["element"]
        if name == "browser_type":
            if "text" in props and "text" in raw:
                out["text"] = raw["text"]
            if "submit" in props and "submit" in raw:
                out["submit"] = raw["submit"]
        for key, val in raw.items():
            if key in props and key not in out and key not in ("ref", "target", "element"):
                out[key] = val
        return out

    if name == "browser_press_key":
        out = {}
        if "key" in props and "key" in raw:
            out["key"] = raw["key"]
        for key, val in raw.items():
            if key in props and key not in out:
                out[key] = val
        return out or raw

    if name == "browser_wait_for":
        out = {}
        if "text" in props and "text" in raw:
            out["text"] = raw["text"]
        raw_time = raw.get("time", raw.get("time_seconds"))
        if raw_time is not None:
            if "time" in props:
                out["time"] = raw_time
            elif "time_seconds" in props:
                out["time_seconds"] = raw_time
        for key, val in raw.items():
            if key in props and key not in out and key not in ("time", "time_seconds"):
                out[key] = val
        return out

    return raw


def truncate_snapshot(text: str, max_chars: int = DEFAULT_MAX_SNAPSHOT_CHARS) -> Tuple[str, bool, int]:
    """Safely truncate an accessibility snapshot string to at most ``max_chars`` characters."""
    raw = str(text or "")
    total = len(raw)
    try:
        req_limit = int(max_chars)
    except (TypeError, ValueError):
        req_limit = DEFAULT_MAX_SNAPSHOT_CHARS
    limit = max(1, min(req_limit, MAX_SNAPSHOT_CHARS_LIMIT))
    if total <= limit:
        return raw, False, total
    return raw[:limit], True, total


def _extract_result_text(result: Any) -> str:
    """Extract concatenated text content from an MCP v2.x ``CallToolResult``."""
    parts: List[str] = []
    for item in getattr(result, "content", None) or ():
        text = getattr(item, "text", None)
        if text is not None:
            parts.append(str(text))
        elif isinstance(item, Mapping) and "text" in item:
            parts.append(str(item["text"]))
        else:
            parts.append(str(item))
    return redact_secrets("\n".join(parts).strip())


def _is_result_error(result: Any) -> bool:
    """Read ``is_error`` from an MCP v2.x ``CallToolResult``."""
    return bool(getattr(result, "is_error", False))


class PlaywrightMCPManager:
    """Lazy, single-session manager for a ``@playwright/mcp`` stdio subprocess."""

    def __init__(
        self,
        *,
        headless: bool = False,
        package: str = DEFAULT_PLAYWRIGHT_MCP_PACKAGE,
        extra_args: Optional[Sequence[str]] = None,
        output_dir: Optional[str | Path] = None,
        env: Optional[Mapping[str, str]] = None,
        cwd: Optional[str | Path] = None,
        errlog: Optional[TextIO] = None,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
        close_timeout_s: float = DEFAULT_CLOSE_TIMEOUT_S,
        client_factory: Optional[Callable[[StdioServerParameters, TextIO], Any]] = None,
        npx_resolver: Optional[Callable[[], str]] = None,
    ) -> None:
        self.headless = bool(headless)
        self.package = str(package or DEFAULT_PLAYWRIGHT_MCP_PACKAGE).strip()
        self.extra_args: Tuple[str, ...] = tuple(str(a) for a in (extra_args or ()))
        self._output_dir: Optional[Path] = Path(output_dir) if output_dir is not None else None
        self._env = dict(env) if env is not None else None
        self._cwd = cwd
        self._errlog = errlog
        self.connect_timeout_s = max(1.0, float(connect_timeout_s))
        self.call_timeout_s = max(1.0, float(call_timeout_s))
        self.close_timeout_s = max(1.0, float(close_timeout_s))
        self._client_factory = client_factory
        self._npx_resolver = npx_resolver or resolve_npx_executable

        self._state_lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stack: Optional[AsyncExitStack] = None
        self._client: Optional[Any] = None
        self._available_tools: Optional[frozenset[str]] = None
        self._tool_schemas: Dict[str, Dict[str, Any]] = {}
        self.last_server_params: Optional[StdioServerParameters] = None

        with _ACTIVE_LOCK:
            _ACTIVE_MANAGERS.add(self)

    @property
    def is_connected(self) -> bool:
        """Return True when the managed MCP subprocess session is currently open."""
        with self._state_lock:
            return self._client is not None

    def get_tool_schema_properties(self, tool_name: str) -> Optional[Dict[str, Any]]:
        """Return cached ``inputSchema['properties']`` dict for an allowed MCP tool."""
        with self._state_lock:
            props = self._tool_schemas.get(str(tool_name or "").strip())
            return dict(props) if props is not None else None

    def _build_server_params(self) -> StdioServerParameters:
        command = self._npx_resolver()
        eff_output_dir = self._output_dir if self._output_dir is not None else (paths.DATA_DIR / "playwright_tmp")
        try:
            eff_output_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        args = build_playwright_mcp_args(
            headless=self.headless,
            package=self.package,
            output_dir=eff_output_dir,
            extra_args=self.extra_args,
        )
        return StdioServerParameters(
            command=command,
            args=args,
            env=self._env,
            cwd=self._cwd,
        )

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._state_lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            ready = threading.Event()
            holder: Dict[str, asyncio.AbstractEventLoop] = {}

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                holder["loop"] = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        loop.run_until_complete(loop.shutdown_asyncgens())
                    except Exception:
                        pass
                    loop.close()

            thread = threading.Thread(
                target=_runner,
                daemon=True,
                name="playwright-mcp-loop",
            )
            thread.start()
            if not ready.wait(timeout=5.0):
                raise RuntimeError("Timed out starting Playwright-MCP event loop thread.")
            self._loop = holder["loop"]
            self._thread = thread
            return self._loop

    def _run_coro(self, coro: Any, *, timeout: float) -> Any:
        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout=timeout)
        except BaseException:
            if not future.done():
                future.cancel()
            raise

    async def _async_ensure_connected(self) -> Any:
        if self._client is not None:
            return self._client

        params = self._build_server_params()
        self.last_server_params = params

        stack = AsyncExitStack()
        try:
            errlog: TextIO
            if self._errlog is not None:
                errlog = self._errlog
            else:
                # Use os.devnull so stdio_client never fails on missing fileno() under pythonw/pytest.
                errlog = stack.enter_context(open(os.devnull, "w", encoding="utf-8"))

            if self._client_factory is not None:
                client = self._client_factory(params, errlog)
            else:
                transport = stdio_client(params, errlog=errlog)
                client = Client(transport, mode="auto")

            connected_client = await stack.enter_async_context(client)
            listed = await connected_client.list_tools()
            raw_tools = list(getattr(listed, "tools", None) or ())
            raw_names = [
                str(getattr(t, "name", "") or "").strip()
                for t in raw_tools
            ]
            allowed_names = filter_allowed_browser_tools([n for n in raw_names if n])
            allowed_set = frozenset(allowed_names)
            schema_cache: Dict[str, Dict[str, Any]] = {}
            for t in raw_tools:
                tname = str(getattr(t, "name", "") or "").strip()
                if tname and tname in allowed_set:
                    schema_cache[tname] = _extract_tool_input_properties(t)
            with self._state_lock:
                self._stack = stack
                self._client = connected_client
                self._available_tools = allowed_set
                self._tool_schemas = schema_cache
            return connected_client
        except BaseException:
            try:
                await stack.aclose()
            except Exception:
                pass
            raise

    async def _async_disconnect(self, *, call_remote_close: bool = True) -> bool:
        with self._state_lock:
            client = self._client
            stack = self._stack
            avail = self._available_tools
            self._client = None
            self._stack = None
            self._available_tools = None
            self._tool_schemas = {}

        was_connected = client is not None or stack is not None
        if call_remote_close and client is not None and (avail is None or "browser_close" in avail):
            try:
                await asyncio.wait_for(
                    client.call_tool("browser_close", {}),
                    timeout=min(self.close_timeout_s, 5.0),
                )
            except Exception:
                pass
        if stack is not None:
            try:
                await asyncio.wait_for(stack.aclose(), timeout=self.close_timeout_s)
            except Exception:
                pass
        return was_connected

    def list_allowed_tools(self) -> Dict[str, Any]:
        """Connect lazily (if needed) and return allowed MCP tool names (blocked tools excluded)."""
        try:
            async def _op() -> List[str]:
                await self._async_ensure_connected()
                with self._state_lock:
                    return sorted(self._available_tools or ())

            names = self._run_coro(_op(), timeout=self.connect_timeout_s)
            return {"ok": True, "tools": names, "count": len(names)}
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")}

    def call_tool(
        self,
        tool_name: str,
        arguments: Optional[Mapping[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Invoke an allowed Playwright-MCP tool lazily over the managed stdio session."""
        name = str(tool_name or "").strip()
        if is_blocked_browser_tool(name):
            return {
                "ok": False,
                "error": f"Blocked browser tool '{name}' is disabled for security.",
            }

        eff_args = dict(arguments) if isinstance(arguments, Mapping) else {}
        eff_timeout = max(1.0, float(timeout if timeout is not None else self.call_timeout_s))

        async def _op() -> Dict[str, Any]:
            client = await self._async_ensure_connected()
            with self._state_lock:
                schema_props = self._tool_schemas.get(name)
            mapped_args = adapt_browser_tool_args(name, eff_args, schema_props)
            result = await client.call_tool(name, mapped_args)
            text = _extract_result_text(result)
            is_err = _is_result_error(result)
            payload: Dict[str, Any] = {
                "ok": not is_err,
                "tool": name,
                "output": text,
            }
            if is_err:
                payload["error"] = text or f"Browser tool '{name}' reported an error."
            structured = getattr(result, "structured_content", None)
            if structured is not None:
                payload["structured"] = structured
            return payload

        try:
            return self._run_coro(_op(), timeout=max(eff_timeout, self.connect_timeout_s if not self.is_connected else eff_timeout))
        except Exception as exc:
            # Drop broken session state cleanly so a subsequent call won't hang on a dead pipe.
            self.close()
            return {
                "ok": False,
                "tool": name,
                "error": redact_secrets(f"{type(exc).__name__}: {exc}"),
            }

    def close(self, *, call_remote_close: bool = True) -> bool:
        """Cleanly shut down the Playwright-MCP subprocess and background event loop.

        Idempotent and safe to call even if never started, after errors, or during Ctrl+C.
        Returns True if an active session was closed.
        """
        with self._state_lock:
            loop = self._loop
            thread = self._thread
            has_session = self._client is not None or self._stack is not None

        was_connected = False
        if loop is not None and loop.is_running():
            if has_session:
                try:
                    fut = asyncio.run_coroutine_threadsafe(
                        self._async_disconnect(call_remote_close=call_remote_close),
                        loop,
                    )
                    was_connected = bool(fut.result(timeout=self.close_timeout_s + 2.0))
                except BaseException:
                    pass
            try:
                loop.call_soon_threadsafe(loop.stop)
            except Exception:
                pass
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=3.0)
        elif has_session:
            with self._state_lock:
                self._client = None
                self._stack = None
                self._available_tools = None
            was_connected = True

        with self._state_lock:
            self._loop = None
            self._thread = None
            self._client = None
            self._stack = None
            self._available_tools = None
            self._tool_schemas = {}

        return was_connected

    def __enter__(self) -> "PlaywrightMCPManager":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


def build_browser_tool_map(manager: PlaywrightMCPManager) -> Dict[str, Callable[..., Dict[str, Any]]]:
    """Build the safe, structured ``browser_*`` wrapper tool map for ``TaskRunner``."""

    def browser_navigate(url: str) -> Dict[str, Any]:
        """Navigate the isolated browser to an http:// or https:// URL."""
        ok, checked = validate_navigation_url(url)
        if not ok:
            return {"ok": False, "url": str(url or ""), "error": checked}
        res = manager.call_tool("browser_navigate", {"url": checked})
        res.setdefault("url", checked)
        return res

    def browser_snapshot(max_chars: int = DEFAULT_MAX_SNAPSHOT_CHARS) -> Dict[str, Any]:
        """Capture the current page accessibility tree snapshot with element refs."""
        res = manager.call_tool("browser_snapshot", {})
        if not res.get("ok"):
            return res
        raw_text = str(res.get("output") or "")
        clipped, truncated, total = truncate_snapshot(raw_text, max_chars=max_chars)
        try:
            eff_limit = max(1, min(int(max_chars), MAX_SNAPSHOT_CHARS_LIMIT))
        except (TypeError, ValueError):
            eff_limit = DEFAULT_MAX_SNAPSHOT_CHARS
        return {
            "ok": True,
            "snapshot": clipped,
            "truncated": truncated,
            "total_chars": total,
            "max_chars": eff_limit,
        }

    def browser_click(ref: str, element: str) -> Dict[str, Any]:
        """Click an element from the latest browser accessibility snapshot by ref and label."""
        ref_str = str(ref or "").strip()
        elem_str = str(element or "").strip()
        if not ref_str:
            return {"ok": False, "error": "Element 'ref' is required."}
        return manager.call_tool("browser_click", {"ref": ref_str, "element": elem_str})

    def browser_type(ref: str, text: str, element: str, submit: bool = False) -> Dict[str, Any]:
        """Type text into an input element from the latest snapshot, optionally submitting."""
        ref_str = str(ref or "").strip()
        elem_str = str(element or "").strip()
        if not ref_str:
            return {"ok": False, "error": "Element 'ref' is required."}
        return manager.call_tool(
            "browser_type",
            {
                "ref": ref_str,
                "element": elem_str,
                "text": str(text if text is not None else ""),
                "submit": bool(submit),
            },
        )

    def browser_press_key(key: str) -> Dict[str, Any]:
        """Press a keyboard key in the active browser page (for example, Enter or Escape)."""
        key_str = str(key or "").strip()
        if not key_str:
            return {"ok": False, "error": "Key name must not be empty."}
        return manager.call_tool("browser_press_key", {"key": key_str})

    def browser_navigate_back() -> Dict[str, Any]:
        """Navigate back to the previous page in the browser history."""
        return manager.call_tool("browser_navigate_back", {})

    def browser_wait_for(
        text: Optional[str] = None,
        time_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Wait until text appears on the page or for a bounded number of seconds."""
        args: Dict[str, Any] = {}
        if text is not None and str(text).strip():
            args["text"] = str(text)
        if time_seconds is not None:
            try:
                secs = float(time_seconds)
            except (TypeError, ValueError):
                return {"ok": False, "error": "time_seconds must be a number."}
            if secs < 0:
                return {"ok": False, "error": "time_seconds must be non-negative."}
            args["time"] = min(secs, 30.0)
        if not args:
            return {"ok": False, "error": "Provide 'text' or 'time_seconds' to wait for."}
        return manager.call_tool("browser_wait_for", args)

    def browser_close() -> Dict[str, Any]:
        """Close the isolated Playwright browser session and stop its MCP subprocess."""
        if not manager.is_connected:
            manager.close(call_remote_close=False)
            return {"ok": True, "closed": False, "message": "Browser session was not active."}
        closed = manager.close(call_remote_close=True)
        return {"ok": True, "closed": closed, "message": "Browser session closed."}

    candidates: Dict[str, Callable[..., Dict[str, Any]]] = {
        "browser_navigate": browser_navigate,
        "browser_snapshot": browser_snapshot,
        "browser_click": browser_click,
        "browser_type": browser_type,
        "browser_press_key": browser_press_key,
        "browser_navigate_back": browser_navigate_back,
        "browser_wait_for": browser_wait_for,
        "browser_close": browser_close,
    }
    return {k: v for k, v in candidates.items() if not is_blocked_browser_tool(k)}


__all__ = [
    "DEFAULT_PLAYWRIGHT_MCP_PACKAGE",
    "DEFAULT_MAX_SNAPSHOT_CHARS",
    "MAX_SNAPSHOT_CHARS_LIMIT",
    "BROWSER_SAFE_READ_TOOLS",
    "BROWSER_MUTATION_TOOLS",
    "BROWSER_TOOL_NAMES",
    "BLOCKED_BROWSER_TOOL_NAMES",
    "BLOCKED_BROWSER_TOOL_PREFIXES",
    "PlaywrightMCPManager",
    "is_blocked_browser_tool",
    "filter_allowed_browser_tools",
    "validate_navigation_url",
    "resolve_npx_executable",
    "build_playwright_mcp_args",
    "adapt_browser_tool_args",
    "truncate_snapshot",
    "build_browser_tool_map",
]
