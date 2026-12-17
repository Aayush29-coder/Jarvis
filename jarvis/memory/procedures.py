"""
procedures.py — Portable Tier-0 Procedural Memory engine for Jarvis.

Passively records successful non-destructive tool workflows into SQLite +
ChromaDB ("jarvis_procedures") and replays them in <30ms (0 tokens, 0 VRAM)
on repeated requests, with automatic self-healing on errors.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
import inspect
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from jarvis.core.paths import APP_DIR, DATA_DIR, DB_PATH, DEFAULT_PROCEDURES_JSON

# Strictly read-only, side-effect-free lookup tools eligible for 0-token Tier-0 auto-replay.
# Any tool that mutates local/OS/browser state, deletes data, launches apps/URLs, or spawns
# external commands/subprocesses MUST NOT be included here.
SAFE_CACHEABLE_TOOLS = frozenset({
    "read_clipboard",
    "inspect_active_app",
    "list_open_taskbar_apps",
    "browser_inspect_page",
    "get_current_datetime",
    "recall_notes",
    "get_jarvis_briefing",
    "search_local_documents",
    "list_onshape_documents",
    "list_onshape_parts",
    "ask_local_brain",
})

_STARTER_PATH = DEFAULT_PROCEDURES_JSON
_DB_LOCK = threading.Lock()
_TLS = threading.local()
_PROC_COLLECTION = None
_INITIALIZED = False


def _get_conn() -> sqlite3.Connection:
    if not getattr(_TLS, "conn", None):
        conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.row_factory = sqlite3.Row
        _TLS.conn = conn
        try:
            from jarvis.core.reset import register_sqlite_connection
            register_sqlite_connection(conn)
        except Exception:
            pass
    return _TLS.conn


def _get_proc_collection():
    global _PROC_COLLECTION
    if _PROC_COLLECTION is not None:
        return _PROC_COLLECTION
    try:
        from jarvis.memory.memory import get_chroma_client
        client, ef, lock = get_chroma_client()
        with lock:
            if _PROC_COLLECTION is None:
                try:
                    _PROC_COLLECTION = client.get_or_create_collection(
                        name="jarvis_procedures",
                        embedding_function=ef,
                        configuration={"hnsw": {"space": "cosine"}},
                    )
                except TypeError:
                    _PROC_COLLECTION = client.get_or_create_collection(
                        name="jarvis_procedures",
                        embedding_function=ef,
                        metadata={"hnsw:space": "cosine"},
                    )
    except Exception as exc:
        logging.warning("procedures ChromaDB init skipped: %s", exc)
        _PROC_COLLECTION = None
    return _PROC_COLLECTION


def _ensure_initialized() -> None:
    global _INITIALIZED
    if _INITIALIZED:
        return
    with _DB_LOCK:
        if _INITIALIZED:
            return
        conn = _get_conn()
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS procedures (
                id TEXT PRIMARY KEY,
                intent_template TEXT NOT NULL,
                regex_pattern TEXT NOT NULL DEFAULT '',
                params_json TEXT NOT NULL DEFAULT '[]',
                steps_json TEXT NOT NULL DEFAULT '[]',
                risk_level TEXT NOT NULL DEFAULT 'safe',
                status TEXT NOT NULL DEFAULT 'active',
                success_count INTEGER NOT NULL DEFAULT 0,
                fail_count INTEGER NOT NULL DEFAULT 0,
                last_used TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
        count = conn.execute("SELECT COUNT(*) FROM procedures").fetchone()[0]
        if count == 0 and _STARTER_PATH.exists():
            _seed_starter_pack(conn)
        _INITIALIZED = True


def _seed_starter_pack(conn: sqlite3.Connection) -> None:
    try:
        items = json.loads(_STARTER_PATH.read_text(encoding="utf-8"))
        if not isinstance(items, list):
            return
    except Exception:
        return

    now = datetime.now().isoformat(timespec="seconds")
    col = _get_proc_collection()
    for item in items:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        intent = str(item.get("intent_template") or "").strip()
        if not pid or not intent:
            continue
        regex_pat = str(item.get("regex_pattern") or "")
        params = item.get("params") or []
        steps = sanitize_to_portable(item.get("steps") or [])
        risk = str(item.get("risk_level") or "safe")

        conn.execute(
            """
            INSERT OR IGNORE INTO procedures
            (id, intent_template, regex_pattern, params_json, steps_json,
             risk_level, status, success_count, fail_count, last_used, created_at)
            VALUES (?,?,?,?,?,?, 'active', 0, 0, '', ?)
            """,
            (pid, intent, regex_pat, json.dumps(params), json.dumps(steps), risk, now),
        )
        if col is not None:
            try:
                from jarvis.memory.memory import _chroma_lock
                with _chroma_lock:
                    col.upsert(ids=[pid], documents=[intent], metadatas=[{"status": "active"}])
            except Exception:
                pass
    conn.commit()


def sanitize_to_portable(value: Any) -> Any:
    """Replace machine-specific paths with portable runtime tokens."""
    if isinstance(value, dict):
        return {k: sanitize_to_portable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_to_portable(v) for v in value]
    if not isinstance(value, str):
        return value

    home = Path.home()
    replacements = [
        (str(DATA_DIR), "{{DATA_DIR}}"),
        (str(home / "Desktop"), "{{DESKTOP}}"),
        (str(home / "Documents"), "{{DOCUMENTS}}"),
        (str(home), "{{USER_HOME}}"),
    ]
    out = value
    for raw_path, token in replacements:
        if not raw_path:
            continue
        for variant in {raw_path, raw_path.replace("\\", "/"), raw_path.replace("/", "\\")}:
            pattern = re.compile(re.escape(variant), re.IGNORECASE)
            out = pattern.sub(token, out)
    return out


def resolve_runtime_tokens(args_dict: Any, slot_values: Optional[Dict[str, str]] = None) -> Any:
    """Expand portable runtime tokens and slot values dynamically at execution time."""
    if isinstance(args_dict, dict):
        return {k: resolve_runtime_tokens(v, slot_values) for k, v in args_dict.items()}
    if isinstance(args_dict, list):
        return [resolve_runtime_tokens(v, slot_values) for v in args_dict]
    if not isinstance(args_dict, str):
        return args_dict

    home = Path.home()
    out = args_dict
    runtime_map = {
        "{{DATA_DIR}}": str(DATA_DIR),
        "{{DESKTOP}}": str(home / "Desktop"),
        "{{DOCUMENTS}}": str(home / "Documents"),
        "{{USER_HOME}}": str(home),
    }
    for tok, val in runtime_map.items():
        if tok in out:
            out = out.replace(tok, val)
    if slot_values:
        for k, v in slot_values.items():
            out = out.replace(f"{{{{{k}}}}}", str(v))
    return out


def _is_soft_error(result: Any) -> bool:
    """Return True if a tool result (dict or JSON/text string) indicates a soft failure."""
    if result is None:
        return False

    obj = result
    if isinstance(result, str):
        stripped = result.strip()
        low = stripped.lower()
        if low.startswith("error:") or low.startswith("failed:"):
            return True
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                obj = json.loads(stripped)
            except Exception:
                obj = None
        else:
            obj = None

    if isinstance(obj, dict):
        if obj.get("error"):
            return True
        if obj.get("ok") is False:
            return True
        status = str(obj.get("status") or "").strip().lower()
        bad_tokens = ("error", "fail", "not_connected", "cdp_not_connected", "timeout", "missing")
        if any(tok in status for tok in bad_tokens):
            return True
    return False


def _build_regex_from_template(intent_template: str, params: List[str]) -> str:
    """Convert an intent template like 'search notes for {{query}}' to an anchored regex."""
    if not params:
        return ""
    stripped = intent_template.strip()
    # Never generate overly broad regexes starting with a wildcard or lacking >=2 static words
    if stripped.startswith("{{"):
        return ""
    static_text = re.sub(r"\{\{\w+\}\}", " ", stripped)
    static_words = [w for w in re.findall(r"[a-zA-Z0-9]+", static_text)]
    if len(static_words) < 2:
        return ""

    parts = re.split(r"(\{\{\w+\}\})", stripped)
    regex_parts = ["^"]
    seen = set()
    for part in parts:
        m = re.fullmatch(r"\{\{(\w+)\}\}", part)
        if m:
            pname = m.group(1)
            if pname not in seen:
                regex_parts.append(f"(?P<{pname}>.+?)")
                seen.add(pname)
            else:
                regex_parts.append(f"(?P={pname})")
        elif part:
            # Collapse whitespace runs into \s+
            tokens = re.split(r"(\s+)", part)
            for tok in tokens:
                if not tok:
                    continue
                if tok.isspace():
                    regex_parts.append(r"\s+")
                else:
                    regex_parts.append(re.escape(tok))
    regex_parts.append("$")
    return "".join(regex_parts)


def record_successful_trace(user_text: str, executed_steps: List[Dict[str, Any]]) -> Optional[str]:
    """Passively record a verified non-destructive workflow trace for Tier-0 replay."""
    _ensure_initialized()
    clean_text = (user_text or "").strip()
    if not clean_text or not executed_steps:
        return None

    normalized_steps: List[Dict[str, Any]] = []
    for step in executed_steps:
        if not isinstance(step, dict):
            return None
        tname = str(step.get("tool") or step.get("name") or "").strip()
        if not tname or tname not in SAFE_CACHEABLE_TOOLS:
            return None
        if step.get("status") == "error":
            return None
        step_out = step.get("output") if "output" in step else step.get("result")
        if _is_soft_error(step_out):
            return None
        targs = step.get("args") if isinstance(step.get("args"), dict) else (
            step.get("arguments") if isinstance(step.get("arguments"), dict) else {}
        )
        normalized_steps.append({"tool": tname, "args": sanitize_to_portable(dict(targs))})

    # Auto-parameterize string args (>=3 chars) appearing verbatim in user_text
    intent_template = clean_text
    params: List[str] = []
    for step in normalized_steps:
        for arg_key, arg_val in list(step["args"].items()):
            if not isinstance(arg_val, str):
                continue
            val_stripped = arg_val.strip()
            if len(val_stripped) < 3 or "{{" in val_stripped:
                continue
            m = re.search(re.escape(val_stripped), intent_template, re.IGNORECASE)
            if m:
                pname = re.sub(r"[^a-zA-Z0-9_]", "_", arg_key) or "arg"
                if pname not in params:
                    params.append(pname)
                placeholder = f"{{{{{pname}}}}}"
                intent_template = (
                    intent_template[:m.start()] + placeholder + intent_template[m.end():]
                )
                step["args"][arg_key] = placeholder

    regex_pattern = _build_regex_from_template(intent_template, params)
    proc_id = "proc_" + hashlib.sha1(intent_template.lower().encode("utf-8")).hexdigest()[:16]
    now = datetime.now().isoformat(timespec="seconds")

    conn = _get_conn()
    with _DB_LOCK:
        conn.execute(
            """
            INSERT INTO procedures
            (id, intent_template, regex_pattern, params_json, steps_json,
             risk_level, status, success_count, fail_count, last_used, created_at)
            VALUES (?,?,?,?,?, 'safe', 'active', 1, 0, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                intent_template=excluded.intent_template,
                regex_pattern=excluded.regex_pattern,
                params_json=excluded.params_json,
                steps_json=excluded.steps_json,
                risk_level='safe',
                status='active',
                last_used=excluded.last_used
            """,
            (
                proc_id,
                intent_template,
                regex_pattern,
                json.dumps(params),
                json.dumps(normalized_steps),
                now,
                now,
            ),
        )
        conn.commit()

    col = _get_proc_collection()
    if col is not None:
        try:
            from jarvis.memory.memory import _chroma_lock
            with _chroma_lock:
                col.upsert(
                    ids=[proc_id],
                    documents=[intent_template],
                    metadatas=[{"status": "active", "risk_level": "safe"}],
                )
        except Exception as exc:
            logging.warning("procedures ChromaDB upsert failed: %s", exc)

    return proc_id


def _invoke_tool(fn: Callable[..., Any], args: Dict[str, Any]) -> Any:
    if inspect.iscoroutinefunction(fn):
        try:
            asyncio.get_running_loop()
            with ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, fn(**args)).result(timeout=60.0)
        except RuntimeError:
            return asyncio.run(fn(**args))
    res = fn(**args)
    if inspect.isawaitable(res):
        try:
            asyncio.get_running_loop()
            with ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, res).result(timeout=60.0)
        except RuntimeError:
            return asyncio.run(res)
    return res


def format_tool_reply(tool_name: str, result: Any) -> str:
    """Format a tool's raw return value into clean, human-readable text (never raw JSON)."""
    if result is None:
        return "Done."

    data = result
    if isinstance(result, str):
        stripped = result.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                data = json.loads(stripped)
            except Exception:
                return stripped
        else:
            return stripped

    if not isinstance(data, dict):
        return str(data)

    if tool_name == "recall_notes":
        q = str(data.get("query") or "").strip()
        bullets: List[str] = []
        seen = set()

        kw = data.get("keyword")
        if isinstance(kw, dict):
            for f in kw.get("facts") or []:
                line = f"{f.get('key', '')}: {f.get('value', '')}".strip(": ")
                if line and line not in seen:
                    seen.add(line)
                    bullets.append(line)
            for t in kw.get("turns") or []:
                ut = str(t.get("user_text") or "").strip()
                jt = str(t.get("jarvis_text") or "").strip()
                line = ut if ut else jt
                if line and line not in seen:
                    seen.add(line)
                    bullets.append(line[:180])

        for s in data.get("semantic") or []:
            txt = str(s.get("text") or "").strip()
            if txt and txt not in seen:
                seen.add(txt)
                bullets.append(txt[:180])

        if not bullets:
            # Handle no-query profile/facts dict
            if "facts" in data and isinstance(data["facts"], dict):
                for k, v in list(data["facts"].items())[:5]:
                    bullets.append(f"{k}: {v}")
            if not bullets:
                return f"No relevant notes found for '{q}'." if q else "No saved notes found."

        header = f"Found {len(bullets)} memory match(es) for '{q}':" if q else f"Found {len(bullets)} saved note(s):"
        return header + "\n" + "\n".join(f"• {b}" for b in bullets[:5])

    if tool_name == "search_local_documents":
        matches = data.get("results") or data.get("matches") or data.get("chunks") or []
        if not matches:
            q = str(data.get("query") or "").strip()
            return f"No matching local documents found for '{q}'." if q else "No matching local documents found."
        lines: List[str] = []
        for item in matches[:5]:
            if isinstance(item, dict):
                fname = item.get("filename") or item.get("file") or item.get("source") or "Document"
                page = item.get("page")
                snip = str(item.get("snippet") or item.get("text") or "").strip().replace("\n", " ")[:140]
                loc = f"{fname} (p.{page})" if page is not None else str(fname)
                lines.append(f"• {loc}: {snip}" if snip else f"• {loc}")
            else:
                lines.append(f"• {str(item)[:140]}")
        return f"Found {len(matches)} document match(es):\n" + "\n".join(lines)

    for key in ("message", "summary", "reply", "response"):
        val = data.get(key)
        if val:
            return str(val).strip()

    status = str(data.get("status") or "").strip()
    target = str(data.get("target") or data.get("app") or data.get("opened") or "").strip()
    if status and target:
        return f"{status.replace('_', ' ').capitalize()}: {target}"
    if status:
        return status.replace("_", " ").capitalize()

    parts = [f"{k}: {v}" for k, v in data.items() if v not in (None, "", [], {})]
    return ", ".join(parts) if parts else "Done."


def try_execute_procedure(
    user_text: str,
    tool_registry: Dict[str, Callable[..., Any]],
    broadcast_fn: Optional[Callable[[str], None]] = None,
    permission_broker: Optional[Any] = None,
    task_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Attempt Tier-0 procedural replay (<30ms, 0 tokens). Returns result dict or None."""
    _ensure_initialized()
    clean_text = (user_text or "").strip()
    if not clean_text or not tool_registry:
        return None

    conn = _get_conn()
    matched_row = None
    slot_values: Dict[str, str] = {}
    col = _get_proc_collection()

    # 1. Fast pass: active safe procedures with anchored regex_pattern (>=2 static words)
    rows = conn.execute(
        "SELECT * FROM procedures WHERE status='active' AND risk_level='safe' AND regex_pattern != ''"
    ).fetchall()
    for row in rows:
        try:
            m = re.match(row["regex_pattern"], clean_text, re.IGNORECASE)
            if m:
                matched_row = row
                slot_values = {k: (v or "").strip() for k, v in m.groupdict().items()}
                break
        except re.error:
            continue

    # 2. Semantic pass via ChromaDB
    if matched_row is None and col is not None:
        try:
            from jarvis.memory.memory import _chroma_lock
            with _chroma_lock:
                qres = col.query(query_texts=[clean_text], n_results=3)
            ids = (qres.get("ids") or [[]])[0]
            dists = (qres.get("distances") or [[]])[0]
            for pid, dist in zip(ids, dists):
                similarity = 1.0 - float(dist)
                row = conn.execute("SELECT * FROM procedures WHERE id=?", (pid,)).fetchone()
                if row is None or row["status"] != "active" or row["risk_level"] != "safe":
                    continue
                params = json.loads(row["params_json"] or "[]")
                if not params:
                    if similarity >= 0.88:
                        matched_row = row
                        break
                elif similarity >= 0.82 and row["regex_pattern"]:
                    m = re.match(row["regex_pattern"], clean_text, re.IGNORECASE)
                    if m:
                        extracted = {k: (v or "").strip() for k, v in m.groupdict().items()}
                        if all(extracted.get(p) for p in params):
                            matched_row = row
                            slot_values = extracted
                            break
        except Exception as exc:
            logging.warning("procedures semantic query failed: %s", exc)

    if matched_row is None:
        return None

    proc_id = matched_row["id"]
    steps = json.loads(matched_row["steps_json"] or "[]")
    if not steps:
        return None

    # Safety gate before replay
    for st in steps:
        if st.get("tool") not in SAFE_CACHEABLE_TOOLS:
            return None

    t0 = time.perf_counter()
    tools_used: List[Dict[str, Any]] = []
    outputs: List[Any] = []

    try:
        from jarvis.security.permission_broker import get_permission_broker, make_denied_result

        broker = permission_broker if permission_broker is not None else get_permission_broker()
        prepared = [
            (st["tool"], resolve_runtime_tokens(st.get("args") or {}, slot_values))
            for st in steps
        ]
        if hasattr(broker, "request_batch_approval_sync"):
            decisions = broker.request_batch_approval_sync(prepared, task_id=task_id)
        else:
            decisions = [broker.request_approval_sync(tn, ra) for tn, ra in prepared]

        for (tname, resolved_args), decision in zip(prepared, decisions):
            fn = tool_registry.get(tname)
            st0 = time.perf_counter()

            if not decision.approved:
                denied_payload = make_denied_result(tname, decision)
                dt_ms = int((time.perf_counter() - t0) * 1000)
                st_ms = int((time.perf_counter() - st0) * 1000)
                tools_used.append({"name": tname, "status": "denied", "duration_ms": st_ms})
                outputs.append(denied_payload)
                return {
                    "reply": denied_payload["message"],
                    "tools_used": tools_used,
                    "outputs": outputs,
                    "source": "permission_denied",
                    "duration_ms": dt_ms,
                }

            if fn is None:
                raise RuntimeError(f"Tool '{tname}' not in registry")
            out = _invoke_tool(fn, resolved_args)
            if _is_soft_error(out):
                raise RuntimeError(f"Soft error from '{tname}': {out}")
            st_ms = int((time.perf_counter() - st0) * 1000)
            tools_used.append({"name": tname, "status": "ok", "duration_ms": st_ms})
            outputs.append(out)

        total_ms = int((time.perf_counter() - t0) * 1000)
        now = datetime.now().isoformat(timespec="seconds")
        with _DB_LOCK:
            conn.execute(
                "UPDATE procedures SET success_count = success_count + 1, last_used=? WHERE id=?",
                (now, proc_id),
            )
            conn.commit()

        if broadcast_fn is not None:
            try:
                broadcast_fn(f"procedure_cache · {total_ms}ms (0 tokens)")
            except Exception:
                pass

        last_out = outputs[-1] if outputs else ""
        last_tool = tools_used[-1]["name"] if tools_used else ""
        reply = format_tool_reply(last_tool, last_out)

        return {
            "reply": reply,
            "tools_used": tools_used,
            "outputs": outputs,
            "source": "procedure_cache",
            "duration_ms": total_ms,
        }
    except Exception as exc:
        logging.warning("Procedure '%s' failed (%s) -> marking stale.", proc_id, exc)
        with _DB_LOCK:
            conn.execute(
                "UPDATE procedures SET fail_count = fail_count + 1, status='stale' WHERE id=?",
                (proc_id,),
            )
            conn.commit()
        return None


def list_saved_procedures() -> Dict[str, Any]:
    """List saved Tier-0 procedures (active and stale) with hit and fail counts."""
    _ensure_initialized()
    conn = _get_conn()
    rows = conn.execute(
        "SELECT id, intent_template, steps_json, status, risk_level, success_count, fail_count, last_used, created_at "
        "FROM procedures ORDER BY success_count DESC, created_at DESC"
    ).fetchall()
    items: List[Dict[str, Any]] = []
    for r in rows:
        entry = dict(r)
        raw_steps = entry.pop("steps_json", "[]")
        try:
            parsed_steps = json.loads(raw_steps or "[]")
        except Exception:
            parsed_steps = []
        entry["tools"] = [
            str(s.get("tool")) for s in parsed_steps if isinstance(s, dict) and s.get("tool")
        ]
        items.append(entry)
    return {
        "count": len(items),
        "procedures": items,
    }


def delete_procedure(procedure_id_or_query: str, exact_id: bool = False) -> Dict[str, Any]:
    """Delete a saved Tier-0 procedure by ID or matching intent text from SQLite and ChromaDB."""
    _ensure_initialized()
    q = (procedure_id_or_query or "").strip()
    if not q:
        return {"ok": False, "error": "procedure_id_or_query is required"}

    conn = _get_conn()
    if exact_id:
        rows = conn.execute("SELECT id FROM procedures WHERE id=?", (q,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT id FROM procedures WHERE id=? OR LOWER(intent_template) LIKE ?",
            (q, f"%{q.lower()}%"),
        ).fetchall()
    ids = [r["id"] for r in rows]
    if not ids:
        return {"ok": False, "deleted": 0, "message": f"No procedure matching '{q}'."}

    with _DB_LOCK:
        for pid in ids:
            conn.execute("DELETE FROM procedures WHERE id=?", (pid,))
        conn.commit()

    col = _get_proc_collection()
    if col is not None:
        try:
            from jarvis.memory.memory import _chroma_lock
            with _chroma_lock:
                col.delete(ids=ids)
        except Exception:
            pass

    return {"ok": True, "deleted": len(ids), "ids": ids}


def register_tools(jarvis: Any) -> List[Callable[..., Any]]:
    """Initialize procedures table and register management tools on JarvisCore."""
    _ensure_initialized()
    return [list_saved_procedures, delete_procedure]
