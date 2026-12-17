"""Structured JSONL Flight Recorder for JARVIS runtime diagnostics.

Captures every decision pipeline step with a shared `turn_id` and timestamp into
`JARVIS_DATA_DIR / flight_recorder.jsonl`, auto-rotating at 10 MB while redacting
all secrets and sensitive credential fields.
"""

from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Dict, Optional

from jarvis.core import paths
from jarvis.security.secrets_manager import redact_secrets

_LOG = logging.getLogger(__name__)

MAX_FLIGHT_BYTES = 10 * 1024 * 1024  # 10 MB auto-rotation threshold
_MAX_STR_LEN = 1200

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:api[_-]?key|secret|token|password|passwd|auth(?:orization)?|oauth|"
    r"credential|private[_-]?key|app[_-]?pw|access[_-]?key|secret[_-]?key)"
)

_CURRENT_TURN_ID: ContextVar[str] = ContextVar("jarvis_flight_turn_id", default="")


def _resolve_flight_path() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    if override:
        return Path(override) / "flight_recorder.jsonl"
    return paths.DATA_DIR / "flight_recorder.jsonl"


def sanitize_value(value: Any, *, key_name: str = "", depth: int = 0) -> Any:
    """Recursively redact sensitive keys, API key patterns, and oversized blobs."""
    if depth > 6:
        return "[...]"

    if key_name and _SENSITIVE_KEY_RE.search(key_name):
        if value in (None, "", [], {}):
            return value
        return "[REDACTED]"

    if isinstance(value, dict):
        return {
            str(k): sanitize_value(v, key_name=str(k), depth=depth + 1)
            for k, v in value.items()
        }

    if isinstance(value, (list, tuple)):
        return [sanitize_value(item, depth=depth + 1) for item in list(value)[:30]]

    if isinstance(value, (bool, int, float)) or value is None:
        return value

    text = redact_secrets(str(value))
    if len(text) > _MAX_STR_LEN:
        return text[:_MAX_STR_LEN] + "...[truncated]"
    return text


def new_turn_id() -> str:
    """Return a short unique turn identifier."""
    return f"turn_{secrets.token_hex(5)}"


def get_current_turn_id() -> str:
    """Return the active context turn_id, or empty string if none is bound."""
    return _CURRENT_TURN_ID.get() or ""


def set_current_turn_id(turn_id: str) -> None:
    """Bind `turn_id` to the current execution context."""
    _CURRENT_TURN_ID.set(str(turn_id or "").strip())


def begin_turn(turn_id: Optional[str] = None) -> str:
    """Start and bind a fresh `turn_id` in the active context."""
    tid = str(turn_id or "").strip() or new_turn_id()
    _CURRENT_TURN_ID.set(tid)
    return tid


def end_turn() -> None:
    """Clear the bound `turn_id` from the current execution context."""
    _CURRENT_TURN_ID.set("")


class FlightRecorder:
    """Thread-safe JSONL trace recorder with 10 MB rotation and secret redaction."""

    def __init__(
        self,
        log_path: Optional[Path] = None,
        max_bytes: int = MAX_FLIGHT_BYTES,
        max_backups: int = 3,
    ) -> None:
        self._explicit_path = Path(log_path) if log_path is not None else None
        self.max_bytes = max(1024, int(max_bytes))
        self.max_backups = max(1, int(max_backups))
        self._lock = threading.Lock()
        self._fallback_turn_id: str = ""

    def get_log_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return _resolve_flight_path()

    def _rotate_if_needed(self, log_path: Path, incoming_bytes: int) -> None:
        if not log_path.exists():
            return
        try:
            cur_size = log_path.stat().st_size
        except OSError:
            return
        if (cur_size + incoming_bytes) <= self.max_bytes:
            return

        # Shift backups: .2 -> .3, .1 -> .2, active -> .1
        for idx in range(self.max_backups, 1, -1):
            src = Path(f"{log_path}.{idx - 1}")
            dst = Path(f"{log_path}.{idx}")
            if src.exists():
                try:
                    os.replace(src, dst)
                except OSError:
                    pass
        first_backup = Path(f"{log_path}.1")
        try:
            os.replace(log_path, first_backup)
        except OSError as exc:
            _LOG.warning("FlightRecorder rotation warning: %s", exc)

    def _resolve_turn_id(self, turn_id: Optional[str]) -> str:
        explicit = str(turn_id or "").strip()
        if explicit:
            return explicit
        ctx_tid = get_current_turn_id()
        if ctx_tid:
            return ctx_tid
        if self._fallback_turn_id:
            return self._fallback_turn_id
        return "turn_unscoped"

    def log_event(
        self,
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        turn_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Write one sanitized event record to `flight_recorder.jsonl`."""
        from jarvis.core.reset import is_factory_resetting
        if is_factory_resetting():
            return {"event": str(event_type or "").strip() or "unknown", "skipped": "factory_resetting"}
        now_dt = datetime.now().astimezone()
        record: Dict[str, Any] = {
            "ts": now_dt.isoformat(timespec="milliseconds"),
            "epoch": round(time.time(), 3),
            "turn_id": self._resolve_turn_id(turn_id),
            "event": str(event_type or "").strip() or "unknown",
        }
        if isinstance(payload, dict):
            sanitized = sanitize_value(payload)
            for k, v in sanitized.items():
                if k not in ("ts", "epoch", "turn_id", "event"):
                    record[k] = v

        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        line_bytes = line.encode("utf-8")
        log_path = self.get_log_path()

        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                self._rotate_if_needed(log_path, len(line_bytes))
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(line)
        except Exception as exc:
            _LOG.warning("Failed to write flight recorder %s: %s", log_path, exc)

        return record

    def record_stt_transcript(
        self,
        raw_text: str,
        *,
        filtered_text: str = "",
        confidence: Optional[float] = None,
        audio_rms: Optional[float] = None,
        dropped_reason: Optional[str] = None,
        source: str = "offline_stt",
        turn_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.log_event(
            "stt_transcript",
            {
                "raw_text": str(raw_text or ""),
                "filtered_text": str(filtered_text or ""),
                "confidence": round(float(confidence), 4) if confidence is not None else None,
                "audio_rms": round(float(audio_rms), 6) if audio_rms is not None else None,
                "dropped_reason": dropped_reason,
                "source": source,
            },
            turn_id=turn_id,
        )

    def record_gesture_event(
        self,
        gesture: str,
        *,
        confidence: Optional[float] = None,
        accepted: bool = False,
        reason: str = "",
        action: str = "",
        mode: str = "",
        turn_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.log_event(
            "gesture_event",
            {
                "gesture": str(gesture or ""),
                "confidence": round(float(confidence), 4) if confidence is not None else None,
                "accepted": bool(accepted),
                "status": "accepted" if accepted else "debounced",
                "reason": reason,
                "action": action,
                "mode": mode,
            },
            turn_id=turn_id,
        )

    def record_llm_tool_call(
        self,
        tool: str,
        args: Optional[Dict[str, Any]] = None,
        *,
        source: str = "llm",
        turn_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.log_event(
            "llm_tool_call",
            {
                "tool": str(tool or ""),
                "args": dict(args) if isinstance(args, dict) else {},
                "source": source,
            },
            turn_id=turn_id,
        )

    def record_permission_decision(
        self,
        tool: str,
        *,
        tier: str,
        approved: bool,
        source: str,
        reason: str = "",
        target: str = "",
        turn_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.log_event(
            "permission_decision",
            {
                "tool": str(tool or ""),
                "tier": str(tier or ""),
                "approved": bool(approved),
                "decision": "approved" if approved else "denied",
                "source": str(source or ""),
                "reason": str(reason or ""),
                "target": str(target or ""),
            },
            turn_id=turn_id,
        )

    def record_tool_result(
        self,
        tool: str,
        *,
        status: str,
        duration_ms: int = 0,
        error: Optional[str] = None,
        turn_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.log_event(
            "tool_result",
            {
                "tool": str(tool or ""),
                "status": str(status or ""),
                "duration_ms": max(0, int(duration_ms)),
                "error": str(error) if error else None,
            },
            turn_id=turn_id,
        )

    def record_tts_output(
        self,
        text: str,
        *,
        engine: str = "tts",
        turn_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self.log_event(
            "tts_output",
            {
                "text": str(text or ""),
                "engine": str(engine or "tts"),
            },
            turn_id=turn_id,
        )


_RECORDER_LOCK = threading.Lock()
_DEFAULT_RECORDER: Optional[FlightRecorder] = None


def get_flight_recorder() -> FlightRecorder:
    """Return the process-wide FlightRecorder singleton."""
    global _DEFAULT_RECORDER
    with _RECORDER_LOCK:
        if _DEFAULT_RECORDER is None:
            _DEFAULT_RECORDER = FlightRecorder()
        return _DEFAULT_RECORDER


def set_flight_recorder(recorder: Optional[FlightRecorder]) -> None:
    """Install or clear the process-wide FlightRecorder singleton (primarily for tests)."""
    global _DEFAULT_RECORDER
    with _RECORDER_LOCK:
        _DEFAULT_RECORDER = recorder


def record_stt_transcript(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return get_flight_recorder().record_stt_transcript(*args, **kwargs)


def record_gesture_event(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return get_flight_recorder().record_gesture_event(*args, **kwargs)


def record_llm_tool_call(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return get_flight_recorder().record_llm_tool_call(*args, **kwargs)


def record_permission_decision(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return get_flight_recorder().record_permission_decision(*args, **kwargs)


def record_tool_result(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return get_flight_recorder().record_tool_result(*args, **kwargs)


def record_tts_output(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return get_flight_recorder().record_tts_output(*args, **kwargs)


__all__ = [
    "MAX_FLIGHT_BYTES",
    "FlightRecorder",
    "sanitize_value",
    "new_turn_id",
    "begin_turn",
    "end_turn",
    "get_current_turn_id",
    "set_current_turn_id",
    "get_flight_recorder",
    "set_flight_recorder",
    "record_stt_transcript",
    "record_gesture_event",
    "record_llm_tool_call",
    "record_permission_decision",
    "record_tool_result",
    "record_tts_output",
]
