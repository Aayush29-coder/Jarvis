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
import ipaddress
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, TextIO, Tuple
from urllib.parse import urlsplit
import weakref

from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from jarvis.core import paths
from jarvis.security.secrets_manager import get_secret, redact_secrets

DEFAULT_PLAYWRIGHT_MCP_PACKAGE = "@playwright/mcp@latest"
BROWSER_PROFILE_MODES: Tuple[str, ...] = ("persistent", "isolated", "extension")
DEFAULT_BROWSER_PROFILE_MODE = "persistent"
DEFAULT_WARM_IDLE_TIMEOUT_S = 300.0
DEFAULT_SIGNIN_URL = "https://accounts.google.com"
SIGNIN_BROWSER_LOCK_MESSAGE = "Close the Jarvis Sign-In browser window before running browser tasks"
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
BROWSER_OPTIONAL_READ_TOOLS: Tuple[str, ...] = (
    "browser_find",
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
_BLOCKED_LOOPBACK_HOSTS = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
})
_BLOCKED_EXTRA_ARG_PREFIXES = (
    "--isolated",
    "--extension",
    "--user-data-dir",
    "--webmcp",
    "--cdp-endpoint",
    "--caps",
    "--executable-path",
)
_SAFE_NPX_ENV_ALLOWLIST = frozenset({
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PUBLIC",
    "NODE_PATH",
    "NODE_OPTIONS",
    "NPM_CONFIG_CACHE",
    "NPM_CONFIG_PREFIX",
    "PLAYWRIGHT_BROWSERS_PATH",
    "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD",
    "DISPLAY",
    "XAUTHORITY",
    "DBUS_SESSION_BUS_ADDRESS",
    "LANG",
    "LC_ALL",
    "TZ",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "NODE_EXTRA_CA_CERTS",
})
_PROFILE_LOCK_ERROR_PATTERNS: Tuple[str, ...] = (
    "processsingleton",
    "singletonlock",
    "profile is already in use",
    "profile appears to be in use",
    "browser is already in use",
    "user data directory is already in use",
    "already running",
)

# Weak-ref registry so unclosed managers are cleaned up on interpreter exit without leaking references.
_ACTIVE_MANAGERS: "weakref.WeakSet[PlaywrightMCPManager]" = weakref.WeakSet()
_ACTIVE_LOCK = threading.Lock()

# Tracks sign-in browser Popen handles launched by launch_signin_browser(), keyed by normalized profile dir.
_SIGNIN_PROCS_LOCK = threading.Lock()
_SIGNIN_PROCS: Dict[str, List[subprocess.Popen[Any]]] = {}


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


def _is_blocked_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(
        addr.is_loopback
        or addr.is_link_local
        or addr.is_private
        or addr.is_unspecified
        or addr.is_multicast
        or addr.is_reserved
    )


def _build_sanitized_npx_env(explicit_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return a minimal allowlisted environment for ``npx`` so API keys/secrets never leak."""
    if explicit_env is not None:
        return dict(explicit_env)
    return {
        k: v
        for k, v in os.environ.items()
        if k.upper() in _SAFE_NPX_ENV_ALLOWLIST
    }


def validate_navigation_url(raw_url: str) -> Tuple[bool, str]:
    """Validate that a navigation URL uses strictly ``http`` or ``https`` and targets a public host.

    Rejects non-http/https schemes, embedded credentials, loopback hostnames,
    RFC1918 private addresses, link-local (including cloud metadata 169.254.169.254),
    unspecified, multicast, and reserved IP literals (including hex/octal/integer IPv4 forms).
    """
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
    if parsed.username is not None or parsed.password is not None:
        return False, "Blocked URL: embedded credentials (user:pass@host) are not allowed."

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False, f"Invalid URL '{url}': missing hostname."
    if host in _BLOCKED_LOOPBACK_HOSTS or host.endswith(".localhost"):
        return False, f"Blocked URL host '{host}': loopback addresses are not allowed."

    raw_ip = host.strip("[]")
    try:
        ip_obj = ipaddress.ip_address(raw_ip)
    except ValueError:
        ip_obj = None
    if ip_obj is None and ":" not in raw_ip:
        # Catch obfuscated IPv4 literals (e.g., 2130706433, 0x7f000001, 127.1, 0177.0.0.1) without DNS.
        try:
            packed = socket.inet_aton(raw_ip)
            ip_obj = ipaddress.IPv4Address(packed)
        except OSError:
            ip_obj = None
    if ip_obj is not None and _is_blocked_ip(ip_obj):
        return (
            False,
            f"Blocked URL host '{host}': loopback, link-local, or private network addresses are not allowed.",
        )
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


def normalize_browser_profile_mode(
    value: Optional[str],
    *,
    default: str = DEFAULT_BROWSER_PROFILE_MODE,
    strict_validation: bool = False,
) -> str:
    """Normalize browser profile mode to ``persistent``, ``isolated``, or ``extension``."""
    raw = str(value if value is not None else "").strip().lower()
    if not raw:
        return default
    if raw in BROWSER_PROFILE_MODES:
        return raw
    if strict_validation:
        raise ValueError(
            f"Invalid browser_profile_mode '{value}'. Expected one of: {', '.join(BROWSER_PROFILE_MODES)}."
        )
    return default


def resolve_browser_profile_mode(explicit: Optional[str] = None) -> str:
    """Resolve effective profile mode: explicit arg -> settings.json -> ``'persistent'``."""
    if explicit is not None and str(explicit).strip():
        return normalize_browser_profile_mode(explicit, strict_validation=True)
    try:
        from jarvis.core.settings_store import load_settings

        settings = load_settings()
        return normalize_browser_profile_mode(
            settings.get("browser_profile_mode"),
            default=DEFAULT_BROWSER_PROFILE_MODE,
        )
    except Exception:
        return DEFAULT_BROWSER_PROFILE_MODE


def resolve_browser_profile_dir(explicit: Optional[str | Path] = None) -> Path:
    """Resolve persistent Playwright browser profile directory (respects ``JARVIS_DATA_DIR``)."""
    if explicit is not None and str(explicit).strip():
        return Path(explicit)
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    if override:
        return Path(override) / "browser_profile"
    return paths.BROWSER_PROFILE_DIR


def load_extension_token() -> str:
    """Load optional ``PLAYWRIGHT_MCP_EXTENSION_TOKEN`` from DPAPI vault or env var."""
    for vault_key in ("playwright_mcp_extension_token", "PLAYWRIGHT_MCP_EXTENSION_TOKEN"):
        try:
            tok = str(get_secret(vault_key) or "").strip()
            if tok:
                return tok
        except Exception:
            pass
    return str(os.environ.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN", "") or "").strip()


def build_playwright_mcp_args(
    *,
    profile_mode: Optional[str] = None,
    user_data_dir: Optional[str | Path] = None,
    headless: bool = False,
    package: str = DEFAULT_PLAYWRIGHT_MCP_PACKAGE,
    output_dir: Optional[str | Path] = None,
    extra_args: Optional[Sequence[str]] = None,
) -> List[str]:
    """Build stdio launch args for ``@playwright/mcp`` with mutually exclusive profile flags.

    Modes:
      - ``"persistent"`` (default): ``--user-data-dir=<dir> --no-webmcp`` (never ``--isolated``).
      - ``"isolated"``: ``--isolated --no-webmcp``.
      - ``"extension"``: ``--extension --no-webmcp`` (never ``--isolated`` or ``--user-data-dir``).
    """
    eff_mode = normalize_browser_profile_mode(profile_mode, default=DEFAULT_BROWSER_PROFILE_MODE)
    args: List[str] = [str(package or DEFAULT_PLAYWRIGHT_MCP_PACKAGE).strip()]
    if eff_mode == "persistent":
        eff_dir = resolve_browser_profile_dir(user_data_dir)
        args.extend([f"--user-data-dir={eff_dir}", "--no-webmcp"])
    elif eff_mode == "isolated":
        args.extend(["--isolated", "--no-webmcp"])
    else:
        args.extend(["--extension", "--no-webmcp"])

    if headless:
        args.append("--headless")
    if output_dir is not None and str(output_dir).strip():
        args.extend(["--output-dir", str(output_dir)])
    if extra_args:
        for item in extra_args:
            val = str(item).strip()
            if not val:
                continue
            low = val.lower()
            if any(low == p or low.startswith(f"{p}=") for p in _BLOCKED_EXTRA_ARG_PREFIXES):
                continue
            if val not in args:
                args.append(val)
    return args


def _normalize_profile_key(profile_dir: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(profile_dir)))


def _is_proc_alive(proc: Any) -> bool:
    try:
        return proc is not None and proc.poll() is None
    except Exception:
        return False


def _is_profile_lock_error(message: str) -> bool:
    low = str(message or "").lower()
    return any(pat in low for pat in _PROFILE_LOCK_ERROR_PATTERNS)


def is_signin_browser_running(user_data_dir: Optional[str | Path] = None) -> bool:
    """Return True if a Jarvis Sign-In browser launched for ``user_data_dir`` is still running."""
    key = _normalize_profile_key(resolve_browser_profile_dir(user_data_dir))
    with _SIGNIN_PROCS_LOCK:
        procs = _SIGNIN_PROCS.get(key)
        if not procs:
            return False
        alive = [p for p in procs if _is_proc_alive(p)]
        if alive:
            _SIGNIN_PROCS[key] = alive
            return True
        _SIGNIN_PROCS.pop(key, None)
        return False


def launch_signin_browser(
    url: str = DEFAULT_SIGNIN_URL,
    *,
    user_data_dir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Launch Chrome/Edge windowlessly on the persistent Jarvis browser profile for manual sign-in."""
    from jarvis.tools.actions import _find_chromium_exe

    ok, checked_url = validate_navigation_url(url or DEFAULT_SIGNIN_URL)
    if not ok:
        return {"ok": False, "error": checked_url}
    exe = _find_chromium_exe()
    if not exe:
        return {"ok": False, "error": "Could not find chrome.exe or msedge.exe on this PC."}
    eff_dir = resolve_browser_profile_dir(user_data_dir)
    eff_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe,
        f"--user-data-dir={eff_dir}",
        "--no-first-run",
        "--start-maximized",
        checked_url,
    ]
    kwargs: Dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000
    proc = subprocess.Popen(cmd, **kwargs)
    key = _normalize_profile_key(eff_dir)
    with _SIGNIN_PROCS_LOCK:
        existing = [p for p in _SIGNIN_PROCS.get(key, []) if _is_proc_alive(p)]
        existing.append(proc)
        _SIGNIN_PROCS[key] = existing
    return {
        "ok": True,
        "status": "launched",
        "exe": Path(exe).name,
        "profile_dir": str(eff_dir),
        "url": checked_url,
    }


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
        profile_mode: Optional[str] = None,
        user_data_dir: Optional[str | Path] = None,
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
        self.profile_mode: str = resolve_browser_profile_mode(profile_mode)
        self._user_data_dir: Optional[Path] = Path(user_data_dir) if user_data_dir is not None else None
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
        self._connect_lock: Optional[asyncio.Lock] = None
        self._connect_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._op_lock: Optional[asyncio.Lock] = None
        self._op_lock_loop: Optional[asyncio.AbstractEventLoop] = None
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

    def has_tool(self, tool_name: str) -> bool:
        """Return True if ``list_tools()`` advertised the given allowed tool name."""
        name = str(tool_name or "").strip()
        if not name or is_blocked_browser_tool(name):
            return False
        with self._state_lock:
            return bool(self._available_tools and name in self._available_tools)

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
        eff_user_data_dir: Optional[Path] = None
        if self.profile_mode == "persistent":
            eff_user_data_dir = resolve_browser_profile_dir(self._user_data_dir)
            try:
                eff_user_data_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        eff_env = _build_sanitized_npx_env(self._env)
        if self.profile_mode == "extension":
            ext_tok = load_extension_token()
            if ext_tok:
                eff_env["PLAYWRIGHT_MCP_EXTENSION_TOKEN"] = ext_tok
        args = build_playwright_mcp_args(
            profile_mode=self.profile_mode,
            user_data_dir=eff_user_data_dir,
            headless=self.headless,
            package=self.package,
            output_dir=eff_output_dir,
            extra_args=self.extra_args,
        )
        return StdioServerParameters(
            command=command,
            args=args,
            env=eff_env,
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

    def _format_error(self, exc: BaseException) -> str:
        msg = str(exc or "")
        if self.profile_mode == "persistent" and (
            msg == SIGNIN_BROWSER_LOCK_MESSAGE or _is_profile_lock_error(msg)
        ):
            return SIGNIN_BROWSER_LOCK_MESSAGE
        return redact_secrets(f"{type(exc).__name__}: {exc}")

    def _get_connect_lock(self) -> asyncio.Lock:
        """Return an ``asyncio.Lock`` bound to the currently running event loop."""
        cur_loop = asyncio.get_running_loop()
        with self._state_lock:
            if self._connect_lock is None or self._connect_lock_loop is not cur_loop:
                self._connect_lock = asyncio.Lock()
                self._connect_lock_loop = cur_loop
            return self._connect_lock

    def _get_op_lock(self) -> asyncio.Lock:
        """Return a per-loop ``asyncio.Lock`` serializing MCP tool operations."""
        cur_loop = asyncio.get_running_loop()
        with self._state_lock:
            if self._op_lock is None or self._op_lock_loop is not cur_loop:
                self._op_lock = asyncio.Lock()
                self._op_lock_loop = cur_loop
            return self._op_lock

    async def _async_ensure_connected(self) -> Any:
        with self._state_lock:
            existing = self._client
        if existing is not None:
            return existing

        async with self._get_connect_lock():
            with self._state_lock:
                existing = self._client
            if existing is not None:
                return existing

            if self.profile_mode == "persistent" and is_signin_browser_running(self._user_data_dir):
                raise RuntimeError(SIGNIN_BROWSER_LOCK_MESSAGE)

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
            err_msg = self._format_error(exc)
            out: Dict[str, Any] = {"ok": False, "error": err_msg}
            if err_msg == SIGNIN_BROWSER_LOCK_MESSAGE:
                out["profile_locked"] = True
            return out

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
            async with self._get_op_lock():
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
                if self.profile_mode == "persistent" and _is_profile_lock_error(text):
                    payload["output"] = SIGNIN_BROWSER_LOCK_MESSAGE
                    payload["error"] = SIGNIN_BROWSER_LOCK_MESSAGE
                    payload["profile_locked"] = True
                else:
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
            err_msg = self._format_error(exc)
            out: Dict[str, Any] = {
                "ok": False,
                "tool": name,
                "error": err_msg,
            }
            if err_msg == SIGNIN_BROWSER_LOCK_MESSAGE:
                out["profile_locked"] = True
            return out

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
            self._connect_lock = None
            self._connect_lock_loop = None
            self._op_lock = None
            self._op_lock_loop = None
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

    def browser_find(query: str) -> Dict[str, Any]:
        """Search the current browser page snapshot for matching text or elements."""
        q_str = str(query or "").strip()
        if not q_str:
            return {"ok": False, "error": "Search 'query' must not be empty."}
        props = manager.get_tool_schema_properties("browser_find") or {}
        if "text" in props and "query" not in props:
            return manager.call_tool("browser_find", {"text": q_str})
        return manager.call_tool("browser_find", {"query": q_str})

    def browser_close() -> Dict[str, Any]:
        """Close the Playwright browser session and stop its MCP subprocess."""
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
    if manager.has_tool("browser_find"):
        candidates["browser_find"] = browser_find
    return {k: v for k, v in candidates.items() if not is_blocked_browser_tool(k)}


__all__ = [
    "DEFAULT_PLAYWRIGHT_MCP_PACKAGE",
    "BROWSER_PROFILE_MODES",
    "DEFAULT_BROWSER_PROFILE_MODE",
    "DEFAULT_WARM_IDLE_TIMEOUT_S",
    "DEFAULT_SIGNIN_URL",
    "SIGNIN_BROWSER_LOCK_MESSAGE",
    "DEFAULT_MAX_SNAPSHOT_CHARS",
    "MAX_SNAPSHOT_CHARS_LIMIT",
    "BROWSER_SAFE_READ_TOOLS",
    "BROWSER_OPTIONAL_READ_TOOLS",
    "BROWSER_MUTATION_TOOLS",
    "BROWSER_TOOL_NAMES",
    "BLOCKED_BROWSER_TOOL_NAMES",
    "BLOCKED_BROWSER_TOOL_PREFIXES",
    "PlaywrightMCPManager",
    "is_blocked_browser_tool",
    "filter_allowed_browser_tools",
    "validate_navigation_url",
    "resolve_npx_executable",
    "normalize_browser_profile_mode",
    "resolve_browser_profile_mode",
    "resolve_browser_profile_dir",
    "load_extension_token",
    "build_playwright_mcp_args",
    "is_signin_browser_running",
    "launch_signin_browser",
    "adapt_browser_tool_args",
    "truncate_snapshot",
    "build_browser_tool_map",
]
