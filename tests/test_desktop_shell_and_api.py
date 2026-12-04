"""Tests for desktop shell window persistence, static UI serving, and procedures/memory APIs."""

from pathlib import Path
from fastapi.testclient import TestClient
import pytest

import hud
import memory
import procedures
from main import JarvisCore
from server import create_app


@pytest.fixture(autouse=True)
def _disable_chroma_in_api_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(procedures, "_get_proc_collection", lambda: None)
    monkeypatch.setattr(memory, "_get_chroma", lambda: None)


def _make_client(isolated_data_dir: Path) -> tuple[JarvisCore, TestClient]:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.load_modules()
    return j, TestClient(create_app(j), headers={"X-Jarvis-Session-Token": j.hud_session_token})


def test_ui_assets_and_hud_route_served(isolated_data_dir: Path) -> None:
    _, client = _make_client(isolated_data_dir)

    r_hud = client.get("/hud")
    assert r_hud.status_code == 200
    assert "/ui/app.css" in r_hud.text
    assert "/ui/app.js" in r_hud.text

    r_css = client.get("/ui/app.css")
    assert r_css.status_code == 200
    assert "#131417" in r_css.text

    r_js = client.get("/ui/app.js")
    assert r_js.status_code == 200
    assert "/api/procedures" in r_js.text
    assert "/api/memory/stats" in r_js.text


def test_procedures_list_and_delete_endpoints(isolated_data_dir: Path) -> None:
    _, client = _make_client(isolated_data_dir)

    pid = procedures.record_successful_trace(
        "search local notes for thermodynamics",
        [{"tool": "recall_notes", "args": {"query": "thermodynamics"}, "status": "ok"}],
    )
    assert pid is not None

    r_list = client.get("/api/procedures")
    assert r_list.status_code == 200
    data = r_list.json()
    assert data["ok"] is True
    assert data["count"] >= 1
    match = [p for p in data["procedures"] if p["id"] == pid]
    assert len(match) == 1
    assert "recall_notes" in match[0]["tools"]

    r_del = client.delete(f"/api/procedures/{pid}")
    assert r_del.status_code == 200
    assert r_del.json()["ok"] is True
    assert r_del.json()["deleted"] == 1

    r_missing = client.delete(f"/api/procedures/{pid}")
    assert r_missing.status_code == 404
    assert r_missing.json()["ok"] is False


def test_memory_stats_endpoint(isolated_data_dir: Path) -> None:
    _, client = _make_client(isolated_data_dir)
    memory._init_sqlite()

    memory.append_session_turn(isolated_data_dir / "memory.json", "sess_1", "hello", "hi there")
    procedures.record_successful_trace(
        "search local notes for kinematics",
        [{"tool": "recall_notes", "args": {"query": "kinematics"}, "status": "ok"}],
    )

    resp = client.get("/api/memory/stats")
    assert resp.status_code == 200
    stats = resp.json()
    assert stats["ok"] is True
    assert stats["turns"] >= 1
    assert stats["procedures"] >= 1
    assert stats["vectors"] == 0
    assert stats["db_size_bytes"] > 0


def test_stop_speaking_hud_action(isolated_data_dir: Path) -> None:
    j, client = _make_client(isolated_data_dir)
    j.set_state("SPEAKING")

    resp = client.post("/api/hud/action", json={"action": "stop_speaking"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["action"] == "stop_speaking"


def test_window_state_persistence_and_offscreen_clamping(isolated_data_dir: Path) -> None:
    screens = [{"x": 0, "y": 0, "width": 1920, "height": 1080}]

    # Fresh install defaults centered at 1280x800
    initial = hud.load_window_state(screens=screens)
    assert initial["width"] == 1280
    assert initial["height"] == 800
    assert initial["x"] == 320
    assert initial["y"] == 140
    assert initial["maximized"] is False

    # Saving undersized or off-screen coordinates clamps cleanly back onto active monitor
    hud.save_window_state({"width": 500, "height": 400, "x": 4200, "y": -900, "maximized": False})
    state_file = isolated_data_dir / "window_state.json"
    assert state_file.exists()

    restored = hud.load_window_state(screens=screens)
    assert restored["width"] == 920
    assert restored["height"] == 620
    assert 0 <= restored["x"] <= 1920 - 920
    assert 0 <= restored["y"] <= 1080 - 620
