"""macOS shell, system-control, and browser-path adapter stubs."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

_PENDING_MSG = "macOS adapter pending"


class MacOSShellAdapter:
    """Typed stub for macOS shell helpers (NSWorkspace, Finder ``open``)."""

    def bring_hud_to_front(self) -> bool:
        raise NotImplementedError(_PENDING_MSG)

    def is_hud_window_focused(self, hud_hwnd: Optional[int] = None) -> bool:
        raise NotImplementedError(_PENDING_MSG)

    def open_folder(self, path: str) -> bool:
        raise NotImplementedError(_PENDING_MSG)

    def launch_hud_cmd(self) -> List[str]:
        raise NotImplementedError(_PENDING_MSG)


class MacOSSystemControlsAdapter:
    """Typed stub for macOS audio volume, display brightness, and CoreAudio watcher."""

    def set_volume(self, level_percent: int = -1, mute: Optional[bool] = None) -> Dict[str, Any]:
        raise NotImplementedError(_PENDING_MSG)

    def set_brightness(self, level_percent: int) -> Dict[str, Any]:
        raise NotImplementedError(_PENDING_MSG)

    def create_audio_device_watcher(self, **kwargs: Any) -> Any:
        raise NotImplementedError(_PENDING_MSG)


class MacOSBrowserPathsAdapter:
    """Typed stub for discovering Chromium-family browser bundles on macOS."""

    def candidate_chromium_paths(self) -> Tuple[str, ...]:
        raise NotImplementedError(_PENDING_MSG)

    def find_chromium_executable(self) -> Optional[str]:
        raise NotImplementedError(_PENDING_MSG)


__all__ = [
    "MacOSBrowserPathsAdapter",
    "MacOSShellAdapter",
    "MacOSSystemControlsAdapter",
]
