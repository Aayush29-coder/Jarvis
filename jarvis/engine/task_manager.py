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
import inspect
import logging
import re
import shlex
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

from jarvis.engine.browser_mcp import (
    DEFAULT_WARM_IDLE_TIMEOUT_S,
    PlaywrightMCPManager,
    normalize_browser_profile_mode,
    resolve_browser_profile_mode,
)
from jarvis.engine.checkpoint_store import CheckpointStore, get_checkpoint_store
from jarvis.engine.hud_broker import (
    DEFAULT_HUD_APPROVAL_TIMEOUT_S,
    HighRiskConfirmationError,
    HudPermissionBroker,
)
from jarvis.engine.interactions_client import (
    API_TIERS,
    EXECUTOR_CHAIN,
    PLANNER_CHAIN,
    SERVICE_TIERS,
    get_chains_for_tier,
    normalize_api_tier,
    normalize_service_tier,
    resolve_api_tier,
)
from jarvis.engine.task_runner import TaskRunner
from jarvis.security.permission_broker import (
    AUTONOMY_MODES,
    DEFAULT_AUTONOMY_MODE,
    HIGH_RISK,
    normalize_autonomy_mode,
    parse_voice_decision,
)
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
    "approval_voice_blocked": "approval_voice_blocked",
    "vision_auto_enabled": "vision_auto_enabled",
    "context_compacted": "context_compacted",
    "direct_exec_fallback": "direct_exec_fallback",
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
_VISION_HINT_RE = re.compile(
    r"(?i)\b(?:screenshot|screen\s+capture|capture\s+(?:the\s+)?screen|"
    r"look\s+at\s+(?:the\s+|my\s+)?screen|what(?:'s|\s+is)\s+on\s+(?:the\s+|my\s+)?screen|"
    r"inspect\s+(?:the\s+)?screen|screen\s+visuals?|visual(?:ly)?\s+(?:inspect|check|find|click)|"
    r"click\s+(?:at\s+)?(?:the\s+)?(?:screen\s+)?(?:point|coordinates?|pixel|icon|button\s+on\s+screen)|"
    r"screen_capture|screen_analyze|screen_click_point)\b",
)
# Voice approval parsing uses the shared strict anchored parser
# (negations such as "do not approve" / "do not confirm approve" deny immediately).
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


def _infer_tool_flags(goal: str) -> Tuple[bool, bool, bool]:
    """Infer whether a task goal benefits from Playwright browser, Windows UIA, or screen-vision tools."""
    text = str(goal or "")
    enable_browser = bool(_BROWSER_HINT_RE.search(text))
    enable_uia = bool(_UIA_HINT_RE.search(text))
    enable_vision = bool(_VISION_HINT_RE.search(text))
    return enable_browser, enable_uia, enable_vision


def _strip_outer_quotes(token: str) -> str:
    """Strip one pair of matching outer quotes (including ``--flag="val"`` forms)."""
    s = str(token or "")
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    if "=" in s and s.startswith("--"):
        key, val = s.split("=", 1)
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            return f"{key}={val[1:-1]}"
    return s


def _tokenize_windows_safe(raw_args: str) -> List[str]:
    """Tokenize CLI-style task args without corrupting Windows backslash paths."""
    try:
        raw_tokens = shlex.split(raw_args, posix=False)
    except ValueError:
        raw_tokens = raw_args.split()
    return [_strip_outer_quotes(t) for t in raw_tokens]


def _parse_task_flags(raw_args: str) -> Dict[str, Any]:
    """Parse optional CLI-style flags from ``/task ...`` without failing on unmatched quotes."""
    tokens = _tokenize_windows_safe(raw_args)

    enable_browser: Optional[bool] = None
    enable_uia: Optional[bool] = None
    enable_vision: Optional[bool] = None
    autonomy_mode: Optional[str] = None
    api_tier: Optional[str] = None
    service_tier: Optional[str] = None
    deep: bool = False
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
        elif low == "--vision":
            enable_vision = True
        elif low == "--no-vision":
            enable_vision = False
        elif low == "--deep":
            deep = True
        elif low == "--mode" and i + 1 < len(tokens):
            cand_mode = tokens[i + 1].strip().lower()
            if cand_mode in AUTONOMY_MODES:
                autonomy_mode = cand_mode
            i += 1
        elif low.startswith("--mode="):
            cand_mode = tok.split("=", 1)[1].strip().lower()
            if cand_mode in AUTONOMY_MODES:
                autonomy_mode = cand_mode
        elif low == "--tier" and i + 1 < len(tokens):
            cand_tier = tokens[i + 1].strip().lower().replace("-", "_")
            if cand_tier in API_TIERS:
                api_tier = cand_tier
            i += 1
        elif low.startswith("--tier="):
            cand_tier = tok.split("=", 1)[1].strip().lower().replace("-", "_")
            if cand_tier in API_TIERS:
                api_tier = cand_tier
        elif low == "--service-tier" and i + 1 < len(tokens):
            cand_st = tokens[i + 1].strip().lower()
            if cand_st in SERVICE_TIERS:
                service_tier = cand_st
            i += 1
        elif low.startswith("--service-tier="):
            cand_st = tok.split("=", 1)[1].strip().lower()
            if cand_st in SERVICE_TIERS:
                service_tier = cand_st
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
    auto_browser, auto_uia, auto_vision = _infer_tool_flags(goal)
    return {
        "goal": goal,
        "enable_browser": auto_browser if enable_browser is None else enable_browser,
        "enable_uia": auto_uia if enable_uia is None else enable_uia,
        "enable_vision": auto_vision if enable_vision is None else enable_vision,
        "autonomy_mode": autonomy_mode,
        "api_tier": api_tier,
        "service_tier": service_tier,
        "deep": deep,
        "model": model,
        "no_local_fallback": no_local_fallback,
        "explicit": True,
    }


def parse_task_command(text: str) -> Optional[Dict[str, Any]]:
    """Detect whether a chat/voice utterance should route to autonomous TaskManager.

    Returns a dict ``{goal, enable_browser, enable_uia, enable_vision, model, no_local_fallback, explicit}``
    or ``None`` when the utterance should stay on the normal fast chat path.
    """
    raw = str(text or "").strip()
    if not raw:
        return None

    m_cmd = _EXPLICIT_TASK_CMD_RE.match(raw)
    if m_cmd:
        tail = str(m_cmd.group(1) or "").strip()
        if not tail:
            return {
                "goal": "",
                "enable_browser": False,
                "enable_uia": False,
                "enable_vision": False,
                "autonomy_mode": None,
                "model": None,
                "no_local_fallback": False,
                "explicit": True,
            }
        return _parse_task_flags(tail)

    m_prefix = _EXPLICIT_TASK_PREFIX_RE.match(raw)
    if m_prefix:
        goal = str(m_prefix.group(1) or "").strip()
        if goal:
            auto_browser, auto_uia, auto_vision = _infer_tool_flags(goal)
            return {
                "goal": goal,
                "enable_browser": auto_browser,
                "enable_uia": auto_uia,
                "enable_vision": auto_vision,
                "autonomy_mode": None,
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
    if not _DOMAIN_TARGET_RE.search(raw) and not _VISION_HINT_RE.search(raw):
        return None
    verbs = {m.group(0).lower() for m in _ACTION_VERB_RE.finditer(raw)}
    if len(verbs) < 2:
        return None

    auto_browser, auto_uia, auto_vision = _infer_tool_flags(raw)
    return {
        "goal": raw,
        "enable_browser": auto_browser,
        "enable_uia": auto_uia,
        "enable_vision": auto_vision,
        "autonomy_mode": None,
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
        notifier: Optional[Any] = None,
        approval_timeout_s: float = DEFAULT_HUD_APPROVAL_TIMEOUT_S,
        warm_browser_idle_timeout_s: float = DEFAULT_WARM_IDLE_TIMEOUT_S,
        browser_manager_factory: Optional[Callable[..., Any]] = None,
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
        self._notifier = notifier
        self._runner_factory = runner_factory
        self._event_broadcast_fn = event_broadcast_fn
        self._workspace_dir = workspace_dir
        self._warm_browser_idle_timeout_s = max(0.05, float(warm_browser_idle_timeout_s))
        self._browser_manager_factory = browser_manager_factory
        self._warm_browser_manager: Optional[Any] = None
        self._warm_browser_profile_mode: Optional[str] = None
        self._warm_browser_idle_timer: Optional[threading.Timer] = None
        self._active_browser_tasks: set[str] = set()
        self._warm_browser_owner: Optional[str] = None

        self._lock = threading.Lock()
        self._warm_browser_cond = threading.Condition(self._lock)
        self._runs: Dict[str, _ActiveRun] = {}
        self._reserved_tasks: set[str] = set()
        self._task_options: Dict[str, Dict[str, Any]] = {}
        self._cancelled_tasks: set[str] = set()
        self._seq: Dict[str, int] = {}
        self._history: Dict[str, Deque[Dict[str, Any]]] = {}
        self._subscribers: Dict[str, List[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}
        self._terminal_emitted: Dict[str, bool] = {}

        # TaskManager is the single owner of approval toast notifications.
        if self._notifier is None and getattr(self.broker, "_notifier", None) is not None:
            self._notifier = self.broker._notifier
        if callable(getattr(self.broker, "set_toast_emission_enabled", None)):
            self.broker.set_toast_emission_enabled(False)
        self.broker.set_event_callback(self._on_broker_event)
        self.broker.set_task_stopped_checker(self._get_stop_reason)

    def _cancel_warm_browser_timer_locked(self) -> None:
        timer = self._warm_browser_idle_timer
        self._warm_browser_idle_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def _acquire_browser_manager_for_task(
        self,
        profile_mode: Optional[str] = None,
        *,
        task_id: Optional[str] = None,
        lease_timeout_s: float = 60.0,
    ) -> Tuple[Any, bool]:
        """Acquire a browser manager for ``task_id``.

        Returns ``(manager, is_warm_leased)``. For ``isolated`` mode when another
        task already holds the warm browser, spawns a dedicated isolated manager so
        tasks never hijack or close each other's tabs. For ``persistent`` mode,
        serializes ownership via a per-task lease until the owning task releases it.
        """
        eff_mode = resolve_browser_profile_mode(profile_mode)
        owner_tid = str(task_id or "").strip() or None
        deadline = time.monotonic() + max(0.1, float(lease_timeout_s))
        to_close: Optional[Any] = None

        with self._warm_browser_cond:
            self._cancel_warm_browser_timer_locked()
            if (
                eff_mode == "isolated"
                and owner_tid is not None
                and self._warm_browser_owner is not None
                and self._warm_browser_owner != owner_tid
            ):
                spawn_dedicated = True
            else:
                spawn_dedicated = False
                if owner_tid is not None:
                    while self._warm_browser_owner is not None and self._warm_browser_owner != owner_tid:
                        if owner_tid in self._cancelled_tasks or self._get_stop_reason_locked(owner_tid):
                            raise RuntimeError("Task stopped while waiting for persistent browser lease.")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError(
                                f"Persistent browser profile is currently leased by task '{self._warm_browser_owner}'."
                            )
                        self._warm_browser_cond.wait(timeout=min(remaining, 0.25))
                    self._warm_browser_owner = owner_tid
                if (
                    self._warm_browser_manager is not None
                    and self._warm_browser_profile_mode == eff_mode
                ):
                    if owner_tid is not None:
                        self._active_browser_tasks.add(owner_tid)
                    return self._warm_browser_manager, True
                to_close = self._warm_browser_manager
                self._warm_browser_manager = None
                self._warm_browser_profile_mode = None

        if spawn_dedicated:
            if callable(self._browser_manager_factory):
                return self._browser_manager_factory(profile_mode="isolated"), False
            return PlaywrightMCPManager(profile_mode="isolated"), False

        if to_close is not None:
            try:
                to_close.close()
            except Exception:
                pass

        try:
            if callable(self._browser_manager_factory):
                mgr = self._browser_manager_factory(profile_mode=eff_mode)
            else:
                mgr = PlaywrightMCPManager(profile_mode=eff_mode)
        except BaseException:
            if owner_tid is not None:
                with self._warm_browser_cond:
                    if self._warm_browser_owner == owner_tid:
                        self._warm_browser_owner = None
                        self._active_browser_tasks.discard(owner_tid)
                        self._warm_browser_cond.notify_all()
            raise

        with self._warm_browser_cond:
            self._warm_browser_manager = mgr
            self._warm_browser_profile_mode = eff_mode
            if owner_tid is not None:
                self._active_browser_tasks.add(owner_tid)
            return mgr, True

    def _acquire_warm_browser_manager(self, profile_mode: Optional[str] = None) -> Any:
        """Backwards-compatible warm browser accessor returning the manager instance."""
        mgr, _leased = self._acquire_browser_manager_for_task(profile_mode, task_id=None)
        return mgr

    def _close_warm_browser_if_idle(self) -> None:
        to_close: Optional[Any] = None
        with self._warm_browser_cond:
            self._warm_browser_idle_timer = None
            if self._active_browser_tasks or self._warm_browser_owner is not None:
                return
            to_close = self._warm_browser_manager
            self._warm_browser_manager = None
            self._warm_browser_profile_mode = None
        if to_close is not None:
            try:
                to_close.close()
            except Exception:
                pass

    def _release_warm_browser_manager(self, tid: str) -> None:
        should_arm = False
        timer: Optional[threading.Timer] = None
        with self._warm_browser_cond:
            self._active_browser_tasks.discard(tid)
            if self._warm_browser_owner == tid:
                self._warm_browser_owner = None
                self._warm_browser_cond.notify_all()
            if (
                not self._active_browser_tasks
                and self._warm_browser_owner is None
                and self._warm_browser_manager is not None
            ):
                self._cancel_warm_browser_timer_locked()
                timer = threading.Timer(self._warm_browser_idle_timeout_s, self._close_warm_browser_if_idle)
                timer.daemon = True
                self._warm_browser_idle_timer = timer
                should_arm = True
        if should_arm and timer is not None:
            timer.start()

    def close_warm_browser(self, *, force: bool = False) -> bool:
        """Close the warm Playwright MCP subprocess immediately when idle (or forced on shutdown)."""
        with self._warm_browser_cond:
            if not force and self._warm_browser_owner is not None:
                return False
            self._cancel_warm_browser_timer_locked()
            mgr = self._warm_browser_manager
            self._warm_browser_manager = None
            self._warm_browser_profile_mode = None
            if force:
                self._warm_browser_owner = None
                self._active_browser_tasks.clear()
                self._warm_browser_cond.notify_all()
        if mgr is None:
            return False
        try:
            return bool(mgr.close())
        except Exception:
            return False

    def get_warm_browser_status(self) -> Dict[str, Any]:
        with self._lock:
            mgr = self._warm_browser_manager
            mode = self._warm_browser_profile_mode
            active = len(self._active_browser_tasks)
            owner = self._warm_browser_owner
        return {
            "warm": mgr is not None,
            "connected": bool(mgr is not None and getattr(mgr, "is_connected", False)),
            "profile_mode": mode or resolve_browser_profile_mode(),
            "active_browser_tasks": active,
            "lease_owner": owner,
        }

    def attach_default_runner(self, runner: Optional[TaskRunner]) -> None:
        """Attach an existing TaskRunner (e.g., for testing or custom DI)."""
        with self._lock:
            self._default_runner = runner
            if runner is not None and self._explicit_store is None:
                self.store = runner.store

    def set_event_broadcast_fn(self, fn: Optional[Callable[[Dict[str, Any]], Any]]) -> None:
        with self._lock:
            self._event_broadcast_fn = fn

    def _get_stop_reason_locked(self, task_id: str) -> Optional[str]:
        tid = str(task_id or "").strip()
        run = self._runs.get(tid)
        if run is not None and run.stop_reason:
            return run.stop_reason
        if tid in self._cancelled_tasks:
            return "task_cancelled"
        return None

    def _get_stop_reason(self, task_id: str) -> Optional[str]:
        tid = str(task_id or "").strip()
        with self._lock:
            return self._get_stop_reason_locked(tid)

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

    def _chain_pair(
        self,
        model: Optional[str],
        *,
        api_tier: Optional[str] = None,
        deep: bool = False,
    ) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
        eff_tier = resolve_api_tier(api_tier)
        base_p, base_e = get_chains_for_tier(eff_tier, deep=deep)
        clean = str(model or "").strip()
        if clean:
            p_chain = tuple(dict.fromkeys([clean, *base_p]))
            e_chain = tuple(dict.fromkeys([clean, *base_e]))
            return p_chain, e_chain
        return base_p, base_e

    def _get_notifier(self) -> Any:
        if self._notifier is not None:
            return self._notifier
        try:
            from jarvis.platform.windows.notifier import get_windows_notifier

            return get_windows_notifier()
        except Exception:
            return None

    def _build_runner(self, tid: str, options: Dict[str, Any], *, reuse_default: bool = False) -> TaskRunner:
        enable_browser = bool(options.get("enable_browser", False))
        enable_uia = bool(options.get("enable_uia", False))
        enable_vision = bool(options.get("enable_vision", False))
        autonomy_mode = options.get("autonomy_mode") or None
        api_tier = resolve_api_tier(options.get("api_tier"))
        service_tier = options.get("service_tier") or None
        deep = bool(options.get("deep", False))
        browser_profile_mode = resolve_browser_profile_mode(options.get("browser_profile_mode"))
        model = options.get("model") or None
        no_local_fallback = bool(options.get("no_local_fallback", False))
        p_chain, e_chain = self._chain_pair(model, api_tier=api_tier, deep=deep)
        # Respect explicit opt-out: when enable_vision is False, never silently auto-inject vision tools.
        eff_auto_enable_vision: Optional[bool] = False if options.get("enable_vision") is False else None
        warm_browser_mgr = None
        close_browser_on_exit = True
        if enable_browser and self._default_runner is None and not callable(self._runner_factory):
            warm_browser_mgr, is_warm_leased = self._acquire_browser_manager_for_task(
                browser_profile_mode,
                task_id=tid,
            )
            close_browser_on_exit = not is_warm_leased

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
            factory_kwargs: Dict[str, Any] = {
                "task_id": tid,
                "store": self.store,
                "permission_broker": self.broker,
                "planner_chain": p_chain,
                "executor_chain": e_chain,
                "enable_browser": enable_browser,
                "enable_uia": enable_uia,
                "enable_vision": enable_vision,
                "auto_enable_vision": eff_auto_enable_vision,
                "autonomy_mode": autonomy_mode,
                "api_tier": api_tier,
                "service_tier": service_tier,
                "deep": deep,
                "browser_profile_mode": browser_profile_mode,
                "enable_local_fallback": not no_local_fallback,
                "workspace_dir": self._workspace_dir,
                "on_event": self._make_runner_event_cb(tid),
            }
            try:
                sig = inspect.signature(self._runner_factory)
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if not has_varkw:
                    factory_kwargs = {k: v for k, v in factory_kwargs.items() if k in sig.parameters}
            except (TypeError, ValueError):
                pass
            runner = self._runner_factory(**factory_kwargs)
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
            planner_chain=(p_chain if model else None),
            executor_chain=(e_chain if model else None),
            workspace_dir=self._workspace_dir,
            enable_browser=enable_browser,
            enable_uia=enable_uia,
            enable_vision=enable_vision,
            auto_enable_vision=eff_auto_enable_vision,
            autonomy_mode=autonomy_mode,
            api_tier=api_tier,
            service_tier=service_tier,
            deep=deep,
            browser_profile_mode=browser_profile_mode,
            browser_manager=warm_browser_mgr,
            close_browser_on_exit=close_browser_on_exit,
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

        # Perform any SQLite enrichment outside self._lock to avoid lock contention/deadlocks.
        db_row: Optional[Dict[str, Any]] = None
        if ev_type == "done" and not ev.get("active_model"):
            with self._lock:
                already_done = bool(self._terminal_emitted.get(tid))
            if not already_done:
                try:
                    db_row = self.store.get_task(tid, include_steps=False)
                except Exception:
                    db_row = None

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
                if db_row is not None and not ev.get("active_model"):
                    ev["active_model"] = str(db_row.get("active_model") or "")
                    if ev.get("status") == "completed" and not ev.get("final_output"):
                        ev["final_output"] = redact_secrets(str(db_row.get("final_output") or ""))
                    elif ev.get("status") == "failed" and not ev.get("error"):
                        ev["error"] = redact_secrets(str(db_row.get("error_summary") or ""))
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

        if callable(bcast_fn) and ev_type in (
            "approval_required",
            "approval_resolved",
            "approval_voice_blocked",
            "vision_auto_enabled",
            "done",
            "error",
            "plan",
        ):
            ws_msg = {"type": "task_event", "event": ev}
            try:
                bcast_fn(ws_msg)
            except Exception:
                pass

        # Native Windows toast notifications (non-blocking, safe no-op off Windows / disabled / CI)
        notifier = self._get_notifier()
        if notifier is not None:
            if ev_type == "approval_required":
                try:
                    notifier.notify_approval_required(
                        ev,
                        on_decision=lambda t_id, a_id, act: self.resolve_approval(
                            t_id,
                            a_id,
                            act,
                            confirm_high_risk=False,
                            source="toast",
                        ),
                    )
                except Exception:
                    pass
            elif ev_type == "done" and not ev.get("cancelled"):
                st_done = str(ev.get("status") or "").strip().lower()
                if st_done in ("completed", "failed"):
                    summary = str(ev.get("final_output") or ev.get("error") or "").strip()
                    try:
                        notifier.notify_task_finished(tid, st_done, summary=summary)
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

    def has_terminal_event(self, task_id: str) -> bool:
        """Return True if a terminal ``done`` event has already been emitted for the task's latest run."""
        tid = str(task_id or "").strip()
        with self._lock:
            return bool(self._terminal_emitted.get(tid, False))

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
            opts = dict(self._task_options.get(tid) or data.get("options") or {})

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
        data["autonomy_mode"] = str(opts.get("autonomy_mode") or self.broker.get_task_autonomy_mode(tid))
        data["usage"] = {
            "input_tokens": int(data.get("input_tokens") or 0),
            "cached_input_tokens": int(data.get("cached_input_tokens") or 0),
            "output_tokens": int(data.get("output_tokens") or 0),
            "estimated_cost_usd": float(data.get("estimated_cost_usd") or 0.0),
        }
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
            self._reserved_tasks.discard(tid)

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
                self._release_warm_browser_manager(tid)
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
                if stop_reason != "task_paused" and str((final_task or {}).get("status") or "").lower() != "paused":
                    self.broker.clear_task_state(tid)
                try:
                    self.store.close()
                except Exception:
                    pass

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
        enable_vision: bool = False,
        autonomy_mode: Optional[str] = None,
        api_tier: Optional[str] = None,
        service_tier: Optional[str] = None,
        deep: bool = False,
        browser_profile_mode: Optional[str] = None,
        model: Optional[str] = None,
        no_local_fallback: bool = False,
        task_id: Optional[str] = None,
        chat_session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a SQLite task ledger row and launch execution in a background thread."""
        clean_goal = str(goal or "").strip()
        if not clean_goal:
            raise ValueError("Task goal must not be empty.")

        eff_autonomy = (
            normalize_autonomy_mode(autonomy_mode, strict_validation=True)
            if autonomy_mode is not None and str(autonomy_mode).strip()
            else self.broker.get_default_autonomy_mode()
        )
        eff_api_tier = resolve_api_tier(api_tier)
        eff_service_tier = (
            normalize_service_tier(service_tier, strict_validation=True)
            if service_tier is not None and str(service_tier).strip()
            else ("priority" if eff_api_tier == "paid_priority" else None)
        )
        eff_browser_profile = resolve_browser_profile_mode(browser_profile_mode)
        options = {
            "enable_browser": bool(enable_browser),
            "enable_uia": bool(enable_uia),
            "enable_vision": bool(enable_vision),
            "autonomy_mode": eff_autonomy,
            "api_tier": eff_api_tier,
            "service_tier": eff_service_tier,
            "deep": bool(deep),
            "browser_profile_mode": eff_browser_profile,
            "model": (str(model).strip() if model else None),
            "no_local_fallback": bool(no_local_fallback),
            "chat_session_id": (str(chat_session_id).strip() if chat_session_id else None),
        }
        p_chain, _e_chain = self._chain_pair(options["model"], api_tier=eff_api_tier, deep=bool(deep))
        explicit_tid = str(task_id).strip() if task_id else None
        if explicit_tid:
            with self._lock:
                existing_run = self._runs.get(explicit_tid)
                is_active = (
                    (existing_run is not None and existing_run.thread is not None and existing_run.thread.is_alive())
                    or explicit_tid in self._reserved_tasks
                )
                if is_active:
                    existing_row = None
                else:
                    self._reserved_tasks.add(explicit_tid)
            if is_active:
                existing_row = self.store.get_task(explicit_tid, include_steps=True)
                enriched = self.enrich_task(existing_row) if existing_row else {"task_id": explicit_tid, "status": "running", "display_status": "running"}
                return {
                    "ok": True,
                    "task_id": explicit_tid,
                    "status": enriched.get("status", "running"),
                    "display_status": enriched.get("display_status", "running"),
                    "already_running": True,
                    "task": enriched,
                }

        tid: Optional[str] = explicit_tid
        try:
            created = self.store.create_task(
                clean_goal,
                active_model=p_chain[0],
                task_id=explicit_tid,
                status="pending",
                options=options,
            )
            tid = created["task_id"]
            with self._lock:
                self._reserved_tasks.add(tid)
                self._task_options[tid] = options
            self.broker.set_task_autonomy_mode(tid, eff_autonomy)
            runner = self._build_runner(tid, options, reuse_default=False)
            self._spawn_worker(tid, runner, options)
        except BaseException:
            if tid:
                with self._lock:
                    self._reserved_tasks.discard(tid)
                self._release_warm_browser_manager(tid)
            raise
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
        enable_vision: Optional[bool] = None,
        autonomy_mode: Optional[str] = None,
        api_tier: Optional[str] = None,
        service_tier: Optional[str] = None,
        deep: Optional[bool] = None,
        browser_profile_mode: Optional[str] = None,
        model: Optional[str] = None,
        no_local_fallback: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Resume a paused/failed/pending task in a background worker thread."""
        tid = str(task_id or "").strip()
        existing = self.store.get_task(tid, include_steps=True)
        if existing is None:
            raise KeyError(f"Task not found: {tid}")

        # Atomically check & reserve task_id under self._lock so concurrent calls never spawn two workers.
        with self._lock:
            run = self._runs.get(tid)
            already_active = (
                (run is not None and run.thread is not None and run.thread.is_alive())
                or tid in self._reserved_tasks
            )
            if not already_active:
                self._reserved_tasks.add(tid)
                saved_opts = dict(self._task_options.get(tid) or existing.get("options") or {})

        if already_active:
            enriched = self.enrich_task(existing)
            return {
                "ok": True,
                "task_id": tid,
                "status": enriched["status"],
                "display_status": enriched["display_status"],
                "already_running": True,
                "task": enriched,
            }

        try:
            eff_autonomy = (
                normalize_autonomy_mode(autonomy_mode, strict_validation=True)
                if autonomy_mode is not None and str(autonomy_mode).strip()
                else str(saved_opts.get("autonomy_mode") or self.broker.get_default_autonomy_mode())
            )
            eff_api_tier = resolve_api_tier(api_tier if api_tier is not None else saved_opts.get("api_tier"))
            if service_tier is not None and str(service_tier).strip():
                eff_service_tier = normalize_service_tier(service_tier, strict_validation=True)
            elif saved_opts.get("service_tier"):
                eff_service_tier = saved_opts.get("service_tier")
            else:
                eff_service_tier = "priority" if eff_api_tier == "paid_priority" else None
            eff_browser_profile = resolve_browser_profile_mode(
                browser_profile_mode if browser_profile_mode is not None else saved_opts.get("browser_profile_mode")
            )
            options = {
                "enable_browser": saved_opts.get("enable_browser", False) if enable_browser is None else bool(enable_browser),
                "enable_uia": saved_opts.get("enable_uia", False) if enable_uia is None else bool(enable_uia),
                "enable_vision": saved_opts.get("enable_vision", False) if enable_vision is None else bool(enable_vision),
                "autonomy_mode": eff_autonomy,
                "api_tier": eff_api_tier,
                "service_tier": eff_service_tier,
                "deep": saved_opts.get("deep", False) if deep is None else bool(deep),
                "browser_profile_mode": eff_browser_profile,
                "model": saved_opts.get("model") if model is None else (str(model).strip() or None),
                "no_local_fallback": (
                    saved_opts.get("no_local_fallback", False)
                    if no_local_fallback is None
                    else bool(no_local_fallback)
                ),
                "chat_session_id": saved_opts.get("chat_session_id"),
            }
            with self._lock:
                self._task_options[tid] = options
                self._cancelled_tasks.discard(tid)
            self.broker.set_task_autonomy_mode(tid, eff_autonomy)

            updated = self.store.update_task(tid, status="running", error_summary="", options=options)
            runner = self._build_runner(tid, options, reuse_default=(self._default_runner is not None))
            self._spawn_worker(tid, runner, options)
        except BaseException:
            with self._lock:
                self._reserved_tasks.discard(tid)
            self._release_warm_browser_manager(tid)
            raise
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

    def has_pending_approval(self) -> bool:
        """Return True if any autonomous task currently waits for approval."""
        return self.broker.has_pending_approval()

    def get_active_pending_approval(self) -> Optional[Dict[str, Any]]:
        """Return the earliest pending task approval dict across all tasks, or None."""
        return self.broker.get_first_pending_approval()

    def resolve_approval(
        self,
        task_id: str,
        approval_id: str,
        decision: str,
        *,
        confirm_high_risk: bool = False,
        allow_similar_for_task: bool = False,
        source: str = "hud",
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
            allow_similar_for_task=allow_similar_for_task,
            source=source,
        )

    def handle_voice_approval(self, text: str) -> Optional[Dict[str, Any]]:
        """Process a spoken approval/rejection utterance against a pending task approval.

        HARD SECURITY RULE:
          - ``CONFIRM`` approvals can be approved via spoken confirmation phrases
            (``"approve"``, ``"yes approve"``, ``"confirm"``, ``"go ahead"``).
          - Any pending approval (``CONFIRM`` or ``HIGH_RISK``) can be denied
            immediately via spoken rejection phrases (``"deny"``, ``"reject"``,
            ``"cancel"``, ``"stop"``).
          - ``HIGH_RISK`` approvals MUST NEVER be approved by voice: confirmation
            phrases keep the approval pending and emit ``approval_voice_blocked``.
        """
        pending = self.get_active_pending_approval()
        if pending is None:
            return None

        decision = parse_voice_decision(text)
        if decision is None:
            return None

        tid = str(pending.get("task_id") or "").strip()
        aid = str(pending.get("approval_id") or "").strip()
        tool = str(pending.get("tool") or "action").strip()
        tier = str(pending.get("tier") or HIGH_RISK).strip().upper()

        if decision == "deny":
            resolved = self.resolve_approval(
                tid,
                aid,
                "deny",
                confirm_high_risk=False,
                source="voice",
            )
            if resolved is None:
                return None
            return {
                "handled": True,
                "action": "denied",
                "task_id": tid,
                "approval_id": aid,
                "tier": tier,
                "tool": tool,
                "message": f"Denied '{tool}' via voice.",
                "approval": resolved,
            }

        if tier == HIGH_RISK:
            warning_msg = (
                f"HIGH_RISK action '{tool}' cannot be approved by voice. "
                "Manual HUD approval is required."
            )
            self.record_event(
                tid,
                {
                    "type": "approval_voice_blocked",
                    "task_id": tid,
                    "approval_id": aid,
                    "tool": tool,
                    "tier": HIGH_RISK,
                    "message": warning_msg,
                    "reason": "manual_hud_approval_required",
                },
            )
            return {
                "handled": True,
                "action": "blocked_high_risk",
                "task_id": tid,
                "approval_id": aid,
                "tier": HIGH_RISK,
                "tool": tool,
                "message": warning_msg,
                "approval": pending,
            }

        resolved = self.resolve_approval(
            tid,
            aid,
            "approve",
            confirm_high_risk=False,
            source="voice",
        )
        if resolved is None:
            return None
        return {
            "handled": True,
            "action": "approved",
            "task_id": tid,
            "approval_id": aid,
            "tier": tier,
            "tool": tool,
            "message": f"Approved '{tool}' via voice.",
            "approval": resolved,
        }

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

        self.close_warm_browser(force=True)


_MANAGER_LOCK = threading.Lock()
_DEFAULT_MANAGER: Optional[TaskManager] = None


def peek_task_manager() -> Optional[TaskManager]:
    """Return the active TaskManager singleton if initialized, without creating one."""
    with _MANAGER_LOCK:
        return _DEFAULT_MANAGER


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
    "peek_task_manager",
    "reset_task_manager",
    "set_task_manager",
]
