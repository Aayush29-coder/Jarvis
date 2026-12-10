"""Isolated tests for Cross-AI Memory Bridge, backfill export parsers, and API endpoints."""

import io
import json
from pathlib import Path
import zipfile

from fastapi.testclient import TestClient
from ollama._utils import convert_function_to_tool
import pytest

import jarvis.memory.ai_memory_bridge as amb
from main import JarvisCore
from jarvis.core.server import create_app


@pytest.fixture(autouse=True)
def _disable_chroma_in_bridge_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep unit tests sub-second without loading ONNX embeddings
    monkeypatch.setattr(amb, "_get_chroma_collection", lambda: None)


def _make_client(isolated_data_dir: Path) -> tuple[JarvisCore, TestClient]:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.load_modules()
    return j, TestClient(create_app(j), headers={"X-Jarvis-Session-Token": j.hud_session_token})


def test_bridge_token_lifecycle_and_ingest_auth(isolated_data_dir: Path) -> None:
    _, client = _make_client(isolated_data_dir)

    # Reject ingest when unauthenticated or wrong token
    r_unauth = client.post(
        "/api/memory/ingest",
        json={"provider": "chatgpt", "thread_id": "t1", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_unauth.status_code == 401

    r_status = client.get("/api/memory/bridge-status")
    assert r_status.status_code == 200
    assert r_status.json()["has_token"] is True
    assert "token" not in r_status.json()

    r_tok = client.post("/api/memory/bridge-token")
    assert r_tok.status_code == 200
    tok1 = r_tok.json()["token"]
    assert amb.verify_bridge_token(tok1) is True

    # Reject bad token
    r_bad = client.post(
        "/api/memory/ingest",
        headers={"X-Jarvis-Bridge-Token": "wrong-token-value"},
        json={"provider": "chatgpt", "thread_id": "t1", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_bad.status_code == 401

    # Rotate invalidates old token and activates new token
    r_rot = client.post("/api/memory/bridge-token", json={"rotate": True})
    assert r_rot.status_code == 200
    tok2 = r_rot.json()["token"]
    assert tok2 != tok1
    assert amb.verify_bridge_token(tok1) is False
    assert amb.verify_bridge_token(tok2) is True


def test_idempotent_deduplication_and_thread_lifecycle(isolated_data_dir: Path) -> None:
    _, client = _make_client(isolated_data_dir)
    tok = client.post("/api/memory/bridge-token").json()["token"]

    payload = {
        "provider": "claude",
        "thread_id": "claude_abc",
        "title": "WebGPU Shader Architecture",
        "url": "https://claude.ai/chat/claude_abc",
        "messages": [
            {"role": "user", "content": "How should we structure the compute pass?"},
            {"role": "assistant", "content": "Use double-buffered storage buffers for particle simulation."},
        ],
    }

    r1 = client.post("/api/memory/ingest", headers={"X-Jarvis-Bridge-Token": tok}, json=payload)
    assert r1.status_code == 200
    assert r1.json()["inserted"] == 2
    assert r1.json()["skipped"] == 0

    # Re-ingest identical messages -> idempotent skip
    r2 = client.post("/api/memory/ingest", headers={"X-Jarvis-Bridge-Token": tok}, json=payload)
    assert r2.status_code == 200
    assert r2.json()["inserted"] == 0
    assert r2.json()["skipped"] == 2

    # List & search endpoints
    r_threads = client.get("/api/memory/threads?provider=claude")
    assert r_threads.status_code == 200
    threads = r_threads.json()["threads"]
    assert len(threads) == 1
    db_tid = threads[0]["id"]
    assert threads[0]["message_count"] == 2

    r_search = client.get("/api/memory/search", params={"q": "double-buffered storage buffers"})
    assert r_search.status_code == 200
    assert r_search.json()["count"] == 1

    # Delete removes from SQLite and FTS5
    r_del = client.delete(f"/api/memory/threads/{db_tid}")
    assert r_del.status_code == 200
    assert r_del.json()["ok"] is True

    r_after = client.get("/api/memory/search", params={"q": "double-buffered storage buffers"})
    assert r_after.json()["count"] == 0


def test_export_importers_chatgpt_claude_gemini_and_zip_upload(isolated_data_dir: Path) -> None:
    _, client = _make_client(isolated_data_dir)

    # 1) ChatGPT mapping tree (walks backward from current_node, skips system + abandoned branch)
    chatgpt_export = [
        {
            "id": "cg_001",
            "title": "PyInstaller Spec Fix",
            "create_time": 1730000000,
            "current_node": "n_asst",
            "mapping": {
                "root": {"id": "root", "parent": None, "message": None},
                "n_sys": {
                    "id": "n_sys",
                    "parent": "root",
                    "message": {"author": {"role": "system"}, "content": {"parts": ["System prompt"]}},
                },
                "n_user": {
                    "id": "n_user",
                    "parent": "n_sys",
                    "message": {
                        "author": {"role": "user"},
                        "create_time": 1730000010,
                        "content": {"parts": ["How do I include hidden data files in PyInstaller?"]},
                    },
                },
                "n_abandoned": {
                    "id": "n_abandoned",
                    "parent": "n_sys",
                    "message": {
                        "author": {"role": "user"},
                        "content": {"parts": ["Abandoned branch prompt that should not appear"]},
                    },
                },
                "n_asst": {
                    "id": "n_asst",
                    "parent": "n_user",
                    "message": {
                        "author": {"role": "assistant"},
                        "create_time": 1730000020,
                        "content": {"parts": ["Use collect_data_files and collect_all in jarvis.spec."]},
                    },
                },
            },
        }
    ]
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("conversations.json", json.dumps(chatgpt_export))
        zf.writestr("user.json", json.dumps({"email": "ignored@example.com"}))

    r_zip = client.post(
        "/api/memory/import",
        files={"file": ("chatgpt_export.zip", zip_buf.getvalue(), "application/zip")},
    )
    assert r_zip.status_code == 200
    body_cg = r_zip.json()
    assert body_cg["provider"] == "chatgpt"
    assert body_cg["threads_imported"] == 1
    assert body_cg["messages_inserted"] == 2

    # Verify abandoned branch and system prompt were NOT imported into the thread
    cg_threads = amb.list_external_threads(provider="chatgpt")
    assert len(cg_threads) == 1
    cg_texts = " ".join(m["content"] for m in cg_threads[0]["preview_messages"])
    assert "Abandoned branch prompt" not in cg_texts
    assert "System prompt" not in cg_texts

    # 2) Claude chat_messages export
    claude_export = [
        {
            "uuid": "cl_001",
            "name": "Onshape STL Export",
            "created_at": "2026-01-10T10:00:00Z",
            "chat_messages": [
                {"sender": "human", "text": "Which endpoint exports Onshape STL in millimeters?", "created_at": "2026-01-10T10:00:01Z"},
                {
                    "sender": "assistant",
                    "content": [
                        {"type": "thinking", "text": "internal thought"},
                        {"type": "text", "text": "Use /partstudios/d/{did}/w/{wid}/e/{eid}/stl with units=millimeter."},
                    ],
                    "created_at": "2026-01-10T10:00:05Z",
                },
            ],
        }
    ]
    r_cl = client.post(
        "/api/memory/import",
        files={"file": ("claude_conversations.json", json.dumps(claude_export).encode("utf-8"), "application/json")},
    )
    assert r_cl.status_code == 200
    assert r_cl.json()["provider"] == "claude"
    assert r_cl.json()["messages_inserted"] == 2

    # 3) Gemini Takeout MyActivity.json export
    gemini_takeout = [
        {
            "header": "Gemini Apps",
            "title": "Prompted How to configure DPAPI vault ACLs on Windows",
            "time": "2026-02-01T12:30:00Z",
            "safeHtmlItem": [
                {"html": "<p>Use CryptProtectData with CRYPTPROTECT_UI_FORBIDDEN and icacls user-only grant.</p>"}
            ],
        }
    ]
    r_gem = client.post(
        "/api/memory/import",
        files={"file": ("MyActivity.json", json.dumps(gemini_takeout).encode("utf-8"), "application/json")},
    )
    assert r_gem.status_code == 200
    assert r_gem.json()["provider"] == "gemini"
    assert r_gem.json()["messages_inserted"] == 2


def test_agent_recall_tool_conversion_and_recall(isolated_data_dir: Path) -> None:
    j, _ = _make_client(isolated_data_dir)
    off_tools = j.get_offline_tool_map()
    assert "search_external_ai_memory" in off_tools
    assert "search_external_ai_memory" in j.tool_registry

    tool_fn = off_tools["search_external_ai_memory"]
    schema = convert_function_to_tool(tool_fn)
    assert schema is not None

    amb.ingest_messages(
        provider="claude",
        thread_id="cl_xyz",
        title="FastAPI Lifespan Notes",
        messages=[
            {"role": "user", "content": "What database backs procedural memory?"},
            {"role": "assistant", "content": "Jarvis uses SQLite WAL mode plus ChromaDB jarvis_procedures."},
        ],
    )

    reply = tool_fn(query="procedural memory SQLite", provider="claude")
    assert "FastAPI Lifespan Notes" in reply
    assert "SQLite WAL mode" in reply
    assert len(reply) < 1800


def test_bridge_ping_and_extension_manifest(isolated_data_dir: Path) -> None:
    j, client = _make_client(isolated_data_dir)
    tok = client.post("/api/memory/bridge-token").json()["token"]
    ext_client = TestClient(create_app(j))

    r_bad = ext_client.get("/api/memory/ping", headers={"X-Jarvis-Bridge-Token": "invalid"})
    assert r_bad.status_code == 401

    r_ok = ext_client.get("/api/memory/ping", headers={"X-Jarvis-Bridge-Token": tok})
    assert r_ok.status_code == 200
    assert r_ok.json() == {"ok": True}

    manifest_path = Path(__file__).resolve().parent.parent / "browser_extension" / "manifest.json"
    assert manifest_path.exists()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    assert {"storage", "alarms", "tabs", "activeTab", "scripting"}.issubset(set(manifest["permissions"]))
    assert set(manifest["host_permissions"]) == {
        "http://127.0.0.1/*",
        "http://localhost/*",
        "https://myactivity.google.com/product/gemini*",
    }
    assert "https://myactivity.google.com/product/gemini*" in manifest["content_scripts"][0]["matches"]
    assert manifest["background"]["service_worker"] == "background.js"


def test_hyphenated_fts5_natural_question_and_recency_fallback(isolated_data_dir: Path) -> None:
    amb.ingest_messages(
        provider="gemini",
        thread_id="gem_codename_1",
        title="Project Codename",
        messages=[
            {"role": "user", "content": "Remember our internal codename is Orion-7."},
            {"role": "assistant", "content": "Got it — Orion-7 is noted."},
        ],
    )

    # 1) Direct hyphenated term & natural-language question with stopwords
    hits_hyphen = amb.search_external_memory("Orion-7")
    assert len(hits_hyphen) == 1
    assert "Orion-7" in hits_hyphen[0]["snippet"]

    hits_nlq = amb.search_external_memory("What is my codename from my latest external AI chat?")
    assert len(hits_nlq) == 1
    assert "Orion-7" in hits_nlq[0]["snippet"]

    # 2) Recency fallback when query shares zero keywords with latest synced chat
    hits_zero = amb.search_external_memory("completely unrelated xylophone zebra")
    assert len(hits_zero) == 1
    assert hits_zero[0]["source"] == "recent"
    assert "Orion-7" in hits_zero[0]["snippet"]
