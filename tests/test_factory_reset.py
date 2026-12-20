"""Unit tests for two-phase deferred Factory Reset (Windows WAL-safe wipe & write guards)."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import List

from fastapi.testclient import TestClient
import pytest

from jarvis.core import flight_recorder, reset, settings_store
from jarvis.core.server import create_app
from apps.windows.shell import hud
from jarvis.memory import ai_memory_bridge as amb
from jarvis.memory import memory, waterfall
from jarvis.security import secrets_manager as sm
from main import JarvisCore


@pytest.fixture(autouse=True)
def _reset_flag_cleanup(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(memory, "_get_chroma", lambda: None)
    monkeypatch.setattr(amb, "_get_chroma_collection", lambda: None)
    reset.set_factory_resetting(False)
    yield
    reset.set_factory_resetting(False)


def test_two_phase_factory_reset_blocks_writes_and_wipes_wal_db_and_artifacts(
    isolated_data_dir: Path,
    tmp_path: Path,
) -> None:
    stray_cwd = tmp_path / "runtime_cwd"
    stray_cwd.mkdir(parents=True, exist_ok=True)

    # Seed active WAL-mode SQLite DB with chats & memories
    memory._init_sqlite()
    mem_json = isolated_data_dir / "memory.json"
    memory.append_session_turn(mem_json, "chat_reset_1", "Keep this secret", "Stored secret.")
    conn = memory._get_conn()
    conn.execute(
        "INSERT INTO facts(key, value, source, updated_at) VALUES(?,?,?,?)",
        ("reset_fact", "Should vanish completely", "note", "2026-12-17 10:00"),
    )
    conn.commit()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    # Seed external AI memory DB (WAL mode), settings, vault, logs, profile & WebView2 dirs
    amb.ingest_messages(
        provider="gemini",
        thread_id="g_reset",
        title="Synced Chat",
        messages=[{"role": "user", "content": "External secret message"}],
    )
    settings_store.save_settings({"user_name": "TestUser", "setup_completed": True})
    sm.set_secret("gemini_api_key", "DUMMY_RESET_TEST_KEY")
    (isolated_data_dir / "macros.json").write_text("{}", encoding="utf-8")
    (isolated_data_dir / "session.token").write_text("tok123", encoding="utf-8")
    (isolated_data_dir / "flight_recorder.jsonl").write_text('{"event":"x"}\n', encoding="utf-8")
    (isolated_data_dir / "chrome_profile" / "Default").mkdir(parents=True, exist_ok=True)
    (isolated_data_dir / "chrome_profile" / "Default" / "Cookies").write_bytes(b"cookie")
    (isolated_data_dir / "browser_profile" / "Default").mkdir(parents=True, exist_ok=True)
    (isolated_data_dir / "browser_profile" / "Default" / "Cookies").write_bytes(b"playwright-cookie")
    (isolated_data_dir / "exports").mkdir(parents=True, exist_ok=True)
    (isolated_data_dir / "exports" / "part.stl").write_bytes(b"stl")
    (isolated_data_dir / "webview2" / "EBWebView").mkdir(parents=True, exist_ok=True)
    (isolated_data_dir / "webview2" / "EBWebView" / "Cache").write_bytes(b"cache")
    (isolated_data_dir / "external_ai_memory").mkdir(parents=True, exist_ok=True)
    (isolated_data_dir / "external_ai_memory" / "chatgpt_export.json").write_text("[]", encoding="utf-8")

    # Seed stray local files in runtime working directory
    stray_db = stray_cwd / "jarvis_memory.db"
    sconn = sqlite3.connect(str(stray_db))
    sconn.execute("PRAGMA journal_mode=WAL")
    sconn.execute("CREATE TABLE t(x INT)")
    sconn.execute("INSERT INTO t VALUES(1)")
    sconn.commit()
    (stray_cwd / "settings.json").write_text("{}", encoding="utf-8")
    (stray_cwd / "vault.bin").write_bytes(b"bin")
    (stray_cwd / "keep_me_source.py").write_text("# source code", encoding="utf-8")

    # Phase 1: trigger_factory_reset()
    res1 = reset.trigger_factory_reset(
        app_data_dir=isolated_data_dir,
        working_dir=stray_cwd,
        extra_connections=[sconn],
    )
    assert res1["ok"] is True
    assert reset.IS_FACTORY_RESETTING is True
    assert reset.is_factory_resetting() is True
    sentinel = isolated_data_dir / reset.FACTORY_RESET_SENTINEL
    assert sentinel.exists()

    # All subsequent persistence/auto-save/flush calls MUST be blocked while resetting
    settings_path = isolated_data_dir / "settings.json"
    settings_before = settings_path.read_text(encoding="utf-8")
    settings_store.save_settings({"user_name": "SHOULD_NOT_SAVE"})
    assert settings_path.read_text(encoding="utf-8") == settings_before

    fr = flight_recorder.FlightRecorder(log_path=isolated_data_dir / "flight_recorder.jsonl")
    fr_before = (isolated_data_dir / "flight_recorder.jsonl").read_text(encoding="utf-8")
    assert fr.log_event("after_reset").get("skipped") == "factory_resetting"
    assert (isolated_data_dir / "flight_recorder.jsonl").read_text(encoding="utf-8") == fr_before

    # DB files must not be written by blocked hooks
    memory.append_session_turn(mem_json, "chat_reset_1", "Late turn", "Should be ignored")
    assert memory.upsert_chat_summary("chat_reset_1") is None
    assert waterfall.promote_facts_to_own_memory([("k", "Durable text value here")]) == 0
    assert waterfall.sync_external_file_logs_to_fts().get("skipped") == "factory_resetting"

    hud_win_path = isolated_data_dir / "window_state.json"
    hud.save_window_state({"width": 1200, "height": 800, "x": 10, "y": 10, "maximized": False})
    assert not hud_win_path.exists()

    # Phase 2: apply_pending_factory_reset() wipes 100% cleanly on Windows
    res2 = reset.apply_pending_factory_reset(
        app_data_dir=isolated_data_dir,
        working_dir=stray_cwd,
        retry_timeout_sec=1.0,
        retry_interval_sec=0.05,
    )
    assert res2["ran"] is True
    assert res2["failed"] == []
    assert res2["sentinel_removed"] is True
    assert reset.IS_FACTORY_RESETTING is False

    # Zero user data artifacts remain in DATA_DIR
    remaining_data = list(isolated_data_dir.iterdir())
    assert remaining_data == [], f"Leftover artifacts in DATA_DIR: {remaining_data}"

    # Stray cwd data files gone, source code preserved untouched
    assert not stray_db.exists()
    assert not (stray_cwd / "jarvis_memory.db-wal").exists()
    assert not (stray_cwd / "jarvis_memory.db-shm").exists()
    assert not (stray_cwd / "settings.json").exists()
    assert not (stray_cwd / "vault.bin").exists()
    assert (stray_cwd / "keep_me_source.py").exists()


def test_apply_pending_factory_reset_retries_and_reports_permission_error(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    locked_file = isolated_data_dir / "vault.bin"
    locked_file.write_bytes(b"locked")
    sentinel = isolated_data_dir / reset.FACTORY_RESET_SENTINEL
    sentinel.write_text("{}", encoding="utf-8")

    attempts = {"count": 0}
    real_unlink = Path.unlink

    def _failing_unlink(self: Path, *args, **kwargs):
        if self == locked_file:
            attempts["count"] += 1
            raise PermissionError(32, "The process cannot access the file because it is being used")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _failing_unlink)
    logs: List[str] = []

    res = reset.apply_pending_factory_reset(
        app_data_dir=isolated_data_dir,
        working_dir=isolated_data_dir,
        retry_timeout_sec=0.25,
        retry_interval_sec=0.05,
        log_fn=logs.append,
    )
    assert attempts["count"] >= 2
    assert res["sentinel_removed"] is False
    assert sentinel.exists()
    assert len(res["failed"]) == 1
    assert "vault.bin" in res["failed"][0]["path"]
    assert "PermissionError" in res["failed"][0]["error"]
    assert any("FAILED to delete" in line for line in logs)


def test_factory_reset_api_auth_webview_clear_and_no_env_key_autoseed(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Even if GEMINI_API_KEY exists in env, post-reset unconfigured boot MUST NOT activate it
    monkeypatch.setenv("GEMINI_API_KEY", "DUMMY_SHOULD_NOT_AUTOSEED")
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    try:
        assert j.setup_required is True
        assert j.api_key_ready is False
        assert j.client is None

        unauth = TestClient(create_app(j))
        assert unauth.post("/api/factory-reset").status_code == 401
        assert unauth.post("/api/settings/factory_reset").status_code == 401

        client = TestClient(create_app(j), headers={"X-Jarvis-Session-Token": j.hud_session_token})
        resp = client.post("/api/factory-reset")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["factory_resetting"] is True
        assert body["needs_setup"] is True
        assert reset.is_factory_resetting() is True
        assert (isolated_data_dir / reset.FACTORY_RESET_SENTINEL).exists()

        # Verify HudApi.clear_webview_data clears localStorage, sessionStorage, caches, and cookies
        eval_calls: List[str] = []
        cookie_cleared = {"ok": False}
        fake_win = SimpleNamespace(
            evaluate_js=lambda script: eval_calls.append(script),
            clear_cookies=lambda: cookie_cleared.__setitem__("ok", True),
        )
        api = hud.HudApi(session_token=j.hud_session_token)
        api.attach_window(fake_win)
        assert api.clear_webview_data() is True
        assert eval_calls and "localStorage.clear()" in eval_calls[0]
        assert "sessionStorage.clear()" in eval_calls[0]
        assert cookie_cleared["ok"] is True
    finally:
        j.speaker._stop.set()
        j.speaker._thread.join(timeout=1.5)
