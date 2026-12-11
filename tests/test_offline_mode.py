"""Smoke tests for Offline Mode routing, tool schemas, and Win32 taskbar detection."""

from pathlib import Path
from fastapi.testclient import TestClient
from ollama._utils import convert_function_to_tool
import pytest

from jarvis.tools import actions
from jarvis.core import local_llm
from main import JarvisCore
from jarvis.core.server import create_app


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
    client = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})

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
    client = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    r = client.post("/api/hud/command", json={"text": "hi"})
    assert r.status_code == 200
    data = r.json()
    assert "Ollama is not running" in data["reply"]


def test_list_open_taskbar_apps_returns_string() -> None:
    res = actions.list_open_taskbar_apps()
    assert isinstance(res, str)
    assert len(res) > 0


def test_battery_power_profile_scaling(monkeypatch: pytest.MonkeyPatch) -> None:
    import types
    import psutil
    from jarvis.core import telemetry

    # Unplugged laptop -> battery eco profile
    monkeypatch.setattr(
        psutil,
        "sensors_battery",
        lambda: types.SimpleNamespace(percent=62.0, power_plugged=False),
    )
    assert telemetry.is_on_battery() is True
    bat_prof = telemetry.get_local_power_profile()
    assert bat_prof["mode"] == "battery"
    assert bat_prof["vision_max_px"] == 768
    assert bat_prof["vision_num_predict"] == 120
    assert bat_prof["num_ctx"] == 6144
    assert bat_prof["keep_alive"] == "2m"

    # Plugged laptop -> full AC profile
    monkeypatch.setattr(
        psutil,
        "sensors_battery",
        lambda: types.SimpleNamespace(percent=80.0, power_plugged=True),
    )
    assert telemetry.is_on_battery() is False
    ac_prof = telemetry.get_local_power_profile()
    assert ac_prof["mode"] == "ac"
    assert ac_prof["vision_max_px"] == 1024
    assert ac_prof["vision_num_predict"] == 220
    assert ac_prof["num_ctx"] == 8192

    # Desktop PC (sensors_battery() -> None) -> full AC profile
    monkeypatch.setattr(psutil, "sensors_battery", lambda: None)
    assert telemetry.is_on_battery() is False
    desk_prof = telemetry.get_local_power_profile()
    assert desk_prof["mode"] == "ac"
    assert desk_prof["vision_max_px"] == 1024
    assert desk_prof["vision_num_predict"] == 220
    assert desk_prof["num_ctx"] == 8192


def test_local_llm_truncates_oversized_tool_outputs_and_recovers_ctx_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import types

    # 1) Verify truncation helper caps strictly at MAX_TOOL_RESULT_CHARS
    huge_payload = "X" * 5000
    truncated = local_llm._truncate_tool_result(huge_payload)
    assert len(truncated) <= local_llm.MAX_TOOL_RESULT_CHARS
    assert truncated.endswith("...[truncated]")

    # 2) Verify run_local_agent truncates oversized tool output & recovers from 400 context length error
    monkeypatch.setattr(local_llm, "is_ollama_available", lambda **kwargs: True)
    recorded_calls = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def chat(self, **kwargs):
            recorded_calls.append(kwargs["messages"])
            step = len(recorded_calls)
            if step == 1:
                fn = types.SimpleNamespace(name="big_tool", arguments={})
                tc = types.SimpleNamespace(function=fn)
                msg = types.SimpleNamespace(role="assistant", content="", tool_calls=[tc])
                return types.SimpleNamespace(message=msg)
            if step == 2:
                raise RuntimeError("HTTP 400: prompt exceeds context length")
            msg = types.SimpleNamespace(role="assistant", content="Recovered reply.", tool_calls=[])
            return types.SimpleNamespace(message=msg)

    monkeypatch.setattr(local_llm.ollama, "Client", FakeClient)

    def big_tool() -> str:
        """Returns huge text."""
        return "A" * 6000

    allow_broker = types.SimpleNamespace(
        request_approval_sync=lambda name, args=None: types.SimpleNamespace(
            approved=True, tier="AUTO_ALLOW", reason="unit_test"
        )
    )

    res = local_llm.run_local_agent(
        "test prompt",
        system_prompt="sys",
        tool_map={"big_tool": big_tool},
        max_steps=4,
        permission_broker=allow_broker,
    )
    assert res["reply"] == "Recovered reply."
    assert len(recorded_calls) == 3
    # Retry payload must have compacted tool output <= 1200 chars
    retry_tool_msgs = [m for m in recorded_calls[2] if isinstance(m, dict) and m.get("role") == "tool"]
    assert retry_tool_msgs
    assert len(retry_tool_msgs[0]["content"]) <= 1200


