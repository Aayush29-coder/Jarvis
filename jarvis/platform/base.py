"""Abstract OS adapter protocols defining the cross-platform contract for Jarvis.

Concrete implementations live under:
  - ``jarvis.platform.windows`` (active Windows adapters)
  - ``jarvis.platform.macos``   (typed stubs awaiting macOS implementation)

All concrete adapters MUST keep heavy native imports (COM, WinRT, pywinauto,
pycaw, AppKit, PyObjC) lazy inside methods/properties so importing
``jarvis.platform`` never initializes OS UI or COM runtimes prematurely.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, runtime_checkable


@runtime_checkable
class VaultAdapter(Protocol):
    """OS-backed encrypted secret storage contract."""

    def get_secret(self, key_name: str, default: str = "") -> str: ...

    def set_secret(self, key_name: str, value: str) -> None: ...

    def delete_secret(self, key_name: str) -> None: ...

    def has_secret(self, key_name: str) -> bool: ...

    def set_json_secret(self, key_name: str, obj: Any) -> None: ...

    def get_json_secret(self, key_name: str, default: Any = None) -> Any: ...

    def wipe_all_secrets(self) -> None: ...


@runtime_checkable
class ShellAdapter(Protocol):
    """Desktop shell / window management helpers."""

    def bring_hud_to_front(self) -> bool: ...

    def is_hud_window_focused(self, hud_hwnd: Optional[int] = None) -> bool: ...

    def open_folder(self, path: str) -> bool: ...

    def launch_hud_cmd(self) -> List[str]: ...


@runtime_checkable
class UIAutomationAdapter(Protocol):
    """Structured OS accessibility-tree automation contract (never raw coords)."""

    def list_windows(self, max_windows: int = 100) -> Dict[str, Any]: ...

    def inspect_window(
        self,
        title_re: str,
        *,
        max_depth: int = 6,
        max_nodes: int = 200,
    ) -> Dict[str, Any]: ...

    def click_control(
        self,
        title_re: str,
        *,
        name: str = "",
        auto_id: str = "",
        control_type: str = "",
    ) -> Dict[str, Any]: ...

    def type_text(
        self,
        title_re: str,
        text: str,
        *,
        name: str = "",
        auto_id: str = "",
        control_type: str = "",
        clear_first: bool = False,
    ) -> Dict[str, Any]: ...

    def send_keys(self, title_re: str, keys: str) -> Dict[str, Any]: ...

    def build_tool_map(
        self,
        *,
        desktop_factory: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Callable[..., Any]]: ...


@runtime_checkable
class NotifierAdapter(Protocol):
    """Native OS toast / notification delivery contract."""

    def notify_approval_required(
        self,
        approval: Mapping[str, Any],
        *,
        on_decision: Optional[Callable[[str, str, str], Any]] = None,
        on_focus: Optional[Callable[[str], Any]] = None,
    ) -> bool: ...

    def notify_task_finished(
        self,
        task_id: str,
        status: str,
        *,
        summary: str = "",
        on_focus: Optional[Callable[[str], Any]] = None,
    ) -> bool: ...

    def reset(self) -> None: ...


@runtime_checkable
class SystemControlsAdapter(Protocol):
    """OS audio volume, display brightness, and audio device watcher contract."""

    def set_volume(self, level_percent: int = -1, mute: Optional[bool] = None) -> Dict[str, Any]: ...

    def set_brightness(self, level_percent: int) -> Dict[str, Any]: ...

    def create_audio_device_watcher(self, **kwargs: Any) -> Any: ...


@runtime_checkable
class BrowserPathsAdapter(Protocol):
    """Platform discovery of Chromium-family browser executables."""

    def candidate_chromium_paths(self) -> Sequence[str]: ...

    def find_chromium_executable(self) -> Optional[str]: ...


@runtime_checkable
class OSAdapter(Protocol):
    """Composite platform adapter exposing all OS-specific capabilities."""

    @property
    def platform_name(self) -> str: ...

    @property
    def vault(self) -> VaultAdapter: ...

    @property
    def shell(self) -> ShellAdapter: ...

    @property
    def ui_automation(self) -> UIAutomationAdapter: ...

    @property
    def notifier(self) -> NotifierAdapter: ...

    @property
    def system_controls(self) -> SystemControlsAdapter: ...

    @property
    def browser_paths(self) -> BrowserPathsAdapter: ...


__all__ = [
    "BrowserPathsAdapter",
    "NotifierAdapter",
    "OSAdapter",
    "ShellAdapter",
    "SystemControlsAdapter",
    "UIAutomationAdapter",
    "VaultAdapter",
]
