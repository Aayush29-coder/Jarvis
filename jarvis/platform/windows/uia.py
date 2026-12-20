"""Native Windows UI Automation (UIA) tools via ``pywinauto`` (Phase 2).

Operates strictly on structured UIA accessibility trees (never raw screen
coordinates) and returns compact, hard-capped JSON payloads with clean
timeouts and structured ``{"ok": False, "error": "..."}`` failures.

Risk tiers (registered in ``jarvis.security.permission_broker.TOOL_RISK_TIERS``):
  - AUTO_ALLOW: ``uia_list_windows``, ``uia_inspect_window``
  - CONFIRM:    ``uia_click_control``, ``uia_type_text``
  - HIGH_RISK:  ``uia_send_keys``
"""

from __future__ import annotations

import re
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from jarvis.security.secrets_manager import redact_secrets

DEFAULT_UIA_TIMEOUT_S = 10.0
DEFAULT_MAX_WINDOWS = 100
DEFAULT_MAX_UIA_DEPTH = 6
MAX_UIA_DEPTH_LIMIT = 6
DEFAULT_MAX_UIA_NODES = 200
MAX_UIA_NODES_LIMIT = 300
_CONTROL_SEARCH_MAX_DEPTH = 10
_CONTROL_SEARCH_MAX_NODES = 500
_MAX_NAME_CHARS = 160
_MAX_AUTO_ID_CHARS = 120

UIA_SAFE_READ_TOOLS: Tuple[str, ...] = (
    "uia_list_windows",
    "uia_inspect_window",
)
UIA_MUTATION_TOOLS: Tuple[str, ...] = (
    "uia_click_control",
    "uia_type_text",
    "uia_send_keys",
)
UIA_TOOL_NAMES: Tuple[str, ...] = UIA_SAFE_READ_TOOLS + UIA_MUTATION_TOOLS

# Mandatory repo rule: never run deep UIA COM tree walks on browser executables.
_BROWSER_PROCESS_NAMES = frozenset({
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "vivaldi.exe",
    "chromium.exe",
})


def _escape_pywinauto_literal(text: str) -> str:
    """Escape pywinauto ``type_keys`` metacharacters so literal text cannot trigger hotkeys."""
    special = set("{}()+^%~")
    out: List[str] = []
    for ch in str(text or ""):
        if ch in special:
            out.append("{" + ch + "}")
        elif ch == "\r":
            continue
        elif ch == "\n":
            out.append("{ENTER}")
        elif ch == "\t":
            out.append("{TAB}")
        else:
            out.append(ch)
    return "".join(out)


def _default_desktop_factory() -> Any:
    """Lazy-import ``pywinauto.Desktop`` and return a UIA backend handle."""
    from pywinauto import Desktop  # type: ignore[import-untyped]

    return Desktop(backend="uia")


def _lookup_process_name(pid: Any) -> str:
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return ""
    if pid_int <= 0:
        return ""
    try:
        import psutil

        return str(psutil.Process(pid_int).name() or "")
    except Exception:
        return ""


def _safe_element_info(ctrl: Any) -> Dict[str, Any]:
    """Read compact UIA identity fields from a pywinauto wrapper without throwing."""
    info = getattr(ctrl, "element_info", None)
    raw_name = ""
    raw_type = ""
    raw_auto_id = ""
    raw_handle: Any = 0
    raw_pid: Any = 0

    if info is not None:
        try:
            raw_name = str(getattr(info, "name", "") or "")
        except Exception:
            pass
        try:
            raw_type = str(getattr(info, "control_type", "") or "")
        except Exception:
            pass
        try:
            raw_auto_id = str(getattr(info, "automation_id", "") or "")
        except Exception:
            pass
        try:
            raw_handle = getattr(info, "handle", 0) or 0
        except Exception:
            pass
        try:
            raw_pid = getattr(info, "process_id", 0) or 0
        except Exception:
            pass

    if not raw_name:
        wt = getattr(ctrl, "window_text", None)
        if callable(wt):
            try:
                raw_name = str(wt() or "")
            except Exception:
                pass

    if not raw_handle:
        handle_attr = getattr(ctrl, "handle", None)
        if handle_attr:
            raw_handle = handle_attr

    if not raw_pid:
        pid_fn = getattr(ctrl, "process_id", None)
        if callable(pid_fn):
            try:
                raw_pid = pid_fn() or 0
            except Exception:
                pass

    try:
        handle_int = int(raw_handle or 0)
    except (TypeError, ValueError):
        handle_int = 0
    try:
        pid_int = int(raw_pid or 0)
    except (TypeError, ValueError):
        pid_int = 0

    return {
        "name": raw_name[:_MAX_NAME_CHARS],
        "control_type": raw_type,
        "automation_id": raw_auto_id[:_MAX_AUTO_ID_CHARS],
        "handle": handle_int,
        "pid": pid_int,
    }


def _is_window_visible(win: Any) -> bool:
    checker = getattr(win, "is_visible", None)
    if not callable(checker):
        return True
    try:
        return bool(checker())
    except Exception:
        return False


def _safe_children(ctrl: Any) -> List[Any]:
    fn = getattr(ctrl, "children", None)
    if not callable(fn):
        return []
    try:
        res = fn()
        return list(res) if res is not None else []
    except Exception:
        return []


def _reject_if_browser_window(
    win: Any,
    action_hint: str = "use browser_* (Playwright-MCP) instead",
) -> Optional[Dict[str, Any]]:
    win_info = _safe_element_info(win)
    proc_name = _lookup_process_name(win_info["pid"])
    if proc_name.lower() in _BROWSER_PROCESS_NAMES:
        return {
            "ok": False,
            "error": (
                f"Refusing UIA operation on browser process '{proc_name}'; "
                f"{action_hint}."
            ),
        }
    return None


def _compile_title_regex(title_re: str) -> Tuple[Optional[re.Pattern[str]], str]:
    raw = str(title_re or "").strip()
    if not raw:
        return None, "Parameter 'title_re' must not be empty."
    try:
        return re.compile(raw), ""
    except re.error as exc:
        return None, f"Invalid regex '{raw}': {exc}"


def _find_matching_window(desktop: Any, pattern: re.Pattern[str]) -> Optional[Any]:
    windows_fn = getattr(desktop, "windows", None)
    if not callable(windows_fn):
        return None
    for win in windows_fn() or ():
        if not _is_window_visible(win):
            continue
        info = _safe_element_info(win)
        if info["name"] and pattern.search(info["name"]):
            return win
    return None


def _matches_control_criteria(
    info: Dict[str, Any],
    *,
    name: Optional[str],
    auto_id: Optional[str],
    control_type: Optional[str],
) -> bool:
    if name is not None and str(name).strip():
        if info["name"].strip().lower() != str(name).strip().lower():
            return False
    if auto_id is not None and str(auto_id).strip():
        if info["automation_id"].strip() != str(auto_id).strip():
            return False
    if control_type is not None and str(control_type).strip():
        if info["control_type"].strip().lower() != str(control_type).strip().lower():
            return False
    return True


def _find_matching_control(
    win: Any,
    *,
    name: Optional[str],
    auto_id: Optional[str],
    control_type: Optional[str],
    max_depth: int = _CONTROL_SEARCH_MAX_DEPTH,
    max_nodes: int = _CONTROL_SEARCH_MAX_NODES,
) -> Tuple[Optional[Any], bool]:
    """Breadth-first bounded UIA tree search returning ``(control, truncated)``."""
    queue: List[Tuple[Any, int]] = [(win, 0)]
    visited = 0
    truncated = False

    while queue:
        node, depth = queue.pop(0)
        visited += 1
        if depth > 0:
            info = _safe_element_info(node)
            if _matches_control_criteria(info, name=name, auto_id=auto_id, control_type=control_type):
                return node, truncated
        if visited >= max_nodes:
            if queue or (depth < max_depth and _safe_children(node)):
                truncated = True
            break
        if depth < max_depth:
            for child in _safe_children(node):
                queue.append((child, depth + 1))
        elif _safe_children(node):
            truncated = True
    return None, truncated


def _build_capped_tree(
    root: Any,
    *,
    max_depth: int,
    max_nodes: int,
) -> Tuple[Dict[str, Any], int, bool]:
    """Build a compact JSON accessibility tree strictly capped at ``max_depth`` and ``max_nodes``."""
    state = {"count": 0, "truncated": False}

    def _visit(ctrl: Any, depth: int) -> Optional[Dict[str, Any]]:
        if state["count"] >= max_nodes:
            state["truncated"] = True
            return None
        state["count"] += 1
        info = _safe_element_info(ctrl)
        node: Dict[str, Any] = {
            "name": info["name"],
            "control_type": info["control_type"],
            "automation_id": info["automation_id"],
        }
        raw_children = _safe_children(ctrl)
        if not raw_children:
            return node
        if depth >= max_depth:
            state["truncated"] = True
            return node

        children_out: List[Dict[str, Any]] = []
        for child in raw_children:
            if state["count"] >= max_nodes:
                state["truncated"] = True
                break
            child_node = _visit(child, depth + 1)
            if child_node is not None:
                children_out.append(child_node)
        if children_out:
            node["children"] = children_out
        return node

    tree = _visit(root, 0) or {"name": "", "control_type": "", "automation_id": ""}
    return tree, state["count"], state["truncated"]


def _run_with_timeout(
    fn: Callable[[], Dict[str, Any]],
    *,
    timeout_s: float = DEFAULT_UIA_TIMEOUT_S,
    allow_non_windows: bool = False,
) -> Dict[str, Any]:
    """Run a UIA/COM operation on a daemon thread with a hard wall-clock timeout.

    Intentionally avoids ``ThreadPoolExecutor.__exit__`` so a hung COM call can
    never block shutdown forever waiting on the stuck thread.
    """
    if sys.platform != "win32" and not allow_non_windows:
        return {"ok": False, "error": "Windows UI Automation is only available on Windows."}

    eff_timeout = max(0.05, float(timeout_s))
    done = threading.Event()
    outcome: Dict[str, Any] = {}

    def _worker() -> None:
        com_inited = False
        if sys.platform == "win32" and not allow_non_windows:
            try:
                import pythoncom  # type: ignore[import-untyped]

                pythoncom.CoInitialize()
                com_inited = True
            except Exception:
                pass
        try:
            res = fn()
            if isinstance(res, dict):
                outcome["result"] = res
            else:
                outcome["result"] = {"ok": True, "output": res}
        except Exception as exc:
            outcome["error"] = redact_secrets(f"{type(exc).__name__}: {exc}")
        finally:
            if com_inited:
                try:
                    import pythoncom  # type: ignore[import-untyped]

                    pythoncom.CoUninitialize()
                except Exception:
                    pass
            done.set()

    thread = threading.Thread(target=_worker, daemon=True, name="jarvis-uia-call")
    thread.start()
    if not done.wait(timeout=eff_timeout):
        return {"ok": False, "error": f"UIA operation timed out after {eff_timeout:.2f}s."}
    if "error" in outcome:
        return {"ok": False, "error": outcome["error"]}
    return outcome.get("result", {"ok": False, "error": "UIA operation produced no result."})


def _invoke_control_action(ctrl: Any) -> str:
    """Activate a control strictly via UIA patterns/methods (never raw screen coordinates)."""
    for method_name in ("invoke", "toggle", "select", "click"):
        fn = getattr(ctrl, method_name, None)
        if not callable(fn):
            continue
        try:
            fn()
            return method_name
        except Exception as exc:
            # Move to the next UIA pattern only when the current pattern is unsupported.
            err_name = type(exc).__name__
            if method_name == "click":
                raise
            if any(tok in err_name.lower() for tok in ("pattern", "attribute", "notimplemented")):
                continue
            if "not supported" in str(exc).lower() or "no pattern" in str(exc).lower():
                continue
            raise
    raise RuntimeError("Control does not expose an invocable UIA action (invoke/toggle/select/click).")


def _set_control_text(ctrl: Any, text: str) -> str:
    """Set text via UIA ValuePattern first, falling back to literal escaped ``type_keys``."""
    set_edit = getattr(ctrl, "set_edit_text", None)
    if callable(set_edit):
        try:
            set_edit(text)
            return "set_edit_text"
        except Exception as exc:
            err_low = f"{type(exc).__name__} {exc}".lower()
            if not any(tok in err_low for tok in ("pattern", "not supported", "readonly", "edit", "notimplemented")):
                raise

    set_focus = getattr(ctrl, "set_focus", None)
    if callable(set_focus):
        try:
            set_focus()
        except Exception:
            pass
    type_keys = getattr(ctrl, "type_keys", None)
    if callable(type_keys):
        type_keys(_escape_pywinauto_literal(text), with_spaces=True, set_foreground=False)
        return "type_keys_literal"
    raise RuntimeError("Control does not support set_edit_text or type_keys.")


def build_uia_tool_map(
    *,
    timeout_s: float = DEFAULT_UIA_TIMEOUT_S,
    desktop_factory: Optional[Callable[[], Any]] = None,
) -> Dict[str, Callable[..., Dict[str, Any]]]:
    """Build the structured ``uia_*`` tool map for ``TaskRunner``."""
    eff_factory = desktop_factory or _default_desktop_factory
    allow_non_win = desktop_factory is not None

    def uia_list_windows() -> Dict[str, Any]:
        """List visible top-level Windows desktop windows with titles, handles, and process names."""

        def _op() -> Dict[str, Any]:
            desktop = eff_factory()
            windows_out: List[Dict[str, Any]] = []
            raw_windows = list(desktop.windows() or ())
            truncated = False
            for win in raw_windows:
                if not _is_window_visible(win):
                    continue
                info = _safe_element_info(win)
                if not info["name"] and not info["handle"]:
                    continue
                if len(windows_out) >= DEFAULT_MAX_WINDOWS:
                    truncated = True
                    break
                windows_out.append({
                    "title": info["name"],
                    "handle": info["handle"],
                    "process_name": _lookup_process_name(info["pid"]),
                    "pid": info["pid"],
                })
            return {
                "ok": True,
                "count": len(windows_out),
                "windows": windows_out,
                "truncated": truncated,
            }

        return _run_with_timeout(_op, timeout_s=timeout_s, allow_non_windows=allow_non_win)

    def uia_inspect_window(
        title_re: str,
        max_depth: int = DEFAULT_MAX_UIA_DEPTH,
        max_nodes: int = DEFAULT_MAX_UIA_NODES,
    ) -> Dict[str, Any]:
        """Inspect a window's UIA accessibility tree as compact capped JSON."""
        pattern, err = _compile_title_regex(title_re)
        if pattern is None:
            return {"ok": False, "error": err}

        try:
            eff_depth = max(0, min(int(max_depth), MAX_UIA_DEPTH_LIMIT))
        except (TypeError, ValueError):
            eff_depth = DEFAULT_MAX_UIA_DEPTH
        try:
            eff_nodes = max(1, min(int(max_nodes), MAX_UIA_NODES_LIMIT))
        except (TypeError, ValueError):
            eff_nodes = DEFAULT_MAX_UIA_NODES

        def _op() -> Dict[str, Any]:
            desktop = eff_factory()
            win = _find_matching_window(desktop, pattern)
            if win is None:
                return {"ok": False, "error": f"No visible window matching regex '{title_re}'."}
            blocked = _reject_if_browser_window(
                win,
                action_hint="use browser_snapshot (Playwright-MCP) instead",
            )
            if blocked is not None:
                return blocked
            win_info = _safe_element_info(win)
            proc_name = _lookup_process_name(win_info["pid"])
            tree, count, truncated = _build_capped_tree(
                win,
                max_depth=eff_depth,
                max_nodes=eff_nodes,
            )
            return {
                "ok": True,
                "title": win_info["name"],
                "handle": win_info["handle"],
                "process_name": proc_name,
                "node_count": count,
                "max_depth": eff_depth,
                "max_nodes": eff_nodes,
                "truncated": truncated,
                "tree": tree,
            }

        return _run_with_timeout(_op, timeout_s=timeout_s, allow_non_windows=allow_non_win)

    def uia_click_control(
        title_re: str,
        name: Optional[str] = None,
        auto_id: Optional[str] = None,
        control_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Click/invoke a control inside a window using structured UIA selectors only."""
        pattern, err = _compile_title_regex(title_re)
        if pattern is None:
            return {"ok": False, "error": err}
        if not any(str(v or "").strip() for v in (name, auto_id, control_type)):
            return {
                "ok": False,
                "error": "Provide at least one selector: name, auto_id, or control_type.",
            }

        def _op() -> Dict[str, Any]:
            desktop = eff_factory()
            win = _find_matching_window(desktop, pattern)
            if win is None:
                return {"ok": False, "error": f"No visible window matching regex '{title_re}'."}
            blocked = _reject_if_browser_window(
                win,
                action_hint="use browser_click (Playwright-MCP) instead",
            )
            if blocked is not None:
                return blocked
            ctrl, truncated = _find_matching_control(
                win,
                name=name,
                auto_id=auto_id,
                control_type=control_type,
            )
            if ctrl is None:
                suffix = " (search tree truncated)" if truncated else ""
                return {
                    "ok": False,
                    "error": f"Control not found in window matching '{title_re}'{suffix}.",
                }
            method = _invoke_control_action(ctrl)
            win_info = _safe_element_info(win)
            ctrl_info = _safe_element_info(ctrl)
            return {
                "ok": True,
                "window": win_info["name"],
                "method": method,
                "control": {
                    "name": ctrl_info["name"],
                    "control_type": ctrl_info["control_type"],
                    "automation_id": ctrl_info["automation_id"],
                },
            }

        return _run_with_timeout(_op, timeout_s=timeout_s, allow_non_windows=allow_non_win)

    def uia_type_text(
        title_re: str,
        text: str,
        name: Optional[str] = None,
        auto_id: Optional[str] = None,
        control_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Type literal text into a window control selected by structured UIA attributes."""
        pattern, err = _compile_title_regex(title_re)
        if pattern is None:
            return {"ok": False, "error": err}
        if not any(str(v or "").strip() for v in (name, auto_id, control_type)):
            return {
                "ok": False,
                "error": "Provide at least one selector: name, auto_id, or control_type.",
            }
        value = str(text if text is not None else "")

        def _op() -> Dict[str, Any]:
            desktop = eff_factory()
            win = _find_matching_window(desktop, pattern)
            if win is None:
                return {"ok": False, "error": f"No visible window matching regex '{title_re}'."}
            blocked = _reject_if_browser_window(
                win,
                action_hint="use browser_type (Playwright-MCP) instead",
            )
            if blocked is not None:
                return blocked
            ctrl, truncated = _find_matching_control(
                win,
                name=name,
                auto_id=auto_id,
                control_type=control_type,
            )
            if ctrl is None:
                suffix = " (search tree truncated)" if truncated else ""
                return {
                    "ok": False,
                    "error": f"Control not found in window matching '{title_re}'{suffix}.",
                }
            method = _set_control_text(ctrl, value)
            win_info = _safe_element_info(win)
            ctrl_info = _safe_element_info(ctrl)
            return {
                "ok": True,
                "window": win_info["name"],
                "method": method,
                "chars_typed": len(value),
                "control": {
                    "name": ctrl_info["name"],
                    "control_type": ctrl_info["control_type"],
                    "automation_id": ctrl_info["automation_id"],
                },
            }

        return _run_with_timeout(_op, timeout_s=timeout_s, allow_non_windows=allow_non_win)

    def uia_send_keys(title_re: str, keys: str) -> Dict[str, Any]:
        """Send raw pywinauto keystrokes/hotkeys to a matching window (HIGH_RISK)."""
        pattern, err = _compile_title_regex(title_re)
        if pattern is None:
            return {"ok": False, "error": err}
        key_spec = str(keys or "")
        if not key_spec:
            return {"ok": False, "error": "Parameter 'keys' must not be empty."}

        def _op() -> Dict[str, Any]:
            desktop = eff_factory()
            win = _find_matching_window(desktop, pattern)
            if win is None:
                return {"ok": False, "error": f"No visible window matching regex '{title_re}'."}
            blocked = _reject_if_browser_window(
                win,
                action_hint="use browser_press_key (Playwright-MCP) instead",
            )
            if blocked is not None:
                return blocked
            set_focus = getattr(win, "set_focus", None)
            if callable(set_focus):
                try:
                    set_focus()
                except Exception:
                    pass
            type_keys = getattr(win, "type_keys", None)
            if not callable(type_keys):
                return {"ok": False, "error": "Target window does not support type_keys."}
            type_keys(key_spec, with_spaces=True, set_foreground=True)
            win_info = _safe_element_info(win)
            return {
                "ok": True,
                "window": win_info["name"],
                "keys_sent": redact_secrets(key_spec),
            }

        return _run_with_timeout(_op, timeout_s=timeout_s, allow_non_windows=allow_non_win)

    return {
        "uia_list_windows": uia_list_windows,
        "uia_inspect_window": uia_inspect_window,
        "uia_click_control": uia_click_control,
        "uia_type_text": uia_type_text,
        "uia_send_keys": uia_send_keys,
    }


class WindowsUIAAdapter:
    """Thin ``UIAutomationAdapter`` wrapping ``build_uia_tool_map()``."""

    def __init__(self, *, desktop_factory: Optional[Callable[[], Any]] = None) -> None:
        self._desktop_factory = desktop_factory
        self._tools: Optional[Dict[str, Callable[..., Any]]] = None

    def _get_tools(self) -> Dict[str, Callable[..., Any]]:
        if self._tools is None:
            self._tools = build_uia_tool_map(desktop_factory=self._desktop_factory)
        return self._tools

    def list_windows(self, max_windows: int = DEFAULT_MAX_WINDOWS) -> Dict[str, Any]:
        return self._get_tools()["uia_list_windows"](max_windows=max_windows)

    def inspect_window(
        self,
        title_re: str,
        *,
        max_depth: int = DEFAULT_MAX_UIA_DEPTH,
        max_nodes: int = DEFAULT_MAX_UIA_NODES,
    ) -> Dict[str, Any]:
        return self._get_tools()["uia_inspect_window"](
            title_re, max_depth=max_depth, max_nodes=max_nodes
        )

    def click_control(
        self,
        title_re: str,
        *,
        name: str = "",
        auto_id: str = "",
        control_type: str = "",
    ) -> Dict[str, Any]:
        return self._get_tools()["uia_click_control"](
            title_re, name=name, auto_id=auto_id, control_type=control_type
        )

    def type_text(
        self,
        title_re: str,
        text: str,
        *,
        name: str = "",
        auto_id: str = "",
        control_type: str = "",
        clear_first: bool = False,
    ) -> Dict[str, Any]:
        return self._get_tools()["uia_type_text"](
            title_re,
            text,
            name=name,
            auto_id=auto_id,
            control_type=control_type,
            clear_first=clear_first,
        )

    def send_keys(self, title_re: str, keys: str) -> Dict[str, Any]:
        return self._get_tools()["uia_send_keys"](title_re, keys)

    def build_tool_map(
        self,
        *,
        desktop_factory: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Callable[..., Any]]:
        return build_uia_tool_map(desktop_factory=desktop_factory or self._desktop_factory)


__all__ = [
    "DEFAULT_UIA_TIMEOUT_S",
    "DEFAULT_MAX_WINDOWS",
    "DEFAULT_MAX_UIA_DEPTH",
    "MAX_UIA_DEPTH_LIMIT",
    "DEFAULT_MAX_UIA_NODES",
    "MAX_UIA_NODES_LIMIT",
    "UIA_SAFE_READ_TOOLS",
    "UIA_MUTATION_TOOLS",
    "UIA_TOOL_NAMES",
    "WindowsUIAAdapter",
    "build_uia_tool_map",
]
