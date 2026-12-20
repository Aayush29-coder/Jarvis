"""Checkpointed SQLite Task Ledger for Jarvis's General Autonomous Task Engine.

Stores autonomous task state inside Jarvis's existing SQLite database
(``paths.DB_PATH``, WAL mode, app data dir) with two tables:
  - ``tasks``
  - ``task_steps``

Every planned step, tool execution, and verification check is committed
immediately so crashes, API outages, expired ``previous_interaction_id``
windows (Free Tier 1-day retention), cross-model failovers, or manual pauses
can resume cleanly from the next unverified step without repeating verified work.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import uuid
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence

from jarvis.core import paths
from jarvis.security.secrets_manager import redact_secrets

TASK_STATUSES = frozenset({"pending", "running", "paused", "completed", "failed"})
STEP_STATUSES = frozenset({"pending", "running", "verified", "failed", "skipped"})

_UNSET: Any = object()
_DEFAULT_STORE_LOCK = threading.Lock()
_DEFAULT_STORE: Optional["CheckpointStore"] = None

_DATA_URI_BLOB_RE = re.compile(
    r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{120,}",
    re.IGNORECASE,
)
_JSON_B64_FIELD_RE = re.compile(
    r'("(?:image_base64|base64|image_b64|b64_image|raw_image|screenshot_b64|data)"\s*:\s*")([A-Za-z0-9+/=]{256,})(")',
    re.IGNORECASE,
)
_LONG_B64_RUN_RE = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/]{1024,}={0,2}(?![A-Za-z0-9+/=_-])")


def strip_base64_blobs(text: str) -> str:
    """Replace embedded base64 image payloads with compact placeholders to prevent SQLite bloat."""
    raw = str(text or "")
    if not raw or len(raw) < 120:
        return raw
    cleaned = _DATA_URI_BLOB_RE.sub(
        lambda m: f"[image_data_uri_omitted:{len(m.group(0))}chars]",
        raw,
    )
    cleaned = _JSON_B64_FIELD_RE.sub(
        lambda m: f"{m.group(1)}[base64_omitted:{len(m.group(2))}chars]{m.group(3)}",
        cleaned,
    )
    if len(cleaned) >= 1024:
        cleaned = _LONG_B64_RUN_RE.sub(
            lambda m: f"[base64_omitted:{len(m.group(0))}chars]",
            cleaned,
        )
    return cleaned


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _resolve_default_db_path() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    if override:
        return Path(override) / "jarvis_memory.db"
    return paths.DB_PATH


class CheckpointStore:
    """Thread-safe WAL SQLite store for durable autonomous task checkpoints."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._explicit_db_path = Path(db_path) if db_path is not None else None
        self._tls = threading.local()
        self._init_lock = threading.Lock()
        self._initialized_paths: set[str] = set()

    @property
    def db_path(self) -> Path:
        return self._explicit_db_path if self._explicit_db_path is not None else _resolve_default_db_path()

    def _get_conn(self) -> sqlite3.Connection:
        target = self.db_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target_str = str(target.resolve())

        conn: Optional[sqlite3.Connection] = getattr(self._tls, "conn", None)
        conn_path: Optional[str] = getattr(self._tls, "db_path", None)

        if conn is not None and conn_path != target_str:
            try:
                conn.close()
            except Exception:
                pass
            conn = None

        if conn is None:
            conn = sqlite3.connect(
                target_str,
                check_same_thread=False,
                timeout=10.0,
                isolation_level=None,
            )
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.row_factory = sqlite3.Row
            self._tls.conn = conn
            self._tls.db_path = target_str
            try:
                from jarvis.core.reset import register_sqlite_connection
                register_sqlite_connection(conn)
            except Exception:
                pass

        if target_str not in self._initialized_paths:
            with self._init_lock:
                if target_str not in self._initialized_paths:
                    self._init_schema(conn)
                    self._initialized_paths.add(target_str)
        return conn

    @contextmanager
    def _write_tx(self, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        """Run a write transaction with ``BEGIN IMMEDIATE`` and automatic rollback on error."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        with self._write_tx(conn):
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'running', 'paused', 'completed', 'failed')),
                    active_model TEXT NOT NULL DEFAULT '',
                    last_interaction_id TEXT DEFAULT NULL,
                    plan_json TEXT NOT NULL DEFAULT '[]',
                    current_step_index INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error_summary TEXT NOT NULL DEFAULT '',
                    final_output TEXT NOT NULL DEFAULT '',
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                    replans_used INTEGER NOT NULL DEFAULT 0,
                    options_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            # Idempotent migration for existing SQLite databases created before new columns existed.
            existing_task_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            migrations = (
                ("final_output", "TEXT NOT NULL DEFAULT ''"),
                ("input_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("cached_input_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("output_tokens", "INTEGER NOT NULL DEFAULT 0"),
                ("estimated_cost_usd", "REAL NOT NULL DEFAULT 0.0"),
                ("replans_used", "INTEGER NOT NULL DEFAULT 0"),
                ("options_json", "TEXT NOT NULL DEFAULT '{}'"),
            )
            for col_name, col_def in migrations:
                if col_name not in existing_task_cols:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_def}")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    step_index INTEGER NOT NULL,
                    description TEXT NOT NULL,
                    phase TEXT NOT NULL DEFAULT 'act',
                    tool_name TEXT NOT NULL DEFAULT '',
                    tool_args_json TEXT NOT NULL DEFAULT '{}',
                    expected_postcondition TEXT NOT NULL DEFAULT '',
                    actual_result TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'running', 'verified', 'failed', 'skipped')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    model_used TEXT NOT NULL DEFAULT '',
                    thinking_level TEXT NOT NULL DEFAULT '',
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_task_steps_task_idx ON task_steps(task_id, step_index)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_status_updated ON tasks(status, updated_at DESC)"
            )

    def close(self) -> None:
        """Close the current thread's SQLite connection (used on shutdown / test teardown)."""
        conn: Optional[sqlite3.Connection] = getattr(self._tls, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._tls.conn = None
            self._tls.db_path = None

    @staticmethod
    def _row_to_task(row: sqlite3.Row, steps: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        plan_raw = str(row["plan_json"] or "[]")
        try:
            plan = json.loads(plan_raw)
            if not isinstance(plan, list):
                plan = []
        except Exception:
            plan = []
        keys = set(row.keys())
        opts_raw = str(row["options_json"] or "{}") if "options_json" in keys else "{}"
        try:
            opts = json.loads(opts_raw)
            if not isinstance(opts, dict):
                opts = {}
        except Exception:
            opts = {}
        data: Dict[str, Any] = {
            "task_id": str(row["task_id"]),
            "goal": str(row["goal"]),
            "status": str(row["status"]),
            "active_model": str(row["active_model"] or ""),
            "last_interaction_id": row["last_interaction_id"],
            "plan_json": plan_raw,
            "plan": plan,
            "current_step_index": int(row["current_step_index"] or 0),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "error_summary": str(row["error_summary"] or ""),
            "final_output": str(row["final_output"] or "") if "final_output" in keys else "",
            "input_tokens": int(row["input_tokens"] or 0) if "input_tokens" in keys else 0,
            "cached_input_tokens": int(row["cached_input_tokens"] or 0) if "cached_input_tokens" in keys else 0,
            "output_tokens": int(row["output_tokens"] or 0) if "output_tokens" in keys else 0,
            "estimated_cost_usd": float(row["estimated_cost_usd"] or 0.0) if "estimated_cost_usd" in keys else 0.0,
            "replans_used": int(row["replans_used"] or 0) if "replans_used" in keys else 0,
            "options_json": opts_raw,
            "options": opts,
        }
        if steps is not None:
            data["steps"] = steps
        return data

    @staticmethod
    def _row_to_step(row: sqlite3.Row) -> Dict[str, Any]:
        args_raw = str(row["tool_args_json"] or "{}")
        try:
            tool_args = json.loads(args_raw)
            if not isinstance(tool_args, dict):
                tool_args = {}
        except Exception:
            tool_args = {}
        return {
            "id": int(row["id"]),
            "task_id": str(row["task_id"]),
            "step_index": int(row["step_index"]),
            "description": str(row["description"]),
            "phase": str(row["phase"] or "act"),
            "tool_name": str(row["tool_name"] or ""),
            "tool_args_json": args_raw,
            "tool_args": tool_args,
            "expected_postcondition": str(row["expected_postcondition"] or ""),
            "actual_result": str(row["actual_result"] or ""),
            "status": str(row["status"]),
            "attempts": int(row["attempts"] or 0),
            "model_used": str(row["model_used"] or ""),
            "thinking_level": str(row["thinking_level"] or ""),
            "latency_ms": int(row["latency_ms"] or 0),
            "created_at": str(row["created_at"]),
        }

    def create_task(
        self,
        goal: str,
        *,
        active_model: str = "",
        task_id: Optional[str] = None,
        status: str = "pending",
        options: Optional[Mapping[str, Any]] = None,
        replans_used: int = 0,
    ) -> Dict[str, Any]:
        clean_goal = redact_secrets(str(goal or "").strip())
        if not clean_goal:
            raise ValueError("Task goal must not be empty.")
        if status not in TASK_STATUSES:
            raise ValueError(f"Invalid task status: {status!r}")
        tid = str(task_id or f"task_{uuid.uuid4().hex[:12]}").strip()
        now = _utc_now_iso()
        opts_json = redact_secrets(json.dumps(dict(options or {}), ensure_ascii=False, default=str))

        conn = self._get_conn()
        with self._write_tx(conn):
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, goal, status, active_model, last_interaction_id,
                    plan_json, current_step_index, created_at, updated_at, error_summary, final_output,
                    input_tokens, cached_input_tokens, output_tokens, estimated_cost_usd,
                    replans_used, options_json
                ) VALUES (?, ?, ?, ?, NULL, '[]', 0, ?, ?, '', '', 0, 0, 0, 0.0, ?, ?)
                """,
                (
                    tid,
                    clean_goal,
                    status,
                    str(active_model or ""),
                    now,
                    now,
                    max(0, int(replans_used or 0)),
                    opts_json,
                ),
            )
        return self.get_task(tid) or {}

    def get_task(self, task_id: str, *, include_steps: bool = True) -> Optional[Dict[str, Any]]:
        conn = self._get_conn()
        row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (str(task_id),)).fetchone()
        if row is None:
            return None
        steps = self.get_steps(task_id) if include_steps else None
        return self._row_to_task(row, steps=steps)

    def list_tasks(
        self,
        *,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        eff_limit = max(1, min(int(limit), 200))
        if status:
            if status not in TASK_STATUSES:
                raise ValueError(f"Invalid task status filter: {status!r}")
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status = ? ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (status, eff_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY updated_at DESC, rowid DESC LIMIT ?",
                (eff_limit,),
            ).fetchall()
        return [self._row_to_task(r, steps=self.get_steps(str(r["task_id"]))) for r in rows]

    def update_task(
        self,
        task_id: str,
        *,
        status: Optional[str] = None,
        active_model: Optional[str] = None,
        last_interaction_id: Any = _UNSET,
        plan: Optional[Sequence[Dict[str, Any]]] = None,
        current_step_index: Optional[int] = None,
        error_summary: Optional[str] = None,
        final_output: Optional[str] = None,
        replans_used: Optional[int] = None,
        options: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        updates: List[str] = ["updated_at = ?"]
        params: List[Any] = [_utc_now_iso()]

        if status is not None:
            if status not in TASK_STATUSES:
                raise ValueError(f"Invalid task status: {status!r}")
            updates.append("status = ?")
            params.append(status)
        if active_model is not None:
            updates.append("active_model = ?")
            params.append(str(active_model))
        if last_interaction_id is not _UNSET:
            updates.append("last_interaction_id = ?")
            params.append(None if last_interaction_id is None else str(last_interaction_id))
        if plan is not None:
            updates.append("plan_json = ?")
            params.append(redact_secrets(json.dumps(list(plan), ensure_ascii=False, default=str)))
        if current_step_index is not None:
            updates.append("current_step_index = ?")
            params.append(max(0, int(current_step_index)))
        if error_summary is not None:
            updates.append("error_summary = ?")
            params.append(redact_secrets(str(error_summary)))
        if final_output is not None:
            updates.append("final_output = ?")
            params.append(redact_secrets(str(final_output)))
        if replans_used is not None:
            updates.append("replans_used = ?")
            params.append(max(0, int(replans_used)))
        if options is not None:
            updates.append("options_json = ?")
            params.append(redact_secrets(json.dumps(dict(options), ensure_ascii=False, default=str)))

        params.append(str(task_id))
        conn = self._get_conn()
        with self._write_tx(conn):
            cur = conn.execute(f"UPDATE tasks SET {', '.join(updates)} WHERE task_id = ?", params)
            if cur.rowcount == 0:
                raise KeyError(f"Task not found: {task_id}")
        return self.get_task(task_id) or {}

    def add_task_usage(
        self,
        task_id: str,
        *,
        input_tokens: int = 0,
        cached_input_tokens: int = 0,
        output_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
    ) -> Dict[str, Any]:
        """Atomically accumulate token usage and estimated USD cost on a task row."""
        in_tok = max(0, int(input_tokens or 0))
        cached_tok = max(0, int(cached_input_tokens or 0))
        out_tok = max(0, int(output_tokens or 0))
        cost = max(0.0, float(estimated_cost_usd or 0.0))
        conn = self._get_conn()
        with self._write_tx(conn):
            cur = conn.execute(
                """
                UPDATE tasks
                SET input_tokens = input_tokens + ?,
                    cached_input_tokens = cached_input_tokens + ?,
                    output_tokens = output_tokens + ?,
                    estimated_cost_usd = ROUND(estimated_cost_usd + ?, 8),
                    updated_at = ?
                WHERE task_id = ?
                """,
                (in_tok, cached_tok, out_tok, cost, _utc_now_iso(), str(task_id)),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Task not found: {task_id}")
        return self.get_task(task_id, include_steps=False) or {}

    def clear_interaction_id(self, task_id: str) -> None:
        """Clear persisted ``last_interaction_id`` (e.g., on 400 expiry or model failover)."""
        conn = self._get_conn()
        with self._write_tx(conn):
            conn.execute(
                "UPDATE tasks SET last_interaction_id = NULL, updated_at = ? WHERE task_id = ?",
                (_utc_now_iso(), str(task_id)),
            )

    def get_steps(self, task_id: str) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM task_steps WHERE task_id = ? ORDER BY step_index ASC, id ASC",
            (str(task_id),),
        ).fetchall()
        return [self._row_to_step(r) for r in rows]

    def get_step(self, task_id: str, step_index: int) -> Optional[Dict[str, Any]]:
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM task_steps WHERE task_id = ? AND step_index = ? ORDER BY id DESC LIMIT 1",
            (str(task_id), int(step_index)),
        ).fetchone()
        return self._row_to_step(row) if row is not None else None

    def get_next_unverified_step(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Return the earliest step whose status is not ``verified`` or ``skipped``."""
        conn = self._get_conn()
        row = conn.execute(
            """
            SELECT * FROM task_steps
            WHERE task_id = ? AND status NOT IN ('verified', 'skipped')
            ORDER BY step_index ASC, id ASC
            LIMIT 1
            """,
            (str(task_id),),
        ).fetchone()
        return self._row_to_step(row) if row is not None else None

    def replace_plan(
        self,
        task_id: str,
        steps: Sequence[Dict[str, Any]],
        *,
        start_step_index: int = 0,
        preserve_verified: bool = True,
        active_model: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Persist an initial plan or replace unverified steps during re-planning.

        When ``preserve_verified=True`` and ``start_step_index > 0``, all existing
        ``verified``/``skipped`` steps strictly before ``start_step_index`` remain
        untouched in ``task_steps``, and the revised steps are appended starting at
        ``start_step_index``.
        """
        conn = self._get_conn()
        now = _utc_now_iso()
        start_idx = max(0, int(start_step_index))

        with self._write_tx(conn):
            if preserve_verified and start_idx > 0:
                preserved_rows = conn.execute(
                    """
                    SELECT * FROM task_steps
                    WHERE task_id = ? AND step_index < ? AND status IN ('verified', 'skipped')
                    ORDER BY step_index ASC, id ASC
                    """,
                    (str(task_id), start_idx),
                ).fetchall()
                preserved = [self._row_to_step(r) for r in preserved_rows]
                conn.execute(
                    """
                    DELETE FROM task_steps
                    WHERE task_id = ? AND (step_index >= ? OR status NOT IN ('verified', 'skipped'))
                    """,
                    (str(task_id), start_idx),
                )
                next_index = max((s["step_index"] for s in preserved), default=-1) + 1
            else:
                preserved = []
                conn.execute("DELETE FROM task_steps WHERE task_id = ?", (str(task_id),))
                next_index = 0

            full_plan: List[Dict[str, Any]] = [
                {
                    "step_index": s["step_index"],
                    "description": s["description"],
                    "phase": s["phase"],
                    "tool_name": s["tool_name"],
                    "tool_args": s["tool_args"],
                    "expected_postcondition": s["expected_postcondition"],
                }
                for s in preserved
            ]

            for offset, item in enumerate(steps):
                sidx = next_index + offset
                desc = redact_secrets(str(item.get("description") or "").strip())
                phase = str(item.get("phase") or "act").strip() or "act"
                tool_name = str(item.get("tool_name") or "").strip()
                raw_args = item.get("tool_args") if isinstance(item.get("tool_args"), dict) else {}
                if not raw_args and isinstance(item.get("tool_args_json"), str):
                    try:
                        loaded = json.loads(item["tool_args_json"])
                        if isinstance(loaded, dict):
                            raw_args = loaded
                    except Exception:
                        raw_args = {}
                args_json = redact_secrets(json.dumps(raw_args, ensure_ascii=False, default=str))
                expected = redact_secrets(str(item.get("expected_postcondition") or "").strip())
                conn.execute(
                    """
                    INSERT INTO task_steps (
                        task_id, step_index, description, phase, tool_name,
                        tool_args_json, expected_postcondition, actual_result,
                        status, attempts, model_used, thinking_level, latency_ms, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '', 'pending', 0, '', '', 0, ?)
                    """,
                    (str(task_id), sidx, desc, phase, tool_name, args_json, expected, now),
                )
                full_plan.append(
                    {
                        "step_index": sidx,
                        "description": desc,
                        "phase": phase,
                        "tool_name": tool_name,
                        "tool_args": raw_args,
                        "expected_postcondition": expected,
                    }
                )

            updates = ["plan_json = ?", "current_step_index = ?", "updated_at = ?"]
            params: List[Any] = [
                redact_secrets(json.dumps(full_plan, ensure_ascii=False, default=str)),
                next_index,
                now,
            ]
            if active_model is not None:
                updates.append("active_model = ?")
                params.append(str(active_model))
            params.append(str(task_id))

            cur = conn.execute(f"UPDATE tasks SET {', '.join(updates)} WHERE task_id = ?", params)
            if cur.rowcount == 0:
                raise KeyError(f"Task not found: {task_id}")
        return self.get_steps(task_id)

    def record_step_checkpoint(
        self,
        task_id: str,
        step_index: int,
        *,
        status: Optional[str] = None,
        description: Optional[str] = None,
        phase: Optional[str] = None,
        tool_name: Optional[str] = None,
        tool_args: Optional[Dict[str, Any]] = None,
        expected_postcondition: Optional[str] = None,
        actual_result: Optional[Any] = None,
        attempts: Optional[int] = None,
        increment_attempts: bool = False,
        model_used: Optional[str] = None,
        thinking_level: Optional[str] = None,
        latency_ms: Optional[int] = None,
        update_current_step: bool = True,
    ) -> Dict[str, Any]:
        """Persist a step-level checkpoint immediately to WAL SQLite."""
        conn = self._get_conn()
        with self._write_tx(conn):
            existing = conn.execute(
                "SELECT * FROM task_steps WHERE task_id = ? AND step_index = ? ORDER BY id DESC LIMIT 1",
                (str(task_id), int(step_index)),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Task step not found: task_id={task_id}, step_index={step_index}")

            updates: List[str] = []
            params: List[Any] = []

            if status is not None:
                if status not in STEP_STATUSES:
                    raise ValueError(f"Invalid step status: {status!r}")
                updates.append("status = ?")
                params.append(status)
            if description is not None:
                updates.append("description = ?")
                params.append(redact_secrets(str(description)))
            if phase is not None:
                updates.append("phase = ?")
                params.append(str(phase))
            if tool_name is not None:
                updates.append("tool_name = ?")
                params.append(str(tool_name))
            if tool_args is not None:
                updates.append("tool_args_json = ?")
                params.append(redact_secrets(json.dumps(tool_args, ensure_ascii=False, default=str)))
            if expected_postcondition is not None:
                updates.append("expected_postcondition = ?")
                params.append(redact_secrets(str(expected_postcondition)))
            if actual_result is not None:
                if isinstance(actual_result, str):
                    res_str = actual_result
                else:
                    try:
                        res_str = json.dumps(actual_result, ensure_ascii=False, default=str)
                    except Exception:
                        res_str = str(actual_result)
                updates.append("actual_result = ?")
                params.append(redact_secrets(strip_base64_blobs(res_str)))
            if attempts is not None:
                updates.append("attempts = ?")
                params.append(max(0, int(attempts)))
            elif increment_attempts:
                updates.append("attempts = attempts + 1")
            if model_used is not None:
                updates.append("model_used = ?")
                params.append(str(model_used))
            if thinking_level is not None:
                updates.append("thinking_level = ?")
                params.append(str(thinking_level))
            if latency_ms is not None:
                updates.append("latency_ms = ?")
                params.append(max(0, int(latency_ms)))

            if updates:
                params.append(int(existing["id"]))
                conn.execute(f"UPDATE task_steps SET {', '.join(updates)} WHERE id = ?", params)

            now = _utc_now_iso()
            if update_current_step:
                conn.execute(
                    "UPDATE tasks SET current_step_index = ?, updated_at = ? WHERE task_id = ?",
                    (max(0, int(step_index)), now, str(task_id)),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET updated_at = ? WHERE task_id = ?",
                    (now, str(task_id)),
                )
        return self.get_step(task_id, step_index) or {}

    def build_checkpoint_summary(
        self,
        task_id: str,
        *,
        current_failure: str = "",
        max_result_chars: int = 500,
    ) -> str:
        """Build a compact state replay summary from SQLite for expired-ID or failover recovery."""
        task = self.get_task(task_id, include_steps=True)
        if task is None:
            raise KeyError(f"Task not found: {task_id}")

        lines: List[str] = [
            f"TASK ID: {task['task_id']}",
            f"GOAL: {task['goal']}",
            f"STATUS: {task['status']}",
            f"CURRENT_STEP_INDEX: {task['current_step_index']}",
        ]
        steps: List[Dict[str, Any]] = task.get("steps") or []
        if steps:
            lines.append("PLAN & STEP CHECKPOINTS:")
            for s in steps:
                snippet = str(s.get("actual_result") or "").replace("\n", " ").strip()
                if len(snippet) > max_result_chars:
                    snippet = snippet[:max_result_chars].rstrip() + "..."
                line = (
                    f"  - Step {s['step_index']} [{s['status']}] "
                    f"(attempts={s['attempts']}): {s['description']} "
                    f"| expected: {s['expected_postcondition']}"
                )
                if s.get("tool_name"):
                    line += f" | tool: {s['tool_name']}"
                if snippet:
                    line += f" | actual: {snippet}"
                lines.append(line)
        else:
            lines.append("PLAN & STEP CHECKPOINTS: (no steps planned yet)")

        if current_failure:
            lines.append(f"CURRENT_FAILURE: {redact_secrets(str(current_failure).strip())}")
        elif task.get("error_summary"):
            lines.append(f"LAST_ERROR: {task['error_summary']}")

        return "\n".join(lines)


def get_checkpoint_store() -> CheckpointStore:
    """Return the process-wide default CheckpointStore."""
    global _DEFAULT_STORE
    with _DEFAULT_STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = CheckpointStore()
        return _DEFAULT_STORE


__all__ = [
    "TASK_STATUSES",
    "STEP_STATUSES",
    "CheckpointStore",
    "get_checkpoint_store",
    "strip_base64_blobs",
]
