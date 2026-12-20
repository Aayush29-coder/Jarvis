"""Core Plan -> Act -> Verify -> Re-plan autonomous task engine.

Features:
  - Durable SQLite checkpointing via ``CheckpointStore`` after every planned
    step, tool execution, and verification check.
  - Role-based cloud failover chains (preserving ``--model`` override first):
    - ``PLANNER_CHAIN`` (``plan`` / ``replan``):
      ``["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]``
    - ``EXECUTOR_CHAIN`` (routine ``act`` / ``verify``):
      ``["gemini-3.6-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-4-hydrogen", "gemini-3.1-flash-lite"]``
    followed by Jarvis's local Ollama Qwen provider when reachable with the model installed.
  - Full-chain rotation on resume (``[active_model, *all_other_chain_models]``),
    per-process daily-quota ``429`` cooldown skipping, and 1 short ``2.5s`` retry
    on transient ``503`` errors only.
  - Clean cross-model failover: clears ``previous_interaction_id`` and seeds the
    new model with the compact SQLite checkpoint summary.
  - Seamless ``400`` expired ``previous_interaction_id`` recovery via SQLite replay.
  - Bounded re-planning (``max_replans``, default 2) when a step fails
    verification twice (``max_step_attempts``, default 2).
  - Sync & async API plus CLI harness:
    ``python -m jarvis.engine.task_runner --goal "..."``.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import hashlib
import inspect
import json
import logging
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Type, TypeVar

import httpx
from pydantic import BaseModel, Field, model_validator
import requests

from jarvis.core.model_router import is_coding_prompt
from jarvis.engine.checkpoint_store import CheckpointStore, get_checkpoint_store, strip_base64_blobs
from jarvis.engine.interactions_client import (
    API_TIERS,
    DEFAULT_API_TIER,
    DEFAULT_FAILOVER_CHAIN,
    DEFAULT_MAX_CHAIN_CHARS,
    EXECUTOR_CHAIN,
    ExpiredInteractionError,
    InteractionResult,
    InteractionsClient,
    PLANNER_CHAIN,
    SERVICE_TIERS,
    ToolCallEvent,
    build_tool_declarations,
    extract_http_status,
    get_chains_for_tier,
    is_auth_error,
    is_daily_quota_error,
    is_failover_error,
    is_model_access_error,
    is_transient_503_error,
    load_gemini_api_key,
    normalize_api_tier,
    normalize_service_tier,
    resolve_api_tier,
    resolve_max_chain_chars,
    select_thinking_level,
    timeout_for_phase_and_model,
)
from jarvis.engine.tools_adapter import (
    ALL_MUTATION_TOOLS,
    BUILTIN_GATED_WRITE_TOOLS,
    BUILTIN_SAFE_READ_TOOLS,
    CliPermissionBroker,
    build_default_tool_map,
)
from jarvis.security.permission_broker import (
    AUTO_ALLOW,
    AUTONOMY_MODES,
    PermissionBroker,
    classify_tool,
    find_sensitive_action_match,
    normalize_autonomy_mode,
)
from jarvis.security.secrets_manager import redact_secrets

logger = logging.getLogger(__name__)

TModel = TypeVar("TModel", bound=BaseModel)

DEFAULT_MAX_REPLANS = 2
DEFAULT_MAX_STEP_ATTEMPTS = 2
DEFAULT_MAX_TOOL_ROUNDS = 12
DEFAULT_MAX_TOTAL_STEPS = 40
TRANSIENT_503_RETRY_DELAY_S = 2.5
TRANSIENT_COOLDOWN_S = 300.0
MODEL_UNAVAILABLE_COOLDOWN_S = 1800.0
OLLAMA_HEALTH_CHECK_TIMEOUT_S = 2.0
OLLAMA_COLD_LOAD_TIMEOUT_S = 120.0

_PHASE2_SAFE_READ_AUTO_VERIFY_TOOLS = frozenset({
    "uia_list_windows",
    "uia_inspect_window",
    "browser_navigate",
    "browser_snapshot",
})
_PHASE4_SAFE_READ_AUTO_VERIFY_TOOLS = frozenset({
    "screen_capture",
    "screen_analyze",
})
_DIRECT_EXEC_AUTO_ALLOW_TOOLS = frozenset({
    "list_directory",
    "read_file",
    "search_files",
    "uia_list_windows",
    "uia_inspect_window",
    "browser_navigate",
    "browser_snapshot",
})

_TIMEOUT_KEYWORDS = (
    "timed out",
    "timeout",
    "deadline_exceeded",
    "deadline exceeded",
)

_COOLDOWN_LOCK = threading.Lock()
_PROCESS_DAILY_COOLDOWN_MODELS: Dict[Tuple[str, str], float] = {}
_PROCESS_MODEL_UNAVAILABLE_UNTIL: Dict[Tuple[str, str], float] = {}
_PROCESS_TRANSIENT_COOLDOWN_UNTIL: Dict[str, float] = {}
_LAST_PROCESS_API_KEY_HASH: Optional[str] = None


def _hash_api_key(raw_key: Optional[str]) -> str:
    clean = str(raw_key or "").strip()
    if not clean:
        return "default"
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:16]


def _sync_api_key_hash_locked(key_hash: str) -> None:
    """Clear per-key model cooldowns automatically if the active API key changed."""
    global _LAST_PROCESS_API_KEY_HASH
    if _LAST_PROCESS_API_KEY_HASH is not None and _LAST_PROCESS_API_KEY_HASH != key_hash:
        _PROCESS_DAILY_COOLDOWN_MODELS.clear()
        _PROCESS_MODEL_UNAVAILABLE_UNTIL.clear()
    _LAST_PROCESS_API_KEY_HASH = key_hash


def clear_model_cooldowns() -> None:
    """Clear daily-quota 429, model-unavailable TTL, and transient timeout/503 cooldowns."""
    global _LAST_PROCESS_API_KEY_HASH
    with _COOLDOWN_LOCK:
        _PROCESS_DAILY_COOLDOWN_MODELS.clear()
        _PROCESS_MODEL_UNAVAILABLE_UNTIL.clear()
        _PROCESS_TRANSIENT_COOLDOWN_UNTIL.clear()
        _LAST_PROCESS_API_KEY_HASH = None


def _mark_process_daily_cooldown(model_name: str, api_key_hash: str = "default") -> None:
    with _COOLDOWN_LOCK:
        _sync_api_key_hash_locked(api_key_hash)
        _PROCESS_DAILY_COOLDOWN_MODELS[(api_key_hash, str(model_name))] = time.monotonic()


def _is_process_daily_cooldown(model_name: str, api_key_hash: str = "default") -> bool:
    with _COOLDOWN_LOCK:
        _sync_api_key_hash_locked(api_key_hash)
        return (api_key_hash, str(model_name)) in _PROCESS_DAILY_COOLDOWN_MODELS


def _mark_process_model_unavailable(
    model_name: str,
    api_key_hash: str = "default",
    duration_s: float = MODEL_UNAVAILABLE_COOLDOWN_S,
) -> None:
    until = time.monotonic() + max(0.0, float(duration_s))
    with _COOLDOWN_LOCK:
        _sync_api_key_hash_locked(api_key_hash)
        _PROCESS_MODEL_UNAVAILABLE_UNTIL[(api_key_hash, str(model_name))] = until


def _process_model_unavailable_expiry(model_name: str, api_key_hash: str = "default") -> float:
    now = time.monotonic()
    with _COOLDOWN_LOCK:
        _sync_api_key_hash_locked(api_key_hash)
        key = (api_key_hash, str(model_name))
        until = _PROCESS_MODEL_UNAVAILABLE_UNTIL.get(key, 0.0)
        if until <= now:
            _PROCESS_MODEL_UNAVAILABLE_UNTIL.pop(key, None)
            return 0.0
        return until


def _mark_process_transient_cooldown(model_name: str, duration_s: float = TRANSIENT_COOLDOWN_S) -> None:
    until = time.monotonic() + max(0.0, float(duration_s))
    with _COOLDOWN_LOCK:
        _PROCESS_TRANSIENT_COOLDOWN_UNTIL[str(model_name)] = until


def _process_transient_cooldown_expiry(model_name: str) -> float:
    now = time.monotonic()
    with _COOLDOWN_LOCK:
        key = str(model_name)
        until = _PROCESS_TRANSIENT_COOLDOWN_UNTIL.get(key, 0.0)
        if until <= now:
            _PROCESS_TRANSIENT_COOLDOWN_UNTIL.pop(key, None)
            return 0.0
        return until


def _is_timeout_error(exc: BaseException) -> bool:
    """Return True for client/server timeout errors eligible for transient cooldown."""
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return True
    status = extract_http_status(exc)
    if status in (408, 504):
        return True
    msg = str(exc or "").lower()
    return any(tok in msg for tok in _TIMEOUT_KEYWORDS)


_RUNTIME_RULES = (
    "OS: Windows (PowerShell). Prefer list_directory, read_file, search_files, and "
    "write_file over run_shell_command. Avoid Unix-only commands like head, tail, "
    "grep, sed, or cat. "
    "Step scoping: Execute ONLY the current step_index. Do not perform future steps "
    "early (for example, do not write output files during an inspection step). "
    "If a user denies a tool (status=denied), respect the denial and pivot to a safer "
    "read-only alternative if available."
)

_PLANNER_SYSTEM_PROMPT = (
    "You are Jarvis's autonomous task planner. Decompose the goal into concrete, "
    "minimal, ordered executable steps. Every step MUST include a clear, testable "
    "expected_postcondition describing how to verify success. Use ONLY tools listed "
    "in Available tools. If accomplishing the goal requires a tool that is NOT in "
    "Available tools (or no tools are available for a required local/external action), "
    "do NOT invent tool names — populate missing_tools with the missing capability "
    "names and explain why in rationale. "
    "Speed & batching: Group tightly coupled UI or browser actions (such as sequential "
    "control interactions or navigating and selecting a target item) into ONE logical step "
    "executed in a single multi-tool ACT turn with ONE thorough VERIFY check on the "
    "outcome. When searching or opening a specific resource on a website, prefer direct "
    "parameterized query or canonical target URLs when the URL pattern is known instead of "
    "opening a homepage and typing into a search box first. "
    f"{_RUNTIME_RULES} "
    "Return strictly valid JSON matching the requested schema."
)

_ACTOR_SYSTEM_PROMPT = (
    "You are Jarvis's autonomous task executor. Complete ONLY the current step "
    "using ONLY the listed available tools when appropriate. Respect user approval "
    "and safety checks; if a tool is denied or missing, report that clearly instead "
    "of retrying it. "
    f"{_RUNTIME_RULES} "
    "When finished, summarize the concrete outcome observed."
)

_VERIFIER_SYSTEM_PROMPT = (
    "You are Jarvis's strict step verifier. Compare the actual observed outcome "
    "against expected_postcondition. Set verified=true ONLY if the evidence "
    "clearly satisfies the postcondition; otherwise set verified=false and explain "
    "the exact gap or error. Return strictly valid JSON matching the requested schema."
)

_FINAL_VERIFIER_SYSTEM_PROMPT = (
    "You are Jarvis's strict step verifier performing FINAL goal verification. "
    "Because this is the FINAL step of the plan, you MUST verify BOTH this step's "
    "expected_postcondition AND whether the ENTIRE overall GOAL was actually satisfied "
    "by the combined evidence across all completed steps. "
    "If the final step passed its own narrow tool call (for example, navigating to a website homepage) "
    "but leaves ANY part of the overall GOAL undone (for example, never searched, clicked, opened "
    "the requested item, or produced the requested output because a plan was incomplete or a stub), "
    "you MUST set verified=false and goal_satisfied=false and explain specifically which parts of "
    "the GOAL remain undone so a replan can run. Set verified=true and goal_satisfied=true "
    "ONLY when the entire overall GOAL is complete. Return strictly valid JSON matching the requested schema."
)

_TERMINAL_EVENT_TYPES = frozenset({"task_completed", "task_paused", "task_cancelled"})


class PlanStep(BaseModel):
    """Single planned step produced by the planner/re-planner."""

    description: str = Field(..., min_length=1)
    phase: str = Field(default="act")
    tool_name: str = Field(default="")
    tool_args: Dict[str, Any] = Field(default_factory=dict)
    expected_postcondition: str = Field(..., min_length=1)


class PlanOutput(BaseModel):
    """Structured output returned by planning and re-planning turns."""

    steps: List[PlanStep] = Field(default_factory=list)
    rationale: str = Field(default="")
    missing_tools: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_steps_or_missing_tools(self) -> "PlanOutput":
        if not self.steps and not self.missing_tools:
            raise ValueError("PlanOutput must contain at least one step or declare missing_tools.")
        return self


class MissingToolError(RuntimeError):
    """Raised to abort immediately when a goal/step requires an unregistered tool."""


class VerificationOutput(BaseModel):
    """Structured output returned by step verification turns."""

    verified: bool
    reason: str
    observed_outcome: str = Field(default="")
    goal_satisfied: Optional[bool] = Field(default=None)


def _strip_json_fences(raw: str) -> str:
    s = str(raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _parse_json_model(raw_text: str, schema_cls: Type[TModel]) -> TModel:
    cleaned = _strip_json_fences(raw_text)
    try:
        return schema_cls.model_validate_json(cleaned)
    except Exception:
        return schema_cls.model_validate(json.loads(cleaned))


def _format_tool_events(events: Sequence[ToolCallEvent]) -> str:
    if not events:
        return ""
    parts: List[str] = []
    for ev in events:
        is_err = bool(ev.is_error or (isinstance(ev.result, Mapping) and ev.result.get("ok") is False))
        status = "DENIED" if ev.denied else ("ERROR" if is_err else "OK")
        try:
            res_str = ev.result if isinstance(ev.result, str) else json.dumps(ev.result, ensure_ascii=False, default=str)
        except Exception:
            res_str = str(ev.result)
        parts.append(f"[{ev.name} -> {status}] {redact_secrets(strip_base64_blobs(res_str))}")
    return "\n".join(parts)


def _format_act_outcome(result: InteractionResult) -> str:
    chunks: List[str] = []
    tools_text = _format_tool_events(result.tool_events)
    if tools_text:
        chunks.append(tools_text)
    if result.text:
        chunks.append(redact_secrets(result.text))
    return "\n".join(chunks).strip()


_TOOL_LOG_LINE_RE = re.compile(r"^\s*\[([^\]]+?)\s*->\s*(OK|ERROR|DENIED)\]\s*(.*)$")
_VERIFY_FAIL_LINE_RE = re.compile(r"^\s*\[VERIFY FAILED\]\s*.*$")
_GENERIC_VERIFY_REASONS = frozenset({
    "ok",
    "done",
    "passed",
    "verified",
    "auto-verified from ok=true tool output",
})
_MAX_FINAL_OUTPUT_CHARS = 4000


def _strip_tool_result_prefixes(raw: str) -> str:
    """Remove raw ``[tool -> OK|ERROR|DENIED] {...}`` log lines and return clean prose."""
    clean_lines: List[str] = []
    for line in str(raw or "").splitlines():
        if _TOOL_LOG_LINE_RE.match(line):
            continue
        if _VERIFY_FAIL_LINE_RE.match(line):
            continue
        clean_lines.append(line)
    return redact_secrets("\n".join(clean_lines).strip())


def _parse_tool_log_entries(raw: str) -> List[Tuple[str, str, Optional[Dict[str, Any]]]]:
    """Parse ``[tool -> STATUS] {json}`` lines for concise tool-only fallback summaries."""
    entries: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
    for line in str(raw or "").splitlines():
        m = _TOOL_LOG_LINE_RE.match(line)
        if not m:
            continue
        tname, tstatus, tail = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
        payload: Optional[Dict[str, Any]] = None
        if tail.startswith("{") and tail.endswith("}"):
            try:
                loaded = json.loads(tail)
                if isinstance(loaded, dict):
                    payload = loaded
            except Exception:
                payload = None
        entries.append((tname, tstatus, payload))
    return entries


def _summarize_tool_entry(tname: str, tstatus: str, payload: Optional[Dict[str, Any]]) -> str:
    """Build a short human-readable summary for a single tool execution."""
    if tstatus == "DENIED":
        reason = str((payload or {}).get("reason") or "denied")
        return f"{tname} was denied ({reason})"
    if tstatus == "ERROR":
        err = str((payload or {}).get("error") or (payload or {}).get("stderr") or "error").strip()
        return f"{tname} failed ({err[:160]})"
    if not isinstance(payload, dict):
        return f"ran {tname}"
    if tname == "write_file" and payload.get("path"):
        written = payload.get("bytes_written")
        if isinstance(written, int):
            return f"wrote {written} bytes to {payload['path']}"
        return f"wrote file {payload['path']}"
    if tname == "read_file" and payload.get("path"):
        return f"read {payload['path']}"
    if tname == "list_directory" and payload.get("path"):
        cnt = payload.get("count")
        if isinstance(cnt, int):
            return f"listed {cnt} item(s) in {payload['path']}"
        return f"listed {payload['path']}"
    if tname == "search_files":
        cnt = payload.get("count")
        root = payload.get("root") or ""
        if isinstance(cnt, int):
            return f"found {cnt} matching file(s)" + (f" in {root}" if root else "")
    if tname == "run_shell_command":
        rc = payload.get("returncode")
        out = " ".join(str(payload.get("stdout") or "").split())
        if out:
            snippet = (out[:200] + "...") if len(out) > 200 else out
            return f"command exited {rc}: {snippet}"
        return f"command exited {rc}"
    if tname == "browser_navigate" and payload.get("url"):
        return f"navigated to {payload['url']}"
    if tname == "browser_click" and payload.get("element"):
        return f"clicked {payload['element']}"
    if tname == "uia_list_windows" and isinstance(payload.get("count"), int):
        return f"listed {payload['count']} window(s)"
    if tname == "screen_capture" and payload.get("path"):
        return f"captured {payload.get('width', '?')}x{payload.get('height', '?')} screen to {payload['path']}"
    if tname == "screen_analyze" and payload.get("description"):
        desc = " ".join(str(payload["description"]).split())
        snippet = (desc[:180] + "...") if len(desc) > 180 else desc
        if payload.get("x") is not None and payload.get("y") is not None:
            return f"analyzed screen (point {payload['x']}, {payload['y']}): {snippet}"
        return f"analyzed screen: {snippet}"
    if tname == "screen_click_point" and payload.get("x") is not None and payload.get("y") is not None:
        return f"clicked screen point ({payload['x']}, {payload['y']})"
    return f"ran {tname}"


def _synthesize_tool_fallback(step: Mapping[str, Any], raw_result: str, verify_hint: str = "") -> str:
    """Synthesize a concise outcome string when the final step has no model prose."""
    entries = _parse_tool_log_entries(raw_result)
    written_paths: List[str] = []
    summaries: List[str] = []
    for tname, tstatus, payload in entries:
        summaries.append(_summarize_tool_entry(tname, tstatus, payload))
        if tname == "write_file" and tstatus == "OK" and isinstance(payload, dict) and payload.get("path"):
            written_paths.append(str(payload["path"]))

    if summaries:
        outcome = "Completed: " + "; ".join(summaries[:4])
        if not outcome.endswith("."):
            outcome += "."
        if verify_hint and verify_hint.lower() not in _GENERIC_VERIFY_REASONS and verify_hint not in outcome:
            outcome += f" {verify_hint}"
        return redact_secrets(outcome)

    if verify_hint and verify_hint.lower() not in _GENERIC_VERIFY_REASONS:
        return redact_secrets(verify_hint)

    desc = str(step.get("description") or "").strip()
    if written_paths:
        return redact_secrets(f"Completed: wrote {', '.join(written_paths)}.")
    if desc:
        return redact_secrets(f"Completed: {desc}.")
    return "Task completed."


def extract_final_output(
    steps: Sequence[Mapping[str, Any]],
    *,
    last_model_text: str = "",
    last_verify_observed: str = "",
    last_verify_reason: str = "",
) -> str:
    """Extract a clean, human-readable ``final_output`` for a completed task.

    Prefers non-tool prose from the final verified step (or final model text),
    stripping raw ``[tool -> OK] {...}`` log lines. If the final step was a
    file write or tool-only step, synthesizes a concise fallback naming the
    outcome and any written file path. Always redacts secrets.
    """
    verified_steps = [
        s for s in steps
        if str(s.get("status") or "").strip().lower() in ("verified", "skipped")
    ]
    ordered = verified_steps if verified_steps else list(steps)

    # 1) Check the last completed step's own prose (after stripping raw tool lines)
    if ordered:
        last_step = ordered[-1]
        last_raw = str(last_step.get("actual_result") or "")
        last_clean = _strip_tool_result_prefixes(last_raw)
        if last_clean:
            return redact_secrets(last_clean)[:_MAX_FINAL_OUTPUT_CHARS]

        # 2) Check explicit final model text / verifier observed outcome
        clean_model = _strip_tool_result_prefixes(last_model_text)
        if clean_model:
            return redact_secrets(clean_model)[:_MAX_FINAL_OUTPUT_CHARS]

        clean_observed = _strip_tool_result_prefixes(last_verify_observed)
        if clean_observed and clean_observed.lower() not in _GENERIC_VERIFY_REASONS:
            return redact_secrets(clean_observed)[:_MAX_FINAL_OUTPUT_CHARS]

        # 3) If the last step was a write_file or tool-only step, synthesize a concise fallback
        last_entries = _parse_tool_log_entries(last_raw)
        clean_reason = str(last_verify_reason or "").strip()
        if last_entries:
            has_write = any(t == "write_file" and st == "OK" for t, st, _ in last_entries)
            if has_write:
                return _synthesize_tool_fallback(last_step, last_raw, clean_reason)[:_MAX_FINAL_OUTPUT_CHARS]
            # For non-write tool-only steps, prefer an earlier step's prose if present, else synthesize
            for prev in reversed(ordered[:-1]):
                prev_clean = _strip_tool_result_prefixes(str(prev.get("actual_result") or ""))
                if prev_clean:
                    tool_note = _synthesize_tool_fallback(last_step, last_raw, "")
                    return redact_secrets(f"{prev_clean}\n\n{tool_note}")[:_MAX_FINAL_OUTPUT_CHARS]
            return _synthesize_tool_fallback(last_step, last_raw, clean_reason)[:_MAX_FINAL_OUTPUT_CHARS]

    # 4) Fallback to last non-empty clean prose across earlier verified steps
    for prev in reversed(ordered):
        prev_clean = _strip_tool_result_prefixes(str(prev.get("actual_result") or ""))
        if prev_clean:
            return redact_secrets(prev_clean)[:_MAX_FINAL_OUTPUT_CHARS]

    clean_model = _strip_tool_result_prefixes(last_model_text)
    if clean_model:
        return redact_secrets(clean_model)[:_MAX_FINAL_OUTPUT_CHARS]

    clean_observed = _strip_tool_result_prefixes(last_verify_observed)
    if clean_observed and clean_observed.lower() not in _GENERIC_VERIFY_REASONS:
        return redact_secrets(clean_observed)[:_MAX_FINAL_OUTPUT_CHARS]

    clean_reason = str(last_verify_reason or "").strip()
    if clean_reason and clean_reason.lower() not in _GENERIC_VERIFY_REASONS:
        return redact_secrets(clean_reason)[:_MAX_FINAL_OUTPUT_CHARS]

    if ordered:
        return redact_secrets(
            f"Completed {len(ordered)} step(s): {str(ordered[-1].get('description') or '').strip() or 'done'}."
        )[:_MAX_FINAL_OUTPUT_CHARS]
    return "Task completed."


def _is_ok_tool_result(result: Any) -> bool:
    return isinstance(result, Mapping) and result.get("ok") is True and not result.get("error")


_NAV_HTTP_ERROR_RE = re.compile(
    r"(?i)(?:"
    r"\bhttp/\d(?:\.\d)?\s+[45]\d{2}\b|"
    r"\bstatus(?:\s+code)?\s*[:=]\s*[45]\d{2}\b|"
    r"\b(?:400\s+bad\s+request|401\s+unauthorized|403\s+forbidden|404\s+not\s+found|"
    r"429\s+too\s+many\s+requests|500\s+internal\s+server\s+error|"
    r"502\s+bad\s+gateway|503\s+service\s+unavailable|504\s+gateway\s+timeout)\b|"
    r"\b(?:err_name_not_resolved|err_connection_refused|err_connection_timed_out|"
    r"err_http_response_code_failure|err_ssl_protocol_error|err_too_many_redirects)\b|"
    r"this\s+site\s+can['’]t\s+be\s+reached|"
    r"chrome-error://"
    r")"
)


def _is_browser_error_page(res: Mapping[str, Any]) -> bool:
    """Return True when a ``browser_navigate`` result indicates HTTP 4xx/5xx or a browser error page."""
    for key in ("status_code", "http_status", "status"):
        val = res.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 400:
            return True
    combined = "\n".join(
        str(res.get(k) or "") for k in ("output", "snapshot", "title", "url")
    )
    if not combined.strip():
        return False
    return bool(_NAV_HTTP_ERROR_RE.search(combined))


def _has_nonempty_payload(ev: ToolCallEvent) -> bool:
    """Return True only when a tool returned actual non-empty data (not just ok=True)."""
    res = ev.result
    if isinstance(res, str):
        return bool(res.strip())
    if not _is_ok_tool_result(res):
        return False

    if ev.name == "read_file":
        return bool(str(res.get("content") or "").strip())
    if ev.name == "list_directory":
        entries = res.get("entries")
        count = int(res.get("count", len(entries) if isinstance(entries, list) else 0) or 0)
        return isinstance(entries, list) and len(entries) > 0 and count > 0
    if ev.name == "search_files":
        matches = res.get("matches")
        count = int(res.get("count", len(matches) if isinstance(matches, list) else 0) or 0)
        return isinstance(matches, list) and len(matches) > 0 and count > 0
    if ev.name == "browser_snapshot":
        return bool(str(res.get("snapshot") or res.get("output") or "").strip())
    if ev.name == "browser_navigate":
        if _is_browser_error_page(res):
            return False
        return bool(str(res.get("output") or res.get("snapshot") or "").strip())
    if ev.name == "uia_list_windows":
        windows = res.get("windows")
        count = int(res.get("count", len(windows) if isinstance(windows, list) else 0) or 0)
        return isinstance(windows, list) and len(windows) > 0 and count > 0
    if ev.name == "uia_inspect_window":
        tree = res.get("tree")
        node_count = int(res.get("node_count", 0) or 0)
        return isinstance(tree, Mapping) and len(tree) > 0 and node_count > 0
    if ev.name == "screen_capture":
        return (
            bool(str(res.get("path") or "").strip())
            and int(res.get("width", 0) or 0) > 0
            and int(res.get("height", 0) or 0) > 0
        )
    if ev.name == "screen_analyze":
        return res.get("found") is True and bool(str(res.get("description") or res.get("analysis") or "").strip())

    # Generic non-mutation verification tool payload check
    for key in ("content", "entries", "matches", "output", "data", "items", "results"):
        val = res.get(key)
        if isinstance(val, str) and val.strip():
            return True
        if isinstance(val, (list, dict)) and len(val) > 0:
            return True
    if isinstance(res.get("count"), int) and res["count"] > 0:
        return True
    return any(k != "ok" and bool(v) for k, v in res.items())


def _can_direct_exec_step(
    step: Mapping[str, Any],
    tool_map: Mapping[str, Callable[..., Any]],
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Return ``(tool_name, args)`` when a concrete AUTO_ALLOW step can bypass the ACT LLM."""
    req_tool = str(step.get("tool_name") or "").strip()
    if req_tool not in _DIRECT_EXEC_AUTO_ALLOW_TOOLS:
        return None
    fn = tool_map.get(req_tool)
    if fn is None or not callable(fn):
        return None

    raw_args = step.get("tool_args")
    if isinstance(raw_args, Mapping):
        args = dict(raw_args)
    else:
        raw_json = str(step.get("tool_args_json") or "").strip()
        if not raw_json or raw_json == "{}":
            args = {}
        else:
            try:
                loaded = json.loads(raw_json)
                args = dict(loaded) if isinstance(loaded, Mapping) else {}
            except Exception:
                return None

    if classify_tool(req_tool, args) != AUTO_ALLOW:
        return None

    # Validate signature compatibility & required parameters cleanly before bypassing LLM.
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return None
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if not has_var_kw:
        for key in args:
            if key not in sig.parameters:
                return None
    for pname, param in sig.parameters.items():
        if pname in ("self", "cls"):
            continue
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if param.default is inspect.Parameter.empty:
            if pname not in args or args[pname] is None:
                return None
            if isinstance(args[pname], str) and not args[pname].strip():
                return None

    # Tool-specific concrete argument sanity checks.
    if req_tool == "read_file":
        if not str(args.get("path") or "").strip():
            return None
    elif req_tool == "browser_navigate":
        url = str(args.get("url") or "").strip().lower()
        if not url.startswith(("http://", "https://")):
            return None
    elif req_tool == "uia_inspect_window":
        if not str(args.get("title_re") or "").strip():
            return None

    return req_tool, args


def _should_skip_verify_llm(
    step: Mapping[str, Any],
    act_res: InteractionResult,
    *,
    is_final_step: bool = False,
) -> bool:
    """Allow skipping LLM VERIFY ONLY for clean non-final, non-sensitive read steps with real data.

    Always returns False (forcing real LLM verification at thinking_level='medium') for:
      - mutations (``write_file``, ``run_shell_command``, ``browser_click``,
        ``browser_type``, ``browser_press_key``, ``uia_click_control``,
        ``uia_type_text``, ``uia_send_keys``, ``screen_click_point``)
      - sensitive/escalated tool arguments
      - final outcome steps (when ``is_final_step=True``)
      - any denied or errored tool call
      - empty search/read/list results (e.g., ``matches=[]`` / ``count=0``)
      - multi-tool synthesis steps (``len(events) > 1``)
    """
    if is_final_step:
        return False
    events = act_res.tool_events
    if not events or any(ev.denied or ev.is_error for ev in events):
        return False
    # Never auto-verify filesystem, shell, browser, UIA, or vision mutations or sensitive calls
    if any(
        ev.name in ALL_MUTATION_TOOLS
        or ev.name in BUILTIN_GATED_WRITE_TOOLS
        or find_sensitive_action_match(ev.name, ev.arguments)
        for ev in events
    ):
        return False
    # Multi-tool synthesis steps always need a real LLM verification turn
    if len(events) != 1:
        return False

    ev = events[0]
    if not _is_ok_tool_result(ev.result):
        return False
    if ev.name == "screen_analyze" and ev.result.get("found") is not True:
        return False
    if ev.name == "browser_navigate" and _is_browser_error_page(ev.result):
        return False

    step_phase = str(step.get("phase") or "").strip().lower()
    if step_phase == "verification":
        return _has_nonempty_payload(ev)
    if (
        ev.name in BUILTIN_SAFE_READ_TOOLS
        or ev.name in _PHASE2_SAFE_READ_AUTO_VERIFY_TOOLS
        or ev.name in _PHASE4_SAFE_READ_AUTO_VERIFY_TOOLS
    ):
        return _has_nonempty_payload(ev)
    return False


def _uia_needs_vision_fallback(events: Sequence[ToolCallEvent]) -> Optional[str]:
    """Return a reason string when UIA inspection failed or returned an empty control tree."""
    for ev in events:
        if ev.name != "uia_inspect_window":
            continue
        res = ev.result
        if ev.denied:
            continue
        if ev.is_error or (isinstance(res, Mapping) and res.get("ok") is False):
            err_text = str(res.get("error") if isinstance(res, Mapping) else res or "")
            if "browser_snapshot" in err_text.lower():
                continue
            return f"uia_inspect_window failed ({err_text[:120] or 'error'})"
        if isinstance(res, Mapping) and res.get("ok") is True:
            node_count = int(res.get("node_count", 0) or 0)
            tree = res.get("tree")
            has_children = isinstance(tree, Mapping) and bool(tree.get("children"))
            if node_count == 0 or not isinstance(tree, Mapping) or len(tree) == 0:
                return "uia_inspect_window returned an empty control tree"
            if node_count <= 1 and not has_children:
                return "uia_inspect_window returned only a bare root node with no child controls"
    return None


def _host_label(host: str) -> str:
    return str(host or "http://127.0.0.1:11434").strip().rstrip("/").replace("http://", "").replace("https://", "")


def _check_ollama_ready(timeout: float = OLLAMA_HEALTH_CHECK_TIMEOUT_S) -> Tuple[bool, str]:
    """Run a 2s GET /api/tags check confirming Ollama is reachable and has the model."""
    from jarvis.core.local_llm import _load_ollama_settings

    cfg = _load_ollama_settings()
    target_host = str(cfg.get("host") or "http://127.0.0.1:11434").strip().rstrip("/")
    target_model = str(cfg.get("model") or "qwen3.5:4b").strip()
    label = _host_label(target_host)

    try:
        resp = requests.get(f"{target_host}/api/tags", timeout=float(timeout))
        if resp.status_code != 200:
            return False, f"Ollama unavailable at {label} (HTTP {resp.status_code})"
        payload = resp.json() if resp.content else {}
    except Exception:
        return False, f"Ollama unavailable at {label}"

    raw_models = payload.get("models", []) if isinstance(payload, dict) else []
    names = [
        str(m.get("name") or m.get("model") or "").strip()
        for m in raw_models
        if isinstance(m, Mapping)
    ]
    found = any(
        n == target_model or (":" not in target_model and n.startswith(f"{target_model}:"))
        for n in names
        if n
    )
    if not found:
        return False, f"Ollama unavailable at {label} (missing model '{target_model}')"
    return True, target_model


def _default_local_llm_available() -> bool:
    ok, _detail = _check_ollama_ready(timeout=OLLAMA_HEALTH_CHECK_TIMEOUT_S)
    return ok


class TaskRunner:
    """Orchestrates durable multi-step autonomous tasks with failover and verification."""

    def __init__(
        self,
        *,
        interactions_client: Optional[InteractionsClient] = None,
        store: Optional[CheckpointStore] = None,
        tool_map: Optional[Mapping[str, Callable[..., Any]]] = None,
        use_default_tools: bool = True,
        workspace_dir: Optional[Path] = None,
        allowed_write_roots: Optional[Sequence[Path]] = None,
        permission_broker: Optional[PermissionBroker] = None,
        autonomy_mode: Optional[str] = None,
        api_tier: Optional[str] = None,
        service_tier: Optional[str] = None,
        deep: bool = False,
        max_chain_chars: Optional[int] = None,
        enable_browser: bool = False,
        enable_uia: bool = False,
        enable_vision: bool = False,
        auto_enable_vision: Optional[bool] = None,
        browser_headless: bool = False,
        browser_profile_mode: Optional[str] = None,
        browser_manager: Optional[Any] = None,
        close_browser_on_exit: bool = True,
        vision_manager: Optional[Any] = None,
        model_chain: Optional[Sequence[str]] = None,
        planner_chain: Optional[Sequence[str]] = None,
        executor_chain: Optional[Sequence[str]] = None,
        max_replans: int = DEFAULT_MAX_REPLANS,
        max_step_attempts: int = DEFAULT_MAX_STEP_ATTEMPTS,
        max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
        max_total_steps: int = DEFAULT_MAX_TOTAL_STEPS,
        enable_local_fallback: bool = True,
        local_available_fn: Optional[Callable[[], bool]] = None,
        local_invoke_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        transient_503_retry_delay_s: float = TRANSIENT_503_RETRY_DELAY_S,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.store = store or get_checkpoint_store()
        self.interactions = interactions_client or InteractionsClient(
            permission_broker=permission_broker
        )
        self.permission_broker = permission_broker
        self.autonomy_mode: Optional[str] = (
            normalize_autonomy_mode(autonomy_mode, strict_validation=True)
            if autonomy_mode is not None
            else None
        )
        self.api_tier: str = resolve_api_tier(api_tier)
        self.deep: bool = bool(deep)
        if service_tier is not None and str(service_tier).strip():
            self.service_tier: Optional[str] = normalize_service_tier(service_tier, strict_validation=True)
        elif self.api_tier == "paid_priority":
            self.service_tier = "priority"
        else:
            self.service_tier = None
        self.max_chain_chars: int = resolve_max_chain_chars(max_chain_chars)
        self.browser_profile_mode: Optional[str] = (
            str(browser_profile_mode).strip().lower() if browser_profile_mode else None
        )
        self._close_browser_on_exit: bool = bool(close_browser_on_exit)
        self._has_explicit_planner_chain: bool = planner_chain is not None or model_chain is not None
        self._has_explicit_executor_chain: bool = executor_chain is not None or model_chain is not None
        self.enable_browser = bool(enable_browser)
        self.enable_uia = bool(enable_uia)
        self.enable_vision = bool(enable_vision)
        self._auto_enable_vision_allowed = (
            bool(use_default_tools and tool_map is None)
            if auto_enable_vision is None
            else bool(auto_enable_vision)
        )
        self.browser_headless = bool(browser_headless)
        self._browser_manager: Optional[Any] = browser_manager
        self._vision_manager: Optional[Any] = vision_manager
        tier_p_chain, tier_e_chain = get_chains_for_tier(self.api_tier, deep=self.deep, is_coding=False)
        if tool_map is not None:
            self.tool_map: Dict[str, Callable[..., Any]] = dict(tool_map)
            if self.enable_vision and not any(k in self.tool_map for k in ("screen_capture", "screen_analyze")):
                self._attach_vision_tools()
        elif use_default_tools:
            if self.enable_browser and self._browser_manager is None:
                from jarvis.engine.browser_mcp import PlaywrightMCPManager

                self._browser_manager = PlaywrightMCPManager(
                    headless=self.browser_headless,
                    profile_mode=self.browser_profile_mode,
                )
            if self.enable_vision and self._vision_manager is None:
                from jarvis.engine.vision_tools import VisionToolsManager

                self._vision_manager = VisionToolsManager(
                    interactions_client=self.interactions,
                    model_chain=executor_chain or model_chain or tier_e_chain,
                    api_tier=self.api_tier,
                    service_tier=self.service_tier,
                    store=self.store,
                )
            self.tool_map = build_default_tool_map(
                base_dir=workspace_dir,
                allowed_write_roots=allowed_write_roots,
                enable_browser=self.enable_browser,
                enable_uia=self.enable_uia,
                enable_vision=self.enable_vision,
                browser_headless=self.browser_headless,
                browser_profile_mode=self.browser_profile_mode,
                browser_manager=self._browser_manager,
                vision_manager=self._vision_manager,
            )
        else:
            self.tool_map = {}
        if planner_chain is not None:
            self.planner_chain: Tuple[str, ...] = tuple(
                dict.fromkeys(str(m).strip() for m in planner_chain if str(m).strip())
            )
        elif model_chain is not None:
            self.planner_chain = tuple(
                dict.fromkeys(str(m).strip() for m in model_chain if str(m).strip())
            )
        else:
            self.planner_chain = tier_p_chain

        if executor_chain is not None:
            self.executor_chain: Tuple[str, ...] = tuple(
                dict.fromkeys(str(m).strip() for m in executor_chain if str(m).strip())
            )
        elif model_chain is not None:
            self.executor_chain = tuple(
                dict.fromkeys(str(m).strip() for m in model_chain if str(m).strip())
            )
        else:
            self.executor_chain = tier_e_chain

        if not self.planner_chain or not self.executor_chain:
            raise ValueError("planner_chain and executor_chain must each contain at least one model ID.")
        # Keep model_chain attribute pointing to planner_chain for backwards compatibility
        self.model_chain: Tuple[str, ...] = self.planner_chain
        self._last_turn_role_by_task: Dict[str, str] = {}
        self._task_is_coding: Dict[str, bool] = {}
        self.max_replans = max(0, int(max_replans))
        self.max_step_attempts = max(1, int(max_step_attempts))
        self.max_tool_rounds = max(1, int(max_tool_rounds))
        self.max_total_steps = max(1, int(max_total_steps))
        self.enable_local_fallback = bool(enable_local_fallback)
        self._has_custom_local_available = local_available_fn is not None
        self._local_available_fn = local_available_fn or _default_local_llm_available
        self._local_invoke_fn = local_invoke_fn
        self.transient_503_retry_delay_s = max(0.0, float(transient_503_retry_delay_s))
        self._on_event = on_event
        self._external_stop_fn: Optional[Callable[[str], Optional[str]]] = None

        self._lock = threading.Lock()
        self._pause_events: Dict[str, threading.Event] = {}
        self._cancel_events: Dict[str, threading.Event] = {}
        self._terminal_emitted: set[str] = set()
        self._daily_cooldown_models: set[str] = set()
        self._unavailable_cooldown_until: Dict[str, float] = {}
        self._transient_cooldown_until: Dict[str, float] = {}
        self._cached_api_key_hash: Optional[str] = None

    def _emit(self, event_type: str, task_id: str, **payload: Any) -> None:
        if event_type in _TERMINAL_EVENT_TYPES:
            with self._lock:
                if task_id in self._terminal_emitted:
                    return
                self._terminal_emitted.add(task_id)
        if not callable(self._on_event):
            return
        try:
            self._on_event({"type": event_type, "task_id": task_id, **payload})
        except Exception:
            pass

    def _get_pause_event(self, task_id: str) -> threading.Event:
        with self._lock:
            ev = self._pause_events.get(task_id)
            if ev is None:
                ev = threading.Event()
                self._pause_events[task_id] = ev
            return ev

    def _get_cancel_event(self, task_id: str) -> threading.Event:
        with self._lock:
            ev = self._cancel_events.get(task_id)
            if ev is None:
                ev = threading.Event()
                self._cancel_events[task_id] = ev
            return ev

    def _external_stop_reason(self, task_id: str) -> Optional[str]:
        fn = self._external_stop_fn
        if callable(fn):
            try:
                val = fn(task_id)
                return str(val).strip() if val else None
            except Exception:
                return None
        return None

    def _is_cancelled(self, task_id: str) -> bool:
        return self._get_cancel_event(task_id).is_set() or self._external_stop_reason(task_id) == "task_cancelled"

    def _is_paused(self, task_id: str) -> bool:
        if self._get_pause_event(task_id).is_set() or self._external_stop_reason(task_id) == "task_paused":
            return True
        task = self.store.get_task(task_id, include_steps=False)
        return bool(task and task.get("status") == "paused")

    def _is_stopped(self, task_id: str) -> bool:
        return self._is_cancelled(task_id) or self._is_paused(task_id)

    def get_stop_reason(self, task_id: str) -> Optional[str]:
        """Return ``'task_cancelled'``, ``'task_paused'``, or ``None``."""
        if self._is_cancelled(task_id):
            return "task_cancelled"
        if self._is_paused(task_id):
            return "task_paused"
        return None

    def _interrupt_broker_approvals(self, task_id: str, reason: str) -> None:
        broker = self.permission_broker
        if broker is not None and callable(getattr(broker, "cancel_pending_for_task", None)):
            try:
                broker.cancel_pending_for_task(task_id, reason=reason)
            except Exception:
                pass

    def _sleep_interruptibly(self, task_id: str, delay_s: float) -> bool:
        """Sleep up to ``delay_s`` returning True early if pause/cancel was requested."""
        if self._is_stopped(task_id):
            return True
        if self._external_stop_fn is None:
            time.sleep(float(delay_s))
            return self._is_stopped(task_id)
        # Background TaskManager run: wake immediately when pause/cancel sets the event.
        if self._get_pause_event(task_id).wait(timeout=max(0.0, float(delay_s))):
            return True
        return self._is_stopped(task_id)

    def _finalize_stopped(self, task_id: str) -> Optional[Dict[str, Any]]:
        if self._is_cancelled(task_id):
            updated = self.store.update_task(
                task_id,
                status="failed",
                error_summary="Cancelled by user.",
            )
            self._emit("task_cancelled", task_id, reason="Cancelled by user.")
            return updated
        if self._is_paused(task_id):
            updated = self.store.update_task(task_id, status="paused")
            self._emit("task_paused", task_id)
            return updated
        return None

    def _is_planner_phase(self, phase: str) -> bool:
        norm = str(phase or "").strip().lower()
        return norm in ("plan", "planning", "initial_plan", "replan", "re_plan", "re-plan", "recovery", "recover")

    def _chain_for_phase(self, phase: str) -> Tuple[str, ...]:
        return self.planner_chain if self._is_planner_phase(phase) else self.executor_chain

    def _ordered_models_starting_from(
        self,
        preferred_model: Optional[str],
        chain: Optional[Sequence[str]] = None,
    ) -> List[str]:
        """Put ``preferred_model`` first and rotate through all other models in ``chain``."""
        target_chain = tuple(chain) if chain is not None else self.model_chain
        if preferred_model and preferred_model in target_chain:
            return [preferred_model, *(m for m in target_chain if m != preferred_model)]
        return list(target_chain)

    def _active_api_key_hash(self) -> str:
        explicit = getattr(self.interactions, "_api_key", None)
        raw_key = str(explicit).strip() if explicit else load_gemini_api_key()
        key_hash = _hash_api_key(raw_key)
        if self._cached_api_key_hash is not None and self._cached_api_key_hash != key_hash:
            self._daily_cooldown_models.clear()
            self._unavailable_cooldown_until.clear()
        self._cached_api_key_hash = key_hash
        return key_hash

    def _is_model_daily_cooldown(self, model_name: str) -> bool:
        key_hash = self._active_api_key_hash()
        return model_name in self._daily_cooldown_models or _is_process_daily_cooldown(model_name, key_hash)

    def _model_unavailable_expiry(self, model_name: str) -> float:
        now = time.monotonic()
        key_hash = self._active_api_key_hash()
        local_until = self._unavailable_cooldown_until.get(model_name, 0.0)
        if local_until <= now:
            self._unavailable_cooldown_until.pop(model_name, None)
            local_until = 0.0
        proc_until = _process_model_unavailable_expiry(model_name, key_hash)
        return max(local_until, proc_until)

    def _transient_cooldown_expiry(self, model_name: str) -> float:
        now = time.monotonic()
        local_until = self._transient_cooldown_until.get(model_name, 0.0)
        if local_until <= now:
            self._transient_cooldown_until.pop(model_name, None)
            local_until = 0.0
        proc_until = _process_transient_cooldown_expiry(model_name)
        return max(local_until, proc_until)

    def _is_model_on_cooldown(self, model_name: str) -> bool:
        now = time.monotonic()
        return (
            self._is_model_daily_cooldown(model_name)
            or self._model_unavailable_expiry(model_name) > now
            or self._transient_cooldown_expiry(model_name) > now
        )

    def _mark_model_daily_exhausted(self, model_name: str) -> None:
        key_hash = self._active_api_key_hash()
        self._daily_cooldown_models.add(model_name)
        _mark_process_daily_cooldown(model_name, key_hash)

    def _mark_model_unavailable(self, model_name: str, duration_s: float = MODEL_UNAVAILABLE_COOLDOWN_S) -> None:
        key_hash = self._active_api_key_hash()
        self._unavailable_cooldown_until[model_name] = time.monotonic() + max(0.0, float(duration_s))
        _mark_process_model_unavailable(model_name, key_hash, duration_s=duration_s)

    def _mark_model_transient_cooldown(self, model_name: str, duration_s: float = TRANSIENT_COOLDOWN_S) -> None:
        self._transient_cooldown_until[model_name] = time.monotonic() + max(0.0, float(duration_s))
        _mark_process_transient_cooldown(model_name, duration_s=duration_s)

    def _invoke_local_fallback(
        self,
        *,
        task_id: str,
        phase: str,
        prompt: str,
        system_instruction: str,
        response_schema: Optional[Type[TModel]] = None,
        with_tools: bool = False,
    ) -> InteractionResult:
        """Fallback to Jarvis's local Ollama Qwen provider when all cloud models fail."""
        if self._has_custom_local_available:
            if not self._local_available_fn():
                raise RuntimeError("Ollama unavailable at 127.0.0.1:11434")
        else:
            ok, detail = _check_ollama_ready(timeout=OLLAMA_HEALTH_CHECK_TIMEOUT_S)
            if not ok:
                raise RuntimeError(detail)

        full_sys = system_instruction
        if response_schema is not None:
            schema_json = json.dumps(response_schema.model_json_schema(), ensure_ascii=False)
            full_sys = (
                f"{system_instruction}\n\n"
                f"Respond ONLY with valid JSON conforming to this schema:\n{schema_json}"
            ).strip()

        def _map_local_tool_events(raw_tools: Sequence[Any]) -> List[ToolCallEvent]:
            mapped: List[ToolCallEvent] = []
            for i, t in enumerate(raw_tools or ()):
                if not isinstance(t, Mapping):
                    continue
                t_status = str(t.get("status") or "").strip().lower()
                raw_output = t["output"] if "output" in t else t.get("result", "")
                is_denied = bool(t.get("denied", False) or t_status == "denied")
                is_err = bool(
                    t.get("is_error", False)
                    or t_status in ("error", "denied")
                    or (
                        isinstance(raw_output, Mapping)
                        and (
                            raw_output.get("ok") is False
                            or str(raw_output.get("status") or "").strip().lower() == "error"
                        )
                    )
                )
                try:
                    lat_ms = max(0, int(t.get("duration_ms") or t.get("latency_ms") or 0))
                except (TypeError, ValueError):
                    lat_ms = 0
                mapped.append(
                    ToolCallEvent(
                        call_id=f"local_{i}",
                        name=str(t.get("name") or t.get("tool") or "tool"),
                        arguments=dict(t.get("arguments") or t.get("args") or {}),
                        result=raw_output,
                        is_error=is_err,
                        denied=is_denied,
                        latency_ms=lat_ms,
                    )
                )
            return mapped

        if callable(self._local_invoke_fn):
            local_res = self._local_invoke_fn(
                prompt=prompt,
                system_instruction=full_sys,
                tool_map=self.tool_map if with_tools else None,
                phase=phase,
                response_schema=response_schema,
                task_id=task_id,
            )
            text = str(local_res.get("reply") or local_res.get("text") or "").strip()
            model_name = str(local_res.get("model") or "local:qwen")
            events = _map_local_tool_events(local_res.get("tools_used") or [])
        else:
            from jarvis.core.local_llm import _load_ollama_settings, local_chat, run_local_agent

            ollama_cfg = _load_ollama_settings()
            model_name = f"local:{ollama_cfg['model']}"
            if with_tools and self.tool_map:
                agent_res = run_local_agent(
                    user_text=prompt,
                    system_prompt=full_sys,
                    tool_map=self.tool_map,
                    max_steps=min(self.max_tool_rounds, 6),
                    permission_broker=self.permission_broker,
                    task_id=task_id,
                    timeout=OLLAMA_COLD_LOAD_TIMEOUT_S,
                )
                text = str(agent_res.get("reply") or "").strip()
                events = _map_local_tool_events(agent_res.get("tools_used") or [])
            else:
                raw = local_chat(
                    prompt=prompt,
                    system=full_sys,
                    think=False,
                    timeout=OLLAMA_COLD_LOAD_TIMEOUT_S,
                )
                text = str(raw.get("content") if isinstance(raw, dict) else raw or "").strip()
                events = []

        parsed = _parse_json_model(text, response_schema) if response_schema is not None else None
        return InteractionResult(
            interaction=None,
            interaction_id=None,
            model=model_name,
            thinking_level="local",
            text=text,
            parsed=parsed,
            tool_events=events,
            latency_ms=0,
            rounds=1,
        )

    def _run_turn_with_resilience(
        self,
        *,
        task_id: str,
        phase: str,
        prompt: str,
        system_instruction: str,
        response_schema: Optional[Type[TModel]] = None,
        with_tools: bool = False,
        current_failure: str = "",
        on_tool_checkpoint: Optional[Callable[[Any, str, str, List[ToolCallEvent], int], None]] = None,
    ) -> InteractionResult:
        """Execute one turn with expired-ID SQLite replay and cross-model failover.

        - Does NOT stack an extra per-model retry loop on top of SDK retries.
        - On ``400`` expired ``previous_interaction_id``: clears the ID in SQLite,
          rebuilds compact checkpoint summary, and replays ONCE on the same model.
        - On ``503``/``429``/``504``/unavailable: clears ``last_interaction_id``,
          rebuilds compact checkpoint summary, and fails over cleanly to the next
          model in ``self.model_chain`` (and then Local Qwen if enabled).
        """
        task = self.store.get_task(task_id, include_steps=True) or {}
        persisted_model = str(task.get("active_model") or "").strip()
        persisted_prev_id = task.get("last_interaction_id")
        role = "planner" if self._is_planner_phase(phase) else "executor"
        is_coding_task = bool(self._task_is_coding.get(task_id) or is_coding_prompt(str(task.get("goal") or "")))
        is_replan_turn = str(phase or "").strip().lower() in ("replan", "re_plan", "re-plan", "recovery", "recover")
        if role == "planner" and not self._has_explicit_planner_chain:
            role_chain, _ = get_chains_for_tier(
                self.api_tier,
                deep=(self.deep or is_replan_turn),
                is_coding=is_coding_task,
            )
        else:
            role_chain = self._chain_for_phase(phase)
        last_role = self._last_turn_role_by_task.get(task_id)
        accumulated_step_chars = sum(
            len(str(s.get("actual_result") or ""))
            for s in (task.get("steps") or ())
        )
        chain_budget_exceeded = bool(
            self.api_tier in ("paid", "paid_priority")
            and accumulated_step_chars > self.max_chain_chars
        )

        if role == "planner":
            # Planning & re-planning always prefer the top of PLANNER_CHAIN (gemini-4-hydrogen first).
            preferred_cloud = role_chain[0]
        elif (
            last_role == "planner"
            and self.executor_chain != self.planner_chain
            and not self._is_model_on_cooldown(self.executor_chain[0])
        ):
            # Transitioning from planner -> executor under role-based routing: start at EXECUTOR_CHAIN[0] (gemini-3.6-flash).
            preferred_cloud = role_chain[0]
        elif not persisted_model or persisted_model not in role_chain:
            preferred_cloud = role_chain[0]
        else:
            # Resuming, staying within executor turns, or using a single explicit model_chain override:
            # rotate starting from persisted active_model so we do not jump back onto a failing model.
            preferred_cloud = persisted_model

        candidate_models = self._ordered_models_starting_from(preferred_cloud, role_chain)
        active_candidates = [m for m in candidate_models if not self._is_model_on_cooldown(m)]
        skipped_cooldown = [m for m in candidate_models if self._is_model_on_cooldown(m)]
        for skipped in skipped_cooldown:
            skip_reason = "daily_quota_429" if self._is_model_daily_cooldown(skipped) else "transient_cooldown"
            self._emit("model_cooldown_skip", task_id, model=skipped, reason=skip_reason)

        # If every model is on cooldown, fall back to transiently cooled-down models (soonest-to-expire first).
        # Daily-quota-exhausted models remain skipped.
        if not active_candidates and skipped_cooldown:
            transient_fallback = [m for m in candidate_models if not self._is_model_daily_cooldown(m)]
            if transient_fallback:
                active_candidates = sorted(transient_fallback, key=self._transient_cooldown_expiry)

        tool_map = self.tool_map if with_tools else None
        tool_decls = build_tool_declarations(self.tool_map) if (with_tools and self.tool_map) else None
        last_error: Optional[Exception] = (
            RuntimeError(f"All cloud models on daily-quota cooldown: {', '.join(skipped_cooldown)}")
            if (not active_candidates and skipped_cooldown)
            else None
        )

        for idx, model_name in enumerate(active_candidates):
            if self._is_stopped(task_id):
                break
            is_model_switch = bool(idx > 0 or (persisted_model and persisted_model != model_name))
            # Free tier resets previous_interaction_id at turn/step boundaries so TPM doesn't choke
            # on stale DOM/UIA dumps (while keeping it chained within run_with_tools' tool loop).
            # Paid / Paid-Priority keeps previous_interaction_id chained across steps on the same model
            # until switching models or exceeding max_chain_chars (default 80,000 chars).
            reset_for_free_boundary = bool(self.api_tier == "free")
            should_reset_chain = bool(is_model_switch or reset_for_free_boundary or chain_budget_exceeded)
            prev_id = str(persisted_prev_id) if (persisted_prev_id and not should_reset_chain) else None
            if should_reset_chain and persisted_prev_id:
                self.store.clear_interaction_id(task_id)
                persisted_prev_id = None

            if is_model_switch or chain_budget_exceeded or reset_for_free_boundary or prev_id is None:
                needs_ctx = is_model_switch or chain_budget_exceeded or reset_for_free_boundary
                if needs_ctx and not prompt.lstrip().startswith("TASK ID:"):
                    checkpoint_ctx = self.store.build_checkpoint_summary(
                        task_id,
                        current_failure=current_failure or (redact_secrets(str(last_error)) if last_error else ""),
                    )
                    turn_input = f"{checkpoint_ctx}\n\n---\n{prompt}"
                else:
                    turn_input = prompt
                if is_model_switch or chain_budget_exceeded or (reset_for_free_boundary and persisted_prev_id):
                    self.store.update_task(task_id, active_model=model_name, last_interaction_id=None)
                if chain_budget_exceeded and not is_model_switch:
                    self._emit(
                        "context_compacted",
                        task_id,
                        model=model_name,
                        accumulated_chars=accumulated_step_chars,
                        budget_chars=self.max_chain_chars,
                    )
                if last_error is not None and is_model_switch:
                    err_status = extract_http_status(last_error)
                    self._emit(
                        "model_failover",
                        task_id,
                        model=model_name,
                        previous_model=persisted_model,
                        status_code=err_status,
                        reason=redact_secrets(str(last_error))[:180],
                    )
            else:
                turn_input = prompt

            # Track one expired-ID replay and one transient 503 retry per model.
            expired_replayed = False
            retried_503 = False
            turn_thinking = select_thinking_level(
                phase,
                model_name,
                api_tier=self.api_tier,
                deep=self.deep,
                is_coding=is_coding_task,
            )
            turn_timeout = timeout_for_phase_and_model(
                phase,
                model_name,
                api_tier=self.api_tier,
                deep=self.deep,
                is_coding=is_coding_task,
            )
            while True:
                if self._is_stopped(task_id):
                    break
                if role == "planner":
                    self._emit(
                        "planning_started",
                        task_id,
                        model=model_name,
                        thinking_level=turn_thinking,
                        phase=phase,
                    )
                try:
                    result = self.interactions.run_with_tools(
                        input_payload=turn_input,
                        model=model_name,
                        phase=phase,
                        system_instruction=system_instruction,
                        tool_map=tool_map,
                        tool_declarations=tool_decls,
                        thinking_level=turn_thinking,
                        response_schema=response_schema,
                        previous_interaction_id=prev_id,
                        task_id=task_id,
                        max_tool_rounds=self.max_tool_rounds,
                        on_turn=on_tool_checkpoint,
                        service_tier=self.service_tier,
                        timeout=turn_timeout,
                        should_stop=lambda: self._is_stopped(task_id),
                    )
                    if (
                        result.input_tokens
                        or result.cached_input_tokens
                        or result.output_tokens
                        or result.thought_tokens
                        or result.estimated_cost_usd
                    ):
                        try:
                            self.store.add_task_usage(
                                task_id,
                                input_tokens=result.input_tokens,
                                cached_input_tokens=result.cached_input_tokens,
                                output_tokens=result.output_tokens + result.thought_tokens,
                                estimated_cost_usd=result.estimated_cost_usd,
                            )
                        except Exception:
                            pass
                    if self._is_stopped(task_id):
                        return result
                    if response_schema is not None and result.parsed is None:
                        result.parsed = _parse_json_model(result.text, response_schema)

                    self._last_turn_role_by_task[task_id] = role
                    # Keep last_interaction_id in SQLite for paid cross-step caching; clear on free tier.
                    next_persisted_id = None if self.api_tier == "free" else result.interaction_id
                    self.store.update_task(
                        task_id,
                        active_model=model_name,
                        last_interaction_id=next_persisted_id,
                    )
                    return result
                except ExpiredInteractionError as exp_exc:
                    last_error = exp_exc
                    logger.warning(
                        "Task %s previous_interaction_id expired (%s); replaying from SQLite checkpoint.",
                        task_id,
                        exp_exc,
                    )
                    self.store.clear_interaction_id(task_id)
                    persisted_prev_id = None
                    prev_id = None
                    if expired_replayed:
                        raise
                    expired_replayed = True
                    checkpoint_ctx = self.store.build_checkpoint_summary(
                        task_id,
                        current_failure=current_failure,
                    )
                    turn_input = f"{checkpoint_ctx}\n\n---\n{prompt}"
                    self._emit("checkpoint_replay", task_id, model=model_name, reason="expired_interaction_id")
                    continue
                except Exception as exc:
                    last_error = exc
                    if is_auth_error(exc):
                        auth_status = extract_http_status(exc) or 401
                        logger.error(
                            "Task %s authentication error (HTTP %s) on '%s': %s — aborting without banning models.",
                            task_id,
                            auth_status,
                            model_name,
                            redact_secrets(str(exc)),
                        )
                        raise
                    if is_model_access_error(exc):
                        self._mark_model_unavailable(model_name, duration_s=MODEL_UNAVAILABLE_COOLDOWN_S)
                        access_status = extract_http_status(exc) or 403
                        logger.warning(
                            "Task %s model '%s' returned HTTP %s access error (%s); cooling down %.0fs and advancing chain.",
                            task_id,
                            model_name,
                            access_status,
                            redact_secrets(str(exc)),
                            MODEL_UNAVAILABLE_COOLDOWN_S,
                        )
                        self._emit(
                            "model_cooldown",
                            task_id,
                            model=model_name,
                            status_code=access_status,
                            reason="model_access_denied",
                            cooldown_s=MODEL_UNAVAILABLE_COOLDOWN_S,
                        )
                        self.store.clear_interaction_id(task_id)
                        persisted_prev_id = None
                        persisted_model = model_name
                        break
                    if is_daily_quota_error(exc):
                        self._mark_model_daily_exhausted(model_name)
                        logger.warning(
                            "Task %s model '%s' hit daily quota 429 (%s); cooling down and advancing chain.",
                            task_id,
                            model_name,
                            redact_secrets(str(exc)),
                        )
                        self._emit(
                            "model_cooldown",
                            task_id,
                            model=model_name,
                            status_code=429,
                            reason="daily_quota_exhausted",
                        )
                        self.store.clear_interaction_id(task_id)
                        persisted_prev_id = None
                        persisted_model = model_name
                        break
                    if is_transient_503_error(exc) and not retried_503:
                        retried_503 = True
                        logger.warning(
                            "Task %s model '%s' hit transient 503; retrying once after %.1fs.",
                            task_id,
                            model_name,
                            self.transient_503_retry_delay_s,
                        )
                        self._emit(
                            "retry_transient",
                            task_id,
                            model=model_name,
                            status_code=503,
                            delay_s=self.transient_503_retry_delay_s,
                        )
                        if self.transient_503_retry_delay_s > 0:
                            if self._sleep_interruptibly(task_id, self.transient_503_retry_delay_s):
                                break
                        continue
                    if is_failover_error(exc):
                        if is_transient_503_error(exc) or _is_timeout_error(exc):
                            cd_reason = "transient_503" if is_transient_503_error(exc) else "transient_timeout"
                            cd_status = extract_http_status(exc) or (503 if cd_reason == "transient_503" else 504)
                            self._mark_model_transient_cooldown(model_name, TRANSIENT_COOLDOWN_S)
                            logger.warning(
                                "Task %s model '%s' hit %s (%s); cooling down for %.0fs and advancing chain.",
                                task_id,
                                model_name,
                                cd_reason,
                                redact_secrets(str(exc)),
                                TRANSIENT_COOLDOWN_S,
                            )
                            self._emit(
                                "model_cooldown",
                                task_id,
                                model=model_name,
                                status_code=cd_status,
                                reason=cd_reason,
                                cooldown_s=TRANSIENT_COOLDOWN_S,
                            )
                        else:
                            logger.warning(
                                "Task %s model '%s' hit failover error (%s); advancing chain.",
                                task_id,
                                model_name,
                                redact_secrets(str(exc)),
                            )
                        self.store.clear_interaction_id(task_id)
                        persisted_prev_id = None
                        persisted_model = model_name
                        break
                    raise

        # All cloud models failed with failover errors -> try Local Qwen if enabled
        if self._is_stopped(task_id):
            return InteractionResult(
                interaction=None,
                interaction_id=None,
                model=persisted_model or role_chain[0],
                thinking_level="stopped",
                text="",
                parsed=None,
                tool_events=[],
                latency_ms=0,
                rounds=0,
            )
        if self.enable_local_fallback:
            logger.warning("Task %s exhausted cloud failover chain; attempting local Ollama fallback.", task_id)
            checkpoint_ctx = self.store.build_checkpoint_summary(
                task_id,
                current_failure=current_failure or (redact_secrets(str(last_error)) if last_error else ""),
            )
            local_prompt = f"{checkpoint_ctx}\n\n---\n{prompt}"
            self.store.clear_interaction_id(task_id)
            local_res = self._invoke_local_fallback(
                task_id=task_id,
                phase=phase,
                prompt=local_prompt,
                system_instruction=system_instruction,
                response_schema=response_schema,
                with_tools=with_tools,
            )
            self.store.update_task(task_id, active_model=local_res.model, last_interaction_id=None)
            self._emit("local_fallback", task_id, model=local_res.model)
            return local_res

        raise RuntimeError(
            redact_secrets(f"All models in failover chain failed: {last_error}")
        )

    def _tools_prompt_label(self) -> str:
        tool_names = sorted(self.tool_map.keys())
        if tool_names:
            return ", ".join(tool_names)
        return "NONE (no tools are registered; do not attempt or invent tool calls)"

    def _plan_steps(
        self,
        task_id: str,
        goal: str,
        *,
        is_replan: bool = False,
        start_step_index: int = 0,
        failure_reason: str = "",
    ) -> List[Dict[str, Any]]:
        phase = "replan" if is_replan else "plan"
        tools_hint = self._tools_prompt_label()

        if is_replan:
            summary = self.store.build_checkpoint_summary(task_id, current_failure=failure_reason)
            prompt = (
                f"{summary}\n\n"
                f"Verification failed: {failure_reason}\n"
                f"Revise ONLY the remaining unverified steps starting from step {start_step_index} "
                f"to fully accomplish the original goal.\nAvailable tools: {tools_hint}"
            )
        else:
            prompt = (
                f"GOAL: {goal}\n"
                f"Available tools: {tools_hint}\n"
                "Produce an ordered step-by-step plan with a testable expected_postcondition for each step."
            )

        res = self._run_turn_with_resilience(
            task_id=task_id,
            phase=phase,
            prompt=prompt,
            system_instruction=_PLANNER_SYSTEM_PROMPT,
            response_schema=PlanOutput,
            with_tools=False,
            current_failure=failure_reason,
        )
        if self._is_stopped(task_id):
            return []
        plan_obj: PlanOutput = res.parsed if isinstance(res.parsed, PlanOutput) else _parse_json_model(res.text, PlanOutput)

        if plan_obj.missing_tools:
            missing_list = ", ".join(str(m).strip() for m in plan_obj.missing_tools if str(m).strip())
            msg = f"missing_tool: Required tool(s) unavailable ({missing_list}). Available: {tools_hint}"
            self._emit("missing_tool", task_id, model=res.model, thinking_level=res.thinking_level, reason=msg)
            raise MissingToolError(msg)

        for idx, planned in enumerate(plan_obj.steps):
            req_tool = str(planned.tool_name or "").strip()
            if str(planned.phase or "").strip().lower() == "missing_tool":
                msg = f"missing_tool: Step {start_step_index + idx} marked missing_tool ({planned.description})."
                self._emit("missing_tool", task_id, model=res.model, thinking_level=res.thinking_level, reason=msg)
                raise MissingToolError(msg)
            if req_tool and req_tool not in self.tool_map:
                msg = (
                    f"missing_tool: Step {start_step_index + idx} requires unregistered tool "
                    f"'{req_tool}'. Available: {tools_hint}"
                )
                self._emit("missing_tool", task_id, model=res.model, thinking_level=res.thinking_level, reason=msg)
                raise MissingToolError(msg)

        raw_steps = [s.model_dump() for s in plan_obj.steps]
        saved_steps = self.store.replace_plan(
            task_id,
            raw_steps,
            start_step_index=start_step_index,
            preserve_verified=is_replan,
            active_model=res.model,
        )
        self._emit(
            "plan_saved",
            task_id,
            is_replan=is_replan,
            step_count=len(saved_steps),
            model=res.model,
            thinking_level=res.thinking_level,
            latency_ms=res.latency_ms,
        )
        return saved_steps

    def _run_loop(self, task_id: str) -> Dict[str, Any]:
        task = self.store.get_task(task_id, include_steps=True)
        if task is None:
            raise KeyError(f"Task not found: {task_id}")
        if task["status"] == "completed" and self.store.get_next_unverified_step(task_id) is None:
            if not str(task.get("final_output") or "").strip():
                backfilled = extract_final_output(task.get("steps") or [])
                return self.store.update_task(task_id, final_output=backfilled)
            return task

        self._get_pause_event(task_id).clear()
        self._get_cancel_event(task_id).clear()
        with self._lock:
            self._terminal_emitted.discard(task_id)
        if (
            self.autonomy_mode is not None
            and self.permission_broker is not None
            and callable(getattr(self.permission_broker, "set_task_autonomy_mode", None))
        ):
            self.permission_broker.set_task_autonomy_mode(task_id, self.autonomy_mode)
        self.store.update_task(task_id, status="running", error_summary="", final_output="")
        if self._vision_manager is not None and callable(getattr(self._vision_manager, "set_task_context", None)):
            self._vision_manager.set_task_context(task_id=task_id, store=self.store)
        goal = task["goal"]
        self._task_is_coding[task_id] = is_coding_prompt(goal)
        replans_used = int(task.get("replans_used") or 0)
        iterations = 0
        last_model_text = ""
        last_verify_observed = ""
        last_verify_reason = ""

        try:
            if not self.store.get_steps(task_id):
                stopped = self._finalize_stopped(task_id)
                if stopped is not None:
                    return stopped
                self._plan_steps(task_id, goal, is_replan=False, start_step_index=0)
                stopped = self._finalize_stopped(task_id)
                if stopped is not None:
                    return stopped

            while iterations < self.max_total_steps:
                iterations += 1
                stopped = self._finalize_stopped(task_id)
                if stopped is not None:
                    return stopped

                step = self.store.get_next_unverified_step(task_id)
                if step is None:
                    final_out = extract_final_output(
                        self.store.get_steps(task_id),
                        last_model_text=last_model_text,
                        last_verify_observed=last_verify_observed,
                        last_verify_reason=last_verify_reason,
                    )
                    updated = self.store.update_task(
                        task_id,
                        status="completed",
                        error_summary="",
                        final_output=final_out,
                    )
                    self._emit(
                        "task_completed",
                        task_id,
                        status="completed",
                        final_output=updated.get("final_output", final_out),
                    )
                    return updated

                sidx = int(step["step_index"])
                total_steps = len(self.store.get_steps(task_id))
                is_final_step = sidx >= (total_steps - 1)
                req_tool = str(step.get("tool_name") or "").strip()
                if req_tool and req_tool not in self.tool_map:
                    msg = (
                        f"missing_tool: Step {sidx} requires unregistered tool '{req_tool}'. "
                        f"Available: {self._tools_prompt_label()}"
                    )
                    self.store.record_step_checkpoint(task_id, sidx, status="failed", actual_result=msg)
                    self._emit("missing_tool", task_id, step_index=sidx, reason=msg)
                    return self.store.update_task(task_id, status="failed", error_summary=msg)

                persisted_act_model = str(
                    (self.store.get_task(task_id, include_steps=False) or {}).get("active_model")
                    or self.executor_chain[0]
                )
                if (
                    self._last_turn_role_by_task.get(task_id) == "planner"
                    or persisted_act_model not in self.executor_chain
                ):
                    active_model = next(
                        (m for m in self.executor_chain if not self._is_model_on_cooldown(m)),
                        self.executor_chain[0],
                    )
                else:
                    active_model = persisted_act_model
                act_phase = str(step.get("phase") or "act")
                act_thinking = select_thinking_level(
                    act_phase,
                    active_model,
                    api_tier=self.api_tier,
                    deep=self.deep,
                    is_coding=bool(self._task_is_coding.get(task_id)),
                )

                # Mark running & increment attempt counter BEFORE invoking the model/tool
                step = self.store.record_step_checkpoint(
                    task_id,
                    sidx,
                    status="running",
                    increment_attempts=True,
                    model_used=active_model,
                    thinking_level=act_thinking,
                )
                self._emit(
                    "step_started",
                    task_id,
                    step_index=sidx,
                    total_steps=total_steps,
                    attempt=step["attempts"],
                    model=active_model,
                    thinking_level=act_thinking,
                    description=step["description"],
                )

                # Universal Zero-Waste Speedup: direct-execute concrete AUTO_ALLOW read steps
                # via PermissionBroker before calling the ACT LLM. Fall through cleanly on error/empty.
                act_res: Optional[InteractionResult] = None
                direct_spec = _can_direct_exec_step(step, self.tool_map)
                if direct_spec is not None:
                    d_name, d_args = direct_spec
                    d_ev = self.interactions._execute_single_tool(
                        call_id=f"direct_{sidx}_{step['attempts']}",
                        name=d_name,
                        arguments=d_args,
                        tool_map=self.tool_map,
                        task_id=task_id,
                    )
                    self._emit(
                        "tool_executed",
                        task_id,
                        step_index=sidx,
                        model="direct",
                        thinking_level="none",
                        tool_name=d_ev.name,
                        tool_args=d_ev.arguments,
                        is_error=d_ev.is_error,
                        denied=d_ev.denied,
                        latency_ms=d_ev.latency_ms,
                        direct_exec=True,
                    )
                    d_fb_reason = None
                    if self._auto_enable_vision_allowed and not self.enable_vision:
                        d_fb_reason = _uia_needs_vision_fallback([d_ev])
                        if d_fb_reason:
                            self._auto_enable_vision(task_id, d_fb_reason)
                    if not d_fb_reason and not d_ev.denied and not d_ev.is_error and _has_nonempty_payload(d_ev):
                        act_res = InteractionResult(
                            interaction=None,
                            interaction_id=None,
                            model="direct",
                            thinking_level="none",
                            text="",
                            parsed=None,
                            tool_events=[d_ev],
                            latency_ms=d_ev.latency_ms,
                            rounds=0,
                        )
                    else:
                        self._emit(
                            "direct_exec_fallback",
                            task_id,
                            step_index=sidx,
                            tool_name=d_name,
                            reason=("denied" if d_ev.denied else ("error" if d_ev.is_error else (d_fb_reason or "empty_result"))),
                        )

                def _checkpoint_tool_round(
                    interaction: Any,
                    used_model: str,
                    used_thinking: str,
                    events: List[ToolCallEvent],
                    call_ms: int,
                ) -> None:
                    iid = getattr(interaction, "id", None) if interaction is not None else None
                    if isinstance(interaction, Mapping):
                        iid = interaction.get("id", iid)
                    if iid and self.api_tier != "free":
                        self.store.update_task(task_id, active_model=used_model, last_interaction_id=str(iid))
                    if events:
                        self.store.record_step_checkpoint(
                            task_id,
                            sidx,
                            actual_result=_format_tool_events(events),
                            model_used=used_model,
                            thinking_level=used_thinking,
                            latency_ms=call_ms,
                        )
                        for ev in events:
                            self._emit(
                                "tool_executed",
                                task_id,
                                step_index=sidx,
                                model=used_model,
                                thinking_level=used_thinking,
                                tool_name=ev.name,
                                tool_args=ev.arguments,
                                is_error=ev.is_error,
                                denied=ev.denied,
                                latency_ms=ev.latency_ms,
                            )

                if act_res is None:
                    act_prompt = (
                        f"GOAL: {goal}\n"
                        f"CURRENT STEP ({sidx}): {step['description']}\n"
                        f"AVAILABLE TOOLS: {self._tools_prompt_label()}\n"
                        f"SUGGESTED TOOL: {step['tool_name'] or '(choose best tool or none)'}\n"
                        f"SUGGESTED ARGS: {step['tool_args_json']}\n"
                        f"EXPECTED POSTCONDITION: {step['expected_postcondition']}\n"
                        "Execute this step now and report the observed result."
                    )

                    act_res = self._run_turn_with_resilience(
                        task_id=task_id,
                        phase=act_phase,
                        prompt=act_prompt,
                        system_instruction=_ACTOR_SYSTEM_PROMPT,
                        response_schema=None,
                        with_tools=bool(self.tool_map),
                        on_tool_checkpoint=_checkpoint_tool_round,
                    )
                actual_summary = _format_act_outcome(act_res)
                if act_res.text:
                    last_model_text = str(act_res.text).strip()
                else:
                    last_model_text = ""
                self.store.record_step_checkpoint(
                    task_id,
                    sidx,
                    actual_result=actual_summary,
                    model_used=act_res.model,
                    thinking_level=act_res.thinking_level,
                    latency_ms=act_res.latency_ms,
                )

                # Abort immediately if the model attempted to invoke an unregistered tool
                unknown_evt = next(
                    (
                        ev
                        for ev in act_res.tool_events
                        if (not ev.denied)
                        and ev.is_error
                        and isinstance(ev.result, Mapping)
                        and str(ev.result.get("error") or "").startswith("Unknown tool:")
                    ),
                    None,
                )
                if unknown_evt is not None:
                    msg = (
                        f"missing_tool: Tool '{unknown_evt.name}' is not registered. "
                        f"Available: {self._tools_prompt_label()}"
                    )
                    self.store.record_step_checkpoint(task_id, sidx, status="failed", actual_result=msg)
                    self._emit(
                        "missing_tool",
                        task_id,
                        step_index=sidx,
                        model=act_res.model,
                        thinking_level=act_res.thinking_level,
                        reason=msg,
                    )
                    return self.store.update_task(task_id, status="failed", error_summary=msg)

                # Auto-enable strict fallback screen-vision when UIA fails or returns empty tree
                fb_reason: Optional[str] = None
                if self._auto_enable_vision_allowed and not self.enable_vision:
                    fb_reason = _uia_needs_vision_fallback(act_res.tool_events)
                    if fb_reason:
                        self._auto_enable_vision(task_id, fb_reason)

                stopped = self._finalize_stopped(task_id)
                if stopped is not None:
                    return stopped

                # Skip redundant VERIFY LLM turn when ACT already returned ok=True structured evidence
                if not fb_reason and _should_skip_verify_llm(step, act_res, is_final_step=is_final_step):
                    was_direct = act_res.model == "direct"
                    auto_reason = (
                        "Direct-executed and auto-verified AUTO_ALLOW tool"
                        if was_direct
                        else "Auto-verified from ok=True tool output"
                    )
                    last_verify_observed = ""
                    last_verify_reason = auto_reason
                    self.store.record_step_checkpoint(
                        task_id,
                        sidx,
                        status="verified",
                        actual_result=actual_summary,
                        model_used=act_res.model,
                        thinking_level=act_res.thinking_level,
                        latency_ms=act_res.latency_ms,
                    )
                    self._emit(
                        "step_verified",
                        task_id,
                        step_index=sidx,
                        model=act_res.model,
                        thinking_level=act_res.thinking_level,
                        latency_ms=act_res.latency_ms,
                        skipped_verify_llm=True,
                        skipped_act_llm=was_direct,
                        direct_exec=was_direct,
                        reason=auto_reason,
                    )
                    continue

                # Verify actual outcome against expected_postcondition (and overall GOAL on the final step)
                if is_final_step:
                    prior_lines: List[str] = []
                    for prev_step in self.store.get_steps(task_id):
                        p_idx = int(prev_step["step_index"])
                        if p_idx == sidx:
                            continue
                        p_res = str(prev_step.get("actual_result") or "").strip()
                        if len(p_res) > 400:
                            p_res = p_res[:400] + "..."
                        prior_lines.append(
                            f"- Step {p_idx} [{prev_step.get('status', 'pending')}]: "
                            f"{prev_step.get('description', '')} | outcome: {p_res or '(none)'}"
                        )
                    progress_block = "\n".join(prior_lines) if prior_lines else "(none — this was the only planned step)"
                    verify_prompt = (
                        f"GOAL: {goal}\n"
                        f"COMPLETED PLAN PROGRESS:\n{progress_block}\n"
                        f"FINAL STEP ({sidx}): {step['description']}\n"
                        f"EXPECTED POSTCONDITION: {step['expected_postcondition']}\n"
                        f"ACTUAL RESULT:\n{actual_summary or '(empty output)'}\n\n"
                        "This is the FINAL step of the plan. Check BOTH:\n"
                        "1. Does the actual result satisfy this step's expected postcondition?\n"
                        "2. Does the combined evidence across ALL steps satisfy the ENTIRE overall GOAL?\n"
                        "If ANY part of the overall GOAL is still undone (for example, only navigated to a "
                        "homepage without performing the requested search, click, extraction, or output), "
                        "set verified=false and goal_satisfied=false and list exactly what remains undone."
                    )
                    verify_sys_prompt = _FINAL_VERIFIER_SYSTEM_PROMPT
                else:
                    verify_prompt = (
                        f"GOAL: {goal}\n"
                        f"STEP ({sidx}): {step['description']}\n"
                        f"EXPECTED POSTCONDITION: {step['expected_postcondition']}\n"
                        f"ACTUAL RESULT:\n{actual_summary or '(empty output)'}\n\n"
                        "Does the actual result satisfy the expected postcondition?"
                    )
                    verify_sys_prompt = _VERIFIER_SYSTEM_PROMPT
                verify_res = self._run_turn_with_resilience(
                    task_id=task_id,
                    phase="verify",
                    prompt=verify_prompt,
                    system_instruction=verify_sys_prompt,
                    response_schema=VerificationOutput,
                    with_tools=False,
                )
                if self._is_stopped(task_id):
                    stopped = self._finalize_stopped(task_id)
                    if stopped is not None:
                        return stopped
                verdict: VerificationOutput = (
                    verify_res.parsed
                    if isinstance(verify_res.parsed, VerificationOutput)
                    else _parse_json_model(verify_res.text, VerificationOutput)
                )

                final_goal_gap = is_final_step and (verdict.goal_satisfied is not True)
                explicit_goal_gap = is_final_step and (
                    verdict.goal_satisfied is False
                    or (verdict.verified is True and verdict.goal_satisfied is not True)
                )
                if verdict.verified and not final_goal_gap:
                    last_verify_observed = str(verdict.observed_outcome or "").strip()
                    last_verify_reason = str(verdict.reason or "").strip()
                    combined = actual_summary or verdict.observed_outcome or verdict.reason
                    self.store.record_step_checkpoint(
                        task_id,
                        sidx,
                        status="verified",
                        actual_result=combined,
                        model_used=act_res.model,
                        thinking_level=act_res.thinking_level,
                        latency_ms=act_res.latency_ms + verify_res.latency_ms,
                    )
                    self._emit(
                        "step_verified",
                        task_id,
                        step_index=sidx,
                        model=verify_res.model,
                        thinking_level=verify_res.thinking_level,
                        latency_ms=act_res.latency_ms + verify_res.latency_ms,
                        reason=verdict.reason,
                    )
                    continue

                # Verification failed -> checkpoint failure and decide retry vs bounded re-plan
                default_fail_msg = (
                    "Final verification failed: overall goal satisfaction was not confirmed (goal_satisfied must be true)."
                    if final_goal_gap
                    else "Step failed verification."
                )
                fail_msg = redact_secrets(verdict.reason or default_fail_msg)
                if explicit_goal_gap and "goal_satisfied" not in fail_msg.lower() and verdict.goal_satisfied is None:
                    fail_msg = redact_secrets(
                        f"{fail_msg} (final verification failed closed: goal_satisfied must be true)"
                    )
                step = self.store.record_step_checkpoint(
                    task_id,
                    sidx,
                    status="failed",
                    actual_result=f"{actual_summary}\n[VERIFY FAILED] {fail_msg}".strip(),
                    model_used=verify_res.model,
                    thinking_level=verify_res.thinking_level,
                    latency_ms=act_res.latency_ms + verify_res.latency_ms,
                )
                self.store.update_task(task_id, error_summary=fail_msg)
                self._emit(
                    "step_failed",
                    task_id,
                    step_index=sidx,
                    model=verify_res.model,
                    thinking_level=verify_res.thinking_level,
                    latency_ms=act_res.latency_ms + verify_res.latency_ms,
                    attempts=step["attempts"],
                    reason=fail_msg,
                )

                # On the final step, if the step's own tool call(s) succeeded cleanly or goal_satisfied=False,
                # repeating the same stub step won't finish missing goal work -> replan immediately.
                clean_tool_only_final_gap = is_final_step and (
                    explicit_goal_gap
                    or (
                        bool(act_res.tool_events)
                        and all((not ev.is_error and not ev.denied) for ev in act_res.tool_events)
                    )
                )
                if int(step["attempts"]) >= self.max_step_attempts or clean_tool_only_final_gap:
                    stopped = self._finalize_stopped(task_id)
                    if stopped is not None:
                        return stopped
                    if replans_used < self.max_replans:
                        replans_used += 1
                        self.store.update_task(task_id, replans_used=replans_used)
                        self._emit(
                            "replan_started",
                            task_id,
                            step_index=sidx,
                            replan_number=replans_used,
                            reason=fail_msg,
                        )
                        self._plan_steps(
                            task_id,
                            goal,
                            is_replan=True,
                            start_step_index=sidx,
                            failure_reason=fail_msg,
                        )
                    else:
                        return self.store.update_task(
                            task_id,
                            status="failed",
                            error_summary=(
                                f"Step {sidx} failed verification {step['attempts']} times and "
                                f"replan limit ({self.max_replans}) was reached: {fail_msg}"
                            ),
                        )

            return self.store.update_task(
                task_id,
                status="failed",
                error_summary=f"Exceeded max_total_steps ({self.max_total_steps}).",
            )
        except Exception as exc:
            stopped = self._finalize_stopped(task_id)
            if stopped is not None:
                return stopped
            err = redact_secrets(str(exc))
            logger.error("Task %s terminated with error: %s", task_id, err)
            self._emit("task_failed", task_id, error=err)
            return self.store.update_task(task_id, status="failed", error_summary=err)
        finally:
            self.close()
            if threading.current_thread() is not threading.main_thread():
                try:
                    self.store.close()
                except Exception:
                    pass

    def _attach_vision_tools(self) -> None:
        from jarvis.engine.vision_tools import VisionToolsManager, build_vision_tool_map

        if self._vision_manager is None:
            self._vision_manager = VisionToolsManager(
                interactions_client=self.interactions,
                model_chain=getattr(self, "executor_chain", EXECUTOR_CHAIN),
                api_tier=self.api_tier,
                service_tier=self.service_tier,
                store=self.store,
            )
        self.tool_map.update(build_vision_tool_map(manager=self._vision_manager))

    def _auto_enable_vision(self, task_id: str, reason: str) -> None:
        if self.enable_vision:
            return
        self._attach_vision_tools()
        if self._vision_manager is not None and callable(getattr(self._vision_manager, "set_task_context", None)):
            self._vision_manager.set_task_context(task_id=task_id, store=self.store)
        self.enable_vision = True
        self._emit("vision_auto_enabled", task_id, reason=reason)

    def close(self) -> None:
        """Cleanly tear down any managed browser MCP subprocess (when owned) and temp vision captures."""
        mgr = self._browser_manager
        if mgr is not None and self._close_browser_on_exit:
            try:
                mgr.close()
            except Exception as exc:
                logger.warning("Browser MCP cleanup warning: %s", redact_secrets(str(exc)))
        vmgr = self._vision_manager
        if vmgr is not None:
            try:
                vmgr.close()
            except Exception as exc:
                logger.warning("Vision tmp cleanup warning: %s", redact_secrets(str(exc)))

    # ------------------------------------------------------------------
    # Public Sync & Async API
    # ------------------------------------------------------------------
    def start_task(self, goal: str, *, task_id: Optional[str] = None) -> Dict[str, Any]:
        """Create a new task ledger entry and run it to completion/pause/failure."""
        task = self.store.create_task(
            goal,
            active_model=self.model_chain[0],
            task_id=task_id,
            status="pending",
        )
        return self._run_loop(task["task_id"])

    async def start_task_async(self, goal: str, *, task_id: Optional[str] = None) -> Dict[str, Any]:
        return await asyncio.to_thread(self.start_task, goal, task_id=task_id)

    def resume_task(self, task_id: str) -> Dict[str, Any]:
        """Resume an existing paused/interrupted/failed task from its next unverified step."""
        return self._run_loop(str(task_id))

    async def resume_task_async(self, task_id: str) -> Dict[str, Any]:
        return await asyncio.to_thread(self.resume_task, task_id)

    def pause_task(self, task_id: str) -> Dict[str, Any]:
        """Request pause and mark the task paused in SQLite (preserving verified progress)."""
        tid = str(task_id)
        self._get_pause_event(tid).set()
        self._interrupt_broker_approvals(tid, reason="task_paused")
        updated = self.store.update_task(tid, status="paused")
        self._emit("task_paused", tid)
        return updated

    def cancel_task(self, task_id: str, reason: str = "Cancelled by user.") -> Dict[str, Any]:
        """Cancel a running/paused task, deny pending approvals, and tear down browser resources."""
        tid = str(task_id)
        self._get_cancel_event(tid).set()
        self._get_pause_event(tid).set()
        self._interrupt_broker_approvals(tid, reason="task_cancelled")
        updated = self.store.update_task(tid, status="failed", error_summary=reason)
        self.close()
        self._emit("task_cancelled", tid, reason=reason)
        return updated

    def get_task_status(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Fetch current task status, plan, and step checkpoints from SQLite."""
        return self.store.get_task(str(task_id), include_steps=True)

    def list_tasks(self, *, status: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        return self.store.list_tasks(status=status, limit=limit)


# ----------------------------------------------------------------------
# Module-level convenience interface
# ----------------------------------------------------------------------
_DEFAULT_RUNNER_LOCK = threading.Lock()
_DEFAULT_RUNNER: Optional[TaskRunner] = None


def _get_default_runner() -> TaskRunner:
    global _DEFAULT_RUNNER
    with _DEFAULT_RUNNER_LOCK:
        if _DEFAULT_RUNNER is None:
            _DEFAULT_RUNNER = TaskRunner()
        return _DEFAULT_RUNNER


def start_task(goal: str, *, runner: Optional[TaskRunner] = None, task_id: Optional[str] = None) -> Dict[str, Any]:
    return (runner or _get_default_runner()).start_task(goal, task_id=task_id)


def resume_task(task_id: str, *, runner: Optional[TaskRunner] = None) -> Dict[str, Any]:
    return (runner or _get_default_runner()).resume_task(task_id)


def pause_task(task_id: str, *, runner: Optional[TaskRunner] = None) -> Dict[str, Any]:
    return (runner or _get_default_runner()).pause_task(task_id)


def get_task_status(task_id: str, *, runner: Optional[TaskRunner] = None) -> Optional[Dict[str, Any]]:
    return (runner or _get_default_runner()).get_task_status(task_id)


def _format_cli_event(evt: Dict[str, Any]) -> str:
    """Format a TaskRunner event as ``[HH:MM:SS] [PHASE] model=... thinking=... step=...``."""
    ts = datetime.now().strftime("%H:%M:%S")
    etype = str(evt.get("type") or "")
    model = str(evt.get("model") or "-")
    thinking = str(evt.get("thinking_level") or "-")
    step = evt.get("step_index")
    step_str = str(step) if step is not None else "-"
    lat = evt.get("latency_ms")
    lat_str = f" latency={int(lat)}ms" if lat is not None else ""

    if etype == "planning_started":
        return f"[{ts}] [PLANNING] model={model} thinking={thinking}"
    if etype == "plan_saved":
        phase = "REPLAN" if evt.get("is_replan") else "PLAN"
        return (
            f"[{ts}] [{phase}] model={model} thinking={thinking} "
            f"steps={evt.get('step_count', 0)}{lat_str}"
        )
    if etype == "step_started":
        total = evt.get("total_steps", "?")
        desc = str(evt.get("description") or "").replace("\n", " ")[:100]
        return (
            f"[{ts}] [ACT] model={model} thinking={thinking} "
            f"step={step_str}/{total} attempt={evt.get('attempt', 1)} desc={desc}"
        )
    if etype == "tool_executed":
        status = "DENIED" if evt.get("denied") else ("ERROR" if evt.get("is_error") else "OK")
        args_raw = json.dumps(evt.get("tool_args") or {}, ensure_ascii=False, default=str)
        args_short = (args_raw[:120] + "...") if len(args_raw) > 120 else args_raw
        return (
            f"[{ts}] [TOOL] model={model} thinking={thinking} step={step_str} "
            f"tool={evt.get('tool_name')} args={args_short} status={status}{lat_str}"
        )
    if etype == "step_verified":
        reason = str(evt.get("reason") or "")[:120]
        return (
            f"[{ts}] [VERIFY] model={model} thinking={thinking} step={step_str} "
            f"status=PASS{lat_str} reason={reason}"
        )
    if etype == "step_failed":
        reason = str(evt.get("reason") or "")[:140]
        return (
            f"[{ts}] [VERIFY] model={model} thinking={thinking} step={step_str} "
            f"status=FAIL attempts={evt.get('attempts', 1)}{lat_str} reason={reason}"
        )
    if etype == "model_failover":
        code = evt.get("status_code")
        label = f"{code}" if code is not None else "error"
        prev = str(evt.get("previous_model") or "unknown")
        return (
            f"[{ts}] [FAILOVER] {label} on {prev} -> failing over to {model}"
        )
    if etype == "retry_transient":
        delay = float(evt.get("delay_s", TRANSIENT_503_RETRY_DELAY_S))
        return f"[{ts}] [RETRY] {evt.get('status_code', 503)} on {model} -> retrying once after {delay:.1f}s"
    if etype == "model_cooldown":
        reason = str(evt.get("reason") or "daily_quota_exhausted")
        if reason in ("transient_503", "transient_timeout"):
            cd_s = int(float(evt.get("cooldown_s", TRANSIENT_COOLDOWN_S)))
            return f"[{ts}] [COOLDOWN] {reason} on {model} -> skipping for {cd_s}s"
        return f"[{ts}] [COOLDOWN] 429 daily quota on {model} -> skipping for rest of run"
    if etype == "model_cooldown_skip":
        reason = str(evt.get("reason") or "daily_quota_429")
        label = "transient cooldown" if reason == "transient_cooldown" else "daily quota exhausted"
        return f"[{ts}] [COOLDOWN] skipping {model} ({label})"
    if etype == "checkpoint_replay":
        return f"[{ts}] [REPLAY] model={model} reason={evt.get('reason', 'expired_interaction_id')}"
    if etype == "replan_started":
        return (
            f"[{ts}] [REPLAN] step={step_str} replan={evt.get('replan_number', 1)} "
            f"reason={str(evt.get('reason') or '')[:120]}"
        )
    if etype == "local_fallback":
        return f"[{ts}] [FALLBACK] cloud exhausted -> local model={model}"
    if etype == "vision_auto_enabled":
        return f"[{ts}] [VISION] auto-enabled fallback vision tools ({str(evt.get('reason') or '')[:120]})"
    if etype == "approval_voice_blocked":
        return f"[{ts}] [APPROVAL] {str(evt.get('message') or 'Manual HUD approval required for HIGH_RISK action.')}"
    if etype == "missing_tool":
        return f"[{ts}] [ABORT] model={model} thinking={thinking} step={step_str} {evt.get('reason', 'missing_tool')}"
    if etype == "task_completed":
        return f"[{ts}] [DONE] task_id={evt.get('task_id')} status=completed"
    if etype == "task_failed":
        return f"[{ts}] [DONE] task_id={evt.get('task_id')} status=failed error={str(evt.get('error') or '')[:160]}"
    return f"[{ts}] [{etype.upper()}] task_id={evt.get('task_id')}"


def _cli_main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Jarvis General Autonomous Task Engine CLI")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--goal", type=str, help="Goal description to plan and execute.")
    group.add_argument("--resume", type=str, metavar="TASK_ID", help="Resume a task by ID.")
    group.add_argument("--pause", type=str, metavar="TASK_ID", help="Pause a task by ID.")
    group.add_argument("--status", type=str, metavar="TASK_ID", help="Inspect a task status by ID.")
    parser.add_argument("--model", type=str, default=None, help="Preferred primary model ID.")
    parser.add_argument("--max-replans", type=int, default=DEFAULT_MAX_REPLANS, help="Maximum re-plans.")
    parser.add_argument("--workspace", type=str, default=None, help="Workspace directory for default tools.")
    parser.add_argument(
        "--auto-approve-safe",
        action="store_true",
        help="Auto-approve CONFIRM-tier workspace writes (e.g. write_file); HIGH_RISK still prompts.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Never prompt on stdin; deny unapproved gated tools immediately.",
    )
    parser.add_argument(
        "--enable-browser",
        action="store_true",
        help="Enable Playwright-MCP isolated browser control tools (browser_*).",
    )
    parser.add_argument(
        "--enable-uia",
        action="store_true",
        help="Enable native Windows UI Automation tools via pywinauto (uia_*).",
    )
    parser.add_argument(
        "--enable-vision",
        action="store_true",
        help="Enable strict fallback screen-vision tools (screen_capture, screen_analyze, screen_click_point).",
    )
    parser.add_argument(
        "--mode",
        type=str,
        choices=list(AUTONOMY_MODES),
        default=None,
        help="Per-task autonomy mode: strict, balanced, or autonomous.",
    )
    parser.add_argument(
        "--api-tier",
        type=str,
        choices=list(API_TIERS),
        default=None,
        help="Routing API tier override: free, paid, or paid_priority.",
    )
    parser.add_argument(
        "--service-tier",
        type=str,
        choices=list(SERVICE_TIERS),
        default=None,
        help="Optional Interactions API service_tier: standard, priority, or flex.",
    )
    parser.add_argument(
        "--deep",
        action="store_true",
        help="Enable deep planning mode (high thinking / Carbon escalation on paid tiers).",
    )
    parser.add_argument(
        "--browser-profile",
        type=str,
        choices=["persistent", "isolated", "extension"],
        default=None,
        help="Playwright MCP browser profile mode: persistent, isolated, or extension.",
    )
    parser.add_argument("--no-local-fallback", action="store_true", help="Disable Ollama fallback.")
    args = parser.parse_args(argv)

    def _log_event(evt: Dict[str, Any]) -> None:
        if sys.stdout is not None:
            print(_format_cli_event(evt), flush=True)

    workspace_path = Path(args.workspace).expanduser().resolve() if args.workspace else Path.cwd().resolve()
    broker = CliPermissionBroker(
        auto_approve_safe=bool(args.auto_approve_safe),
        autonomy_mode=args.mode,
        interactive=False if args.non_interactive else None,
    )
    eff_tier = resolve_api_tier(args.api_tier)
    tier_p, tier_e = get_chains_for_tier(eff_tier, deep=bool(args.deep))
    if args.model and args.model.strip():
        override = args.model.strip()
        p_chain = tuple(dict.fromkeys([override, *tier_p]))
        e_chain = tuple(dict.fromkeys([override, *tier_e]))
    else:
        p_chain = None
        e_chain = None
    runner = TaskRunner(
        planner_chain=p_chain,
        executor_chain=e_chain,
        workspace_dir=workspace_path,
        enable_browser=bool(args.enable_browser),
        enable_uia=bool(args.enable_uia),
        enable_vision=bool(args.enable_vision),
        autonomy_mode=args.mode,
        api_tier=eff_tier,
        service_tier=args.service_tier,
        deep=bool(args.deep),
        browser_profile_mode=args.browser_profile,
        permission_broker=broker,
        max_replans=args.max_replans,
        enable_local_fallback=not args.no_local_fallback,
        on_event=_log_event,
    )

    try:
        if args.goal:
            out = runner.start_task(args.goal)
        elif args.resume:
            out = runner.resume_task(args.resume)
        elif args.pause:
            out = runner.pause_task(args.pause)
        else:
            out = runner.get_task_status(args.status) or {"error": f"Task not found: {args.status}"}
    finally:
        runner.close()

    ts = datetime.now().strftime("%H:%M:%S")
    if isinstance(out, dict) and "task_id" in out and sys.stdout is not None:
        print(
            f"[{ts}] [SUMMARY] task_id={out['task_id']} status={out.get('status')} "
            f"model={out.get('active_model') or '-'} steps={len(out.get('steps') or [])} "
            f"tokens={int(out.get('input_tokens') or 0)}in/{int(out.get('cached_input_tokens') or 0)}cached/{int(out.get('output_tokens') or 0)}out "
            f"cost=${float(out.get('estimated_cost_usd') or 0.0):.6f}",
            flush=True,
        )
    if sys.stdout is not None:
        print(json.dumps(out, indent=2, ensure_ascii=False, default=str), flush=True)
    return 0 if isinstance(out, dict) and out.get("status") not in ("failed", None) else 1


if __name__ == "__main__":
    sys.exit(_cli_main())


__all__ = [
    "DEFAULT_MAX_REPLANS",
    "DEFAULT_MAX_STEP_ATTEMPTS",
    "DEFAULT_MAX_TOOL_ROUNDS",
    "DEFAULT_MAX_TOTAL_STEPS",
    "TRANSIENT_503_RETRY_DELAY_S",
    "TRANSIENT_COOLDOWN_S",
    "OLLAMA_HEALTH_CHECK_TIMEOUT_S",
    "OLLAMA_COLD_LOAD_TIMEOUT_S",
    "MissingToolError",
    "PlanStep",
    "PlanOutput",
    "VerificationOutput",
    "TaskRunner",
    "clear_model_cooldowns",
    "extract_final_output",
    "start_task",
    "resume_task",
    "pause_task",
    "get_task_status",
]
