"""Background TaskManager, SSE event hub, and lightweight task intent routing.

Manages ``TaskRunner`` instances running inside daemon worker threads so the
FastAPI/uvicorn event loop stays 100% responsive and non-blocking:
  - Uses ``HudPermissionBroker`` so ``CONFIRM`` / ``HIGH_RISK`` tools wait only
    on their worker thread and never touch CLI ``input()``.
  - Keeps a bounded per-task event history ring buffer for instant SSE replay
    on reconnect, forwarding key events to optional WebSocket listeners.
  - Provides clean shutdown teardown (denies pending approvals, signals cancel,
    closes Playwright-MCP browser subprocesses, joins worker threads).
  - Provides deterministic, zero-LLM ``parse_task_command()`` intent detection
    so ``/task <goal>`` and explicit multi-step desktop/browser/file requests
    dispatch to ``TaskManager`` while normal chat stays on the fast path.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import re
import shlex
import threading
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

from jarvis.engine.checkpoint_store import CheckpointStore, get_checkpoint_store
from jarvis.engine.hud_broker import (
    DEFAULT_HUD_APPROVAL_TIMEOUT_S,
    HighRiskConfirmationError,
    HudPermissionBroker,
)
from jarvis.engine.interactions_client import EXECUTOR_CHAIN, PLANNER_CHAIN
from jarvis.engine.task_runner import TaskRunner
from jarvis.security.secrets_manager import redact_secrets

logger = logging.getLogger(__name__)

MAX_EVENT_HISTORY = 250

_EVENT_TYPE_MAP: Dict[str, str] = {
    "planning_started": "planning",
    "plan_saved": "plan",
    "step_started": "act",
    "tool_executed": "tool",
    "step_verified": "verify",
    "step_failed": "verify",
    "model_failover": "failover",
    "approval_required": "approval_required",
    "approval_resolved": "approval_resolved",
    "missing_tool": "error",
    "task_failed": "error",
    "task_completed": "done",
    "task_paused": "done",
    "task_cancelled": "done",
}

_BROWSER_HINT_RE = re.compile(
    r"(?i)\b(?:browser|playwright|chrome|edge|firefox|website|web\s+page|webpage|"
    r"url|link|tab|dom|login|sign\s+in|checkout|dashboard|github|google|"
    r"youtube|reddit|wikipedia|click\s+(?:the\s+)?(?:button|link|submit)|"
    r"fill\s+(?:out\s+)?(?:the\s+)?form|navigate\s+to|go\s+to)\b|https?://",
)
_UIA_HINT_RE = re.compile(
    r"(?i)\b(?:uia|pywinauto|notepad|calculator|file\s+explorer|windows\s+app|"
    r"desktop\s+app|task\s+manager|settings\s+app|dialog|popup|window|"
    r"type\s+.+\s+into\s+|click\s+.+\s+in\s+)\b",
)
_EXPLICIT_TASK_CMD_RE = re.compile(r"^\s*/task(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_EXPLICIT_TASK_PREFIX_RE = re.compile(
    r"^\s*(?:run\s+(?:an?\s+)?(?:autonomous\s+)?task|autonomous\s+task|start\s+(?:an?\s+)?task)\s*[:\-]\s*(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_CONVERSATIONAL_START_RE = re.compile(
    r"^\s*(?:hi|hello|hey|thanks|thank\s+you|good\s+(?:morning|afternoon|evening)|"
    r"what|who|when|where|why|how|which|is|are|was|were|can|could|would|should|"
    r"do|does|did|tell\s+me|explain|define|summarize|describe|list|show\s+me)\b",
    re.IGNORECASE,
)
_MULTISTEP_MARKER_RE = re.compile(
    r"(?i)(?:\band\s+then\b|\bafter\s+that\b|\bstep[\s-]+by[\s-]+step\b|"
    r"\bthen\s+(?:verify|check|save|write|create|click|type|fill|submit|open|read|search|close|export|confirm)\b|"
    r"\bfirst\b.+\bthen\b)",
)
_ACTION_VERB_RE = re.compile(
    r"(?i)\b(?:open|navigate|go\s+to|visit|click|type|fill|press|submit|"
    r"inspect|read|search|find|write|create|save|edit|update|verify|check|"
    r"download|export|run|execute|close|launch)\b",
)
_DOMAIN_TARGET_RE = re.compile(
    r"(?i)(?:https?://|\b(?:browser|website|webpage|page|form|button|url|"
    r"file|folder|directory|repo|repository|report|markdown|json|csv|txt|log|"
    r"notepad|calculator|explorer|window|dialog|desktop\s+app|windows\s+app)\b|"
    r"[\w./\\-]+\.(?:py|js|ts|md|txt|json|csv|html|css|yml|yaml|toml|log)\b)",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def compute_step_counts(steps: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    """Compute summary counts by status for a task's step list."""
    counts = {
        "total": len(steps),
        "pending": 0,
        "running": 0,
        "verified": 0,
        "failed": 0,
        "skipped": 0,
    }
    for s in steps:
        st = str(s.get("status") or "pending").strip().lower()
        if st in counts:
            counts[st] += 1
        else:
            counts["pending"] += 1
    return counts


def _infer_tool_flags(goal: str) -> Tuple[bool, bool]:
    """Infer whether a task goal benefits from Playwright browser or Windows UIA tools."""
    text = str(goal or "")
    enable_browser = bool(_BROWSER_HINT_RE.search(text))
    enable_uia = bool(_UIA_HINT_RE.search(text))
    return enable_browser, enable_uia


def _parse_task_flags(raw_args: str) -> Dict[str, Any]:
    """Parse optional CLI-style flags from ``/task ...`` without failing on unmatched quotes."""
    try:
        tokens = shlex.split(raw_args, posix=True)
    except ValueError:
        tokens = raw_args.split()

    enable_browser: Optional[bool] = None
    enable_uia: Optional[bool] = None
    model: Optional[str] = None
    no_local_fallback = False
    goal_parts: List[str] = []

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low == "--browser":
            enable_browser = True
        elif low == "--no-browser":
            enable_browser = False
        elif low == "--uia":
            enable_uia = True
        elif low == "--no-uia":
            enable_uia = False
        elif low == "--no-local-fallback":
            no_local_fallback = True
        elif low == "--model" and i + 1 < len(tokens):
            model = tokens[i + 1].strip() or None
            i += 1
        elif low.startswith("--model="):
            model = tok.split("=", 1)[1].strip() or None
        else:
            goal_parts.append(tok)
        i += 1

    goal = " ".join(goal_parts).strip()
    auto_browser, auto_uia = _infer_tool_flags(goal)
    return {
        "goal": goal,
        "enable_browser": auto_browser if enable_browser is None else enable_browser,
        "enable_uia": auto_uia if enable_uia is None else enable_uia,
        "model": model,
        "no_local_fallback": no_local_fallback,
        "explicit": True,
    }


def parse_task_command(text: str) -> Optional[Dict[str, Any]]:
    """Detect whether a chat/voice utterance should route to autonomous TaskManager.

    Returns a dict ``{goal, enable_browser, enable_uia, model, no_local_fallback, explicit}``
    or ``None`` when the utterance should stay on the normal fast chat path.
    """
    raw = str(text or "").strip()
    if not raw:
        return None

    m_cmd = _EXPLICIT_TASK_CMD_RE.match(raw)
    if m_cmd:
        tail = str(m_cmd.group(1) or "").strip()
        if not tail:
            return {"goal": "", "enable_browser": False, "enable_uia": False, "model": None, "no_local_fallback": False, "explicit": True}
        return _parse_task_flags(tail)

    m_prefix = _EXPLICIT_TASK_PREFIX_RE.match(raw)
    if m_prefix:
        goal = str(m_prefix.group(1) or "").strip()
        if goal:
            auto_browser, auto_uia = _infer_tool_flags(goal)
            return {
                "goal": goal,
                "enable_browser": auto_browser,
                "enable_uia": auto_uia,
                "model": None,
                "no_local_fallback": False,
                "explicit": True,
            }
        return None

    # Keep casual chat, questions, and short single-step OS commands on the fast path.
    if len(raw) < 40 or raw.endswith("?"):
        return None
    if _CONVERSATIONAL_START_RE.match(raw):
        return None
    if not _MULTISTEP_MARKER_RE.search(raw):
        return None
    if not _DOMAIN_TARGET_RE.search(raw):
        return None
    verbs = {m.group(0).lower() for m in _ACTION_VERB_RE.finditer(raw)}
    if len(verbs) < 2:
        return None

    auto_browser, auto_uia = _infer_tool_flags(raw)
    return {
        "goal": raw,
        "enable_browser": auto_browser,
        "enable_uia": auto_uia,
        "model": None,
        "no_local_fallback": False,
        "explicit": False,
    }


def _normalize_task_event(raw_event: Mapping[str, Any]) -> Dict[str, Any]:
    """Normalize internal TaskRunner/HudPermissionBroker events for SSE/HUD consumers."""
    ev = dict(raw_event)
    raw_type = str(ev.get("type") or "").strip()
    mapped = _EVENT_TYPE_MAP.get(raw_type, raw_type or "event")
    ev["raw_type"] = raw_type
    ev["type"] = mapped
    ev.setdefault("timestamp", _utc_now_iso())

    if raw_type == "step_verified":
        ev.setdefault("verified", True)
    elif raw_type == "step_failed":
        ev.setdefault("verified", False)
    elif raw_type == "task_completed":
        ev.setdefault("status", "completed")
        ev.setdefault("cancelled", False)
        ev["final_output"] = redact_secrets(str(ev.get("final_output") or ""))
    elif raw_type == "task_paused":
        ev.setdefault("status", "paused")
        ev.setdefault("cancelled", False)
    elif raw_type == "task_cancelled":
        ev.setdefault("status", "failed")
        ev["cancelled"] = True
        ev.setdefault("final_output", "")
    elif raw_type in ("task_failed", "missing_tool"):
        if "error" not in ev and "reason" in ev:
            ev["error"] = redact_secrets(str(ev["reason"]))
        elif "error" in ev:
            ev["error"] = redact_secrets(str(ev["error"]))
        ev.setdefault("final_output", "")
    if mapped == "done":
        ev["final_output"] = redact_secrets(str(ev.get("final_output") or ""))
        if "error" in ev and ev["error"] is not None:
            ev["error"] = redact_secrets(str(ev["error"]))
    return ev


@dataclass
class _ActiveRun:
    task_id: str
    runner: TaskRunner
    thread: Optional[threading.Thread] = None
    stop_reason: Optional[str] = None
    planning: bool = False
    done_emitted: bool = False
    options: Dict[str, Any] = field(default_factory=dict)


class TaskManager:
    """Singleton orchestrator managing background ``TaskRunner`` threads & SSE streams."""

    def __init__(
        self,
        *,
        store: Optional[CheckpointStore] = None,
        broker: Optional[HudPermissionBroker] = None,
        approval_timeout_s: float = DEFAULT_HUD_APPROVAL_TIMEOUT_S,
        runner_factory: Optional[Callable[..., TaskRunner]] = None,
        default_runner: Optional[TaskRunner] = None,
        event_broadcast_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
        workspace_dir: Optional[Any] = None,
    ) -> None:
        self._explicit_store = store
        self._default_runner = default_runner
        if store is None and default_runner is not None:
            self.store: CheckpointStore = default_runner.store
        else:
            self.store = store or get_checkpoint_store()

        self.broker: HudPermissionBroker = broker or HudPermissionBroker(
            default_timeout=approval_timeout_s
        )
        self._runner_factory = runner_factory
        self._event_broadcast_fn = event_broadcast_fn
        self._workspace_dir = workspace_dir

        self._lock = threading.Lock()
        self._runs: Dict[str, _ActiveRun] = {}
        self._task_options: Dict[str, Dict[str, Any]] = {}
        self._cancelled_tasks: set[str] = set()
        self._seq: Dict[str, int] = {}
        self._history: Dict[str, Deque[Dict[str, Any]]] = {}
        self._subscribers: Dict[str, List[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}
        self._terminal_emitted: Dict[str, bool] = {}

        self.broker.set_event_callback(self._on_broker_event)
        self.broker.set_task_stopped_checker(self._get_stop_reason)

    def attach_default_runner(self, runner: Optional[TaskRunner]) -> None:
        """Attach an existing TaskRunner (e.g., for testing or custom DI)."""
        with self._lock:
            self._default_runner = runner
            if runner is not None and self._explicit_store is None:
                self.store = runner.store

    def set_event_broadcast_fn(self, fn: Optional[Callable[[Dict[str, Any]], Any]]) -> None:
        with self._lock:
            self._event_broadcast_fn = fn

    def _get_stop_reason(self, task_id: str) -> Optional[str]:
        tid = str(task_id or "").strip()
        with self._lock:
            run = self._runs.get(tid)
            if run is not None and run.stop_reason:
                return run.stop_reason
            if tid in self._cancelled_tasks:
                return "task_cancelled"
        return None

    def _on_broker_event(self, payload: Dict[str, Any]) -> None:
        tid = str(payload.get("task_id") or "").strip()
        if tid:
            self.record_event(tid, payload)

    def _make_runner_event_cb(
        self,
        tid: str,
        existing_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Callable[[Dict[str, Any]], None]:
        def _cb(evt: Dict[str, Any]) -> None:
            if callable(existing_cb):
                try:
                    existing_cb(evt)
                except Exception:
                    pass
            self.record_event(tid, evt)

        return _cb

    def _chain_pair(self, model: Optional[str]) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
        clean = str(model or "").strip()
        if clean:
            p_chain = tuple(dict.fromkeys([clean, *PLANNER_CHAIN]))
            e_chain = tuple(dict.fromkeys([clean, *EXECUTOR_CHAIN]))
            return p_chain, e_chain
        return PLANNER_CHAIN, EXECUTOR_CHAIN

    def _build_runner(self, tid: str, options: Dict[str, Any], *, reuse_default: bool = False) -> TaskRunner:
        enable_browser = bool(options.get("enable_browser", False))
        enable_uia = bool(options.get("enable_uia", False))
        model = options.get("model") or None
        no_local_fallback = bool(options.get("no_local_fallback", False))
        p_chain, e_chain = self._chain_pair(model)

        if reuse_default and self._default_runner is not None:
            runner = self._default_runner
            if runner.permission_broker is None:
                runner.permission_broker = self.broker
                if hasattr(runner, "interactions") and runner.interactions is not None:
                    runner.interactions._permission_broker = self.broker
            orig_cb = getattr(runner, "_orig_on_event", runner._on_event)
            setattr(runner, "_orig_on_event", orig_cb)
            runner._on_event = self._make_runner_event_cb(tid, orig_cb)
            runner._external_stop_fn = self._get_stop_reason
            return runner

        if callable(self._runner_factory):
            runner = self._runner_factory(
                task_id=tid,
                store=self.store,
                permission_broker=self.broker,
                planner_chain=p_chain,
                executor_chain=e_chain,
                enable_browser=enable_browser,
                enable_uia=enable_uia,
                enable_local_fallback=not no_local_fallback,
                workspace_dir=self._workspace_dir,
                on_event=self._make_runner_event_cb(tid),
            )
            if runner.permission_broker is None:
                runner.permission_broker = self.broker
                if hasattr(runner, "interactions") and runner.interactions is not None:
                    runner.interactions._permission_broker = self.broker
            if runner._on_event is None:
                runner._on_event = self._make_runner_event_cb(tid)
            runner._external_stop_fn = self._get_stop_reason
            return runner

        runner = TaskRunner(
            store=self.store,
            permission_broker=self.broker,
            planner_chain=p_chain,
            executor_chain=e_chain,
            workspace_dir=self._workspace_dir,
            enable_browser=enable_browser,
            enable_uia=enable_uia,
            enable_local_fallback=not no_local_fallback,
            on_event=self._make_runner_event_cb(tid),
        )
        runner._external_stop_fn = self._get_stop_reason
        return runner

    def record_event(self, task_id: str, raw_event: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Normalize, buffer, and fan out a task event to SSE and WS listeners."""
        tid = str(task_id or "").strip()
        if not tid:
            return None
        ev = _normalize_task_event(raw_event)
        ev["task_id"] = tid
        ev_type = ev["type"]

        with self._lock:
            run = self._runs.get(tid)
            if ev_type == "done":
                if self._terminal_emitted.get(tid):
                    return None
                self._terminal_emitted[tid] = True
                if run is not None:
                    run.done_emitted = True
                    run.planning = False
                opts_snap = dict(self._task_options.get(tid) or {})
                if opts_snap.get("chat_session_id") and not ev.get("chat_session_id"):
                    ev["chat_session_id"] = opts_snap["chat_session_id"]
                if not ev.get("active_model"):
                    try:
                        t_row = self.store.get_task(tid, include_steps=False)
                    except Exception:
                        t_row = None
                    if t_row:
                        ev["active_model"] = str(t_row.get("active_model") or "")
                        if ev.get("status") == "completed" and not ev.get("final_output"):
                            ev["final_output"] = redact_secrets(str(t_row.get("final_output") or ""))
                        elif ev.get("status") == "failed" and not ev.get("error"):
                            ev["error"] = redact_secrets(str(t_row.get("error_summary") or ""))
            elif ev_type == "planning":
                if run is not None:
                    run.planning = True
            elif ev_type in ("plan", "act", "verify", "error"):
                if run is not None:
                    run.planning = False

            next_seq = self._seq.get(tid, 0) + 1
            self._seq[tid] = next_seq
            ev["seq"] = next_seq

            buf = self._history.get(tid)
            if buf is None:
                buf = deque(maxlen=MAX_EVENT_HISTORY)
                self._history[tid] = buf
            buf.append(ev)

            subs = list(self._subscribers.get(tid) or ())
            bcast_fn = self._event_broadcast_fn

        for loop, queue in subs:
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(queue.put_nowait, ev)
            except Exception:
                pass

        if callable(bcast_fn) and ev_type in ("approval_required", "approval_resolved", "done", "error", "plan"):
            ws_msg = {"type": "task_event", "event": ev}
            try:
                bcast_fn(ws_msg)
            except Exception:
                pass

        return ev

    def get_events_since(self, task_id: str, after_seq: int = 0) -> List[Dict[str, Any]]:
        """Return buffered events with ``seq > after_seq``."""
        tid = str(task_id or "").strip()
        with self._lock:
            buf = self._history.get(tid)
            if not buf:
                return []
            return [dict(e) for e in buf if int(e.get("seq", 0)) > int(after_seq)]

    def subscribe(
        self,
        task_id: str,
        loop: asyncio.AbstractEventLoop,
        *,
        after_seq: int = 0,
    ) -> Tuple[asyncio.Queue, List[Dict[str, Any]]]:
        """Atomically register an SSE subscriber queue and return missed replay events."""
        tid = str(task_id or "").strip()
        queue: asyncio.Queue = asyncio.Queue()
        with self._lock:
            self._subscribers.setdefault(tid, []).append((loop, queue))
            buf = self._history.get(tid)
            replay = [dict(e) for e in buf if int(e.get("seq", 0)) > int(after_seq)] if buf else []
        return queue, replay

    def unsubscribe(self, task_id: str, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        tid = str(task_id or "").strip()
        with self._lock:
            subs = self._subscribers.get(tid)
            if not subs:
                return
            try:
                subs.remove((loop, queue))
            except ValueError:
                pass
            if not subs:
                self._subscribers.pop(tid, None)

    def is_task_running(self, task_id: str) -> bool:
        tid = str(task_id or "").strip()
        with self._lock:
            run = self._runs.get(tid)
            return bool(run is not None and run.thread is not None and run.thread.is_alive())

    def enrich_task(self, task: Mapping[str, Any]) -> Dict[str, Any]:
        """Attach runtime display status, step counts, active flag, and options."""
        data = dict(task)
        tid = str(data.get("task_id") or "")
        steps = data.get("steps") or []
        data["step_counts"] = compute_step_counts(steps)

        pending = self.broker.get_pending_approval(tid)
        with self._lock:
            run = self._runs.get(tid)
            is_active = bool(run is not None and run.thread is not None and run.thread.is_alive())
            is_planning = bool(run is not None and run.planning and is_active)
            cancelled = tid in self._cancelled_tasks or (
                str(data.get("error_summary") or "").strip().lower().startswith("cancelled by user")
            )
            opts = dict(self._task_options.get(tid) or {})

        raw_status = str(data.get("status") or "pending")
        if pending is not None:
            display_status = "waiting_approval"
        elif is_planning:
            display_status = "planning"
        elif is_active and raw_status in ("pending", "running"):
            display_status = "running"
        else:
            display_status = raw_status

        data["display_status"] = display_status
        data["is_active"] = is_active
        data["cancelled"] = cancelled
        data["has_pending_approval"] = pending is not None
        if opts:
            data["options"] = opts
        return data

    def list_tasks(self, *, status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        rows = self.store.list_tasks(status=status, limit=limit)
        return [self.enrich_task(r) for r in rows]

    def get_task_detail(self, task_id: str) -> Optional[Dict[str, Any]]:
        tid = str(task_id or "").strip()
        raw = self.store.get_task(tid, include_steps=True)
        if raw is None:
            return None
        return {
            "task": self.enrich_task(raw),
            "approval": self.broker.get_pending_approval(tid),
        }

    def _spawn_worker(self, tid: str, runner: TaskRunner, options: Dict[str, Any]) -> _ActiveRun:
        run = _ActiveRun(task_id=tid, runner=runner, planning=False, options=dict(options))
        with self._lock:
            self._cancelled_tasks.discard(tid)
            self._terminal_emitted[tid] = False
            self._runs[tid] = run

        def _worker() -> None:
            final_task: Optional[Dict[str, Any]] = None
            try:
                pre_stop = self._get_stop_reason(tid)
                if pre_stop == "task_cancelled":
                    final_task = self.store.update_task(tid, status="failed", error_summary="Cancelled by user.")
                    return
                if pre_stop == "task_paused":
                    final_task = self.store.update_task(tid, status="paused")
                    return
                final_task = runner.resume_task(tid)
            except Exception as exc:
                err = redact_secrets(str(exc))
                logger.error("Background task %s crashed: %s", tid, err)
                try:
                    if self._get_stop_reason(tid) == "task_cancelled":
                        final_task = self.store.update_task(tid, status="failed", error_summary="Cancelled by user.")
                    elif self._get_stop_reason(tid) == "task_paused":
                        final_task = self.store.update_task(tid, status="paused")
                    else:
                        self.record_event(tid, {"type": "task_failed", "error": err})
                        final_task = self.store.update_task(tid, status="failed", error_summary=err)
                except Exception:
                    pass
            finally:
                try:
                    runner.close()
                except Exception:
                    pass
                with self._lock:
                    cur_run = self._runs.get(tid)
                    stop_reason = run.stop_reason
                    already_done = self._terminal_emitted.get(tid, False)
                    if cur_run is run:
                        self._runs.pop(tid, None)

                if not already_done:
                    st = str((final_task or {}).get("status") or "failed")
                    if stop_reason == "task_cancelled":
                        self.record_event(
                            tid,
                            {
                                "type": "task_cancelled",
                                "status": "failed",
                                "cancelled": True,
                                "reason": "Cancelled by user.",
                                "error": "Cancelled by user.",
                                "final_output": "",
                            },
                        )
                    elif stop_reason == "task_paused" or st == "paused":
                        self.record_event(tid, {"type": "task_paused", "status": "paused"})
                    elif st == "completed":
                        self.record_event(
                            tid,
                            {
                                "type": "task_completed",
                                "status": "completed",
                                "final_output": str((final_task or {}).get("final_output") or ""),
                            },
                        )
                    else:
                        self.record_event(
                            tid,
                            {
                                "type": "done",
                                "status": st,
                                "cancelled": False,
                                "error": str((final_task or {}).get("error_summary") or ""),
                                "final_output": str((final_task or {}).get("final_output") or ""),
                            },
                        )

        thread = threading.Thread(target=_worker, daemon=True, name=f"jarvis-task-{tid}")
        run.thread = thread
        thread.start()
        return run

    def start_task(
        self,
        goal: str,
        *,
        enable_browser: bool = False,
        enable_uia: bool = False,
        model: Optional[str] = None,
        no_local_fallback: bool = False,
        task_id: Optional[str] = None,
        chat_session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a SQLite task ledger row and launch execution in a background thread."""
        clean_goal = str(goal or "").strip()
        if not clean_goal:
            raise ValueError("Task goal must not be empty.")

        options = {
            "enable_browser": bool(enable_browser),
            "enable_uia": bool(enable_uia),
            "model": (str(model).strip() if model else None),
            "no_local_fallback": bool(no_local_fallback),
            "chat_session_id": (str(chat_session_id).strip() if chat_session_id else None),
        }
        p_chain, _e_chain = self._chain_pair(options["model"])
        created = self.store.create_task(
            clean_goal,
            active_model=p_chain[0],
            task_id=task_id,
            status="pending",
        )
        tid = created["task_id"]
        with self._lock:
            self._task_options[tid] = options
        runner = self._build_runner(tid, options, reuse_default=False)
        self._spawn_worker(tid, runner, options)
        detail = self.get_task_detail(tid)
        task_obj = detail["task"] if detail else self.enrich_task(created)
        return {
            "ok": True,
            "task_id": tid,
            "status": task_obj["status"],
            "display_status": task_obj["display_status"],
            "task": task_obj,
        }

    def resume_task(
        self,
        task_id: str,
        *,
        enable_browser: Optional[bool] = None,
        enable_uia: Optional[bool] = None,
        model: Optional[str] = None,
        no_local_fallback: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Resume a paused/failed/pending task in a background worker thread."""
        tid = str(task_id or "").strip()
        existing = self.store.get_task(tid, include_steps=True)
        if existing is None:
            raise KeyError(f"Task not found: {tid}")

        if self.is_task_running(tid):
            enriched = self.enrich_task(existing)
            return {
                "ok": True,
                "task_id": tid,
                "status": enriched["status"],
                "display_status": enriched["display_status"],
                "already_running": True,
                "task": enriched,
            }

        with self._lock:
            saved_opts = dict(self._task_options.get(tid) or {})
        options = {
            "enable_browser": saved_opts.get("enable_browser", False) if enable_browser is None else bool(enable_browser),
            "enable_uia": saved_opts.get("enable_uia", False) if enable_uia is None else bool(enable_uia),
            "model": saved_opts.get("model") if model is None else (str(model).strip() or None),
            "no_local_fallback": (
                saved_opts.get("no_local_fallback", False)
                if no_local_fallback is None
                else bool(no_local_fallback)
            ),
        }
        with self._lock:
            self._task_options[tid] = options
            self._cancelled_tasks.discard(tid)

        updated = self.store.update_task(tid, status="running", error_summary="")
        runner = self._build_runner(tid, options, reuse_default=(self._default_runner is not None))
        self._spawn_worker(tid, runner, options)
        enriched = self.enrich_task(updated)
        return {
            "ok": True,
            "task_id": tid,
            "status": enriched["status"],
            "display_status": enriched["display_status"],
            "task": enriched,
        }

    def pause_task(self, task_id: str) -> Dict[str, Any]:
        """Request a clean pause at the next checkpoint and wake any pending approvals."""
        tid = str(task_id or "").strip()
        existing = self.store.get_task(tid, include_steps=False)
        if existing is None:
            raise KeyError(f"Task not found: {tid}")

        with self._lock:
            run = self._runs.get(tid)
            if run is not None:
                run.stop_reason = "task_paused"

        self.broker.cancel_pending_for_task(tid, reason="task_paused")
        if run is not None:
            updated = run.runner.pause_task(tid)
        else:
            updated = self.store.update_task(tid, status="paused")
            self.record_event(tid, {"type": "task_paused", "status": "paused"})
        return self.enrich_task(updated)

    def cancel_task(self, task_id: str, reason: str = "Cancelled by user.") -> Dict[str, Any]:
        """Cancel an active or paused task, deny pending approvals, and tear down resources."""
        tid = str(task_id or "").strip()
        existing = self.store.get_task(tid, include_steps=False)
        if existing is None:
            raise KeyError(f"Task not found: {tid}")

        with self._lock:
            self._cancelled_tasks.add(tid)
            run = self._runs.get(tid)
            if run is not None:
                run.stop_reason = "task_cancelled"

        self.broker.cancel_pending_for_task(tid, reason="task_cancelled")
        if run is not None:
            updated = run.runner.cancel_task(tid, reason=reason)
        else:
            updated = self.store.update_task(tid, status="failed", error_summary=reason)
            self.record_event(
                tid,
                {"type": "task_cancelled", "status": "failed", "cancelled": True, "reason": reason},
            )
        return self.enrich_task(updated)

    def resolve_approval(
        self,
        task_id: str,
        approval_id: str,
        decision: str,
        *,
        confirm_high_risk: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Resolve a pending approval via ``HudPermissionBroker``."""
        tid = str(task_id or "").strip()
        if self.store.get_task(tid, include_steps=False) is None:
            raise KeyError(f"Task not found: {tid}")
        return self.broker.resolve_task_approval(
            tid,
            approval_id,
            decision,
            confirm_high_risk=confirm_high_risk,
            source="hud",
        )

    def wait_for_task(self, task_id: str, timeout: float = 5.0) -> bool:
        """Wait for a task's background worker thread to terminate (tests & shutdown)."""
        tid = str(task_id or "").strip()
        with self._lock:
            run = self._runs.get(tid)
            th = run.thread if run is not None else None
        if th is None:
            return True
        th.join(timeout=max(0.05, float(timeout)))
        return not th.is_alive()

    def shutdown(self, join_timeout: float = 3.0) -> None:
        """Cancel all active tasks, deny pending approvals, and close browser resources."""
        with self._lock:
            active_runs = list(self._runs.values())
            for run in active_runs:
                run.stop_reason = "task_cancelled"
                self._cancelled_tasks.add(run.task_id)

        self.broker.cancel_all_pending(reason="shutdown")

        for run in active_runs:
            try:
                run.runner.cancel_task(run.task_id, reason="Server shutting down.")
            except Exception:
                try:
                    run.runner.close()
                except Exception:
                    pass

        for run in active_runs:
            th = run.thread
            if th is not None and th.is_alive():
                th.join(timeout=max(0.1, float(join_timeout)))


_MANAGER_LOCK = threading.Lock()
_DEFAULT_MANAGER: Optional[TaskManager] = None


def get_task_manager() -> TaskManager:
    """Return the process-wide default TaskManager singleton."""
    global _DEFAULT_MANAGER
    with _MANAGER_LOCK:
        if _DEFAULT_MANAGER is None:
            _DEFAULT_MANAGER = TaskManager()
        return _DEFAULT_MANAGER


def set_task_manager(manager: Optional[TaskManager]) -> None:
    """Install or clear the process-wide TaskManager singleton."""
    global _DEFAULT_MANAGER
    with _MANAGER_LOCK:
        _DEFAULT_MANAGER = manager


def reset_task_manager() -> None:
    """Shut down and clear the process-wide TaskManager singleton."""
    global _DEFAULT_MANAGER
    with _MANAGER_LOCK:
        mgr = _DEFAULT_MANAGER
        _DEFAULT_MANAGER = None
    if mgr is not None:
        try:
            mgr.shutdown(join_timeout=1.0)
        except Exception:
            pass


__all__ = [
    "MAX_EVENT_HISTORY",
    "HighRiskConfirmationError",
    "TaskManager",
    "compute_step_counts",
    "get_task_manager",
    "parse_task_command",
    "reset_task_manager",
    "set_task_manager",
]
