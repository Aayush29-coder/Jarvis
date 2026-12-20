"""Windows shell, system-control, and browser-path adapters.

All native Win32/COM/pycaw/brightness imports stay lazy inside methods so
importing this module never initializes COM or loads WinRT assemblies.
"""

from __future__ import annotations

from ctypes import POINTER, cast
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple


class WindowsShellAdapter:
    """Windows shell helpers delegating to notifier/explorer/HUD entry points."""

    def bring_hud_to_front(self) -> bool:
        from jarvis.platform.windows.notifier import bring_hud_to_front

        return bring_hud_to_front()

    def is_hud_window_focused(self, hud_hwnd: Optional[int] = None) -> bool:
        from jarvis.platform.windows.notifier import is_hud_window_focused

        return is_hud_window_focused(hud_hwnd=hud_hwnd)

    def open_folder(self, path: str) -> bool:
        target = Path(path)
        if not target.exists():
            return False
        subprocess.Popen(["explorer", str(target)], creationflags=0x08000000)
        return True

    def launch_hud_cmd(self) -> List[str]:
        if getattr(sys, "frozen", False):
            return [sys.executable, "--hud"]
        from jarvis.core.paths import APP_DIR

        return [sys.executable, str(APP_DIR / "apps" / "windows" / "shell" / "hud.py")]


class WindowsSystemControlsAdapter:
    """Windows volume (pycaw), brightness (SBC), and Core Audio watcher adapter."""

    def set_volume(self, level_percent: int = -1, mute: Optional[bool] = None) -> Dict[str, Any]:
        import comtypes
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        comtypes.CoInitialize()
        try:
            devices = AudioUtilities.GetSpeakers()
            if hasattr(devices, "EndpointVolume"):
                volume = devices.EndpointVolume
            else:
                interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                volume = cast(interface, POINTER(IAudioEndpointVolume))

            if mute is not None:
                volume.SetMute(1 if mute else 0, None)
            if 0 <= level_percent <= 100:
                volume.SetMasterVolumeLevelScalar(level_percent / 100.0, None)

            current_pct = int(round(volume.GetMasterVolumeLevelScalar() * 100))
            is_muted = bool(volume.GetMute())
            return {"volume_percent": current_pct, "muted": is_muted}
        finally:
            comtypes.CoUninitialize()

    def set_brightness(self, level_percent: int) -> Dict[str, Any]:
        import screen_brightness_control as sbc

        clamped = max(0, min(100, int(level_percent)))
        sbc.set_brightness(clamped)
        return {"brightness_percent": clamped}

    def create_audio_device_watcher(self, **kwargs: Any) -> Any:
        from jarvis.voice.device_watcher import AudioDeviceWatcher

        return AudioDeviceWatcher(**kwargs)


class WindowsBrowserPathsAdapter:
    """Discover Chrome and Edge executables in standard Windows locations."""

    def candidate_chromium_paths(self) -> Tuple[str, ...]:
        pf = os.environ.get("ProgramFiles", "")
        pf86 = os.environ.get("ProgramFiles(x86)", "")
        la = os.environ.get("LOCALAPPDATA", "")
        candidates = (
            str(Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe") if pf else "",
            str(Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe") if pf86 else "",
            str(Path(la) / "Google" / "Chrome" / "Application" / "chrome.exe") if la else "",
            str(Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe") if pf86 else "",
            str(Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe") if pf else "",
        )
        return tuple(p for p in candidates if p)

    def find_chromium_executable(self) -> Optional[str]:
        for path in self.candidate_chromium_paths():
            if os.path.exists(path):
                return path
        return None


__all__ = [
    "WindowsBrowserPathsAdapter",
    "WindowsShellAdapter",
    "WindowsSystemControlsAdapter",
]
