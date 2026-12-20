"""Tests for Gemini 4 upgrade, smart model router, API guardrails, Live config, and backend/UI wiring."""

from __future__ import annotations

import asyncio
from pathlib import Path
import types as py_types

from fastapi.testclient import TestClient
from google.genai import types
import pytest

from jarvis.core import model_router as mr
from jarvis.core import settings_store as ss
from jarvis.core import telemetry
from jarvis.core.server import create_app
from jarvis.memory import memory
from main import JarvisCore


@pytest.fixture(autouse=True)
def _disable_chroma(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory, "_get_chroma", lambda: None)


def test_model_constants_and_auto_routing() -> None:
    assert mr.FAST_MODEL == "gemini-3.5-flash-lite"
    assert mr.COMPLEX_MODEL == "gemini-4-hydrogen"
    assert mr.DEEP_MODEL == "gemini-4-carbon"
    assert mr.LIVE_MODEL == "gemini-4-live"

    # Routine OS commands & quick chat -> Flash-Lite
    for prompt in (
        "hi",
        "Hey Jarvis, how are you?",
        "Open Chrome",
        "Set volume to 40%",
        "Take a screenshot",
        "What time is it?",
        "What is the capital of France?",
    ):
        assert mr.select_cloud_model(prompt, "auto") == mr.FAST_MODEL, prompt

    # Everyday coding, debugging, multi-step planning, or long prompts -> Hydrogen
    for prompt in (
        "Write a Python function to parse CSV files",
        "Debug this TypeError in my script",
        "Explain step by step how Windows DPAPI works",
        "Compare FastAPI vs Flask for a local desktop app",
        "Here is a long request: " + ("word " * 60),
    ):
        assert mr.select_cloud_model(prompt, "auto") == mr.COMPLEX_MODEL, prompt

    assert mr.select_cloud_model("Fix typo in greeting", "auto", is_coding_task=True) == mr.COMPLEX_MODEL
    assert mr.select_cloud_model("Summarize this", "auto", has_attachments=True) == mr.COMPLEX_MODEL

    # Deep / architectural / multi-file reasoning or heavy coding-agent tasks -> Carbon
    for prompt in (
        "Design a multi-file architecture for plugin sandboxing",
        "Do a deep architectural review and find the deadlock root cause",
        "Heavy debugging of an intermittent race condition across services",
        "Perform a security audit and threat model for this repo",
    ):
        assert mr.select_cloud_model(prompt, "auto") == mr.DEEP_MODEL, prompt

    assert (
        mr.select_cloud_model(
            "Plan and execute a multi-file refactor across modules",
            "auto",
            is_coding_task=True,
        )
        == mr.DEEP_MODEL
    )
    assert mr.select_cloud_model("x" * 450, "auto", is_coding_task=True) == mr.DEEP_MODEL


def test_manual_mode_overrides_and_invalid_mode_defaults_auto() -> None:
    deep_prompt = "Design a multi-file architecture with deadlock analysis"
    simple_prompt = "hi"

    assert mr.select_cloud_model(deep_prompt, "fast") == mr.FAST_MODEL
    assert mr.select_cloud_model(simple_prompt, "balanced") == mr.COMPLEX_MODEL
    assert mr.select_cloud_model(simple_prompt, "deep") == mr.DEEP_MODEL

    # Invalid mode falls back cleanly to auto
    assert mr.select_cloud_model(simple_prompt, "unknown_mode") == mr.FAST_MODEL
    assert mr.select_cloud_model(deep_prompt, "unknown_mode") == mr.DEEP_MODEL


def test_gemini_4_guardrails_thinking_tokens_and_explicit_caching() -> None:
    # Flash-Lite defaults to minimal thinking and preserves caller max_output_tokens
    fast_cfg = mr.build_generate_config(mr.FAST_MODEL, max_output_tokens=512)
    assert fast_cfg.max_output_tokens == 512
    assert fast_cfg.thinking_config is not None
    assert str(fast_cfg.thinking_config.thinking_level.value).lower() == "minimal"

    # Hydrogen & Carbon NEVER receive thinking_level="minimal" and enforce max_output_tokens >= 32768
    for model_id in (mr.COMPLEX_MODEL, mr.DEEP_MODEL):
        cfg_min = mr.build_generate_config(
            model_id,
            thinking_level="minimal",
            max_output_tokens=1024,
        )
        assert cfg_min.thinking_config is not None
        assert str(cfg_min.thinking_config.thinking_level.value).lower() == "medium"
        assert cfg_min.max_output_tokens >= 32768

        cfg_enum_min = mr.build_generate_config(
            model_id,
            thinking_level=types.ThinkingLevel.MINIMAL,
        )
        assert str(cfg_enum_min.thinking_config.thinking_level.value).lower() == "medium"
        assert cfg_enum_min.max_output_tokens == 32768

        cfg_large = mr.build_generate_config(
            model_id,
            thinking_level="high",
            max_output_tokens=65536,
        )
        assert str(cfg_large.thinking_config.thinking_level.value).lower() == "high"
        assert cfg_large.max_output_tokens == 65536

    # Explicit caching bypassed for Hydrogen, preserved where supported
    calls: list[str] = []

    class _FakeCaches:
        def create(self, **kwargs):
            calls.append(kwargs["model"])
            return {"name": f"caches/{kwargs['model']}"}

    fake_client = py_types.SimpleNamespace(caches=_FakeCaches())
    assert mr.supports_explicit_cache(mr.COMPLEX_MODEL) is False
    assert mr.create_explicit_cache_if_supported(fake_client, mr.COMPLEX_MODEL, config={}) is None
    assert calls == []

    h_cfg = mr.build_generate_config(mr.COMPLEX_MODEL, cached_content="caches/should-strip")
    assert getattr(h_cfg, "cached_content", None) is None

    assert mr.supports_explicit_cache(mr.DEEP_MODEL) is True
    assert mr.create_explicit_cache_if_supported(fake_client, mr.DEEP_MODEL, config={}) is not None
    assert calls == [mr.DEEP_MODEL]

    c_cfg = mr.build_generate_config(mr.DEEP_MODEL, cached_content="caches/keep-me")
    assert c_cfg.cached_content == "caches/keep-me"


@pytest.mark.parametrize(
    "err_exc",
    [
        RuntimeError("403 PERMISSION_DENIED: billing account required for model"),
        RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded on free tier"),
        type("_HttpErr", (Exception,), {"code": 403})("Forbidden"),
    ],
)
def test_carbon_billing_or_quota_error_falls_back_to_hydrogen(err_exc: Exception) -> None:
    attempts: list[tuple[str, types.GenerateContentConfig]] = []
    notices: list[str] = []

    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            attempts.append((model, config))
            if model == mr.DEEP_MODEL:
                raise err_exc
            return py_types.SimpleNamespace(text="Fallback Hydrogen answer.")

    fake_client = py_types.SimpleNamespace(models=_FakeModels())
    resp, model_used = mr.generate_content_with_routing(
        fake_client,
        "Design a multi-file architecture for sandboxing",
        prompt="Design a multi-file architecture for sandboxing",
        mode="auto",
        config_kwargs={"thinking_level": "minimal", "max_output_tokens": 500, "cached_content": "caches/x"},
        log_fn=notices.append,
    )
    assert resp.text == "Fallback Hydrogen answer."
    assert model_used == mr.COMPLEX_MODEL
    assert [m for m, _ in attempts] == [mr.DEEP_MODEL, mr.COMPLEX_MODEL]
    # Guardrails re-applied on fallback model (Hydrogen)
    fb_cfg = attempts[1][1]
    assert str(fb_cfg.thinking_config.thinking_level.value).lower() == "medium"
    assert fb_cfg.max_output_tokens >= 32768
    assert getattr(fb_cfg, "cached_content", None) is None
    assert notices and mr.DEEP_MODEL in notices[0] and mr.COMPLEX_MODEL in notices[0]


def test_non_billing_carbon_error_is_not_swallowed() -> None:
    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            raise ValueError("Invalid request payload")

    fake_client = py_types.SimpleNamespace(models=_FakeModels())
    with pytest.raises(ValueError, match="Invalid request payload"):
        mr.generate_content_with_routing(
            fake_client,
            "hi",
            prompt="hi",
            mode="deep",
        )


def test_live_client_and_config_use_gemini_4_live_v1beta_and_guardrails() -> None:
    assert mr.resolve_live_model(None) == mr.LIVE_MODEL
    assert mr.resolve_live_model("") == mr.LIVE_MODEL
    assert mr.resolve_live_model("gemini-3.8-live") == mr.LIVE_MODEL
    assert mr.resolve_live_model("gemini-2.0-flash-live-001") == mr.LIVE_MODEL
    assert mr.resolve_live_model("gemini-4-live") == mr.LIVE_MODEL

    client = mr.build_gemini_client("dummy-key-for-unit-test")
    http_opts = client._api_client._http_options
    assert http_opts.api_version == "v1beta"

    tools_with_code_exec = [
        types.Tool(code_execution=types.ToolCodeExecution()),
        types.Tool(
            code_execution=types.ToolCodeExecution(),
            function_declarations=[types.FunctionDeclaration(name="ping", description="Ping")],
        ),
    ]
    live_cfg = mr.build_live_connect_config(
        system_instruction=types.Content(parts=[types.Part.from_text(text="You are Jarvis.")]),
        tools=tools_with_code_exec,
        proactivity=types.ProactivityConfig(proactive_audio=False),
        proactive_audio=False,
        thinking_level="HIGH",
        thinking_config=types.ThinkingConfig(thinking_level="HIGH"),
        code_execution={"enabled": True},
    )
    dumped = live_cfg.model_dump(exclude_none=True)

    assert dumped["response_modalities"] == [types.Modality.AUDIO]
    assert "output_audio_transcription" in dumped
    assert "thinking_config" not in dumped
    assert "thinking_level" not in dumped
    assert "code_execution" not in dumped
    # proactive_audio=False must NEVER be present
    pro = dumped.get("proactivity")
    assert pro is None or pro.get("proactive_audio") is not False

    # code_execution tool stripped while preserving function_declarations
    assert live_cfg.tools is not None and len(live_cfg.tools) == 1
    assert live_cfg.tools[0].code_execution is None
    assert [fd.name for fd in live_cfg.tools[0].function_declarations] == ["ping"]

    # proactive_audio=True is allowed if explicitly provided
    live_cfg_pro = mr.build_live_connect_config(
        proactivity=types.ProactivityConfig(proactive_audio=True),
    )
    assert live_cfg_pro.proactivity is not None
    assert live_cfg_pro.proactivity.proactive_audio is True


def test_settings_hud_command_and_cloud_turn_integration(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.setup_required = False
    j.api_key_ready = True
    j.client = object()
    emitted: list[tuple[str, dict]] = []

    async def _fake_emit(_prio, ev_type, payload):
        emitted.append((ev_type, payload))

    monkeypatch.setattr(j, "emit", _fake_emit)
    client = TestClient(create_app(j), headers={"X-Jarvis-Session-Token": j.hud_session_token})

    # Default cloud_model_mode is auto
    assert ss.load_settings()["cloud_model_mode"] == "auto"

    # Unauthenticated access still rejected
    unauth = TestClient(create_app(j))
    assert unauth.post("/api/hud/command", json={"text": "Open Chrome"}).status_code == 401

    # /api/hud/command returns model_used & model_label and preserves TEXT_COMMAND payload
    r_fast = client.post("/api/hud/command", json={"text": "Open Chrome"})
    assert r_fast.status_code == 200
    assert r_fast.json()["model_used"] == mr.FAST_MODEL
    assert r_fast.json()["model_label"] == "3.5 Flash-Lite"
    assert emitted[-1] == ("TEXT_COMMAND", {"prompt": "Open Chrome", "session_id": r_fast.json()["session_id"]})

    r_code = client.post("/api/hud/command", json={"text": "Write a Python function to parse JSON"})
    assert r_code.json()["model_used"] == mr.COMPLEX_MODEL
    assert r_code.json()["model_label"] == "4 Hydrogen"

    r_deep = client.post("/api/hud/command", json={"text": "Design a multi-file architecture for plugins"})
    assert r_deep.json()["model_used"] == mr.DEEP_MODEL
    assert r_deep.json()["model_label"] == "4 Carbon"

    # Persist manual override via /api/settings (with a vault key so reload keeps client ready)
    r_set = client.post(
        "/api/settings",
        json={"cloud_model_mode": "balanced", "gemini_api_key": "DUMMY_ROUTER_TEST_KEY"},
    )
    assert r_set.status_code == 200
    assert r_set.json()["settings"]["cloud_model_mode"] == "balanced"
    assert ss.load_settings()["cloud_model_mode"] == "balanced"
    assert j.settings["cloud_model_mode"] == "balanced"
    assert j.api_key_ready is True
    assert j.client._api_client._http_options.api_version == "v1beta"

    r_ovr = client.post("/api/hud/command", json={"text": "hi"})
    assert r_ovr.json()["model_used"] == mr.COMPLEX_MODEL
    assert telemetry.get_telemetry_snapshot(j)["jarvis"]["active_model"] == mr.COMPLEX_MODEL

    # _run_cloud_text_turn broadcasts actual fallback model_used & saves chat history
    broadcasts: list[dict] = []
    monkeypatch.setattr(j, "_broadcast_async", broadcasts.append)
    monkeypatch.setattr(j, "stop_speaking", lambda: None)

    class _FallbackModels:
        def generate_content(self, *, model, contents, config):
            if model == mr.DEEP_MODEL:
                raise RuntimeError("403 PERMISSION_DENIED: billing disabled")
            return py_types.SimpleNamespace(text="Architecture outline via Hydrogen.", function_calls=[])

    j.client = py_types.SimpleNamespace(models=_FallbackModels())
    j.settings["cloud_model_mode"] = "deep"

    reply = asyncio.run(j._run_cloud_text_turn("Outline plugin boundaries", session_id="sess_cloud_fb"))
    assert reply == "Architecture outline via Hydrogen."
    cloud_msgs = [b for b in broadcasts if b.get("type") == "cloud_reply"]
    assert len(cloud_msgs) == 1
    assert cloud_msgs[0]["model_used"] == mr.COMPLEX_MODEL
    assert cloud_msgs[0]["model_label"] == "4 Hydrogen"

    hist = memory.get_chat_session_messages("sess_cloud_fb")
    assert hist is not None
    assert [m["content"] for m in hist["messages"]] == [
        "Outline plugin boundaries",
        "Architecture outline via Hydrogen.",
    ]

    # UI wiring checks
    root = Path(__file__).resolve().parent.parent
    hud_html = (root / "apps" / "windows" / "ui" / "hud.html").read_text(encoding="utf-8")
    app_js = (root / "apps" / "windows" / "ui" / "app.js").read_text(encoding="utf-8")
    assert "Cloud Model Mode" in hud_html
    assert 'id="setCloudModelMode"' in hud_html
    for label in ("Auto (Recommended)", "Fast · 3.5 Flash-Lite", "Balanced · 4 Hydrogen", "Deep · 4 Carbon"):
        assert label in hud_html
    assert "cloud_model_mode" in app_js
    assert "msg-model-badge" in app_js
    assert "cloud_reply" in app_js
