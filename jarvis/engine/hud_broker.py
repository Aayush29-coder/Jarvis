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
    CONFIRM,
    DEFAULT_AUTONOMY_MODE,
    HIGH_RISK,
    ApprovalDecision,
    PermissionBroker,
    classify_tool,
    evaluate_effective_tier,
    extract_target,
    format_confirmation_prompt,
    normalize_autonomy_mode,
)
from jarvis.security.secrets_manager import redact_secrets

DEFAULT_HUD_APPROVAL_TIMEOUT_S = 300.0
_MAX_ARGS_PREVIEW_CHARS = 600


class HighRiskConfirmationError(ValueError):
    """Raised when approving a HIGH_RISK action without confirm_high_risk=True."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _format_args_preview(
    args: Dict[str, Any],
    *,
    tier: str = CONFIRM,
    limit: int = _MAX_ARGS_PREVIEW_CHARS,
) -> Tuple[str, bool, int]:
    """Serialize redacted tool arguments.

    For ``HIGH_RISK`` actions the full redacted payload is NEVER silently
    truncated so reviewers can inspect every character of the command/code.
    For ``CONFIRM`` actions, long payloads are bounded and flagged with
    ``truncated=True``.
    """
    try:
        raw = json.dumps(args or {}, indent=2, ensure_ascii=False, default=str)
    except Exception:
        raw = str(args or {})
    redacted = redact_secrets(raw)
    total_chars = len(redacted)
    if tier == HIGH_RISK:
        return redacted, False, total_chars
    if total_chars > limit:
        return redacted[:limit].rstrip() + "...", True, total_chars
    return redacted, False, total_chars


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
    args_truncated: bool = False
    args_total_chars: int = 0
    escalated_reason: str = ""
    autonomy_mode: str = ""
    allow_similar_available: bool = False
    done_event: threading.Event = field(default_factory=threading.Event)
    approved: bool = False
    reason: str = "hud_timeout"
    source: str = "timeout"
    resolved: bool = False
    allow_similar_granted: bool = False

    def to_public_dict(self) -> Dict[str, Any]:
        is_high = self.tier == HIGH_RISK
        return {
            "approval_id": self.approval_id,
            "task_id": self.task_id,
            "tool": self.tool,
            "tier": self.tier,
            "target": redact_secrets(self.target),
            "args_preview": self.args_preview,
            "truncated": bool(self.args_truncated),
            "args_truncated": bool(self.args_truncated),
            "args_total_chars": int(self.args_total_chars),
            "prompt": redact_secrets(self.prompt),
            "created_at": self.created_at,
            "timeout_sec": round(float(self.timeout_sec), 2),
            "voice_hint": (
                "Manual HUD approval required"
                if is_high
                else "Voice: say 'approve' or 'deny'"
            ),
            "voice_approvable": not is_high,
            "escalated_reason": self.escalated_reason,
            "autonomy_mode": self.autonomy_mode,
            "allow_similar_available": (not is_high) and bool(self.allow_similar_available),
        }


class HudPermissionBroker(PermissionBroker):
    """Thread-safe PermissionBroker adapter driven by HUD REST/SSE task events."""

    def __init__(
        self,
        *,
        default_timeout: float = DEFAULT_HUD_APPROVAL_TIMEOUT_S,
        default_autonomy_mode: Optional[str] = None,
        notifier: Optional[Any] = None,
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
        self._explicit_default_mode: Optional[str] = (
            normalize_autonomy_mode(default_autonomy_mode, strict_validation=True)
            if default_autonomy_mode is not None
            else None
        )
        self._notifier = notifier
        self._emit_approval_toasts: bool = True
        self._event_cb = event_cb
        self._is_task_stopped_fn = is_task_stopped_fn
        self._hud_lock = threading.Lock()
        self._pending_by_id: Dict[str, _PendingHudApproval] = {}
        self._pending_ids_by_task: Dict[str, List[str]] = {}
        self._task_autonomy_modes: Dict[str, str] = {}
        self._allowed_similar_by_task: Dict[str, set[str]] = {}

    def set_default_autonomy_mode(self, mode: Optional[str]) -> str:
        """Update the broker's fallback autonomy mode (None resets to settings_store)."""
        if mode is None:
            with self._hud_lock:
                self._explicit_default_mode = None
            return self.get_default_autonomy_mode()
        norm = normalize_autonomy_mode(mode, strict_validation=True)
        with self._hud_lock:
            self._explicit_default_mode = norm
        return norm

    def get_default_autonomy_mode(self) -> str:
        with self._hud_lock:
            explicit = self._explicit_default_mode
        if explicit is not None:
            return explicit
        try:
            from jarvis.core.settings_store import load_settings

            return normalize_autonomy_mode(load_settings().get("autonomy_mode"), default=DEFAULT_AUTONOMY_MODE)
        except Exception:
            return DEFAULT_AUTONOMY_MODE

    def set_task_autonomy_mode(self, task_id: str, mode: Optional[str]) -> str:
        """Pin a per-task autonomy mode override for ``task_id``."""
        tid = str(task_id or "").strip()
        if mode is None or not str(mode).strip():
            with self._hud_lock:
                self._task_autonomy_modes.pop(tid, None)
            return self.get_default_autonomy_mode()
        norm = normalize_autonomy_mode(mode, strict_validation=True)
        if tid:
            with self._hud_lock:
                self._task_autonomy_modes[tid] = norm
        return norm

    def get_task_autonomy_mode(self, task_id: str) -> str:
        tid = str(task_id or "").strip()
        if tid:
            with self._hud_lock:
                pinned = self._task_autonomy_modes.get(tid)
            if pinned is not None:
                return pinned
        return self.get_default_autonomy_mode()

    def get_allowed_similar_tools(self, task_id: str) -> Tuple[str, ...]:
        tid = str(task_id or "").strip()
        with self._hud_lock:
            return tuple(sorted(self._allowed_similar_by_task.get(tid) or ()))

    def clear_task_state(self, task_id: str) -> None:
        """Remove per-task autonomy overrides and allow-similar grants after terminal completion."""
        tid = str(task_id or "").strip()
        if not tid:
            return
        with self._hud_lock:
            self._task_autonomy_modes.pop(tid, None)
            self._allowed_similar_by_task.pop(tid, None)

    def set_event_callback(self, event_cb: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """Install or replace the callback invoked on approval lifecycle events."""
        with self._hud_lock:
            self._event_cb = event_cb

    def set_task_stopped_checker(self, fn: Optional[Callable[[str], Optional[str]]]) -> None:
        """Install a callback returning a stop reason ('task_cancelled'/'task_paused') or None."""
        with self._hud_lock:
            self._is_task_stopped_fn = fn

    def set_toast_emission_enabled(self, enabled: bool) -> None:
        """Enable or disable direct approval toast emission (disabled when TaskManager owns toasts)."""
        with self._hud_lock:
            self._emit_approval_toasts = bool(enabled)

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

    def get_first_pending_approval(self) -> Optional[Dict[str, Any]]:
        """Return the earliest unresolved pending approval dict across all tasks, or None."""
        with self._hud_lock:
            for pending in self._pending_by_id.values():
                if not pending.resolved:
                    return pending.to_public_dict()
        return None

    def _finalize_hud_pending(
        self,
        approval_id: str,
        *,
        approved: bool,
        reason: str,
        source: str,
        task_id: Optional[str] = None,
        grant_allow_similar: bool = False,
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
            # Record task-scoped allow-similar grant atomically inside finalization
            # so timed-out or cancelled approvals can NEVER leak a grant.
            if pending.approved and pending.tier == CONFIRM and bool(grant_allow_similar):
                self._allowed_similar_by_task.setdefault(pending.task_id, set()).add(pending.tool)
                pending.allow_similar_granted = True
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
                "allow_similar_for_task": pending.allow_similar_granted,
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
        allow_similar_for_task: bool = False,
        source: str = "hud",
        reason: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Resolve a task approval from REST/HUD/voice/toast input.

        Returns the resolved payload dict, or ``None`` if no matching pending
        approval exists for ``(task_id, approval_id)``.
        Raises ``ValueError`` for invalid decision values and
        ``HighRiskConfirmationError`` if approving a ``HIGH_RISK`` tool without
        ``confirm_high_risk=True`` or via ``source="voice"`` (leaving it pending).
        """
        tid = str(task_id or "").strip()
        aid = str(approval_id or "").strip()
        norm_decision = str(decision or "").strip().lower()
        if norm_decision not in ("approve", "deny"):
            raise ValueError(f"Invalid approval decision '{decision}'. Expected 'approve' or 'deny'.")
        if not tid or not aid:
            return None

        norm_source = str(source or "hud").strip().lower()
        with self._hud_lock:
            pending = self._pending_by_id.get(aid)
            if pending is None or pending.resolved or pending.task_id != tid:
                return None
            if norm_decision == "approve" and pending.tier == HIGH_RISK:
                if norm_source == "voice":
                    raise HighRiskConfirmationError(
                        f"HIGH_RISK tool '{pending.tool}' cannot be approved by voice. "
                        "Manual HUD approval is required."
                    )
                if not bool(confirm_high_risk):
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
            grant_allow_similar=(approved and bool(allow_similar_for_task)),
        )
        if done is None:
            return None
        return {
            **done.to_public_dict(),
            "approved": done.approved,
            "decision": "approve" if done.approved else "deny",
            "reason": done.reason,
            "source": done.source,
            "allow_similar_for_task": done.allow_similar_granted,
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
        base_tier = classify_tool(name, arg_map)
        target = extract_target(name, arg_map)
        question = format_confirmation_prompt(name, arg_map)
        eff_task_id = self._effective_task_id(task_id) or ""
        eff_mode = self.get_task_autonomy_mode(eff_task_id)
        with self._hud_lock:
            similar_tools = frozenset(self._allowed_similar_by_task.get(eff_task_id) or ())
        tier, eff_reason = evaluate_effective_tier(
            name,
            arg_map,
            autonomy_mode=eff_mode,
            allowed_similar_tools=similar_tools,
        )

        if tier == AUTO_ALLOW:
            req_id = ""
            src = "auto"
            if base_tier != AUTO_ALLOW:
                req_id = f"auto_{secrets.token_urlsafe(8)}"
                src = eff_reason
                self._write_audit_entry(
                    tool_name=name,
                    tier=base_tier,
                    target=target,
                    approved=True,
                    reason=eff_reason,
                    request_id=req_id,
                    source=src,
                    task_id=eff_task_id,
                )
            return ApprovalDecision(
                approved=True,
                tier=base_tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=req_id,
                reason=eff_reason,
                source=src,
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
        escalated_reason = eff_reason if eff_reason.startswith("sensitive_escalated:") else ""
        preview_str, args_truncated, args_total_chars = _format_args_preview(arg_map, tier=tier)
        pending = _PendingHudApproval(
            approval_id=approval_id,
            task_id=eff_task_id,
            tool=name,
            tier=tier,
            target=redact_secrets(target),
            args_preview=preview_str,
            prompt=redact_secrets(question),
            created_at=_utc_now_iso(),
            timeout_sec=tout,
            args_truncated=args_truncated,
            args_total_chars=args_total_chars,
            escalated_reason=escalated_reason,
            autonomy_mode=eff_mode,
            allow_similar_available=(tier == CONFIRM),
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

        pub = pending.to_public_dict()
        self._emit_event({"type": "approval_required", **pub})
        with self._hud_lock:
            emit_toast = self._emit_approval_toasts
            notifier = self._notifier
        if emit_toast and notifier is not None:
            try:
                notifier.notify_approval_required(
                    pub,
                    on_decision=lambda tid, aid, dec: self.resolve_task_approval(
                        tid,
                        aid,
                        dec,
                        confirm_high_risk=False,
                        source="toast",
                    ),
                )
            except Exception:
                pass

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
