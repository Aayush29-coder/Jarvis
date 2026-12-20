"""Platform adapter factory for Jarvis (``win32`` vs ``darwin``).

Imports concrete platform adapters lazily so importing ``jarvis.platform``
never triggers eager COM, WinRT, pywinauto, or AppKit initialization.
"""

from __future__ import annotations

import sys
from typing import Optional

from jarvis.platform.base import OSAdapter


def get_os_adapter(platform: Optional[str] = None) -> OSAdapter:
    """Return the active OSAdapter instance for ``platform`` (defaults to ``sys.platform``)."""
    target = str(sys.platform if platform is None else platform).strip().lower()
    if target == "win32":
        from jarvis.platform.windows import WindowsAdapter

        return WindowsAdapter()
    if target == "darwin":
        from jarvis.platform.macos import MacOSAdapter

        return MacOSAdapter()
    raise NotImplementedError(f"Unsupported platform: {target}")


__all__ = ["OSAdapter", "get_os_adapter"]
