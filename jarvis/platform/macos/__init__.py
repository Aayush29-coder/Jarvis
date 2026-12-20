"""macOS OS adapter package (typed stubs awaiting native implementation)."""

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


class MacOSAdapter:
    """Composite ``OSAdapter`` stub for macOS (``darwin``)."""

    platform_name = "darwin"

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
            from jarvis.platform.macos.vault_keychain import MacOSKeychainVaultAdapter

            self._vault = MacOSKeychainVaultAdapter()
        return self._vault

    @property
    def shell(self) -> "ShellAdapter":
        if self._shell is None:
            from jarvis.platform.macos.system import MacOSShellAdapter

            self._shell = MacOSShellAdapter()
        return self._shell

    @property
    def ui_automation(self) -> "UIAutomationAdapter":
        if self._uia is None:
            from jarvis.platform.macos.accessibility import MacOSAccessibilityAdapter

            self._uia = MacOSAccessibilityAdapter()
        return self._uia

    @property
    def notifier(self) -> "NotifierAdapter":
        if self._notifier is None:
            from jarvis.platform.macos.notifier import MacOSNotifierAdapter

            self._notifier = MacOSNotifierAdapter()
        return self._notifier

    @property
    def system_controls(self) -> "SystemControlsAdapter":
        if self._system is None:
            from jarvis.platform.macos.system import MacOSSystemControlsAdapter

            self._system = MacOSSystemControlsAdapter()
        return self._system

    @property
    def browser_paths(self) -> "BrowserPathsAdapter":
        if self._browser_paths is None:
            from jarvis.platform.macos.system import MacOSBrowserPathsAdapter

            self._browser_paths = MacOSBrowserPathsAdapter()
        return self._browser_paths


__all__ = ["MacOSAdapter"]
