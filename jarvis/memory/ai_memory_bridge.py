"""
ai_memory_bridge.py — Cross-AI Memory Bridge & Backfill Importer for Jarvis.

Stores synced and exported conversations from ChatGPT, Claude, Gemini, and
Markdown notes in SQLite + FTS5 (DATA_DIR / "external_ai_memory.db") plus
a dedicated ChromaDB collection ("external_ai_memory") for hybrid recall.
Pairing tokens are stored in Windows DPAPI via secrets_manager.py.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import hmac
import html
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
from typing import Any, Dict, List, Optional, Tuple
import zipfile

from jarvis.core import paths

VALID_PROVIDERS = frozenset({"chatgpt", "claude", "gemini", "other"})
_BRIDGE_SECRET_KEY = "bridge_token"
_MAX_CHUNK_CHARS = 1200
_MAX_TOTAL_SEARCH_CHARS = 1750  # Strictly < 1800 chars total for local 4B context safety
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB raw upload ceiling
MAX_ZIP_ENTRIES = 500
MAX_ZIP_ENTRY_BYTES = 50 * 1024 * 1024  # 50 MB per single uncompressed entry
MAX_ZIP_UNCOMPRESSED_BYTES = 200 * 1024 * 1024  # 200 MB decompressed ceiling
MAX_ZIP_RATIO = 100.0  # Reject >100:1 compression bombs
MAX_INGEST_MESSAGES = 100
MAX_MESSAGE_BYTES = 32 * 1024  # 32 KB per message


class PayloadTooLargeError(ValueError):
    """Raised when an upload, archive, or ingest batch exceeds safety limits."""

_DB_LOCK = threading.Lock()
_TLS = threading.local()
_EXT_COLLECTION = None


def _get_db_path() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    base = Path(override) if override else paths.DATA_DIR
    return base / "external_ai_memory.db"


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _parse_timestamp(raw: Any) -> str:
    if raw is None or raw == "":
        return _now_iso()
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw)).isoformat(timespec="seconds")
        except Exception:
            return _now_iso()
    s = str(raw).strip()
    if not s:
        return _now_iso()
    try:
        num = float(s)
        if num > 1_000_000_000:
            return datetime.fromtimestamp(num).isoformat(timespec="seconds")
    except ValueError:
        pass
    return s[:32]


def _get_conn() -> sqlite3.Connection:
    db_path = _get_db_path()
    conn = getattr(_TLS, "conn", None)
    conn_path = getattr(_TLS, "db_path", None)
    if conn is not None and conn_path == str(db_path):
        return conn
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    _init_schema(conn)
    _TLS.conn = conn
    _TLS.db_path = str(db_path)
    try:
        from jarvis.core.reset import register_sqlite_connection
        register_sqlite_connection(conn)
    except Exception:
        pass
    return conn


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS external_threads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            provider TEXT NOT NULL,
            external_thread_id TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            UNIQUE(provider, external_thread_id)
        );
        CREATE INDEX IF NOT EXISTS idx_ext_threads_provider
            ON external_threads(provider, updated_at DESC);

        CREATE TABLE IF NOT EXISTS external_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_id INTEGER NOT NULL REFERENCES external_threads(id) ON DELETE CASCADE,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT '',
            content_hash TEXT UNIQUE
        );
        CREATE INDEX IF NOT EXISTS idx_ext_msgs_thread
            ON external_messages(thread_id, id);

        CREATE VIRTUAL TABLE IF NOT EXISTS external_messages_fts USING fts5(
            content,
            title,
            provider,
            tokenize='porter unicode61'
        );

        CREATE TABLE IF NOT EXISTS sync_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.commit()


def _get_chroma_collection():
    global _EXT_COLLECTION
    if _EXT_COLLECTION is not None:
        return _EXT_COLLECTION
    try:
        from jarvis.memory.memory import get_chroma_client

        client, ef, lock = get_chroma_client()
        with lock:
            if _EXT_COLLECTION is None:
                try:
                    _EXT_COLLECTION = client.get_or_create_collection(
                        name="external_ai_memory",
                        embedding_function=ef,
                        configuration={"hnsw": {"space": "cosine"}},
                    )
                except TypeError:
                    _EXT_COLLECTION = client.get_or_create_collection(
                        name="external_ai_memory",
                        embedding_function=ef,
                        metadata={"hnsw:space": "cosine"},
                    )
    except Exception as exc:
        logging.warning("ai_memory_bridge ChromaDB init skipped: %s", exc)
        _EXT_COLLECTION = None
    return _EXT_COLLECTION


# ---------------------------------------------------------------------------
# DPAPI Bridge Pairing Token
# ---------------------------------------------------------------------------

def get_or_create_bridge_token() -> str:
    """Return existing DPAPI bridge token, creating and storing one if absent."""
    from jarvis.security.secrets_manager import get_secret, set_secret

    existing = get_secret(_BRIDGE_SECRET_KEY, "").strip()
    if existing:
        return existing
    token = secrets.token_urlsafe(24)
    set_secret(_BRIDGE_SECRET_KEY, token)
    return token


def rotate_bridge_token() -> str:
    """Generate and persist a fresh bridge token in the DPAPI vault."""
    from jarvis.security.secrets_manager import set_secret

    token = secrets.token_urlsafe(24)
    set_secret(_BRIDGE_SECRET_KEY, token)
    return token


def verify_bridge_token(token: str) -> bool:
    """Constant-time verification against DPAPI-stored bridge token."""
    from jarvis.security.secrets_manager import get_secret

    stored = get_secret(_BRIDGE_SECRET_KEY, "").strip()
    cand = str(token or "").strip()
    if not stored or not cand:
        return False
    return hmac.compare_digest(cand.encode("utf-8"), stored.encode("utf-8"))


# ---------------------------------------------------------------------------
# Normalization & Deduplication
# ---------------------------------------------------------------------------

def _normalize_provider(provider: str) -> str:
    p = str(provider or "").strip().lower()
    if p not in VALID_PROVIDERS:
        raise ValueError(f"Unsupported provider '{provider}'. Expected one of: {sorted(VALID_PROVIDERS)}")
    return p


def _normalize_role(role: str) -> Optional[str]:
    r = str(role or "").strip().lower()
    if r in ("user", "human", "prompt"):
        return "user"
    if r in ("assistant", "model", "ai", "bot", "chatgpt", "claude", "gemini"):
        return "assistant"
    return None


def _normalize_text_for_hash(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip())


def _compute_content_hash(provider: str, thread_id: str, role: str, text: str) -> str:
    norm = _normalize_text_for_hash(text)
    payload = f"{provider}\n{thread_id}\n{role}\n{norm}".encode("utf-8", errors="ignore")
    return hashlib.sha256(payload).hexdigest()


def _build_exchange_chunks(
    provider: str,
    thread_db_id: int,
    ext_thread_id: str,
    title: str,
    messages: List[Dict[str, str]],
) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Group user+assistant exchanges into compact <=1200-char ChromaDB chunks."""
    chunks: List[Tuple[str, str, Dict[str, Any]]] = []
    i = 0
    n = len(messages)
    while i < n:
        cur = messages[i]
        role = cur["role"]
        content = cur["content"]
        date_str = cur.get("created_at") or _now_iso()
        parts: List[str] = []

        if role == "user":
            parts.append(f"User: {content}")
            if i + 1 < n and messages[i + 1]["role"] == "assistant":
                parts.append(f"Assistant: {messages[i + 1]['content']}")
                date_str = messages[i + 1].get("created_at") or date_str
                i += 2
            else:
                i += 1
        else:
            parts.append(f"Assistant: {content}")
            i += 1

        combined = "\n".join(parts).strip()
        if title:
            header = f"[{provider} | {title}]\n"
        else:
            header = f"[{provider}]\n"
        full_doc = header + combined
        if len(full_doc) > _MAX_CHUNK_CHARS:
            full_doc = full_doc[: _MAX_CHUNK_CHARS - 3].rstrip() + "..."

        chunk_key = hashlib.sha256(
            f"{provider}\n{ext_thread_id}\n{_normalize_text_for_hash(combined)}".encode("utf-8")
        ).hexdigest()[:24]
        chunk_id = f"ext_{chunk_key}"
        meta = {
            "provider": provider,
            "thread_db_id": int(thread_db_id),
            "external_thread_id": ext_thread_id[:160],
            "title": (title or "")[:160],
            "date": date_str[:32],
        }
        chunks.append((chunk_id, full_doc, meta))
    return chunks


# ---------------------------------------------------------------------------
# Real-Time Ingest
# ---------------------------------------------------------------------------

def ingest_messages(
    provider: str,
    thread_id: str,
    title: str = "",
    url: str = "",
    messages: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Idempotently ingest messages for an external AI thread into SQLite, FTS5, and ChromaDB."""
    prov = _normalize_provider(provider)
    ext_tid = str(thread_id or "").strip()
    if not ext_tid:
        raise ValueError("thread_id is required")

    clean_title = str(title or "").strip()[:240]
    clean_url = str(url or "").strip()[:512]
    msg_list = messages if isinstance(messages, list) else []
    if len(msg_list) > MAX_INGEST_MESSAGES:
        raise PayloadTooLargeError(f"Batch exceeds maximum of {MAX_INGEST_MESSAGES} messages.")

    normalized_msgs: List[Dict[str, str]] = []
    for item in msg_list:
        if not isinstance(item, dict):
            continue
        role = _normalize_role(item.get("role") or item.get("sender") or "")
        if role is None:
            continue
        raw_content = item.get("content")
        if raw_content is None:
            raw_content = item.get("text")
        content = str(raw_content or "").strip()
        if not content:
            continue
        if len(content.encode("utf-8", errors="ignore")) > MAX_MESSAGE_BYTES:
            raise PayloadTooLargeError(f"Single message exceeds {MAX_MESSAGE_BYTES // 1024} KB limit.")
        ts = _parse_timestamp(item.get("created_at") or item.get("timestamp"))
        normalized_msgs.append({"role": role, "content": content, "created_at": ts})

    now = _now_iso()
    first_ts = normalized_msgs[0]["created_at"] if normalized_msgs else now
    last_ts = normalized_msgs[-1]["created_at"] if normalized_msgs else now

    inserted = 0
    skipped = 0
    newly_inserted_msgs: List[Dict[str, str]] = []

    with _DB_LOCK:
        conn = _get_conn()
        existing = conn.execute(
            "SELECT id, title, url, created_at FROM external_threads WHERE provider=? AND external_thread_id=?",
            (prov, ext_tid),
        ).fetchone()

        if existing is None:
            cur = conn.execute(
                """
                INSERT INTO external_threads
                (provider, external_thread_id, title, url, created_at, updated_at)
                VALUES (?,?,?,?,?,?)
                """,
                (prov, ext_tid, clean_title or "Untitled", clean_url, first_ts, last_ts or now),
            )
            thread_db_id = int(cur.lastrowid)
            eff_title = clean_title or "Untitled"
        else:
            thread_db_id = int(existing["id"])
            eff_title = clean_title or existing["title"] or "Untitled"
            eff_url = clean_url or existing["url"] or ""
            conn.execute(
                "UPDATE external_threads SET title=?, url=?, updated_at=? WHERE id=?",
                (eff_title, eff_url, now, thread_db_id),
            )
            if clean_title and clean_title != existing["title"]:
                conn.execute(
                    "UPDATE external_messages_fts SET title=? WHERE rowid IN "
                    "(SELECT id FROM external_messages WHERE thread_id=?)",
                    (eff_title, thread_db_id),
                )

        seen_in_batch = set()
        for m in normalized_msgs:
            chash = _compute_content_hash(prov, ext_tid, m["role"], m["content"])
            if chash in seen_in_batch:
                skipped += 1
                continue
            seen_in_batch.add(chash)

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO external_messages
                (thread_id, role, content, created_at, content_hash)
                VALUES (?,?,?,?,?)
                """,
                (thread_db_id, m["role"], m["content"], m["created_at"], chash),
            )
            if cur.rowcount == 1:
                msg_rowid = int(cur.lastrowid)
                conn.execute(
                    "INSERT INTO external_messages_fts(rowid, content, title, provider) VALUES (?,?,?,?)",
                    (msg_rowid, m["content"], eff_title, prov),
                )
                inserted += 1
                newly_inserted_msgs.append(m)
            else:
                skipped += 1

        conn.execute(
            "INSERT INTO sync_meta(key, value) VALUES('last_sync_at', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (now,),
        )
        conn.commit()

    if newly_inserted_msgs:
        col = _get_chroma_collection()
        if col is not None:
            chunks = _build_exchange_chunks(prov, thread_db_id, ext_tid, eff_title, newly_inserted_msgs)
            if chunks:
                try:
                    from jarvis.memory.memory import _chroma_lock

                    with _chroma_lock:
                        col.upsert(
                            ids=[c[0] for c in chunks],
                            documents=[c[1] for c in chunks],
                            metadatas=[c[2] for c in chunks],
                        )
                except Exception as exc:
                    logging.warning("external_ai_memory ChromaDB upsert failed: %s", exc)

    return {
        "inserted": inserted,
        "skipped": skipped,
        "thread_id": ext_tid,
        "db_thread_id": thread_db_id,
    }


# ---------------------------------------------------------------------------
# Export Importers (ChatGPT, Claude, Gemini Takeout, Markdown/Text)
# ---------------------------------------------------------------------------

def _extract_text_parts(content_obj: Any) -> str:
    if isinstance(content_obj, str):
        return content_obj.strip()
    if isinstance(content_obj, list):
        pieces: List[str] = []
        for item in content_obj:
            if isinstance(item, str):
                pieces.append(item)
            elif isinstance(item, dict):
                itype = str(item.get("type") or "").lower()
                if itype in ("thinking", "tool_use", "tool_result"):
                    continue
                txt = item.get("text") or item.get("content") or ""
                if isinstance(txt, str) and txt.strip():
                    pieces.append(txt)
        return "\n".join(p.strip() for p in pieces if p and p.strip()).strip()
    if isinstance(content_obj, dict):
        if "parts" in content_obj and isinstance(content_obj["parts"], list):
            return _extract_text_parts(content_obj["parts"])
        if isinstance(content_obj.get("text"), str):
            return content_obj["text"].strip()
        if isinstance(content_obj.get("result"), str):
            return content_obj["result"].strip()
    return ""


def _strip_html(raw_html: str) -> str:
    txt = re.sub(r"<\s*(?:br|/p|/div|/li|/h[1-6])\s*/?>", "\n", str(raw_html or ""), flags=re.I)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = html.unescape(txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()


def _parse_chatgpt_conversations(data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    threads: List[Dict[str, Any]] = []
    for conv in data:
        if not isinstance(conv, dict) or not isinstance(conv.get("mapping"), dict):
            continue
        mapping: Dict[str, Any] = conv["mapping"]
        ext_id = str(conv.get("conversation_id") or conv.get("id") or "").strip()
        title = str(conv.get("title") or "ChatGPT Conversation").strip()
        if not ext_id:
            ext_id = hashlib.sha1(title.encode("utf-8", errors="ignore")).hexdigest()[:16]

        chain: List[Dict[str, Any]] = []
        cur_id = conv.get("current_node")
        visited = set()
        while isinstance(cur_id, str) and cur_id in mapping and cur_id not in visited:
            visited.add(cur_id)
            node = mapping[cur_id]
            if isinstance(node, dict):
                chain.append(node)
                cur_id = node.get("parent")
            else:
                break

        if chain:
            chain.reverse()
        else:
            # Fallback if current_node absent: sort valid nodes by message create_time
            chain = [
                n for n in mapping.values() if isinstance(n, dict) and isinstance(n.get("message"), dict)
            ]
            chain.sort(key=lambda n: float((n.get("message") or {}).get("create_time") or 0.0))

        msgs: List[Dict[str, Any]] = []
        for node in chain:
            msg = node.get("message")
            if not isinstance(msg, dict):
                continue
            meta = msg.get("metadata")
            if isinstance(meta, dict) and meta.get("is_visually_hidden_from_conversation"):
                continue
            author = msg.get("author") or {}
            role = _normalize_role(author.get("role") if isinstance(author, dict) else "")
            if role not in ("user", "assistant"):
                continue
            text = _extract_text_parts(msg.get("content"))
            if not text:
                continue
            ts = _parse_timestamp(msg.get("create_time") or conv.get("create_time"))
            msgs.append({"role": role, "content": text, "created_at": ts})

        if msgs:
            threads.append(
                {
                    "provider": "chatgpt",
                    "thread_id": ext_id,
                    "title": title,
                    "url": f"https://chatgpt.com/c/{ext_id}",
                    "messages": msgs,
                }
            )
    return threads


def _parse_claude_conversations(data: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    threads: List[Dict[str, Any]] = []
    for conv in data:
        if not isinstance(conv, dict) or not isinstance(conv.get("chat_messages"), list):
            continue
        ext_id = str(conv.get("uuid") or conv.get("id") or "").strip()
        title = str(conv.get("name") or conv.get("title") or "Claude Conversation").strip()
        if not ext_id:
            ext_id = hashlib.sha1(title.encode("utf-8", errors="ignore")).hexdigest()[:16]

        msgs: List[Dict[str, Any]] = []
        for item in conv["chat_messages"]:
            if not isinstance(item, dict):
                continue
            role = _normalize_role(item.get("sender") or item.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                text = _extract_text_parts(item.get("content"))
            if not text:
                continue
            ts = _parse_timestamp(item.get("created_at") or conv.get("created_at"))
            msgs.append({"role": role, "content": text, "created_at": ts})

        if msgs:
            threads.append(
                {
                    "provider": "claude",
                    "thread_id": ext_id,
                    "title": title,
                    "url": f"https://claude.ai/chat/{ext_id}",
                    "messages": msgs,
                }
            )
    return threads


def _parse_gemini_json(data: Any) -> List[Dict[str, Any]]:
    threads: List[Dict[str, Any]] = []

    items: List[Any] = []
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in ("conversations", "threads", "history", "activities", "items"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
        if not items and any(k in data for k in ("messages", "turns", "contents")):
            items = [data]

    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue

        # Structured Gemini conversation (messages/turns/contents)
        nested = item.get("messages") or item.get("turns") or item.get("contents")
        if isinstance(nested, list):
            ext_id = str(item.get("id") or item.get("thread_id") or f"gemini_{idx}").strip()
            title = str(item.get("title") or "Gemini Conversation").strip()
            msgs: List[Dict[str, Any]] = []
            for m in nested:
                if not isinstance(m, dict):
                    continue
                role = _normalize_role(m.get("role") or m.get("sender") or "")
                if role not in ("user", "assistant"):
                    continue
                txt = _extract_text_parts(m.get("parts") or m.get("content") or m.get("text"))
                if txt:
                    msgs.append({"role": role, "content": txt, "created_at": _parse_timestamp(m.get("timestamp") or m.get("created_at") or item.get("time"))})
            if msgs:
                threads.append({"provider": "gemini", "thread_id": ext_id, "title": title, "url": str(item.get("url") or ""), "messages": msgs})
            continue

        # Google Takeout MyActivity.json format
        header = str(item.get("header") or "").lower()
        raw_title = str(item.get("title") or "").strip()
        is_takeout = ("gemini" in header or "bard" in header or "safeHtmlItem" in item or raw_title.lower().startswith(("prompted ", "asked ")))
        if not is_takeout:
            continue

        prompt_txt = re.sub(r"^(?:Prompted|Asked|Searched for)\s+", "", raw_title, flags=re.I).strip()
        ts = _parse_timestamp(item.get("time") or item.get("timestamp"))
        resp_pieces: List[str] = []
        for sh in item.get("safeHtmlItem") or []:
            if isinstance(sh, dict) and sh.get("html"):
                cleaned = _strip_html(sh["html"])
                if cleaned:
                    resp_pieces.append(cleaned)
        if not resp_pieces and isinstance(item.get("subtitles"), list):
            for sub in item["subtitles"]:
                if isinstance(sub, dict) and sub.get("name"):
                    resp_pieces.append(str(sub["name"]).strip())
        if not resp_pieces and item.get("description"):
            resp_pieces.append(str(item["description"]).strip())

        msgs = []
        if prompt_txt:
            msgs.append({"role": "user", "content": prompt_txt, "created_at": ts})
        resp_txt = "\n\n".join(p for p in resp_pieces if p).strip()
        if resp_txt:
            msgs.append({"role": "assistant", "content": resp_txt, "created_at": ts})

        if msgs:
            seed = f"{ts}\n{prompt_txt}\n{resp_txt[:120]}"
            ext_id = "gemini_" + hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:16]
            threads.append(
                {
                    "provider": "gemini",
                    "thread_id": ext_id,
                    "title": (prompt_txt or "Gemini Activity")[:120],
                    "url": str(item.get("titleUrl") or ""),
                    "messages": msgs,
                }
            )
    return threads


def _parse_json_export(raw_bytes: bytes) -> Tuple[str, List[Dict[str, Any]]]:
    parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    if isinstance(parsed, dict) and ("mapping" in parsed or "chat_messages" in parsed):
        parsed = [parsed]

    if isinstance(parsed, list) and parsed:
        sample = next((x for x in parsed if isinstance(x, dict)), None)
        if sample is not None:
            if isinstance(sample.get("mapping"), dict):
                return "chatgpt", _parse_chatgpt_conversations(parsed)
            if isinstance(sample.get("chat_messages"), list):
                return "claude", _parse_claude_conversations(parsed)

    gemini_threads = _parse_gemini_json(parsed)
    if gemini_threads:
        return "gemini", gemini_threads

    return "other", []


def _parse_markdown_or_text(filename: str, raw_bytes: bytes) -> Tuple[str, List[Dict[str, Any]]]:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return "other", []
    stem = Path(filename or "note").stem or "Imported Note"
    first_h = re.match(r"^#\s+(.+)$", text, flags=re.M)
    title = first_h.group(1).strip()[:160] if first_h else stem
    ext_id = "note_" + hashlib.sha1(f"{filename}\n{text[:256]}".encode("utf-8", errors="ignore")).hexdigest()[:16]
    return "other", [
        {
            "provider": "other",
            "thread_id": ext_id,
            "title": title,
            "url": "",
            "messages": [{"role": "user", "content": text, "created_at": _now_iso()}],
        }
    ]


def _validate_zip_entry_info(info: zipfile.ZipInfo) -> None:
    """Validate zip entry path and compression metrics strictly in memory."""
    raw_name = str(info.filename or "")
    norm = raw_name.replace("\\", "/")
    if (
        norm.startswith("/")
        or re.match(r"^[A-Za-z]:", raw_name)
        or ".." in norm.split("/")
    ):
        raise ValueError(f"Unsafe archive entry path rejected: {raw_name}")

    uncomp = max(0, int(info.file_size))
    comp = max(0, int(info.compress_size))
    if uncomp > MAX_ZIP_ENTRY_BYTES:
        raise PayloadTooLargeError("Single archive entry exceeds 50 MB uncompressed limit.")
    if comp > 0 and (float(uncomp) / float(comp)) > MAX_ZIP_RATIO:
        raise PayloadTooLargeError("Suspicious archive compression ratio exceeds 100:1 limit.")
    if comp == 0 and uncomp > 1024:
        raise PayloadTooLargeError("Suspicious zero-compressed archive entry rejected.")


def _read_zip_entry_bounded(zf: zipfile.ZipFile, name: str, budget_remaining: int) -> bytes:
    """Read a zip entry strictly in memory while enforcing per-entry and cumulative byte budgets."""
    limit = min(int(budget_remaining), MAX_ZIP_ENTRY_BYTES)
    chunks: List[bytes] = []
    read_bytes = 0
    with zf.open(name, "r") as fp:
        while True:
            block = fp.read(65536)
            if not block:
                break
            read_bytes += len(block)
            if read_bytes > limit:
                raise PayloadTooLargeError("Archive uncompressed size exceeds safety limit.")
            chunks.append(block)
    return b"".join(chunks)


def import_export_file(filename: str, raw_bytes: bytes) -> Dict[str, Any]:
    """Auto-detect and import ChatGPT/Claude/Gemini/Markdown archives into external AI memory."""
    fname = Path(str(filename or "export.json")).name.strip() or "export.json"
    ext = Path(fname).suffix.lower()
    if not raw_bytes:
        raise ValueError("Uploaded file is empty.")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise PayloadTooLargeError("Uploaded file exceeds 50 MB limit.")

    parsed_batches: List[Tuple[str, List[Dict[str, Any]]]] = []

    if ext == ".zip" or raw_bytes[:2] == b"PK":
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw_bytes))
        except zipfile.BadZipFile as exc:
            raise ValueError(f"Invalid ZIP archive: {exc}") from exc

        with zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            if len(infos) > MAX_ZIP_ENTRIES:
                raise PayloadTooLargeError(f"Archive exceeds maximum of {MAX_ZIP_ENTRIES} files.")
            for info in infos:
                _validate_zip_entry_info(info)
            declared_total = sum(max(0, int(i.file_size)) for i in infos)
            if declared_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise PayloadTooLargeError("Archive uncompressed size exceeds 200 MB limit.")

            budget = MAX_ZIP_UNCOMPRESSED_BYTES
            names = [i.filename for i in infos]
            json_names = [n for n in names if n.lower().endswith(".json")]
            # Prioritize conversations.json / MyActivity.json first
            json_names.sort(
                key=lambda n: (
                    0 if Path(n).name.lower() in ("conversations.json", "myactivity.json") else 1,
                    len(n),
                )
            )
            for jname in json_names:
                base_lower = Path(jname).name.lower()
                if base_lower in ("user.json", "shared_conversations.json", "message_feedback.json", "model_comparisons.json"):
                    continue
                data = _read_zip_entry_bounded(zf, jname, budget)
                budget -= len(data)
                try:
                    prov, threads = _parse_json_export(data)
                    if threads:
                        parsed_batches.append((prov, threads))
                except PayloadTooLargeError:
                    raise
                except Exception:
                    continue

            if not parsed_batches:
                for mname in [n for n in names if Path(n).suffix.lower() in (".md", ".txt")]:
                    data = _read_zip_entry_bounded(zf, mname, budget)
                    budget -= len(data)
                    try:
                        prov, threads = _parse_markdown_or_text(Path(mname).name, data)
                        if threads:
                            parsed_batches.append((prov, threads))
                    except PayloadTooLargeError:
                        raise
                    except Exception:
                        continue
    elif ext == ".json":
        prov, threads = _parse_json_export(raw_bytes)
        if threads:
            parsed_batches.append((prov, threads))
    elif ext in (".md", ".txt", ".markdown"):
        prov, threads = _parse_markdown_or_text(fname, raw_bytes)
        if threads:
            parsed_batches.append((prov, threads))
    else:
        # Try JSON first, then fallback to text
        try:
            prov, threads = _parse_json_export(raw_bytes)
            if threads:
                parsed_batches.append((prov, threads))
        except Exception:
            prov, threads = _parse_markdown_or_text(fname, raw_bytes)
            if threads:
                parsed_batches.append((prov, threads))

    if not parsed_batches:
        raise ValueError("No recognizable ChatGPT, Claude, Gemini, or Markdown conversations found in file.")

    detected_provider = parsed_batches[0][0]
    threads_imported = 0
    total_inserted = 0
    total_skipped = 0

    for _, thread_list in parsed_batches:
        for th in thread_list:
            res = ingest_messages(
                provider=th["provider"],
                thread_id=th["thread_id"],
                title=th["title"],
                url=th.get("url", ""),
                messages=th["messages"],
            )
            threads_imported += 1
            total_inserted += int(res["inserted"])
            total_skipped += int(res["skipped"])

    return {
        "provider": detected_provider,
        "threads_imported": threads_imported,
        "messages_inserted": total_inserted,
        "messages_skipped": total_skipped,
    }


# ---------------------------------------------------------------------------
# Hybrid Search, Thread Listing & Deletion
# ---------------------------------------------------------------------------

_FTS_STOPWORDS = frozenset({
    "what", "is", "are", "was", "were", "my", "me", "i", "from", "latest",
    "recent", "last", "newest", "external", "ai", "chat", "chats", "the",
    "a", "an", "in", "on", "at", "to", "for", "of", "about", "did", "do",
    "does", "we", "you", "with", "that", "this", "it", "have", "had",
    "today", "just", "any", "all",
})

_RECENCY_RE = re.compile(r"\b(?:latest|last|recent|newest|today|just)\b", re.IGNORECASE)


def _sanitize_fts_query(query: str) -> str:
    """Extract safe FTS5 OR-joined quoted terms, removing stopwords and punctuation."""
    raw_tokens = re.findall(r"[A-Za-z0-9_]+", query or "")
    terms: List[str] = []
    seen = set()
    for tok in raw_tokens:
        low = tok.lower()
        if low in _FTS_STOPWORDS:
            continue
        if len(tok) < 2 and not tok.isdigit():
            continue
        if low not in seen:
            seen.add(low)
            terms.append(tok)
    if not terms:
        return ""
    return " OR ".join(f'"{t}"' for t in terms[:8])


def _format_hit_snippet(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    content = str(row["content"] or "").strip()
    if row["role"] == "user":
        nxt = conn.execute(
            "SELECT content FROM external_messages "
            "WHERE thread_id=? AND id>? AND role='assistant' ORDER BY id ASC LIMIT 1",
            (row["db_thread_id"], row["msg_id"]),
        ).fetchone()
        if nxt and nxt["content"]:
            ans = str(nxt["content"]).strip()
            return f"User: {content[:140]} | Assistant: {ans}"
    elif row["role"] == "assistant":
        prev = conn.execute(
            "SELECT content FROM external_messages "
            "WHERE thread_id=? AND id<? AND role='user' ORDER BY id DESC LIMIT 1",
            (row["db_thread_id"], row["msg_id"]),
        ).fetchone()
        if prev and prev["content"]:
            qtxt = str(prev["content"]).strip()
            return f"User: {qtxt[:120]} | Assistant: {content}"
    return content


def search_external_memory(
    query: str,
    provider: str = "",
    limit: int = 5,
    max_total_chars: int = _MAX_TOTAL_SEARCH_CHARS,
) -> List[Dict[str, Any]]:
    """Hybrid FTS5 + ChromaDB + recency-aware search returning bounded snippets (<1800 chars)."""
    q = (query or "").strip()
    prov_filter = _normalize_provider(provider) if (provider or "").strip() else ""
    lim = max(1, min(int(limit or 5), 30))

    conn = _get_conn()
    candidates: List[Dict[str, Any]] = []
    seen_threads = set()

    # 1. SQLite FTS5 keyword search (sanitized, stopword-filtered OR query)
    fts_expr = _sanitize_fts_query(q)
    if fts_expr:
        sql = (
            "SELECT m.id AS msg_id, m.thread_id AS db_thread_id, m.role, m.content, m.created_at, "
            "t.provider, t.external_thread_id, t.title, t.url "
            "FROM external_messages_fts f "
            "JOIN external_messages m ON m.id = f.rowid "
            "JOIN external_threads t ON t.id = m.thread_id "
            "WHERE external_messages_fts MATCH ? "
        )
        params: List[Any] = [fts_expr]
        if prov_filter:
            sql += "AND t.provider = ? "
            params.append(prov_filter)
        sql += "ORDER BY bm25(external_messages_fts) LIMIT ?"
        params.append(lim * 3)

        try:
            for r in conn.execute(sql, params).fetchall():
                tkey = (r["provider"], r["external_thread_id"])
                if tkey in seen_threads:
                    continue
                seen_threads.add(tkey)
                candidates.append(
                    {
                        "provider": r["provider"],
                        "title": r["title"] or "Untitled",
                        "date": (r["created_at"] or "")[:10],
                        "snippet": _format_hit_snippet(conn, r),
                        "thread_id": r["external_thread_id"],
                        "db_thread_id": int(r["db_thread_id"]),
                        "url": r["url"] or "",
                        "role": r["role"],
                        "source": "fts5",
                    }
                )
        except Exception as exc:
            logging.warning("external_messages_fts query failed: %s", exc)

    # 2. ChromaDB semantic search
    col = _get_chroma_collection() if q else None
    if col is not None:
        try:
            from jarvis.memory.memory import _chroma_lock

            query_kwargs: Dict[str, Any] = {
                "query_texts": [q],
                "n_results": max(lim * 2, 4),
            }
            if prov_filter:
                query_kwargs["where"] = {"provider": prov_filter}

            with _chroma_lock:
                qres = col.query(**query_kwargs)

            docs = (qres.get("documents") or [[]])[0]
            metas = (qres.get("metadatas") or [[]])[0]
            dists = (qres.get("distances") or [[]])[0]
            for doc, meta, dist in zip(docs, metas, dists):
                if float(dist) > 0.85:
                    continue
                meta = meta if isinstance(meta, dict) else {}
                prov = str(meta.get("provider") or "other")
                ext_tid = str(meta.get("external_thread_id") or "")
                tkey = (prov, ext_tid)
                if ext_tid and tkey in seen_threads:
                    continue
                if ext_tid:
                    seen_threads.add(tkey)
                candidates.append(
                    {
                        "provider": prov,
                        "title": str(meta.get("title") or "Untitled"),
                        "date": str(meta.get("date") or "")[:10],
                        "snippet": str(doc or "").strip(),
                        "thread_id": ext_tid,
                        "db_thread_id": int(meta.get("thread_db_id") or 0),
                        "url": "",
                        "role": "exchange",
                        "source": "semantic",
                    }
                )
        except Exception as exc:
            logging.warning("external_ai_memory semantic search failed: %s", exc)

    # 3. Recency-aware fallback: latest synced conversations when query asks for recent/latest or < 2 hits
    wants_recency = (not q) or bool(_RECENCY_RE.search(q))
    if (wants_recency or len(candidates) < 2) and len(candidates) < lim:
        rec_sql = (
            "SELECT m.id AS msg_id, m.thread_id AS db_thread_id, m.role, m.content, m.created_at, "
            "t.provider, t.external_thread_id, t.title, t.url, t.updated_at "
            "FROM external_messages m "
            "JOIN external_threads t ON t.id = m.thread_id "
        )
        rec_params: List[Any] = []
        if prov_filter:
            rec_sql += "WHERE t.provider = ? "
            rec_params.append(prov_filter)
        rec_sql += "ORDER BY t.updated_at DESC, m.id DESC LIMIT ?"
        rec_params.append(lim * 4)

        try:
            for r in conn.execute(rec_sql, rec_params).fetchall():
                if len(candidates) >= lim:
                    break
                tkey = (r["provider"], r["external_thread_id"])
                if tkey in seen_threads:
                    continue
                seen_threads.add(tkey)
                candidates.append(
                    {
                        "provider": r["provider"],
                        "title": r["title"] or "Untitled",
                        "date": (r["created_at"] or r["updated_at"] or "")[:10],
                        "snippet": _format_hit_snippet(conn, r),
                        "thread_id": r["external_thread_id"],
                        "db_thread_id": int(r["db_thread_id"]),
                        "url": r["url"] or "",
                        "role": r["role"],
                        "source": "recent",
                    }
                )
        except Exception as exc:
            logging.warning("external_ai_memory recency fallback failed: %s", exc)

    # 4. Bound individual snippets and total cumulative character budget (<1800 chars)
    bounded: List[Dict[str, Any]] = []
    budget = max(300, int(max_total_chars))
    used = 0
    for item in candidates[:lim]:
        raw_snip = re.sub(r"\s+", " ", item["snippet"]).strip()
        snip = raw_snip[:320].rstrip() + ("..." if len(raw_snip) > 320 else "")
        est = len(item["provider"]) + len(item["title"]) + len(item["date"]) + len(snip) + 24
        if used + est > budget and bounded:
            break
        used += est
        item["snippet"] = snip
        bounded.append(item)

    return bounded


def list_external_threads(provider: str = "", limit: int = 30) -> List[Dict[str, Any]]:
    """List recently synced external AI threads with message counts and compact previews."""
    prov_filter = _normalize_provider(provider) if (provider or "").strip() else ""
    lim = max(1, min(int(limit or 30), 100))
    conn = _get_conn()

    sql = (
        "SELECT t.id, t.provider, t.external_thread_id, t.title, t.url, "
        "t.created_at, t.updated_at, COUNT(m.id) AS message_count "
        "FROM external_threads t "
        "LEFT JOIN external_messages m ON m.thread_id = t.id "
    )
    params: List[Any] = []
    if prov_filter:
        sql += "WHERE t.provider = ? "
        params.append(prov_filter)
    sql += "GROUP BY t.id ORDER BY t.updated_at DESC, t.id DESC LIMIT ?"
    params.append(lim)

    threads: List[Dict[str, Any]] = []
    for r in conn.execute(sql, params).fetchall():
        td = dict(r)
        prev_rows = conn.execute(
            "SELECT role, content, created_at FROM external_messages "
            "WHERE thread_id=? ORDER BY id ASC LIMIT 8",
            (td["id"],),
        ).fetchall()
        td["preview_messages"] = [
            {
                "role": pr["role"],
                "content": str(pr["content"] or "")[:500],
                "created_at": pr["created_at"],
            }
            for pr in prev_rows
        ]
        threads.append(td)
    return threads


def delete_external_thread(thread_db_id: int) -> Dict[str, Any]:
    """Delete an external AI thread from SQLite, FTS5, and ChromaDB."""
    try:
        tid = int(thread_db_id)
    except (TypeError, ValueError):
        return {"ok": False, "deleted": 0, "error": "Invalid thread_id"}

    with _DB_LOCK:
        conn = _get_conn()
        row = conn.execute("SELECT id FROM external_threads WHERE id=?", (tid,)).fetchone()
        if row is None:
            return {"ok": False, "deleted": 0, "error": f"Thread {tid} not found"}

        msg_ids = [
            int(r[0])
            for r in conn.execute("SELECT id FROM external_messages WHERE thread_id=?", (tid,)).fetchall()
        ]
        if msg_ids:
            placeholders = ",".join("?" for _ in msg_ids)
            conn.execute(f"DELETE FROM external_messages_fts WHERE rowid IN ({placeholders})", msg_ids)
        conn.execute("DELETE FROM external_threads WHERE id=?", (tid,))
        conn.commit()

    col = _get_chroma_collection()
    if col is not None:
        try:
            from jarvis.memory.memory import _chroma_lock

            with _chroma_lock:
                col.delete(where={"thread_db_id": tid})
        except Exception:
            pass

    return {"ok": True, "deleted": 1, "id": tid}


def get_bridge_stats() -> Dict[str, Any]:
    """Return aggregate thread/message counts per provider and last sync timestamp."""
    conn = _get_conn()
    provider_threads = {p: 0 for p in VALID_PROVIDERS}
    provider_messages = {p: 0 for p in VALID_PROVIDERS}

    for r in conn.execute(
        "SELECT provider, COUNT(*) AS cnt FROM external_threads GROUP BY provider"
    ).fetchall():
        p = str(r["provider"] or "other").lower()
        provider_threads[p] = int(r["cnt"] or 0)

    for r in conn.execute(
        "SELECT t.provider, COUNT(m.id) AS cnt "
        "FROM external_messages m JOIN external_threads t ON t.id = m.thread_id "
        "GROUP BY t.provider"
    ).fetchall():
        p = str(r["provider"] or "other").lower()
        provider_messages[p] = int(r["cnt"] or 0)

    meta_row = conn.execute("SELECT value FROM sync_meta WHERE key='last_sync_at'").fetchone()
    last_sync = meta_row["value"] if meta_row and meta_row["value"] else ""
    if not last_sync:
        max_row = conn.execute("SELECT MAX(updated_at) FROM external_threads").fetchone()
        last_sync = str(max_row[0] or "") if max_row else ""

    return {
        "total_threads": sum(provider_threads.values()),
        "total_messages": sum(provider_messages.values()),
        "provider_counts": provider_threads,
        "provider_message_counts": provider_messages,
        "last_sync_at": last_sync,
    }
