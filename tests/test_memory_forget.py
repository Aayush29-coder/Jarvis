"""Tests for complete deletion behavior in memory.forget_memory()."""

from pathlib import Path
import pytest

from jarvis.memory import memory


class _FakeCollection:
    metadata = {"hnsw:space": "cosine"}

    def __init__(self, docs: dict[str, str]) -> None:
        self.docs = dict(docs)
        self.deleted_batches: list[list[str]] = []

    def upsert(self, ids, documents, metadatas=None) -> None:
        for item_id, doc in zip(ids, documents):
            self.docs[item_id] = doc

    def get(self):
        return {
            "ids": list(self.docs.keys()),
            "documents": list(self.docs.values()),
        }

    def query(self, query_texts, n_results=5):
        q_terms = [t for t in str((query_texts or [""])[0]).lower().split() if t]
        ids = []
        documents = []
        distances = []
        metadatas = []
        for item_id, doc in list(self.docs.items())[:n_results]:
            low = doc.lower()
            dist = 0.1 if any(t in low for t in q_terms) else 0.9
            ids.append(item_id)
            documents.append(doc)
            distances.append(dist)
            metadatas.append({"type": "mixed"})
        return {
            "ids": [ids],
            "documents": [documents],
            "distances": [distances],
            "metadatas": [metadatas],
        }

    def delete(self, ids):
        batch = list(ids)
        self.deleted_batches.append(batch)
        for item_id in batch:
            self.docs.pop(item_id, None)


def test_forget_memory_removes_facts_chroma_and_sqlite_turns(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory._init_sqlite()
    fake_col = _FakeCollection({})
    monkeypatch.setattr(memory, "_get_chroma", lambda: fake_col)

    mem_json = isolated_data_dir / "memory.json"
    conn = memory._get_conn()

    # Seed matching and unrelated facts
    conn.execute(
        "INSERT INTO facts(key, value, source, updated_at) VALUES(?,?,?,?)",
        ("secret_project", "Project Orion uses custom alloys", "note", "2026-01-01 10:00"),
    )
    conn.execute(
        "INSERT INTO facts(key, value, source, updated_at) VALUES(?,?,?,?)",
        ("favorite_color", "Cobalt blue", "note", "2026-01-01 10:05"),
    )
    conn.commit()
    fake_col.docs["fact_secret_project"] = "secret_project: Project Orion uses custom alloys"
    fake_col.docs["fact_favorite_color"] = "favorite_color: Cobalt blue"

    # Seed matching (both user_text and jarvis_text) and unrelated SQLite conversation turns
    memory.append_session_turn(mem_json, "s1", "Remember Project Orion schematics", "Stored safely.")
    memory.append_session_turn(mem_json, "s1", "What is on my schedule?", "Reviewed PROJECT ORION notes.")
    memory.append_session_turn(mem_json, "s2", "Check battery level", "Battery is at 90%.")

    # Mirror turn rows into fake Chroma collection too
    rows_before = conn.execute("SELECT id, user_text, jarvis_text FROM turns ORDER BY id").fetchall()
    for r in rows_before:
        fake_col.docs[f"turn_{r['id']}"] = f"User: {r['user_text']} | Jarvis: {r['jarvis_text']}"

    res = memory.forget_memory("project orion")
    assert res["status"] == "forgotten"
    assert res["removed_facts"] == 1
    assert res["removed_turns"] == 2

    # SQLite facts & turns must have zero remaining matches
    rem_facts = conn.execute("SELECT key, value FROM facts").fetchall()
    assert [(r["key"], r["value"]) for r in rem_facts] == [("favorite_color", "Cobalt blue")]

    rem_turns = conn.execute("SELECT user_text, jarvis_text FROM turns").fetchall()
    assert [(r["user_text"], r["jarvis_text"]) for r in rem_turns] == [
        ("Check battery level", "Battery is at 90%.")
    ]

    # ChromaDB must have deleted matching fact_* and turn_* entries while keeping unrelated entries
    assert "fact_favorite_color" in fake_col.docs
    assert "fact_secret_project" not in fake_col.docs
    assert all("orion" not in doc.lower() for doc in fake_col.docs.values())

    # Neither recall_notes nor system-prompt context builder can surface the forgotten topic
    recalled = memory.recall_notes("project orion")
    assert recalled["keyword"]["facts"] == []
    assert recalled["keyword"]["turns"] == []
    assert recalled["semantic"] == []

    ctx = memory.load_user_context_prompt(mem_json)
    assert "orion" not in ctx.lower()
    assert "Cobalt blue" in ctx
    assert "Check battery level" in ctx


def test_forget_memory_escapes_like_wildcards(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory._init_sqlite()
    monkeypatch.setattr(memory, "_get_chroma", lambda: None)

    conn = memory._get_conn()
    conn.execute(
        "INSERT INTO facts(key, value, source, updated_at) VALUES(?,?,?,?)",
        ("percent_note", "100%_token_alpha", "note", "2026-01-01 10:00"),
    )
    conn.execute(
        "INSERT INTO facts(key, value, source, updated_at) VALUES(?,?,?,?)",
        ("ordinary_note", "unrelated entry", "note", "2026-01-01 10:01"),
    )
    conn.commit()

    memory.append_session_turn(isolated_data_dir / "memory.json", "s1", "Here is 100%_token_alpha", "Noted.")
    memory.append_session_turn(isolated_data_dir / "memory.json", "s1", "Hello", "Hi there.")

    res = memory.forget_memory("100%_token")
    assert res == {"status": "forgotten", "removed_facts": 1, "removed_turns": 1}

    assert conn.execute("SELECT COUNT(*) FROM facts WHERE key='ordinary_note'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM turns WHERE user_text='Hello'").fetchone()[0] == 1
