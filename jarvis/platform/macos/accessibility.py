"""macOS Accessibility (AXUIElement) adapter stub matching ``UIAutomationAdapter``."""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

_PENDING_MSG = "macOS adapter pending"


class MacOSAccessibilityAdapter:
    """Typed stub for macOS Accessibility-tree automation (AXUIElement / ApplicationServices)."""

    def list_windows(self, max_windows: int = 100) -> Dict[str, Any]:
        raise NotImplementedError(_PENDING_MSG)

    def inspect_window(
        self,
        title_re: str,
        *,
        max_depth: int = 6,
        max_nodes: int = 200,
    ) -> Dict[str, Any]:
        raise NotImplementedError(_PENDING_MSG)

    def click_control(
        self,
        title_re: str,
        *,
        name: str = "",
        auto_id: str = "",
        control_type: str = "",
    ) -> Dict[str, Any]:
        raise NotImplementedError(_PENDING_MSG)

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
        raise NotImplementedError(_PENDING_MSG)

    def send_keys(self, title_re: str, keys: str) -> Dict[str, Any]:
        raise NotImplementedError(_PENDING_MSG)

    def build_tool_map(
        self,
        *,
        desktop_factory: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Callable[..., Any]]:
        raise NotImplementedError(_PENDING_MSG)


__all__ = ["MacOSAccessibilityAdapter"]
