"""Thread-safe, non-blocking native Windows Toast Notifier for Jarvis.

Uses ``windows-toasts`` (WinRT ``InteractableWindowsToaster`` with graceful
fallback to ``WindowsToaster``) and safely degrades to a no-op off Windows,
when disabled in settings, during headless/CI runs, or whenever toast delivery
fails.

Security guarantees:
  - ``CONFIRM`` approval toasts attach inline ``Approve`` and ``Deny`` buttons
    (when the interactive WinRT backend is active).
  - ``HIGH_RISK`` approval toasts NEVER include an inline Approve button;
    clicking the toast body only opens/focuses the Jarvis HUD.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from typing import Any, Callable, Dict, Mapping, Optional

from jarvis.security.secrets_manager import redact_secrets

logger = logging.getLogger(__name__)

DEFAULT_APP_NAME = "Jarvis"
HUD_SHOW_EVENT_NAME = r"Local\JarvisHudShowEvent"
_HUD_HWND_LOCK = threading.Lock()
_REGISTERED_HUD_HWND: int = 0


def register_hud_hwnd(hwnd: Optional[int]) -> None:
    """Register the exact native HUD window handle for foreground focus checks."""
    global _REGISTERED_HUD_HWND
    with _HUD_HWND_LOCK:
        _REGISTERED_HUD_HWND = max(0, int(hwnd or 0))


def _default_notifications_enabled() -> bool:
    try:
        from jarvis.core.settings_store import load_settings

        return bool(load_settings().get("notifications_enabled", True))
    except Exception:
        return True


def is_hud_window_focused(hud_hwnd: Optional[int] = None) -> bool:
    """Return True if the active Windows foreground window matches the Jarvis HUD HWND or PID."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        if fg_hwnd <= 0:
            return False

        target_hwnd = int(hud_hwnd or 0)
        if target_hwnd <= 0:
            with _HUD_HWND_LOCK:
                target_hwnd = _REGISTERED_HUD_HWND
        if target_hwnd > 0:
            return fg_hwnd == target_hwnd

        fg_pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(ctypes.c_void_p(fg_hwnd), ctypes.byref(fg_pid))
        return int(fg_pid.value) == os.getpid()
    except Exception:
        return False


def _encode_toast_action_arg(action: str, task_id: str, approval_id: str) -> str:
    """Serialize toast button payloads as compact JSON (safe against colons/special chars)."""
    return json.dumps(
        {"a": str(action), "t": str(task_id), "i": str(approval_id)},
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _decode_toast_action_arg(raw_arg: str) -> Optional[tuple[str, str, str]]:
    """Decode a compact JSON toast button payload back to ``(action, task_id, approval_id)``."""
    text = str(raw_arg or "").strip()
    if not text or not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, Mapping):
        return None
    action = str(data.get("a") or "").strip().lower()
    tid = str(data.get("t") or "").strip()
    aid = str(data.get("i") or "").strip()
    if action not in ("approve", "deny") or not tid or not aid:
        return None
    return action, tid, aid


def bring_hud_to_front() -> bool:
    """Signal the existing ``Local\\JarvisHudShowEvent`` so the Jarvis HUD rises to foreground."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        EVENT_MODIFY_STATE = 0x0002
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, HUD_SHOW_EVENT_NAME)
        if not handle:
            return False
        try:
            return bool(kernel32.SetEvent(handle))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def _clip(text: str, limit: int = 140) -> str:
    clean = " ".join(redact_secrets(str(text or "")).split())
    return (clean[:limit].rstrip() + "...") if len(clean) > limit else clean


def _load_windows_toasts_module() -> Optional[Any]:
    try:
        import windows_toasts  # type: ignore[import-untyped]

        return windows_toasts
    except Exception:
        return None


class WindowsNotifier:
    """Non-blocking wrapper around ``windows-toasts`` with strict HIGH_RISK button guards."""

    def __init__(
        self,
        *,
        app_name: str = DEFAULT_APP_NAME,
        is_enabled_fn: Optional[Callable[[], bool]] = None,
        is_hud_focused_fn: Optional[Callable[[], bool]] = None,
        focus_hud_fn: Optional[Callable[[], Any]] = None,
        toaster_factory: Optional[Callable[[str], Any]] = None,
        async_dispatch: bool = True,
    ) -> None:
        self.app_name = str(app_name or DEFAULT_APP_NAME).strip() or DEFAULT_APP_NAME
        self._is_enabled_fn = is_enabled_fn or _default_notifications_enabled
        self._is_hud_focused_fn = is_hud_focused_fn or is_hud_window_focused
        self._focus_hud_fn = focus_hud_fn or bring_hud_to_front
        self._toaster_factory = toaster_factory
        self._async_dispatch = bool(async_dispatch)
        self._lock = threading.Lock()
        self._toaster: Any = None
        self._interactive: bool = False
        self._wt_mod: Any = None
        self._init_attempted: bool = False

    def is_enabled(self) -> bool:
        try:
            return bool(self._is_enabled_fn())
        except Exception:
            return True

    def is_hud_focused(self) -> bool:
        try:
            return bool(self._is_hud_focused_fn())
        except Exception:
            return False

    def focus_hud(self) -> bool:
        try:
            res = self._focus_hud_fn()
            return True if res is None else bool(res)
        except Exception as exc:
            logger.debug("HUD focus callback failed: %s", redact_secrets(str(exc)))
            return False

    def _init_real_toaster(self) -> tuple[Any, bool, Any]:
        """Import and initialize ``windows-toasts`` / WinRT on a dedicated worker thread."""
        result: Dict[str, Any] = {"toaster": None, "interactive": False, "wt_mod": None}

        def _worker() -> None:
            wt = _load_windows_toasts_module()
            if wt is None:
                return
            result["wt_mod"] = wt
            try:
                result["toaster"] = wt.InteractableWindowsToaster(self.app_name)
                result["interactive"] = True
            except Exception:
                try:
                    result["toaster"] = wt.WindowsToaster(self.app_name)
                    result["interactive"] = False
                except Exception as exc:
                    logger.warning("Windows toast backend unavailable: %s", redact_secrets(str(exc)))
                    result["toaster"] = None
                    result["interactive"] = False

        # Never import or initialize WinRT / windows-toasts on the main GUI thread.
        if threading.current_thread() is threading.main_thread():
            t = threading.Thread(target=_worker, daemon=True, name="jarvis-toast-init")
            t.start()
            t.join(timeout=5.0)
        else:
            _worker()
        return result["toaster"], bool(result["interactive"]), result["wt_mod"]

    def _ensure_toaster(self) -> tuple[Any, bool, Any]:
        """Lazily initialize the toast backend; returns ``(toaster, interactive, module)``."""
        with self._lock:
            if self._init_attempted:
                return self._toaster, self._interactive, self._wt_mod
            self._init_attempted = True

            if self._toaster_factory is not None:
                try:
                    built = self._toaster_factory(self.app_name)
                    if isinstance(built, tuple) and len(built) == 2:
                        self._toaster, self._interactive = built[0], bool(built[1])
                    else:
                        self._toaster = built
                        self._interactive = True
                    self._wt_mod = _load_windows_toasts_module()
                except Exception as exc:
                    logger.warning("Custom toast backend init failed: %s", redact_secrets(str(exc)))
                    self._toaster = None
                    self._interactive = False
                return self._toaster, self._interactive, self._wt_mod

            if sys.platform != "win32" or os.environ.get("PYTEST_CURRENT_TEST"):
                return None, False, None

            self._toaster, self._interactive, self._wt_mod = self._init_real_toaster()
            return self._toaster, self._interactive, self._wt_mod

    def _build_toast(
        self,
        *,
        title: str,
        body: str,
        buttons: Optional[list[tuple[str, str]]] = None,
        on_activated: Optional[Callable[[Any], None]] = None,
        wt_mod: Any = None,
    ) -> Any:
        if wt_mod is not None and hasattr(wt_mod, "Toast"):
            actions = []
            if buttons and hasattr(wt_mod, "ToastButton"):
                for label, arg in buttons:
                    actions.append(wt_mod.ToastButton(content=label, arguments=arg))
            toast = wt_mod.Toast(
                text_fields=[title, body],
                actions=actions,
                on_activated=on_activated,
            )
            return toast
        # Fallback plain dict representation for custom mocked toaster backends without windows-toasts.
        return {
            "title": title,
            "body": body,
            "buttons": [{"label": lbl, "arguments": arg} for lbl, arg in (buttons or ())],
            "on_activated": on_activated,
        }

    def _dispatch_send(
        self,
        *,
        title: str,
        body: str,
        buttons: Optional[list[tuple[str, str]]] = None,
        on_activated: Optional[Callable[[Any], None]] = None,
    ) -> bool:
        def _send() -> bool:
            try:
                toaster, interactive, wt_mod = self._ensure_toaster()
                if toaster is None:
                    return False
                eff_buttons = buttons if interactive else None
                toast = self._build_toast(
                    title=title,
                    body=body,
                    buttons=eff_buttons,
                    on_activated=on_activated,
                    wt_mod=wt_mod,
                )
                toaster.show_toast(toast)
                return True
            except Exception as exc:
                logger.warning("Windows toast notification failed: %s", redact_secrets(str(exc)))
                return False

        if self._async_dispatch:
            t = threading.Thread(target=_send, daemon=True, name="jarvis-toast")
            t.start()
            return True
        return _send()

    def notify_approval_required(
        self,
        approval: Mapping[str, Any],
        *,
        on_decision: Optional[Callable[[str, str, str], Any]] = None,
        on_focus: Optional[Callable[[], Any]] = None,
    ) -> bool:
        """Fire a toast notification for a pending task approval.

        - ``CONFIRM``: attaches inline ``Approve`` and ``Deny`` buttons when interactive.
        - ``HIGH_RISK``: NEVER attaches an inline Approve button — clicking only focuses the HUD.
        """
        if not self.is_enabled():
            return False

        tid = str(approval.get("task_id") or "").strip()
        aid = str(approval.get("approval_id") or "").strip()
        tier = str(approval.get("tier") or "HIGH_RISK").strip().upper()
        tool = str(approval.get("tool") or approval.get("tool_name") or "action").strip()
        target = _clip(str(approval.get("target") or approval.get("prompt") or ""), limit=120)
        is_high = tier == "HIGH_RISK"

        title = "Jarvis High-Risk Approval" if is_high else "Jarvis Needs Approval"
        body = f"{tool}: {target}" if target else tool
        if is_high:
            body = f"{body} (open HUD to review)"

        if not self._async_dispatch:
            toaster, interactive, _wt = self._ensure_toaster()
            if toaster is None:
                return False
        else:
            with self._lock:
                already_failed = self._init_attempted and self._toaster is None
                interactive = self._interactive
            if already_failed:
                return False
            if self._toaster_factory is not None and not self._init_attempted:
                toaster, interactive, _wt = self._ensure_toaster()
                if toaster is None:
                    return False

        buttons: Optional[list[tuple[str, str]]] = None
        if not is_high and interactive and on_decision is not None and tid and aid:
            buttons = [
                ("Approve", _encode_toast_action_arg("approve", tid, aid)),
                ("Deny", _encode_toast_action_arg("deny", tid, aid)),
            ]

        def _focus() -> None:
            if callable(on_focus):
                try:
                    on_focus()
                    return
                except Exception:
                    pass
            self.focus_hud()

        def _on_activated(evt: Any) -> None:
            raw_arg = str(getattr(evt, "arguments", None) or (evt.get("arguments") if isinstance(evt, Mapping) else "") or "").strip()
            if not is_high and on_decision is not None:
                parsed = _decode_toast_action_arg(raw_arg)
                if parsed is not None:
                    action, ev_tid, ev_aid = parsed
                    try:
                        on_decision(ev_tid, ev_aid, action)
                    except Exception as exc:
                        logger.warning("Toast approval callback failed: %s", redact_secrets(str(exc)))
                    return
            _focus()

        return self._dispatch_send(
            title=title,
            body=body,
            buttons=buttons,
            on_activated=_on_activated,
        )

    def notify_task_finished(
        self,
        task_id: str,
        status: str,
        summary: str = "",
        *,
        goal: str = "",
        on_focus: Optional[Callable[[], Any]] = None,
    ) -> bool:
        """Fire a completion/failure toast when notifications are enabled and HUD is unfocused."""
        if not self.is_enabled():
            return False
        if self.is_hud_focused():
            return False

        norm_status = str(status or "").strip().lower()
        if norm_status == "completed":
            title = "Jarvis Task Completed"
        elif norm_status == "failed":
            title = "Jarvis Task Failed"
        else:
            return False

        detail = _clip(summary or goal or f"Task {task_id} {norm_status}.", limit=150)

        def _on_activated(_evt: Any) -> None:
            if callable(on_focus):
                try:
                    on_focus()
                    return
                except Exception:
                    pass
            self.focus_hud()

        return self._dispatch_send(
            title=title,
            body=detail,
            buttons=None,
            on_activated=_on_activated,
        )

    def reset(self) -> None:
        """Reset cached toaster singleton state."""
        reset_windows_notifier()


_NOTIFIER_LOCK = threading.Lock()
_DEFAULT_NOTIFIER: Optional[WindowsNotifier] = None


def get_windows_notifier() -> WindowsNotifier:
    global _DEFAULT_NOTIFIER
    with _NOTIFIER_LOCK:
        if _DEFAULT_NOTIFIER is None:
            _DEFAULT_NOTIFIER = WindowsNotifier()
        return _DEFAULT_NOTIFIER


def reset_windows_notifier() -> None:
    global _DEFAULT_NOTIFIER
    with _NOTIFIER_LOCK:
        _DEFAULT_NOTIFIER = None


__all__ = [
    "DEFAULT_APP_NAME",
    "HUD_SHOW_EVENT_NAME",
    "WindowsNotifier",
    "bring_hud_to_front",
    "get_windows_notifier",
    "is_hud_window_focused",
    "register_hud_hwnd",
    "reset_windows_notifier",
]
