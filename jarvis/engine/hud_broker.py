"""Non-blocking, thread-safe HUD PermissionBroker for autonomous background tasks.

Background ``TaskRunner`` worker threads never call CLI ``input()`` and never
block or deadlock the FastAPI/uvicorn event loop:
  - ``AUTO_ALLOW`` tools execute immediately.
  - ``CONFIRM`` and ``HIGH_RISK`` tools register a unique ``approval_id``, emit
    an ``approval_required`` task event, and block ONLY the worker thread on a
    ``threading.Event`` until resolved via HTTP API (``approve`` / ``deny``),
    cancelled/paused, or timed out (default ``300s`` -> auto-deny with reason
    ``"hud_timeout"``).
  - ``HIGH_RISK`` approvals require explicit ``confirm_high_risk=True`` before
    unlocking execution; attempts without it are rejected while keeping the
    approval pending.
  - Pausing or cancelling a task immediately wakes and denies all pending waits
    for that task so background worker threads never leak.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from jarvis.security.permission_broker import (
    AUTO_ALLOW,
    HIGH_RISK,
    ApprovalDecision,
    PermissionBroker,
    classify_tool,
    extract_target,
    format_confirmation_prompt,
)
from jarvis.security.secrets_manager import redact_secrets

DEFAULT_HUD_APPROVAL_TIMEOUT_S = 300.0
_MAX_ARGS_PREVIEW_CHARS = 600


class HighRiskConfirmationError(ValueError):
    """Raised when approving a HIGH_RISK action without confirm_high_risk=True."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _format_args_preview(args: Dict[str, Any], limit: int = _MAX_ARGS_PREVIEW_CHARS) -> str:
    """Serialize redacted tool arguments into a compact bounded preview string."""
    try:
        raw = json.dumps(args or {}, indent=2, ensure_ascii=False, default=str)
    except Exception:
        raw = str(args or {})
    redacted = redact_secrets(raw)
    if len(redacted) > limit:
        return redacted[:limit].rstrip() + "..."
    return redacted


@dataclass
class _PendingHudApproval:
    approval_id: str
    task_id: str
    tool: str
    tier: str
    target: str
    args_preview: str
    prompt: str
    created_at: str
    timeout_sec: float
    done_event: threading.Event = field(default_factory=threading.Event)
    approved: bool = False
    reason: str = "hud_timeout"
    source: str = "timeout"
    resolved: bool = False

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "task_id": self.task_id,
            "tool": self.tool,
            "tier": self.tier,
            "target": self.target,
            "args_preview": self.args_preview,
            "prompt": self.prompt,
            "created_at": self.created_at,
            "timeout_sec": round(float(self.timeout_sec), 2),
        }


class HudPermissionBroker(PermissionBroker):
    """Thread-safe PermissionBroker adapter driven by HUD REST/SSE task events."""

    def __init__(
        self,
        *,
        default_timeout: float = DEFAULT_HUD_APPROVAL_TIMEOUT_S,
        event_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        is_task_stopped_fn: Optional[Callable[[str], Optional[str]]] = None,
        audit_log_path: Optional[Path] = None,
    ) -> None:
        super().__init__(
            audit_log_path=audit_log_path,
            default_timeout=max(0.05, float(default_timeout)),
            hud_connected_fn=lambda: True,
            voice_active_fn=lambda: False,
        )
        self._event_cb = event_cb
        self._is_task_stopped_fn = is_task_stopped_fn
        self._hud_lock = threading.Lock()
        self._pending_by_id: Dict[str, _PendingHudApproval] = {}
        self._pending_ids_by_task: Dict[str, List[str]] = {}

    def set_event_callback(self, event_cb: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """Install or replace the callback invoked on approval lifecycle events."""
        with self._hud_lock:
            self._event_cb = event_cb

    def set_task_stopped_checker(self, fn: Optional[Callable[[str], Optional[str]]]) -> None:
        """Install a callback returning a stop reason ('task_cancelled'/'task_paused') or None."""
        with self._hud_lock:
            self._is_task_stopped_fn = fn

    def _emit_event(self, payload: Dict[str, Any]) -> None:
        with self._hud_lock:
            cb = self._event_cb
        if callable(cb):
            try:
                cb(payload)
            except Exception:
                pass

    def _check_stopped_reason(self, task_id: str) -> Optional[str]:
        with self._hud_lock:
            fn = self._is_task_stopped_fn
        if not callable(fn) or not task_id:
            return None
        try:
            reason = fn(task_id)
            return str(reason).strip() if reason else None
        except Exception:
            return None

    def get_pending_approval(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Return the earliest active pending approval dict for ``task_id``, or None."""
        tid = str(task_id or "").strip()
        if not tid:
            return None
        with self._hud_lock:
            ids = self._pending_ids_by_task.get(tid) or []
            for aid in ids:
                pending = self._pending_by_id.get(aid)
                if pending is not None and not pending.resolved:
                    return pending.to_public_dict()
        return None

    def list_pending_approvals(self) -> Dict[str, Dict[str, Any]]:
        """Return a snapshot mapping ``task_id`` -> pending approval dict."""
        out: Dict[str, Dict[str, Any]] = {}
        with self._hud_lock:
            for tid, ids in self._pending_ids_by_task.items():
                for aid in ids:
                    pending = self._pending_by_id.get(aid)
                    if pending is not None and not pending.resolved:
                        out[tid] = pending.to_public_dict()
                        break
        return out

    def has_pending_approval(self) -> bool:
        with self._hud_lock:
            return bool(self._pending_by_id)

    def get_active_pending_id(self) -> Optional[str]:
        with self._hud_lock:
            pending = next(iter(self._pending_by_id.values()), None)
            return pending.approval_id if pending is not None else None

    def _finalize_hud_pending(
        self,
        approval_id: str,
        *,
        approved: bool,
        reason: str,
        source: str,
        task_id: Optional[str] = None,
    ) -> Optional[_PendingHudApproval]:
        with self._hud_lock:
            pending = self._pending_by_id.get(approval_id)
            if pending is None or pending.resolved:
                return None
            if task_id is not None and pending.task_id != str(task_id):
                return None
            pending.resolved = True
            pending.approved = bool(approved)
            pending.reason = str(reason or ("user_approved" if approved else "user_denied"))
            pending.source = str(source or "hud")
            self._pending_by_id.pop(approval_id, None)
            ids = self._pending_ids_by_task.get(pending.task_id)
            if ids is not None:
                try:
                    ids.remove(approval_id)
                except ValueError:
                    pass
                if not ids:
                    self._pending_ids_by_task.pop(pending.task_id, None)

        self._write_audit_entry(
            tool_name=pending.tool,
            tier=pending.tier,
            target=pending.target,
            approved=pending.approved,
            reason=pending.reason,
            request_id=pending.approval_id,
            source=pending.source,
            task_id=pending.task_id,
        )
        pending.done_event.set()
        self._emit_event(
            {
                "type": "approval_resolved",
                "task_id": pending.task_id,
                "approval_id": pending.approval_id,
                "tool": pending.tool,
                "tier": pending.tier,
                "target": pending.target,
                "approved": pending.approved,
                "decision": "approve" if pending.approved else "deny",
                "reason": pending.reason,
                "source": pending.source,
            }
        )
        return pending

    def resolve_task_approval(
        self,
        task_id: str,
        approval_id: str,
        decision: str,
        *,
        confirm_high_risk: bool = False,
        source: str = "hud",
        reason: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Resolve a task approval from REST/HUD input.

        Returns the resolved payload dict, or ``None`` if no matching pending
        approval exists for ``(task_id, approval_id)``.
        Raises ``ValueError`` for invalid decision values and
        ``HighRiskConfirmationError`` if approving a ``HIGH_RISK`` tool without
        ``confirm_high_risk=True`` (leaving the approval safely pending).
        """
        tid = str(task_id or "").strip()
        aid = str(approval_id or "").strip()
        norm_decision = str(decision or "").strip().lower()
        if norm_decision not in ("approve", "deny"):
            raise ValueError(f"Invalid approval decision '{decision}'. Expected 'approve' or 'deny'.")
        if not tid or not aid:
            return None

        with self._hud_lock:
            pending = self._pending_by_id.get(aid)
            if pending is None or pending.resolved or pending.task_id != tid:
                return None
            if norm_decision == "approve" and pending.tier == HIGH_RISK and not bool(confirm_high_risk):
                raise HighRiskConfirmationError(
                    f"HIGH_RISK tool '{pending.tool}' requires confirm_high_risk=True to approve."
                )

        approved = norm_decision == "approve"
        eff_reason = reason or ("user_approved" if approved else "user_denied")
        done = self._finalize_hud_pending(
            aid,
            approved=approved,
            reason=eff_reason,
            source=source,
            task_id=tid,
        )
        if done is None:
            return None
        return {
            **done.to_public_dict(),
            "approved": done.approved,
            "decision": "approve" if done.approved else "deny",
            "reason": done.reason,
            "source": done.source,
        }

    def resolve_approval(
        self,
        request_id: str,
        approved: bool,
        reason: str = "",
        source: str = "hud",
    ) -> bool:
        """Override generic PermissionBroker resolution without bypassing HIGH_RISK guard."""
        aid = str(request_id or "").strip()
        if not aid:
            return False
        with self._hud_lock:
            pending = self._pending_by_id.get(aid)
            if pending is None or pending.resolved:
                return False
            if approved is True and pending.tier == HIGH_RISK:
                # Generic WS resolution has no explicit confirm_high_risk flag; fail closed.
                return False
            tid = pending.task_id
        decision = "approve" if approved is True else "deny"
        return (
            self.resolve_task_approval(
                tid,
                aid,
                decision,
                confirm_high_risk=False,
                source=source,
                reason=reason,
            )
            is not None
        )

    def cancel_pending_for_task(self, task_id: str, reason: str = "task_cancelled") -> int:
        """Immediately wake and deny all pending approvals belonging to ``task_id``."""
        tid = str(task_id or "").strip()
        if not tid:
            return 0
        with self._hud_lock:
            ids = list(self._pending_ids_by_task.get(tid) or ())
        cancelled = 0
        for aid in ids:
            if self._finalize_hud_pending(aid, approved=False, reason=reason, source="system", task_id=tid) is not None:
                cancelled += 1
        return cancelled

    def cancel_all_pending(self, reason: str = "shutdown") -> int:
        """Immediately wake and deny all pending approvals across all tasks."""
        with self._hud_lock:
            ids = [(p.task_id, aid) for aid, p in self._pending_by_id.items()]
        cancelled = 0
        for tid, aid in ids:
            if self._finalize_hud_pending(aid, approved=False, reason=reason, source="system", task_id=tid) is not None:
                cancelled += 1
        return cancelled

    def cancel_pending_on_disconnect(self, reason: str = "hud_disconnected") -> int:
        """Keep background task approvals alive across temporary HUD/WS reconnects."""
        return 0

    def request_approval_sync(
        self,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        task_id: Optional[str] = None,
    ) -> ApprovalDecision:
        """Block ONLY the background worker thread awaiting explicit HUD approval."""
        name = str(tool_name or "").strip()
        arg_map = dict(args) if isinstance(args, dict) else {}
        tier = classify_tool(name, arg_map)
        target = extract_target(name, arg_map)
        question = format_confirmation_prompt(name, arg_map)
        eff_task_id = self._effective_task_id(task_id) or ""

        if tier == AUTO_ALLOW:
            return ApprovalDecision(
                approved=True,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id="",
                reason="auto_allow",
                source="auto",
            )

        approval_id = f"apr_{secrets.token_urlsafe(12)}"
        stop_reason = self._check_stopped_reason(eff_task_id)
        if stop_reason:
            self._write_audit_entry(
                tool_name=name,
                tier=tier,
                target=target,
                approved=False,
                reason=stop_reason,
                request_id=approval_id,
                source="system",
                task_id=eff_task_id,
            )
            return ApprovalDecision(
                approved=False,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=approval_id,
                reason=stop_reason,
                source="system",
            )

        tout = self.default_timeout if timeout is None else max(0.05, float(timeout))
        pending = _PendingHudApproval(
            approval_id=approval_id,
            task_id=eff_task_id,
            tool=name,
            tier=tier,
            target=target,
            args_preview=_format_args_preview(arg_map),
            prompt=question,
            created_at=_utc_now_iso(),
            timeout_sec=tout,
        )

        with self._hud_lock:
            self._pending_by_id[approval_id] = pending
            self._pending_ids_by_task.setdefault(eff_task_id, []).append(approval_id)

        # Double-check stop state after registration to close any pause/cancel race.
        stop_after = self._check_stopped_reason(eff_task_id)
        if stop_after:
            self._finalize_hud_pending(approval_id, approved=False, reason=stop_after, source="system", task_id=eff_task_id)
            return ApprovalDecision(
                approved=False,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=approval_id,
                reason=stop_after,
                source="system",
            )

        self._emit_event({"type": "approval_required", **pending.to_public_dict()})

        completed = pending.done_event.wait(timeout=tout)
        if not completed:
            self._finalize_hud_pending(
                approval_id,
                approved=False,
                reason="hud_timeout",
                source="timeout",
                task_id=eff_task_id,
            )

        return ApprovalDecision(
            approved=pending.approved,
            tier=tier,
            tool_name=name,
            target=target,
            question=question,
            request_id=approval_id,
            reason=pending.reason,
            source=pending.source,
        )

    async def request_approval(
        self,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        task_id: Optional[str] = None,
    ) -> ApprovalDecision:
        """Async wrapper offloaded to a worker thread so the event loop never blocks."""
        return await asyncio.to_thread(
            self.request_approval_sync,
            tool_name,
            args,
            timeout=timeout,
            task_id=task_id,
        )

    def request_batch_approval_sync(
        self,
        calls: Sequence[Tuple[str, Dict[str, Any]]],
        timeout: Optional[float] = None,
        task_id: Optional[str] = None,
    ) -> List[ApprovalDecision]:
        """Evaluate each tool call individually without blocking the ASGI event loop."""
        return [
            self.request_approval_sync(name, args, timeout=timeout, task_id=task_id)
            for name, args in calls
        ]


__all__ = [
    "DEFAULT_HUD_APPROVAL_TIMEOUT_S",
    "HighRiskConfirmationError",
    "HudPermissionBroker",
]
