"""Smoke tests for Offline Mode routing, tool schemas, and Win32 taskbar detection."""

from pathlib import Path
from fastapi.testclient import TestClient
from ollama._utils import convert_function_to_tool
import pytest

import actions
import local_llm
from main import JarvisCore
from server import create_app


def test_all_offline_tools_convert_cleanly(isolated_data_dir: Path) -> None:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.load_modules()
    tmap = j.get_offline_tool_map()
    assert len(tmap) >= 15
    for name, fn in tmap.items():
        schema = convert_function_to_tool(fn)
        assert schema is not None, f"Failed converting {name}"


def test_offline_command_routes_to_local_agent(isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.load_modules()
    monkeypatch.setattr(j, "speak_offline", lambda text: None)

    called = {}

    def fake_agent(prompt: str, **kwargs):
        called["prompt"] = prompt
        return {"reply": "Mock offline reply.", "tools_used": []}

    monkeypatch.setattr(local_llm, "run_local_agent", fake_agent)

    app = create_app(j)
    client = TestClient(app)

    r1 = client.post("/api/hud/action", json={"action": "toggle_offline_mode"})
    assert r1.status_code == 200
    assert r1.json()["offline_mode"] is True

    r2 = client.post("/api/hud/command", json={"text": "hi"})
    assert r2.status_code == 200
    data = r2.json()
    assert data["ok"] is True
    assert data["source"] == "local_llm"
    assert data["reply"] == "Mock offline reply."
    assert called["prompt"] == "hi"


def test_offline_command_reports_clear_error_when_ollama_down(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.load_modules()
    j.offline_mode = True
    monkeypatch.setattr(j, "speak_offline", lambda text: None)
    monkeypatch.setattr(local_llm, "is_ollama_available", lambda **kwargs: False)

    app = create_app(j)
    client = TestClient(app)
    r = client.post("/api/hud/command", json={"text": "hi"})
    assert r.status_code == 200
    data = r.json()
    assert "Ollama is not running" in data["reply"]


def test_list_open_taskbar_apps_returns_string() -> None:
    res = actions.list_open_taskbar_apps()
    assert isinstance(res, str)
    assert len(res) > 0
