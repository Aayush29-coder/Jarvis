"""Windows OS adapter package with lazy sub-adapter instantiation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from jarvis.platform.base import (
        BrowserPathsAdapter,
        NotifierAdapter,
        ShellAdapter,
        SystemControlsAdapter,
        UIAutomationAdapter,
        VaultAdapter,
    )


class WindowsAdapter:
    """Composite ``OSAdapter`` implementation for Windows 10/11 (``win32``)."""

    platform_name = "win32"

    def __init__(self) -> None:
        self._vault: Optional["VaultAdapter"] = None
        self._shell: Optional["ShellAdapter"] = None
        self._uia: Optional["UIAutomationAdapter"] = None
        self._notifier: Optional["NotifierAdapter"] = None
        self._system: Optional["SystemControlsAdapter"] = None
        self._browser_paths: Optional["BrowserPathsAdapter"] = None

    @property
    def vault(self) -> "VaultAdapter":
        if self._vault is None:
            from jarvis.platform.windows.vault_dpapi import DPAPIVaultAdapter

            self._vault = DPAPIVaultAdapter()
        return self._vault

    @property
    def shell(self) -> "ShellAdapter":
        if self._shell is None:
            from jarvis.platform.windows.system import WindowsShellAdapter

            self._shell = WindowsShellAdapter()
        return self._shell

    @property
    def ui_automation(self) -> "UIAutomationAdapter":
        if self._uia is None:
            from jarvis.platform.windows.uia import WindowsUIAAdapter

            self._uia = WindowsUIAAdapter()
        return self._uia

    @property
    def notifier(self) -> "NotifierAdapter":
        if self._notifier is None:
            from jarvis.platform.windows.notifier import get_windows_notifier

            self._notifier = get_windows_notifier()
        return self._notifier

    @property
    def system_controls(self) -> "SystemControlsAdapter":
        if self._system is None:
            from jarvis.platform.windows.system import WindowsSystemControlsAdapter

            self._system = WindowsSystemControlsAdapter()
        return self._system

    @property
    def browser_paths(self) -> "BrowserPathsAdapter":
        if self._browser_paths is None:
            from jarvis.platform.windows.system import WindowsBrowserPathsAdapter

            self._browser_paths = WindowsBrowserPathsAdapter()
        return self._browser_paths


__all__ = ["WindowsAdapter"]
