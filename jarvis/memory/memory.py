"""
memory.py — Jarvis persistent memory engine
SQLite (crash-proof structured store) + ChromaDB (semantic vector store)
Backward-compatible with memory.json for migration; JSON file is kept as
a secondary backup for reminders/daily_plan via the existing watchdog path.
"""

from datetime import datetime, timedelta
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import psutil
from jarvis.tools.comms import fetch_wpn_notifications

# ---------------------------------------------------------------------------
# Paths  (resolved via jarvis.core.paths — no hardcoded drive paths here)
# ---------------------------------------------------------------------------
from jarvis.core.paths import (  # noqa: E402
    APP_DIR,
    CHROMA_DIR as _CHROMA_DIR,
    DATA_DIR,
    DB_PATH as _DB_PATH,
    MEMORY_JSON as _MEMORY_JSON,
)

# ---------------------------------------------------------------------------
# SQLite connection (thread-local so each thread gets its own connection)
# ---------------------------------------------------------------------------
_tls = threading.local()
_DB_INIT_LOCK = threading.Lock()
_DB_READY = False


def _get_conn() -> sqlite3.Connection:
    """Return a per-thread SQLite connection with WAL mode for crash safety."""
    if not getattr(_tls, "conn", None):
        conn = sqlite3.connect(str(_DB_PATH), check_same_thread=False, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.row_factory = sqlite3.Row
        _tls.conn = conn
        try:
            from jarvis.core.reset import register_sqlite_connection
            register_sqlite_connection(conn)
        except Exception:
            pass
    return _tls.conn


DEFAULT_LEGACY_SESSION_ID = "previous_chats"
DEFAULT_LEGACY_SESSION_TITLE = "Previous Chats"


def _now_ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def auto_title_from_text(text: str, max_len: int = 45) -> str:
    """Build a compact session title from the first user message (~45 chars)."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return "New Chat"
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[:max_len].rsplit(" ", 1)[0].strip()
    return (cut if len(cut) >= 12 else cleaned[:max_len].rstrip()) + "…"


def _migrate_chat_sessions(conn: sqlite3.Connection) -> None:
    """Safely ensure turns.session_id exists and backfill legacy orphan turns into chat_sessions."""
    cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(turns)").fetchall()
    }
    if "session_id" not in cols:
        conn.execute("ALTER TABLE turns ADD COLUMN session_id TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_turns_session_id ON turns(session_id, id)")

    now_ts = _now_ts()

    # Assign NULL / blank legacy orphan turns to a default "Previous Chats" session
    orphan_stats = conn.execute(
        "SELECT COUNT(*) AS cnt, MIN(timestamp) AS min_ts, MAX(timestamp) AS max_ts "
        "FROM turns WHERE session_id IS NULL OR TRIM(session_id) = ''"
    ).fetchone()
    if orphan_stats and int(orphan_stats["cnt"] or 0) > 0:
        min_ts = str(orphan_stats["min_ts"] or now_ts)
        max_ts = str(orphan_stats["max_ts"] or min_ts)
        conn.execute(
            "INSERT OR IGNORE INTO chat_sessions(id, title, created_at, updated_at, mode) "
            "VALUES(?, ?, ?, ?, ?)",
            (DEFAULT_LEGACY_SESSION_ID, DEFAULT_LEGACY_SESSION_TITLE, min_ts, max_ts, "cloud"),
        )
        conn.execute(
            "UPDATE turns SET session_id = ? WHERE session_id IS NULL OR TRIM(session_id) = ''",
            (DEFAULT_LEGACY_SESSION_ID,),
        )

    # Ensure any pre-existing non-empty session_ids also have chat_sessions rows so nothing is hidden
    missing_sids = conn.execute(
        "SELECT t.session_id, MIN(t.timestamp) AS min_ts, MAX(t.timestamp) AS max_ts "
        "FROM turns t "
        "LEFT JOIN chat_sessions cs ON cs.id = t.session_id "
        "WHERE cs.id IS NULL AND t.session_id IS NOT NULL AND TRIM(t.session_id) != '' "
        "GROUP BY t.session_id"
    ).fetchall()
    for row in missing_sids:
        sid = str(row["session_id"])
        min_ts = str(row["min_ts"] or now_ts)
        max_ts = str(row["max_ts"] or min_ts)
        first_u = conn.execute(
            "SELECT user_text FROM turns WHERE session_id = ? AND TRIM(user_text) != '' ORDER BY id ASC LIMIT 1",
            (sid,),
        ).fetchone()
        title = (
            DEFAULT_LEGACY_SESSION_TITLE
            if sid == DEFAULT_LEGACY_SESSION_ID
            else (auto_title_from_text(first_u["user_text"]) if first_u else DEFAULT_LEGACY_SESSION_TITLE)
        )
        conn.execute(
            "INSERT OR IGNORE INTO chat_sessions(id, title, created_at, updated_at, mode) "
            "VALUES(?, ?, ?, ?, ?)",
            (sid, title, min_ts, max_ts, "cloud"),
        )
    conn.commit()


def _init_sqlite():
    """Create all tables and migrate memory.json / legacy turns on first boot."""
    global _DB_READY
    with _DB_INIT_LOCK:
        if _DB_READY:
            return
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        conn = _get_conn()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS chat_sessions (
                id          TEXT PRIMARY KEY,
                title       TEXT NOT NULL DEFAULT 'New Chat',
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                mode        TEXT NOT NULL DEFAULT 'cloud'
            );
            CREATE INDEX IF NOT EXISTS idx_chat_sessions_updated ON chat_sessions(updated_at DESC);

            CREATE TABLE IF NOT EXISTS turns (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id  TEXT    NOT NULL,
                timestamp   TEXT    NOT NULL,
                user_text   TEXT    NOT NULL DEFAULT '',
                jarvis_text TEXT    NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_turns_ts     ON turns(timestamp);

            CREATE TABLE IF NOT EXISTS facts (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                key         TEXT    NOT NULL,
                value       TEXT    NOT NULL DEFAULT '',
                source      TEXT    NOT NULL DEFAULT 'manual',
                updated_at  TEXT    NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_facts_key ON facts(key);

            CREATE TABLE IF NOT EXISTS reminders (
                id                  TEXT PRIMARY KEY,
                title               TEXT NOT NULL,
                recurrence          TEXT NOT NULL DEFAULT 'once',
                due_at              TEXT NOT NULL DEFAULT '',
                time_hhmm           TEXT NOT NULL DEFAULT '',
                triggered           INTEGER NOT NULL DEFAULT 0,
                last_triggered_date TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS daily_plan (
                id                  TEXT PRIMARY KEY,
                time_slot           TEXT NOT NULL,
                end_time            TEXT NOT NULL DEFAULT '',
                task                TEXT NOT NULL,
                remind              INTEGER NOT NULL DEFAULT 1,
                last_triggered_date TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS user_profile (
                section     TEXT NOT NULL,
                key         TEXT NOT NULL,
                value       TEXT NOT NULL,
                PRIMARY KEY (section, key)
            );

            CREATE TABLE IF NOT EXISTS chat_summaries (
                session_id  TEXT PRIMARY KEY,
                title       TEXT NOT NULL DEFAULT '',
                summary     TEXT NOT NULL DEFAULT '',
                updated_at  TEXT NOT NULL,
                turn_count  INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_chat_summaries_updated ON chat_summaries(updated_at DESC);

            CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
                user_text,
                jarvis_text,
                session_id UNINDEXED,
                turn_id UNINDEXED,
                timestamp UNINDEXED,
                tokenize='porter unicode61'
            );

            CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
                INSERT INTO turns_fts(rowid, user_text, jarvis_text, session_id, turn_id, timestamp)
                VALUES (new.id, new.user_text, new.jarvis_text, new.session_id, new.id, new.timestamp);
            END;

            CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
                DELETE FROM turns_fts WHERE rowid = old.id;
            END;

            CREATE TRIGGER IF NOT EXISTS turns_au AFTER UPDATE ON turns BEGIN
                DELETE FROM turns_fts WHERE rowid = old.id;
                INSERT INTO turns_fts(rowid, user_text, jarvis_text, session_id, turn_id, timestamp)
                VALUES (new.id, new.user_text, new.jarvis_text, new.session_id, new.id, new.timestamp);
            END;

            CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
                key,
                value,
                source,
                updated_at UNINDEXED,
                tokenize='porter unicode61'
            );

            CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
                INSERT INTO facts_fts(rowid, key, value, source, updated_at)
                VALUES (new.id, new.key, new.value, new.source, new.updated_at);
            END;

            CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
                DELETE FROM facts_fts WHERE rowid = old.id;
            END;

            CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON facts BEGIN
                DELETE FROM facts_fts WHERE rowid = old.id;
                INSERT INTO facts_fts(rowid, key, value, source, updated_at)
                VALUES (new.id, new.key, new.value, new.source, new.updated_at);
            END;
            """
        )
        conn.commit()
        _migrate_chat_sessions(conn)
        _migrate_json()
        _migrate_chat_sessions(conn)
        _backfill_turns_fts(conn)
        _backfill_facts_fts(conn)
        _DB_READY = True


def _backfill_turns_fts(conn: sqlite3.Connection) -> None:
    """Idempotently index any pre-existing turns rows missing from turns_fts."""
    try:
        conn.execute(
            "INSERT INTO turns_fts(rowid, user_text, jarvis_text, session_id, turn_id, timestamp) "
            "SELECT id, user_text, jarvis_text, COALESCE(session_id, ''), id, timestamp "
            "FROM turns "
            "WHERE id NOT IN (SELECT rowid FROM turns_fts)"
        )
        conn.commit()
    except Exception as exc:
        logging.warning("turns_fts backfill warning: %s", exc)


def _backfill_facts_fts(conn: sqlite3.Connection) -> None:
    """Idempotently index any pre-existing facts rows missing from facts_fts."""
    try:
        conn.execute(
            "INSERT INTO facts_fts(rowid, key, value, source, updated_at) "
            "SELECT id, key, value, source, updated_at "
            "FROM facts "
            "WHERE id NOT IN (SELECT rowid FROM facts_fts)"
        )
        conn.commit()
    except Exception as exc:
        logging.warning("facts_fts backfill warning: %s", exc)


def _migrate_json():
    """One-time migration from DATA_DIR/memory.json (or APP_DIR fallback) → SQLite. Idempotent."""
    migrated_flag = DATA_DIR / ".memory_migrated"
    if migrated_flag.exists():
        return
    # Prefer DATA_DIR copy, fall back to APP_DIR sibling (old layout)
    candidates = [_MEMORY_JSON, APP_DIR / "memory.json"]
    mem_path = next((p for p in candidates if p.exists()), None)
    if mem_path is None:
        migrated_flag.touch()
        return
    try:
        with open(mem_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        logging.warning("memory.py: could not read %s for migration: %s", mem_path, exc)
        migrated_flag.touch()
        return

    conn = _get_conn()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")

    # --- user_profile ---
    profile = data.get("user_profile", {})
    for section, kv in profile.items():
        if isinstance(kv, dict):
            for k, v in kv.items():
                conn.execute(
                    "INSERT OR REPLACE INTO user_profile(section, key, value) VALUES(?,?,?)",
                    (str(section), str(k), str(v)),
                )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO user_profile(section, key, value) VALUES(?,?,?)",
                ("general", str(section), str(kv)),
            )

    # --- notes → facts ---
    for key, val in data.get("notes", {}).items():
        value = val.get("value", str(val)) if isinstance(val, dict) else str(val)
        updated = val.get("updated_at", stamp) if isinstance(val, dict) else stamp
        conn.execute(
            "INSERT OR IGNORE INTO facts(key, value, source, updated_at) VALUES(?,?,?,?)",
            (str(key), str(value), "note", str(updated)),
        )

    # --- auto_memories → facts ---
    for m in data.get("auto_memories", []):
        fact = m.get("fact", str(m)) if isinstance(m, dict) else str(m)
        learned = m.get("learned_at", stamp) if isinstance(m, dict) else stamp
        key = f"auto:{fact[:60]}"
        conn.execute(
            "INSERT OR IGNORE INTO facts(key, value, source, updated_at) VALUES(?,?,?,?)",
            (key, fact, "auto", learned),
        )

    # --- reminders ---
    for r in data.get("reminders", []):
        conn.execute(
            """INSERT OR IGNORE INTO reminders
               (id, title, recurrence, due_at, time_hhmm, triggered, last_triggered_date)
               VALUES(?,?,?,?,?,?,?)""",
            (
                str(r.get("id", f"rem_{int(time.time()*1000)%1000000}")),
                str(r.get("title", "")),
                str(r.get("recurrence", "once")),
                str(r.get("due_at", "")),
                str(r.get("time_hhmm", "")),
                int(bool(r.get("triggered", False))),
                str(r.get("last_triggered_date", "")),
            ),
        )

    # --- daily_plan ---
    for b in data.get("daily_plan", []):
        conn.execute(
            """INSERT OR IGNORE INTO daily_plan
               (id, time_slot, end_time, task, remind, last_triggered_date)
               VALUES(?,?,?,?,?,?)""",
            (
                str(b.get("id", f"plan_{int(time.time())%100000}")),
                str(b.get("time", "")),
                str(b.get("end_time", "")),
                str(b.get("task", "")),
                int(bool(b.get("remind", True))),
                str(b.get("last_triggered_date", "")),
            ),
        )

    # --- recent_sessions → turns ---
    for sess in data.get("recent_sessions", []):
        sid = str(sess.get("session_id", "legacy"))
        for turn in sess.get("turns", []):
            ts = f"{datetime.now().strftime('%Y-%m-%d')} {turn.get('time', '00:00')}"
            conn.execute(
                "INSERT INTO turns(session_id, timestamp, user_text, jarvis_text) VALUES(?,?,?,?)",
                (sid, ts, str(turn.get("user", "")), str(turn.get("jarvis", ""))),
            )

    conn.commit()
    migrated_flag.touch()
    logging.info("memory.py: Migrated %s → SQLite successfully.", mem_path)


# ---------------------------------------------------------------------------
# ChromaDB singleton
# ---------------------------------------------------------------------------
_chroma_client = None
_chroma_ef = None
_chroma_collection = None
_chroma_lock = threading.Lock()


def get_chroma_client():
    """Return shared (PersistentClient, DefaultEmbeddingFunction, threading.Lock)."""
    global _chroma_client, _chroma_ef
    if _chroma_client is not None and _chroma_ef is not None:
        return _chroma_client, _chroma_ef, _chroma_lock
    with _chroma_lock:
        if _chroma_client is None or _chroma_ef is None:
            import chromadb
            from chromadb.utils.embedding_functions import DefaultEmbeddingFunction

            _CHROMA_DIR.mkdir(parents=True, exist_ok=True)
            _chroma_client = chromadb.PersistentClient(path=str(_CHROMA_DIR))
            _chroma_ef = DefaultEmbeddingFunction()
    return _chroma_client, _chroma_ef, _chroma_lock


def _get_chroma():
    """Lazy-init ChromaDB PersistentClient with the local all-MiniLM-L6-v2 ONNX embedder (0 API tokens)."""
    global _chroma_collection
    if _chroma_collection is not None:
        return _chroma_collection
    try:
        client, ef, lock = get_chroma_client()
        with lock:
            if _chroma_collection is None:
                _chroma_collection = client.get_or_create_collection(
                    name="jarvis_memories",
                    embedding_function=ef,
                    metadata={"hnsw:space": "cosine"},
                )
    except Exception as exc:
        logging.error("ChromaDB init failed: %s", exc)
        _chroma_collection = None
    return _chroma_collection


# ---------------------------------------------------------------------------
# Boot init (called once at import time)
# ---------------------------------------------------------------------------
_init_sqlite()
# Lazy: ChromaDB initializes on first use to avoid slowing startup


# ===========================================================================
# PUBLIC API
# ===========================================================================

def create_chat_session(
    title: str = "New Chat",
    mode: str = "cloud",
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a persistent chat session row and return its metadata."""
    from jarvis.core.reset import is_factory_resetting
    if is_factory_resetting():
        return {"id": "", "title": title, "created_at": "", "updated_at": "", "mode": mode, "message_count": 0}
    _init_sqlite()
    sid = (session_id or f"chat_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}").strip()
    eff_mode = "local" if str(mode or "").strip().lower() == "local" else "cloud"
    clean_title = re.sub(r"\s+", " ", (title or "New Chat").strip())[:120] or "New Chat"
    ts = _now_ts()
    conn = _get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO chat_sessions(id, title, created_at, updated_at, mode) VALUES(?,?,?,?,?)",
        (sid, clean_title, ts, ts, eff_mode),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id, title, created_at, updated_at, mode FROM chat_sessions WHERE id=?",
        (sid,),
    ).fetchone()
    return {**dict(row), "message_count": 0}


def ensure_chat_session(
    session_id: Optional[str],
    mode: str = "cloud",
    first_user_text: str = "",
) -> Dict[str, Any]:
    """Ensure a chat session exists, auto-titling from the first user message when still 'New Chat'."""
    from jarvis.core.reset import is_factory_resetting
    if is_factory_resetting():
        return {"id": (session_id or "").strip(), "title": "New Chat", "created_at": "", "updated_at": "", "mode": mode, "message_count": 0}
    _init_sqlite()
    sid = (session_id or "").strip()
    eff_mode = "local" if str(mode or "").strip().lower() == "local" else "cloud"
    ts = _now_ts()
    if not sid:
        title = auto_title_from_text(first_user_text) if first_user_text.strip() else "New Chat"
        return create_chat_session(title=title, mode=eff_mode)

    conn = _get_conn()
    row = conn.execute(
        "SELECT id, title, created_at, updated_at, mode FROM chat_sessions WHERE id=?",
        (sid,),
    ).fetchone()
    if row is None:
        title = auto_title_from_text(first_user_text) if first_user_text.strip() else "New Chat"
        conn.execute(
            "INSERT INTO chat_sessions(id, title, created_at, updated_at, mode) VALUES(?,?,?,?,?)",
            (sid, title, ts, ts, eff_mode),
        )
        conn.commit()
    else:
        cur_title = str(row["title"] or "").strip()
        if first_user_text.strip() and cur_title in ("", "New Chat"):
            new_title = auto_title_from_text(first_user_text)
            conn.execute(
                "UPDATE chat_sessions SET title=?, updated_at=?, mode=? WHERE id=?",
                (new_title, ts, eff_mode, sid),
            )
            conn.commit()
        elif first_user_text.strip():
            conn.execute(
                "UPDATE chat_sessions SET updated_at=?, mode=? WHERE id=?",
                (ts, eff_mode, sid),
            )
            conn.commit()

    refreshed = conn.execute(
        "SELECT id, title, created_at, updated_at, mode FROM chat_sessions WHERE id=?",
        (sid,),
    ).fetchone()
    cnt_row = conn.execute(
        "SELECT COALESCE(SUM("
        "CASE WHEN TRIM(user_text) != '' THEN 1 ELSE 0 END + "
        "CASE WHEN TRIM(jarvis_text) != '' THEN 1 ELSE 0 END), 0) "
        "FROM turns WHERE session_id=?",
        (sid,),
    ).fetchone()
    return {**dict(refreshed), "message_count": int(cnt_row[0] or 0) if cnt_row else 0}


def list_chat_sessions(limit: int = 100) -> List[Dict[str, Any]]:
    """List chat sessions ordered by updated_at DESC with message counts."""
    _init_sqlite()
    conn = _get_conn()
    lim = max(1, min(int(limit or 100), 500))
    rows = conn.execute(
        "SELECT cs.id, cs.title, cs.created_at, cs.updated_at, cs.mode, "
        "COALESCE(SUM("
        "CASE WHEN TRIM(t.user_text) != '' THEN 1 ELSE 0 END + "
        "CASE WHEN TRIM(t.jarvis_text) != '' THEN 1 ELSE 0 END), 0) AS message_count "
        "FROM chat_sessions cs "
        "LEFT JOIN turns t ON t.session_id = cs.id "
        "GROUP BY cs.id "
        "ORDER BY cs.updated_at DESC, cs.rowid DESC "
        "LIMIT ?",
        (lim,),
    ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "title": str(r["title"]),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
            "mode": str(r["mode"]),
            "message_count": int(r["message_count"] or 0),
        }
        for r in rows
    ]


def get_chat_session_messages(session_id: str) -> Optional[Dict[str, Any]]:
    """Return session metadata plus ordered messages (role, content, timestamp), or None."""
    _init_sqlite()
    sid = (session_id or "").strip()
    if not sid:
        return None
    conn = _get_conn()
    sess = conn.execute(
        "SELECT id, title, created_at, updated_at, mode FROM chat_sessions WHERE id=?",
        (sid,),
    ).fetchone()
    if sess is None:
        return None

    rows = conn.execute(
        "SELECT id, timestamp, user_text, jarvis_text FROM turns WHERE session_id=? ORDER BY id ASC",
        (sid,),
    ).fetchall()
    messages: List[Dict[str, str]] = []
    for r in rows:
        ts = str(r["timestamp"] or "")
        if str(r["user_text"] or "").strip():
            messages.append({"role": "user", "content": str(r["user_text"]), "timestamp": ts})
        if str(r["jarvis_text"] or "").strip():
            messages.append({"role": "assistant", "content": str(r["jarvis_text"]), "timestamp": ts})
    return {
        "id": str(sess["id"]),
        "title": str(sess["title"]),
        "created_at": str(sess["created_at"]),
        "updated_at": str(sess["updated_at"]),
        "mode": str(sess["mode"]),
        "message_count": len(messages),
        "messages": messages,
    }


def get_recent_session_history(session_id: str, max_turns: int = 10) -> List[Dict[str, str]]:
    """Return the last N turns of a specific session as alternating user/assistant messages."""
    _init_sqlite()
    sid = (session_id or "").strip()
    if not sid:
        return []
    conn = _get_conn()
    rows = conn.execute(
        "SELECT user_text, jarvis_text FROM turns WHERE session_id=? ORDER BY id DESC LIMIT ?",
        (sid, max(1, int(max_turns))),
    ).fetchall()
    history: List[Dict[str, str]] = []
    for r in reversed(rows):
        if str(r["user_text"] or "").strip():
            history.append({"role": "user", "content": str(r["user_text"])})
        if str(r["jarvis_text"] or "").strip():
            history.append({"role": "assistant", "content": str(r["jarvis_text"])})
    return history


def rename_chat_session(session_id: str, title: str) -> Optional[Dict[str, Any]]:
    """Rename an existing chat session and refresh updated_at."""
    _init_sqlite()
    sid = (session_id or "").strip()
    clean_title = re.sub(r"\s+", " ", (title or "").strip())[:120]
    if not sid or not clean_title:
        return None
    conn = _get_conn()
    existing = conn.execute("SELECT id FROM chat_sessions WHERE id=?", (sid,)).fetchone()
    if existing is None:
        return None
    ts = _now_ts()
    conn.execute(
        "UPDATE chat_sessions SET title=?, updated_at=? WHERE id=?",
        (clean_title, ts, sid),
    )
    conn.commit()
    refreshed = conn.execute(
        "SELECT id, title, created_at, updated_at, mode FROM chat_sessions WHERE id=?",
        (sid,),
    ).fetchone()
    cnt_row = conn.execute(
        "SELECT COALESCE(SUM("
        "CASE WHEN TRIM(user_text) != '' THEN 1 ELSE 0 END + "
        "CASE WHEN TRIM(jarvis_text) != '' THEN 1 ELSE 0 END), 0) "
        "FROM turns WHERE session_id=?",
        (sid,),
    ).fetchone()
    return {**dict(refreshed), "message_count": int(cnt_row[0] or 0) if cnt_row else 0}


def delete_chat_session(session_id: str) -> Dict[str, Any]:
    """Delete a chat session, all of its turns, and its matching ChromaDB turn vectors."""
    _init_sqlite()
    sid = (session_id or "").strip()
    if not sid:
        return {"ok": False, "error": "Invalid session ID."}
    conn = _get_conn()
    existing = conn.execute("SELECT id FROM chat_sessions WHERE id=?", (sid,)).fetchone()
    if existing is None:
        return {"ok": False, "error": "Chat session not found."}

    turn_rows = conn.execute("SELECT id FROM turns WHERE session_id=?", (sid,)).fetchall()
    turn_ids = [f"turn_{r['id']}" for r in turn_rows]
    cur_turns = conn.execute("DELETE FROM turns WHERE session_id=?", (sid,))
    conn.execute("DELETE FROM chat_summaries WHERE session_id=?", (sid,))
    conn.execute("DELETE FROM facts WHERE key=?", (f"summary:{sid}",))
    conn.execute("DELETE FROM chat_sessions WHERE id=?", (sid,))
    conn.commit()
    deleted_turns = max(0, int(cur_turns.rowcount if cur_turns.rowcount is not None else len(turn_rows)))

    if turn_ids:
        col = _get_chroma()
        if col is not None:
            try:
                with _chroma_lock:
                    col.delete(ids=turn_ids)
            except Exception as exc:
                logging.warning("ChromaDB session delete failed: %s", exc)

    return {"ok": True, "deleted_session": sid, "deleted_turns": deleted_turns}


def append_session_turn(
    mem_path: Path,  # kept for call-site compatibility; unused (SQLite path is fixed)
    session_id: str,
    user_text: str,
    jarvis_text: str,
    *,
    mode: str = "cloud",
):
    """Immediately commit a conversation turn to SQLite, update chat_sessions, and upsert into ChromaDB."""
    from jarvis.core.reset import is_factory_resetting
    if is_factory_resetting():
        return
    u = (user_text or "").strip()
    j = (jarvis_text or "").strip()
    if not u and not j:
        return

    _init_sqlite()
    sid = (session_id or "").strip() or DEFAULT_LEGACY_SESSION_ID
    ensure_chat_session(sid, mode=mode, first_user_text=u)
    ts = _now_ts()
    conn = _get_conn()
    cur = conn.execute(
        "INSERT INTO turns(session_id, timestamp, user_text, jarvis_text) VALUES(?,?,?,?)",
        (sid, ts, u[:16000], j[:16000]),
    )
    conn.execute(
        "UPDATE chat_sessions SET updated_at=? WHERE id=?",
        (ts, sid),
    )
    conn.commit()
    turn_id = cur.lastrowid

    # Upsert into ChromaDB (non-blocking on failure)
    try:
        col = _get_chroma()
        if col is not None:
            doc = f"User: {u} | Jarvis: {j}"
            col.upsert(
                ids=[f"turn_{turn_id}"],
                documents=[doc],
                metadatas=[{"session_id": sid, "timestamp": ts, "type": "turn"}],
            )
    except Exception as exc:
        logging.warning("ChromaDB upsert failed: %s", exc)


def load_user_context_prompt(
    mem_path: Path,
    session_id: Optional[str] = None,
    max_turns: int = 10,
) -> str:
    """Build the system-prompt memory block from SQLite (profile, reminders, plan, facts, recent turns)."""
    _init_sqlite()
    conn = _get_conn()
    sections: List[str] = []

    # --- user_profile ---
    rows = conn.execute("SELECT section, key, value FROM user_profile ORDER BY section, key").fetchall()
    if rows:
        profile: Dict[str, Any] = {}
        for row in rows:
            profile.setdefault(row["section"], {})[row["key"]] = row["value"]
        sections.append("USER PROFILE & PREFERENCES:\n" + json.dumps(profile, ensure_ascii=False))

    # --- active reminders ---
    active_rems = conn.execute(
        "SELECT * FROM reminders WHERE recurrence='daily' OR triggered=0"
    ).fetchall()
    if active_rems:
        rems_list = [dict(r) for r in active_rems]
        sections.append("ACTIVE REMINDERS:\n" + json.dumps(rems_list, ensure_ascii=False))

    # --- daily_plan ---
    plan_rows = conn.execute(
        "SELECT id, time_slot, end_time, task, remind, last_triggered_date FROM daily_plan ORDER BY time_slot"
    ).fetchall()
    if plan_rows:
        plan_list = [
            {
                "time": r["time_slot"],
                "end_time": r["end_time"],
                "task": r["task"],
                "remind": bool(r["remind"]),
            }
            for r in plan_rows
        ]
        sections.append("USER DAILY SCHEDULE PLAN:\n" + json.dumps(plan_list, ensure_ascii=False))

    # --- top 20 saved facts ---
    fact_rows = conn.execute(
        "SELECT key, value, source, updated_at FROM facts ORDER BY updated_at DESC LIMIT 20"
    ).fetchall()
    if fact_rows:
        facts_dict = {r["key"]: r["value"] for r in fact_rows}
        sections.append("SAVED FACTS & NOTES:\n" + json.dumps(facts_dict, ensure_ascii=False))

    # --- compact summary of recent past chats (cross-chat recall) ---
    sid = (session_id or "").strip()
    past_summary_lines = _build_past_chats_summary_lines(conn, exclude_session_id=sid, limit=5)
    if past_summary_lines:
        sections.append("PAST CHATS SUMMARY (recent previous sessions):\n" + "\n".join(past_summary_lines))

    # --- recent turns (scoped to active session when session_id is provided) ---
    lim = max(1, int(max_turns))
    if sid:
        turn_rows = conn.execute(
            "SELECT timestamp, user_text, jarvis_text FROM turns WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (sid, lim),
        ).fetchall()
        heading = f"ACTIVE CHAT HISTORY (last {lim} turns):"
    else:
        turn_rows = conn.execute(
            "SELECT timestamp, user_text, jarvis_text FROM turns ORDER BY id DESC LIMIT 6"
        ).fetchall()
        heading = "RECENT CONVERSATION (last 6 turns):"
    if turn_rows:
        turn_lines = []
        for r in reversed(turn_rows):
            if r["user_text"]:
                turn_lines.append(f"[{r['timestamp']}] User: {r['user_text']}")
            if r["jarvis_text"]:
                turn_lines.append(f"[{r['timestamp']}] Jarvis: {r['jarvis_text']}")
        sections.append(heading + "\n" + "\n".join(turn_lines))

    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Cross-chat summaries & FTS5 search
# ---------------------------------------------------------------------------

RECALL_PHRASE_RE = re.compile(
    r"\b("
    r"earlier|previous\s+chat|last\s+chat|last\s+time|yesterday|"
    r"remember\s+when|do\s+you\s+remember|we\s+discussed|we\s+talked\s+about|"
    r"you\s+said|you\s+mentioned|i\s+told\s+you|i\s+mentioned|prior\s+session|past\s+chat"
    r")\b",
    re.IGNORECASE,
)

_RECALL_STOP_WORDS = frozenset({
    "the", "and", "for", "that", "this", "with", "from", "have", "has", "had",
    "did", "does", "done", "was", "were", "are", "been", "being", "will", "would",
    "could", "should", "can", "may", "might", "what", "when", "where", "which",
    "who", "whom", "whose", "why", "how", "about", "into", "over", "after",
    "before", "between", "under", "again", "once", "here", "there", "then",
    "you", "your", "yours", "our", "ours", "they", "them", "their", "she", "her",
    "him", "his", "its", "not", "but", "all", "any", "just", "also", "very",
    "earlier", "previous", "prior", "past", "chat", "chats", "conversation",
    "conversations", "session", "sessions", "last", "time", "yesterday",
    "remember", "discussed", "discuss", "talked", "talk", "said", "told",
    "mentioned", "mention", "thing", "stuff", "please", "jarvis", "hey",
    "say", "know", "tell", "ask", "asked",
})


def _extract_search_tokens(query: str, max_tokens: int = 8) -> List[str]:
    """Extract clean alphanumeric content tokens suitable for safe FTS5 MATCH queries."""
    raw_tokens = re.findall(r"[A-Za-z0-9_]+", (query or "").lower())
    seen: set[str] = set()
    kept: List[str] = []
    for tok in raw_tokens:
        if len(tok) < 2 and not tok.isdigit():
            continue
        if tok in _RECALL_STOP_WORDS or tok in seen:
            continue
        seen.add(tok)
        kept.append(tok)
        if len(kept) >= max_tokens:
            break
    if not kept:
        # Fall back to any non-trivial raw tokens so short queries still work
        for tok in raw_tokens:
            if tok and tok not in seen:
                seen.add(tok)
                kept.append(tok)
                if len(kept) >= max_tokens:
                    break
    return kept


def _compact_clip(text: str, max_len: int = 180) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "").strip())
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[:max_len].rsplit(" ", 1)[0].strip()
    return (cut if len(cut) >= max_len // 2 else cleaned[:max_len].rstrip()) + "…"


def _deterministic_session_summary(conn: sqlite3.Connection, session_id: str) -> tuple[str, str, int, str]:
    """Build a compact zero-token summary directly from a session's saved turns."""
    sess = conn.execute(
        "SELECT title, updated_at FROM chat_sessions WHERE id=?",
        (session_id,),
    ).fetchone()
    rows = conn.execute(
        "SELECT timestamp, user_text, jarvis_text FROM turns WHERE session_id=? ORDER BY id ASC",
        (session_id,),
    ).fetchall()
    turn_count = len(rows)
    if not turn_count:
        return (str(sess["title"]) if sess else "", "", 0, str(sess["updated_at"]) if sess else _now_ts())
    title = str(sess["title"] or "").strip() if sess else ""
    updated_at = str(sess["updated_at"] or rows[-1]["timestamp"] or _now_ts()) if sess else str(rows[-1]["timestamp"] or _now_ts())
    first_user = next((str(r["user_text"]).strip() for r in rows if str(r["user_text"] or "").strip()), "")
    last_user = next((str(r["user_text"]).strip() for r in reversed(rows) if str(r["user_text"] or "").strip()), "")
    last_reply = next((str(r["jarvis_text"]).strip() for r in reversed(rows) if str(r["jarvis_text"] or "").strip()), "")
    if not title or title == "New Chat":
        title = auto_title_from_text(first_user or last_reply)
    parts: List[str] = []
    if first_user:
        parts.append(f"User asked: {_compact_clip(first_user, 95)}")
    if last_user and last_user != first_user:
        parts.append(f"Later: {_compact_clip(last_user, 70)}")
    elif last_reply:
        parts.append(f"Reply: {_compact_clip(last_reply, 85)}")
    summary = " | ".join(parts)[:240]
    return title, summary, turn_count, updated_at


def upsert_chat_summary(
    session_id: str,
    summary: str = "",
    *,
    force_deterministic: bool = False,
) -> Optional[Dict[str, Any]]:
    """Persist or refresh a compact summary row in chat_summaries for cross-chat recall."""
    from jarvis.core.reset import is_factory_resetting
    if is_factory_resetting():
        return None
    _init_sqlite()
    sid = (session_id or "").strip()
    if not sid:
        return None
    conn = _get_conn()
    title, det_summary, turn_count, updated_at = _deterministic_session_summary(conn, sid)
    if turn_count == 0:
        conn.execute("DELETE FROM chat_summaries WHERE session_id=?", (sid,))
        conn.commit()
        return None
    final_summary = (det_summary if force_deterministic or not (summary or "").strip() else str(summary).strip())[:240]
    now_ts = updated_at or _now_ts()
    conn.execute(
        "INSERT OR REPLACE INTO chat_summaries(session_id, title, summary, updated_at, turn_count) "
        "VALUES(?,?,?,?,?)",
        (sid, title[:120], final_summary, now_ts, turn_count),
    )
    conn.commit()
    return {
        "session_id": sid,
        "title": title[:120],
        "summary": final_summary,
        "updated_at": now_ts,
        "turn_count": turn_count,
    }


def _build_past_chats_summary_lines(
    conn: sqlite3.Connection,
    *,
    exclude_session_id: str = "",
    limit: int = 5,
) -> List[str]:
    """Return compact one-line summaries of the most recent previous chat sessions."""
    lim = max(1, min(int(limit or 5), 10))
    if exclude_session_id:
        sessions = conn.execute(
            "SELECT cs.id, cs.title, cs.updated_at, cs_sum.summary, "
            "(SELECT COUNT(*) FROM turns t WHERE t.session_id = cs.id) AS turn_cnt "
            "FROM chat_sessions cs "
            "LEFT JOIN chat_summaries cs_sum ON cs_sum.session_id = cs.id "
            "WHERE cs.id != ? AND EXISTS (SELECT 1 FROM turns t WHERE t.session_id = cs.id) "
            "ORDER BY cs.updated_at DESC, cs.rowid DESC LIMIT ?",
            (exclude_session_id, lim),
        ).fetchall()
    else:
        sessions = conn.execute(
            "SELECT cs.id, cs.title, cs.updated_at, cs_sum.summary, "
            "(SELECT COUNT(*) FROM turns t WHERE t.session_id = cs.id) AS turn_cnt "
            "FROM chat_sessions cs "
            "LEFT JOIN chat_summaries cs_sum ON cs_sum.session_id = cs.id "
            "WHERE EXISTS (SELECT 1 FROM turns t WHERE t.session_id = cs.id) "
            "ORDER BY cs.updated_at DESC, cs.rowid DESC LIMIT ?",
            (lim,),
        ).fetchall()

    lines: List[str] = []
    for row in sessions:
        s_id = str(row["id"])
        summary = str(row["summary"] or "").strip()
        title = str(row["title"] or "").strip() or "Chat"
        updated = str(row["updated_at"] or "")[:16]
        if not summary:
            det_title, det_summary, _cnt, _upd = _deterministic_session_summary(conn, s_id)
            title = det_title or title
            summary = det_summary
        if summary:
            lines.append(f"- [{updated}] {title}: {_compact_clip(summary, 170)}")
    return lines


def search_past_chats_impl(
    query: str,
    limit: int = 5,
    *,
    exclude_session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Search saved chat history via SQLite FTS5 (BM25) with LIKE fallback and summary hits."""
    _init_sqlite()
    q = (query or "").strip()
    lim = max(1, min(int(limit or 5), 20))
    if not q:
        return {
            "query": "",
            "found": False,
            "count": 0,
            "matches": [],
            "message": "No query provided for saved chat history search.",
        }

    conn = _get_conn()
    excl = (exclude_session_id or "").strip()
    tokens = _extract_search_tokens(q)
    matches: List[Dict[str, Any]] = []
    seen_turns: set[int] = set()
    seen_sessions_summary: set[str] = set()

    # 1) FTS5 BM25 ranked search over turns_fts
    if tokens:
        fts_query = " OR ".join(f'"{t}"' for t in tokens)
        try:
            sql = (
                "SELECT f.turn_id, f.session_id, f.timestamp, f.user_text, f.jarvis_text, "
                "COALESCE(cs.title, 'Chat') AS title, bm25(turns_fts) AS rank "
                "FROM turns_fts f "
                "LEFT JOIN chat_sessions cs ON cs.id = f.session_id "
                "WHERE turns_fts MATCH ? "
            )
            params: List[Any] = [fts_query]
            if excl:
                sql += "AND f.session_id != ? "
                params.append(excl)
            sql += "ORDER BY rank ASC, f.timestamp DESC LIMIT ?"
            params.append(lim)
            rows = conn.execute(sql, params).fetchall()
            for r in rows:
                tid = int(r["turn_id"])
                if tid in seen_turns:
                    continue
                seen_turns.add(tid)
                u_txt = str(r["user_text"] or "").strip()
                j_txt = str(r["jarvis_text"] or "").strip()
                snippet = _compact_clip(f"User: {u_txt} | Jarvis: {j_txt}", 240)
                matches.append({
                    "source": "turn",
                    "session_id": str(r["session_id"]),
                    "title": str(r["title"] or "Chat"),
                    "timestamp": str(r["timestamp"] or ""),
                    "user_text": _compact_clip(u_txt, 260),
                    "jarvis_text": _compact_clip(j_txt, 260),
                    "snippet": snippet,
                })
        except Exception as exc:
            logging.warning("turns_fts search warning (%s); falling back to LIKE.", exc)

    # 2) Fallback / supplement with literal LIKE search across turns
    if len(matches) < lim:
        need = lim - len(matches)
        like_terms = [q] + [t for t in tokens if t != q.lower()][:4]
        for term in like_terms:
            if len(matches) >= lim:
                break
            pat = f"%{_escape_like(term.lower())}%"
            sql = (
                "SELECT t.id, t.session_id, t.timestamp, t.user_text, t.jarvis_text, "
                "COALESCE(cs.title, 'Chat') AS title "
                "FROM turns t "
                "LEFT JOIN chat_sessions cs ON cs.id = t.session_id "
                "WHERE (LOWER(t.user_text) LIKE ? ESCAPE '\\' OR LOWER(t.jarvis_text) LIKE ? ESCAPE '\\') "
            )
            params = [pat, pat]
            if excl:
                sql += "AND t.session_id != ? "
                params.append(excl)
            sql += "ORDER BY t.id DESC LIMIT ?"
            params.append(max(need * 2, lim))
            for r in conn.execute(sql, params).fetchall():
                tid = int(r["id"])
                if tid in seen_turns:
                    continue
                seen_turns.add(tid)
                u_txt = str(r["user_text"] or "").strip()
                j_txt = str(r["jarvis_text"] or "").strip()
                matches.append({
                    "source": "turn",
                    "session_id": str(r["session_id"]),
                    "title": str(r["title"] or "Chat"),
                    "timestamp": str(r["timestamp"] or ""),
                    "user_text": _compact_clip(u_txt, 260),
                    "jarvis_text": _compact_clip(j_txt, 260),
                    "snippet": _compact_clip(f"User: {u_txt} | Jarvis: {j_txt}", 240),
                })
                if len(matches) >= lim:
                    break

    # 3) Also check chat_summaries for matching session titles/summaries
    if len(matches) < lim:
        for term in ([q] + tokens[:4]):
            if len(matches) >= lim:
                break
            pat = f"%{_escape_like(term.lower())}%"
            sql = (
                "SELECT session_id, title, summary, updated_at FROM chat_summaries "
                "WHERE (LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(summary) LIKE ? ESCAPE '\\') "
            )
            params = [pat, pat]
            if excl:
                sql += "AND session_id != ? "
                params.append(excl)
            sql += "ORDER BY updated_at DESC LIMIT ?"
            params.append(lim)
            for r in conn.execute(sql, params).fetchall():
                s_id = str(r["session_id"])
                if s_id in seen_sessions_summary:
                    continue
                seen_sessions_summary.add(s_id)
                matches.append({
                    "source": "summary",
                    "session_id": s_id,
                    "title": str(r["title"] or "Chat"),
                    "timestamp": str(r["updated_at"] or ""),
                    "user_text": "",
                    "jarvis_text": "",
                    "snippet": _compact_clip(str(r["summary"] or ""), 240),
                })
                if len(matches) >= lim:
                    break

    found = bool(matches)
    return {
        "query": q,
        "found": found,
        "count": len(matches),
        "matches": matches[:lim],
        "message": "" if found else "No matching messages were found in saved chat history.",
    }


def search_past_chats(query: str, limit: int = 5) -> Dict[str, Any]:
    """Search previous saved Jarvis chats by keyword/topic. If found is False, tell the user nothing matching was found in saved chat history — never fabricate details."""
    return search_past_chats_impl(query=query, limit=limit)


def build_recall_context_block(
    query: str,
    *,
    exclude_session_id: Optional[str] = None,
    limit: int = 5,
) -> str:
    """Run lightweight pre-turn lookup when user text contains recall phrases."""
    text = (query or "").strip()
    if not text or not RECALL_PHRASE_RE.search(text):
        return ""
    res = search_past_chats_impl(text, limit=limit, exclude_session_id=exclude_session_id)
    if not res.get("found"):
        return (
            "<past_chat_recall>\n"
            "No matching entries were found in saved chat history for this recall question. "
            "State clearly that nothing matching was found in saved chat history rather than guessing or inventing details.\n"
            "</past_chat_recall>"
        )
    lines = ["<past_chat_recall>"]
    lines.append("Matched entries from saved chat history (use exact retrieved details):")
    for m in res.get("matches") or []:
        lines.append(f"- [{m.get('timestamp', '')}] ({m.get('title', 'Chat')}): {m.get('snippet', '')}")
    lines.append("</past_chat_recall>")
    return "\n".join(lines)


def check_due_reminders(mem_path: Path) -> List[str]:
    """Called by watchdog every 2s. Returns alert strings for due reminders/plan blocks."""
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    now_hhmm = now.strftime("%H:%M")
    conn = _get_conn()
    alerts: List[str] = []

    # Once reminders
    rows = conn.execute(
        "SELECT id, title, due_at, recurrence FROM reminders WHERE triggered=0 AND recurrence!='daily'"
    ).fetchall()
    for row in rows:
        try:
            due_dt = datetime.strptime(row["due_at"], "%Y-%m-%d %H:%M")
            if now >= due_dt:
                conn.execute("UPDATE reminders SET triggered=1 WHERE id=?", (row["id"],))
                alerts.append(f"Reminder ({due_dt.strftime('%I:%M %p')}): {row['title']}")
        except Exception:
            pass

    # Daily reminders
    daily_rows = conn.execute(
        "SELECT id, title, time_hhmm, last_triggered_date FROM reminders WHERE recurrence='daily'"
    ).fetchall()
    for row in daily_rows:
        if row["time_hhmm"] == now_hhmm and row["last_triggered_date"] != today_str:
            conn.execute(
                "UPDATE reminders SET last_triggered_date=? WHERE id=?",
                (today_str, row["id"]),
            )
            alerts.append(f"Daily reminder ({row['time_hhmm']}): {row['title']}")

    # Daily plan blocks
    plan_rows = conn.execute(
        "SELECT id, task, time_slot, end_time, last_triggered_date FROM daily_plan WHERE remind=1"
    ).fetchall()
    for row in plan_rows:
        if row["time_slot"] == now_hhmm and row["last_triggered_date"] != today_str:
            conn.execute(
                "UPDATE daily_plan SET last_triggered_date=? WHERE id=?",
                (today_str, row["id"]),
            )
            end_str = f" until {row['end_time']}" if row["end_time"] else ""
            alerts.append(f"Daily Plan ({row['time_slot']}{end_str}): {row['task']}")

    if alerts:
        conn.commit()

    # Keep memory.json reminders in sync for backward compat (watchdog reads mem_path)
    _sync_reminders_to_json(mem_path)
    return alerts


def _sync_reminders_to_json(mem_path: Path):
    """Write active reminders + daily_plan back to memory.json so watchdog stays happy."""
    from jarvis.core.reset import is_factory_resetting
    if is_factory_resetting():
        return
    try:
        conn = _get_conn()
        rems = [dict(r) for r in conn.execute("SELECT * FROM reminders").fetchall()]
        plan = [
            {
                "id": r["id"],
                "time": r["time_slot"],
                "end_time": r["end_time"],
                "task": r["task"],
                "remind": bool(r["remind"]),
                "last_triggered_date": r["last_triggered_date"],
            }
            for r in conn.execute("SELECT * FROM daily_plan ORDER BY time_slot").fetchall()
        ]
        # Load existing JSON (preserve other keys like user_profile for old code)
        try:
            with open(mem_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
        data["reminders"] = rems
        data["daily_plan"] = plan
        mem_path.parent.mkdir(parents=True, exist_ok=True)
        with open(mem_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as exc:
        logging.warning("_sync_reminders_to_json failed: %s", exc)


def consolidate_session_memory(jarvis, mem_path: Path, session_id: str):
    """Background worker on session sleep/switch/close: refresh chat_summaries and extract facts."""
    from jarvis.core.reset import is_factory_resetting
    if is_factory_resetting():
        return
    _init_sqlite()
    sid = (session_id or "").strip()
    if not sid:
        return
    try:
        # Always persist a zero-token deterministic summary first so past-chat recall works offline too
        upsert_chat_summary(sid)
    except Exception as exc:
        logging.warning("upsert_chat_summary fallback failed: %s", exc)

    try:
        # Promote any durable Tier 3 external AI chat hits recalled during this session into Tier 1 own_memory
        from jarvis.memory.waterfall import flush_pending_external_promotions
        promoted_ext = flush_pending_external_promotions(jarvis)
        if promoted_ext and hasattr(jarvis, "log_and_broadcast"):
            jarvis.log_and_broadcast(
                "Memory",
                f"Promoted {promoted_ext} recalled external AI fact(s) into Tier 1 own_memory.",
            )
    except Exception as exc:
        logging.debug("flush_pending_external_promotions warning: %s", exc)

    use_offline = bool(getattr(jarvis, "offline_mode", False)) or not (
        getattr(jarvis, "api_key_ready", False) and getattr(jarvis, "client", None) is not None
    )

    conn = _get_conn()
    rows = conn.execute(
        "SELECT user_text, jarvis_text FROM turns WHERE session_id=? ORDER BY id",
        (sid,),
    ).fetchall()
    if not rows:
        return

    dialogue_lines = []
    for r in rows:
        if r["user_text"]:
            dialogue_lines.append(f"User: {r['user_text']}")
        if r["jarvis_text"]:
            dialogue_lines.append(f"Jarvis: {r['jarvis_text']}")
    dialogue_blob = "\n".join(dialogue_lines).strip()
    if len(dialogue_blob) < 12:
        return

    existing = [
        r["value"]
        for r in conn.execute(
            "SELECT value FROM facts WHERE source='auto' ORDER BY updated_at DESC LIMIT 25"
        ).fetchall()
    ]

    try:
        prompt = (
            "Analyze this conversation between the user and his desktop assistant Jarvis.\n"
            "1. Write a 1-sentence 'summary' of what happened or was discussed.\n"
            "2. Extract any NEW persistent facts, preferences, study updates, plans, or decisions the user mentioned "
            "(even if he did NOT say 'remember'). Skip trivial greetings or one-off commands like 'open new tab'.\n"
            f"Already known facts (do not duplicate): {json.dumps(existing, ensure_ascii=False)}\n\n"
            f"CONVERSATION:\n{dialogue_blob}\n\n"
            'Return ONLY JSON: {"summary": "string", "new_facts": ["fact 1", "fact 2"]}'
        )

        raw_text = ""
        if not use_offline:
            try:
                from google.genai import types
                resp = jarvis.client.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        max_output_tokens=220,
                    ),
                )
                raw_text = resp.text or ""
            except Exception:
                use_offline = True

        if use_offline:
            from jarvis.core.local_llm import is_ollama_available, local_chat
            if not is_ollama_available(config=getattr(jarvis, "config", None)):
                return
            res = local_chat(
                prompt=prompt,
                system="Extract JSON facts concisely. Return ONLY valid JSON.",
                config=getattr(jarvis, "config", None),
            )
            raw_text = res.get("content", "") if isinstance(res, dict) else str(res)

        parsed = json.loads(raw_text or "{}")
        if not isinstance(parsed, dict):
            return

        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        new_facts: List[str] = parsed.get("new_facts") or []
        added = 0
        col = _get_chroma()

        for raw_f in new_facts:
            clean_f = str(raw_f).strip()
            if not clean_f:
                continue
            key = f"auto:{clean_f[:60]}"
            conn.execute(
                "INSERT OR REPLACE INTO facts(key, value, source, updated_at) VALUES(?,?,?,?)",
                (key, clean_f, "auto", stamp),
            )
            # Also index fact in ChromaDB
            if col is not None:
                try:
                    col.upsert(
                        ids=[f"fact_{key}"],
                        documents=[clean_f],
                        metadatas=[{"source": "auto", "timestamp": stamp, "type": "fact"}],
                    )
                except Exception as exc:
                    logging.warning("ChromaDB fact upsert failed: %s", exc)
            added += 1

        conn.commit()
        summary = str(parsed.get("summary", "")).strip()[:240]
        if summary:
            # Store summary in both facts and chat_summaries
            conn.execute(
                "INSERT OR REPLACE INTO facts(key, value, source, updated_at) VALUES(?,?,?,?)",
                (f"summary:{sid}", summary, "summary", stamp),
            )
            conn.commit()
            upsert_chat_summary(sid, summary)

        if added:
            jarvis.log_and_broadcast("Memory", f"Auto-saved {added} new fact(s) from session.")

    except Exception as exc:
        jarvis.log_and_broadcast("Memory", f"consolidate_session_memory error: {exc}")


# ---------------------------------------------------------------------------
# Reminder date parser (unchanged)
# ---------------------------------------------------------------------------

def _parse_reminder_datetime(trigger_time: str, recurrence: str = "once") -> datetime:
    """Parses 'in 15 minutes', '9:30 PM', '21:30', 'tomorrow 08:00', or 'YYYY-MM-DD HH:MM'."""
    now = datetime.now()
    raw = trigger_time.strip().lower()

    rel_match = re.search(r"(?:in|after)\s+(\d+(?:\.\d+)?)\s*(sec|second|min|minute|hr|hour)s?", raw)
    if rel_match:
        val = float(rel_match.group(1))
        unit = rel_match.group(2)
        if unit.startswith("sec"):
            return now + timedelta(seconds=val)
        if unit.startswith("min"):
            return now + timedelta(minutes=val)
        return now + timedelta(hours=val)

    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %I:%M %p", "%Y-%m-%d %I:%M%p"):
        try:
            return datetime.strptime(trigger_time.strip(), fmt)
        except ValueError:
            pass

    day_offset = 1 if "tomorrow" in raw else 0
    time_part = raw.replace("tomorrow", "").replace("today", "").replace("at", "").strip()

    parsed_t = None
    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p", "%I %p", "%I%p"):
        try:
            parsed_t = datetime.strptime(time_part.upper(), fmt).time()
            break
        except ValueError:
            continue

    if parsed_t is None:
        raise ValueError(
            f"Could not understand time '{trigger_time}'. Use formats like '21:30', '9:30 PM', 'in 20 minutes', or '2026-11-22 21:30'."
        )

    candidate = datetime.combine(now.date() + timedelta(days=day_offset), parsed_t)
    if day_offset == 0 and recurrence == "once" and candidate <= now:
        candidate += timedelta(days=1)
    return candidate


# ===========================================================================
# MODULE-LEVEL RECALL / FORGET  (also exposed as tools via register_tools)
# ===========================================================================

def recall_notes(query: str = "") -> Dict[str, Any]:
    """Recalls past notes, facts, and conversation turns via semantic (ChromaDB) + keyword (SQLite) search.
    Call this whenever the user asks about anything discussed in earlier sessions.
    """
    _init_sqlite()
    conn = _get_conn()

    # No query → return full profile + recent facts
    if not query.strip():
        profile_rows = conn.execute("SELECT section, key, value FROM user_profile").fetchall()
        profile: Dict[str, Any] = {}
        for r in profile_rows:
            profile.setdefault(r["section"], {})[r["key"]] = r["value"]
        fact_rows = conn.execute(
            "SELECT key, value, source, updated_at FROM facts ORDER BY updated_at DESC LIMIT 30"
        ).fetchall()
        facts = {r["key"]: r["value"] for r in fact_rows}
        return {"user_profile": profile, "count": len(facts), "facts": facts}

    q = query.strip()
    results: Dict[str, Any] = {"query": q, "semantic": [], "keyword": []}

    # 1. ChromaDB semantic search (top 5, filtered by distance metric)
    col = _get_chroma()
    if col is not None:
        try:
            meta = getattr(col, "metadata", None) or {}
            space = str(meta.get("hnsw:space", "")).lower()
            max_dist = 0.45 if space == "cosine" else 1.05

            res = col.query(query_texts=[q], n_results=5)
            docs = res.get("documents", [[]])[0]
            metas = res.get("metadatas", [[]])[0]
            dists = res.get("distances", [[]])[0]
            filtered = []
            for d, m, dist in zip(docs, metas, dists):
                if float(dist) > max_dist:
                    continue
                txt = (d or "").strip()
                if not txt or txt.startswith("User:  | Jarvis: "):
                    # Keep only if Jarvis reply is substantive (> 20 chars)
                    jarvis_part = txt.split("| Jarvis:", 1)[-1].strip() if "| Jarvis:" in txt else txt
                    if len(jarvis_part) < 20:
                        continue
                filtered.append({"text": d, "meta": m, "distance": round(dist, 4)})
            results["semantic"] = filtered
        except Exception as exc:
            results["semantic_error"] = str(exc)

    # 2. SQLite keyword search across turns + facts
    like = f"%{q}%"
    turn_rows = conn.execute(
        "SELECT session_id, timestamp, user_text, jarvis_text FROM turns "
        "WHERE user_text LIKE ? OR jarvis_text LIKE ? ORDER BY id DESC LIMIT 10",
        (like, like),
    ).fetchall()
    fact_rows = conn.execute(
        "SELECT key, value, source, updated_at FROM facts "
        "WHERE key LIKE ? OR value LIKE ? ORDER BY updated_at DESC LIMIT 10",
        (like, like),
    ).fetchall()
    results["keyword"] = {
        "turns": [dict(r) for r in turn_rows],
        "facts": [dict(r) for r in fact_rows],
    }

    return results


def _escape_like(value: str) -> str:
    """Escape SQLite LIKE wildcard characters so forget/search matches literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def forget_memory(query: str) -> Dict[str, Any]:
    """Removes matching facts, conversation turns, and vector records from persistent memory."""
    q = (query or "").strip().lower()
    if not q:
        return {"error": "Provide a keyword to forget."}

    _init_sqlite()
    conn = _get_conn()
    like_pat = f"%{_escape_like(q)}%"

    fact_rows = conn.execute(
        "SELECT key FROM facts WHERE LOWER(key) LIKE ? ESCAPE '\\' OR LOWER(value) LIKE ? ESCAPE '\\'",
        (like_pat, like_pat),
    ).fetchall()
    turn_rows = conn.execute(
        "SELECT id, session_id FROM turns WHERE LOWER(user_text) LIKE ? ESCAPE '\\' OR LOWER(jarvis_text) LIKE ? ESCAPE '\\'",
        (like_pat, like_pat),
    ).fetchall()
    affected_sessions = {str(r["session_id"]) for r in turn_rows if r["session_id"]}

    cur_facts = conn.execute(
        "DELETE FROM facts WHERE LOWER(key) LIKE ? ESCAPE '\\' OR LOWER(value) LIKE ? ESCAPE '\\'",
        (like_pat, like_pat),
    )
    cur_turns = conn.execute(
        "DELETE FROM turns WHERE LOWER(user_text) LIKE ? ESCAPE '\\' OR LOWER(jarvis_text) LIKE ? ESCAPE '\\'",
        (like_pat, like_pat),
    )
    conn.execute(
        "DELETE FROM chat_summaries WHERE LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(summary) LIKE ? ESCAPE '\\'",
        (like_pat, like_pat),
    )
    conn.commit()
    for aff_sid in affected_sessions:
        try:
            upsert_chat_summary(aff_sid, force_deterministic=True)
        except Exception:
            pass

    removed_facts = max(0, int(cur_facts.rowcount if cur_facts.rowcount is not None else len(fact_rows)))
    removed_turns = max(0, int(cur_turns.rowcount if cur_turns.rowcount is not None else len(turn_rows)))

    # Remove matching ChromaDB vectors (both deterministic IDs and full text/semantic matches)
    ids_to_delete = {f"fact_{r['key']}" for r in fact_rows} | {f"turn_{r['id']}" for r in turn_rows}
    col = _get_chroma()
    if col is not None:
        try:
            with _chroma_lock:
                existing_ids = None
                if callable(getattr(col, "get", None)):
                    try:
                        all_res = col.get() or {}
                        raw_ids = all_res.get("ids") or []
                        existing_ids = set(raw_ids)
                        for id_, doc in zip(raw_ids, all_res.get("documents") or []):
                            if doc and q in str(doc).lower():
                                ids_to_delete.add(id_)
                    except Exception:
                        existing_ids = None

                if callable(getattr(col, "query", None)):
                    try:
                        res = col.query(query_texts=[query], n_results=50)
                        for id_, doc in zip(
                            (res.get("ids") or [[]])[0],
                            (res.get("documents") or [[]])[0],
                        ):
                            if doc and q in str(doc).lower():
                                ids_to_delete.add(id_)
                    except Exception:
                        pass

                if existing_ids is not None:
                    ids_to_delete &= existing_ids

                if ids_to_delete:
                    col.delete(ids=sorted(ids_to_delete))
        except Exception as exc:
            logging.warning("ChromaDB forget: %s", exc)

    return {
        "status": "forgotten",
        "removed_facts": removed_facts,
        "removed_turns": removed_turns,
    }




def register_tools(jarvis) -> List:
    from jarvis.core.paths import MEMORY_JSON as _default_mem
    mem_path = Path(jarvis.config.get("paths", {}).get("memory_file") or str(_default_mem))
    wpn_path = jarvis.config.get("watchdog", {}).get(
        "wpn_db_path",
        r"%LOCALAPPDATA%\Microsoft\Windows\Notifications\wpndatabase.db",
    )

    def get_current_datetime() -> Dict[str, Any]:
        """Returns the exact current local date, day of week, and 24-hour / 12-hour time."""
        now = datetime.now()
        return {
            "date": now.strftime("%Y-%m-%d"),
            "day": now.strftime("%A"),
            "time_24h": now.strftime("%H:%M:%S"),
            "time_12h": now.strftime("%I:%M %p"),
        }

    def set_reminder(title: str, trigger_time: str, recurrence: str = "once") -> Dict[str, Any]:
        """Schedules a time-triggered voice reminder (e.g., '21:30', '9:30 PM', 'in 15 minutes', 'tomorrow 08:00')."""
        rec = "daily" if recurrence.strip().lower() == "daily" else "once"
        try:
            due_dt = _parse_reminder_datetime(trigger_time, recurrence=rec)
        except ValueError as exc:
            return {"error": str(exc)}

        rem_id = f"rem_{int(time.time() * 1000) % 1000000}"
        conn = _get_conn()
        conn.execute(
            """INSERT OR REPLACE INTO reminders
               (id, title, recurrence, due_at, time_hhmm, triggered, last_triggered_date)
               VALUES(?,?,?,?,?,0,'')""",
            (rem_id, title.strip(), rec, due_dt.strftime("%Y-%m-%d %H:%M"), due_dt.strftime("%H:%M")),
        )
        conn.commit()
        _sync_reminders_to_json(mem_path)
        return {
            "status": "reminder_set",
            "id": rem_id,
            "title": title.strip(),
            "scheduled_for": due_dt.strftime("%Y-%m-%d %H:%M") if rec == "once" else f"Daily at {due_dt.strftime('%H:%M')}",
            "recurrence": rec,
        }

    def manage_daily_plan(
        action: str = "get",
        time_slot: str = "",
        end_time: str = "",
        task: str = "",
        remind_at_start: bool = True,
    ) -> Dict[str, Any]:
        """Views ('get'), adds/updates ('set'), or removes ('delete') blocks in the daily schedule plan."""
        act = action.strip().lower()
        conn = _get_conn()

        if act == "get":
            rows = conn.execute(
                "SELECT id, time_slot, end_time, task, remind, last_triggered_date FROM daily_plan ORDER BY time_slot"
            ).fetchall()
            plan = [dict(r) for r in rows]
            return {"count": len(plan), "daily_plan": plan}

        norm_start = ""
        if time_slot.strip():
            dt = _parse_reminder_datetime(time_slot.strip(), recurrence="daily")
            norm_start = dt.strftime("%H:%M")

        norm_end = ""
        if end_time.strip():
            dt_end = _parse_reminder_datetime(end_time.strip(), recurrence="daily")
            norm_end = dt_end.strftime("%H:%M")

        if act == "delete":
            q = (norm_start or time_slot or task).strip().lower()
            before = conn.execute("SELECT COUNT(*) FROM daily_plan").fetchone()[0]
            conn.execute(
                "DELETE FROM daily_plan WHERE LOWER(time_slot)=? OR LOWER(task) LIKE ?",
                (q, f"%{q}%"),
            )
            conn.commit()
            after = conn.execute("SELECT COUNT(*) FROM daily_plan").fetchone()[0]
            _sync_reminders_to_json(mem_path)
            return {"status": "deleted", "removed": before - after}

        if act == "set":
            if not norm_start or not task.strip():
                return {"error": "Provide both time_slot and task to update the daily plan."}
            existing = conn.execute(
                "SELECT id FROM daily_plan WHERE time_slot=?", (norm_start,)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE daily_plan SET task=?, end_time=?, remind=?, last_triggered_date='' WHERE time_slot=?",
                    (task.strip(), norm_end, int(remind_at_start), norm_start),
                )
            else:
                plan_id = f"plan_{int(time.time()) % 100000}"
                conn.execute(
                    "INSERT INTO daily_plan(id, time_slot, end_time, task, remind, last_triggered_date) VALUES(?,?,?,?,?,'')",
                    (plan_id, norm_start, norm_end, task.strip(), int(remind_at_start)),
                )
            conn.commit()
            _sync_reminders_to_json(mem_path)
            rows = conn.execute(
                "SELECT id, time_slot, end_time, task, remind FROM daily_plan ORDER BY time_slot"
            ).fetchall()
            return {"status": "plan_updated", "daily_plan": [dict(r) for r in rows]}

        return {"error": f"Unknown action '{action}'. Use 'get', 'set', or 'delete'."}

    def list_or_delete_reminders(action: str = "list", keyword_or_id: str = "") -> Dict[str, Any]:
        """Lists active reminders ('list') or deletes one by ID or keyword ('delete')."""
        act = action.strip().lower()
        conn = _get_conn()

        if act == "list":
            rows = conn.execute(
                "SELECT * FROM reminders WHERE recurrence='daily' OR triggered=0"
            ).fetchall()
            return {"count": len(rows), "reminders": [dict(r) for r in rows]}

        if act == "delete":
            q = keyword_or_id.strip().lower()
            if not q:
                return {"error": "Provide keyword_or_id to delete a reminder."}
            before = conn.execute("SELECT COUNT(*) FROM reminders").fetchone()[0]
            conn.execute(
                "DELETE FROM reminders WHERE LOWER(id)=? OR LOWER(title) LIKE ?",
                (q, f"%{q}%"),
            )
            conn.commit()
            after = conn.execute("SELECT COUNT(*) FROM reminders").fetchone()[0]
            _sync_reminders_to_json(mem_path)
            return {"status": "deleted", "removed": before - after}

        return {"error": "action must be 'list' or 'delete'."}

    def remember_note(key: str, value: str) -> Dict[str, Any]:
        """Saves a persistent note, Error Book entry, or preference in memory."""
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        conn = _get_conn()
        conn.execute(
            "INSERT OR REPLACE INTO facts(key, value, source, updated_at) VALUES(?,?,?,?)",
            (key.strip(), value.strip(), "note", stamp),
        )
        conn.commit()
        # Index in ChromaDB
        col = _get_chroma()
        if col is not None:
            try:
                col.upsert(
                    ids=[f"fact_{key.strip()}"],
                    documents=[f"{key}: {value}"],
                    metadatas=[{"source": "note", "timestamp": stamp, "type": "fact"}],
                )
            except Exception as exc:
                logging.warning("ChromaDB note upsert: %s", exc)
        return {"status": "saved", "key": key, "value": value}

    def update_user_profile(section: str, key: str, value: str) -> Dict[str, Any]:
        """Updates a permanent fact in the user's core profile."""
        conn = _get_conn()
        conn.execute(
            "INSERT OR REPLACE INTO user_profile(section, key, value) VALUES(?,?,?)",
            (section.strip(), key.strip(), value.strip()),
        )
        conn.commit()
        return {"status": "profile_updated", "section": section, "key": key, "value": value}

    def get_jarvis_briefing() -> Dict[str, Any]:
        """Generates a real-time system status, battery, upcoming reminders, and recent notifications briefing."""
        batt = psutil.sensors_battery()
        cpu_pct = psutil.cpu_percent(interval=0.2)
        ram_pct = psutil.virtual_memory().percent
        recent_alerts = fetch_wpn_notifications(wpn_path, since_id=0, limit=3)

        conn = _get_conn()
        active_rems = conn.execute(
            "SELECT title, due_at, time_hhmm, recurrence FROM reminders WHERE recurrence='daily' OR triggered=0"
        ).fetchall()
        rem_strs = [
            f"{r['title']} ({'Daily ' + r['time_hhmm'] if r['recurrence'] == 'daily' else r['due_at']})"
            for r in active_rems
        ]
        facts_count = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
        turns_count = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]

        profile_name = conn.execute(
            "SELECT value FROM user_profile WHERE section='identity' AND key='name'"
        ).fetchone()
        user_name = profile_name["value"] if profile_name else "User"

        return {
            "user_name": user_name,
            "current_time": datetime.now().strftime("%Y-%m-%d %I:%M %p"),
            "battery": f"{int(batt.percent)}% ({'charging' if batt.power_plugged else 'on battery'})"
            if batt
            else "AC power",
            "cpu_percent": cpu_pct,
            "ram_percent": ram_pct,
            "upcoming_reminders": rem_strs,
            "recent_phone_notifications": [
                f"{n['source']} - {n['sender']}: {n['message']}" for n in recent_alerts
            ],
            "saved_facts_count": facts_count,
            "total_turns_logged": turns_count,
        }

    def search_all_memory(query: str) -> Dict[str, Any]:
        """Unified 3-tier memory search ALWAYS cascading across own_memory, jarvis_chats, and external_ai_chats (Gemini, ChatGPT, Claude). Use this FIRST whenever checking facts, past discussions, decisions, or external AI chats. If found is false, try broader key nouns once before stating nothing was found."""
        from jarvis.memory.waterfall import recall_memory_waterfall, record_recalled_external_hits

        res = recall_memory_waterfall(query=query, max_results_per_tier=5)
        record_recalled_external_hits(jarvis, query, res)
        return res

    def start_new_chat(title: str = "New Chat") -> Dict[str, Any]:
        """Creates and activates a brand-new chat session. ONLY call when the user explicitly asks to start a new chat — NEVER call for sleep or wake."""
        if hasattr(jarvis, "start_new_chat_session"):
            sess = jarvis.start_new_chat_session(title=title)
            if hasattr(jarvis, "_broadcast_async"):
                jarvis._broadcast_async({"type": "chat_updated", "session_id": sess["id"]})
            return {"status": "new_chat_started", "session_id": sess["id"], "title": sess["title"]}
        sess = create_chat_session(title=title)
        return {"status": "new_chat_started", "session_id": sess["id"], "title": sess["title"]}

    return [
        get_current_datetime,
        set_reminder,
        manage_daily_plan,
        list_or_delete_reminders,
        remember_note,
        update_user_profile,
        search_all_memory,
        recall_notes,
        search_past_chats,
        start_new_chat,
        forget_memory,
        get_jarvis_briefing,
    ]
