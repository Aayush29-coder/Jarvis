"""macOS Notification Center adapter stub matching ``NotifierAdapter``."""

from __future__ import annotations

from typing import Any, Callable, Mapping, Optional

_PENDING_MSG = "macOS adapter pending"


class MacOSNotifierAdapter:
    """Typed stub for macOS notifications (UserNotifications / UNUserNotificationCenter)."""

    def notify_approval_required(
        self,
        approval: Mapping[str, Any],
        *,
        on_decision: Optional[Callable[[str, str, str], Any]] = None,
        on_focus: Optional[Callable[[str], Any]] = None,
    ) -> bool:
        raise NotImplementedError(_PENDING_MSG)

    def notify_task_finished(
        self,
        task_id: str,
        status: str,
        *,
        summary: str = "",
        on_focus: Optional[Callable[[str], Any]] = None,
    ) -> bool:
        raise NotImplementedError(_PENDING_MSG)

    def reset(self) -> None:
        raise NotImplementedError(_PENDING_MSG)


__all__ = ["MacOSNotifierAdapter"]
