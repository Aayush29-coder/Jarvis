"""Unit tests for Windows audio hot-swap, persistent active chat across sleep/wake,
Gemini Live session resumption + SQLite hydration, and cross-chat FTS5 memory recall.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List

from fastapi.testclient import TestClient
from google.genai import types
import pytest

from jarvis.voice.device_watcher import (
    AudioChangeEvent,
    AudioDeviceSnapshot,
    AudioDeviceWatcher,
    is_audio_disconnect_error,
)
from jarvis.core.server import create_app
from jarvis.memory import memory
import main as main_mod
from main import JarvisCore


@pytest.fixture(autouse=True)
def _disable_chroma(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory, "_get_chroma", lambda: None)


# ---------------------------------------------------------------------------
# 1. AudioDeviceWatcher + PortAudio re-init + disconnect recovery
# ---------------------------------------------------------------------------

def test_audio_disconnect_error_detection() -> None:
    assert is_audio_disconnect_error(OSError(-9999, "Unanticipated host error")) is True
    assert is_audio_disconnect_error(OSError(-9988, "Stream is stopped")) is True
    assert is_audio_disconnect_error(OSError(-9992, "Insufficient memory")) is True
    assert is_audio_disconnect_error(RuntimeError("PortAudioError: [PaErrorCode -9999]")) is True
    assert is_audio_disconnect_error(OSError("AUDCLNT_E_DEVICE_INVALIDATED 0x88890004")) is True
    assert is_audio_disconnect_error(ValueError("completely unrelated error")) is False


@pytest.mark.windows
def test_audio_device_watcher_debounces_and_reinitializes_in_order() -> None:
    events: List[str] = []
    received: List[AudioChangeEvent] = []
    done = threading.Event()

    class _FakeSD:
        def _terminate(self) -> None:
            events.append("sd_terminate")

        def _initialize(self) -> None:
            events.append("sd_initialize")

        def query_devices(self, kind: str = ""):
            return {"name": f"Fake {kind}"}

    snap_state = {
        "current": AudioDeviceSnapshot(
            capture_id="cap-1",
            capture_name="Laptop Mic",
            render_id="ren-1",
            render_name="Laptop Speakers",
        )
    }

    watcher = AudioDeviceWatcher(
        on_change=lambda ev: (received.append(ev), done.set()),
        debounce_sec=0.12,
        poll_interval_sec=5.0,
        endpoint_provider=lambda: snap_state["current"],
        sounddevice_mod=_FakeSD(),
        platform="win32",
    )
    watcher.register_stream_handler(
        "mic",
        stop_fn=lambda: events.append("stop_mic"),
        reopen_fn=lambda: events.append("reopen_mic"),
    )
    watcher.register_stream_handler(
        "speaker",
        stop_fn=lambda: events.append("stop_speaker"),
        reopen_fn=lambda: events.append("reopen_speaker"),
    )

    # Burst of rapid Bluetooth HFP/A2DP events should coalesce into a single swap
    snap_state["current"] = AudioDeviceSnapshot(
        capture_id="cap-bt",
        capture_name="WH-1000XM5 Hands-Free",
        render_id="ren-bt",
        render_name="WH-1000XM5 Stereo",
    )
    watcher.notify_device_change(reason="default_render_changed", source="com")
    time.sleep(0.03)
    watcher.notify_device_change(reason="default_capture_changed", source="com")
    time.sleep(0.03)
    watcher.notify_device_change(reason="default_render_changed", source="com")

    assert done.wait(timeout=2.0), "Debounced hot-swap callback did not fire"
    time.sleep(0.18)

    assert len(received) == 1
    assert received[0].current.capture_name == "WH-1000XM5 Hands-Free"
    assert received[0].current.render_name == "WH-1000XM5 Stereo"
    assert watcher.swap_generation == 1

    # Strict order: stop all streams -> terminate PortAudio -> initialize PortAudio -> reopen all streams
    assert events.index("stop_mic") < events.index("sd_terminate")
    assert events.index("stop_speaker") < events.index("sd_terminate")
    assert events.index("sd_terminate") < events.index("sd_initialize")
    assert events.index("sd_initialize") < events.index("reopen_mic")
    assert events.index("sd_initialize") < events.index("reopen_speaker")
    watcher.stop()


@pytest.mark.windows
def test_audio_device_watcher_poll_fallback_and_disconnect_recovery() -> None:
    swapped = threading.Event()
    received: List[AudioChangeEvent] = []
    stops: List[str] = []
    reopens: List[str] = []
    sd_calls: List[str] = []

    class _FakeSD:
        def _terminate(self) -> None:
            sd_calls.append("terminate")

        def _initialize(self) -> None:
            sd_calls.append("initialize")

        def query_devices(self, kind: str = ""):
            return {"name": f"Default {kind}"}

    snaps = [
        AudioDeviceSnapshot("cap-a", "Mic A", "ren-a", "Spk A"),
        AudioDeviceSnapshot("cap-b", "Headset Mic", "ren-b", "Headset Audio"),
    ]
    idx = {"i": 0}

    def _on_change(ev: AudioChangeEvent) -> None:
        received.append(ev)
        swapped.set()

    watcher = AudioDeviceWatcher(
        on_change=_on_change,
        debounce_sec=0.05,
        poll_interval_sec=0.10,
        endpoint_provider=lambda: snaps[idx["i"]],
        sounddevice_mod=_FakeSD(),
        platform="win32",
    )
    watcher.register_stream_handler(
        "gate",
        stop_fn=lambda: stops.append("stop"),
        reopen_fn=lambda: reopens.append("reopen"),
    )

    assert watcher.start() is True
    try:
        time.sleep(0.06)
        idx["i"] = 1  # Simulate endpoint ID transition missed by COM
        assert swapped.wait(timeout=2.0), "Poll fallback did not trigger swap"
        assert received[-1].previous.capture_id == "cap-a"
        assert received[-1].current.capture_id == "cap-b"
        assert received[-1].source == "poll"

        # Now trigger disconnect exception recovery (-9988)
        swapped.clear()
        assert watcher.notify_disconnect(OSError(-9988, "Stream is stopped"), source="audio_gate") is True
        assert swapped.wait(timeout=2.0), "Disconnect recovery did not trigger swap"
        assert received[-1].reason == "stream_disconnect"
        assert len(stops) >= 2
        assert len(reopens) >= 2
        assert sd_calls.count("terminate") >= 2
        assert sd_calls.count("initialize") >= 2
    finally:
        watcher.stop()


def test_audio_device_watcher_non_windows_noop() -> None:
    watcher = AudioDeviceWatcher(platform="darwin")
    assert watcher.is_supported is False
    assert watcher.start() is False
    watcher.stop()


def test_audio_speaker_player_hotswap_and_disconnect_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    instances: List[Any] = []
    disconnects: List[BaseException] = []
    logs: List[str] = []

    class _FakeStream:
        def __init__(self, inst_id: int) -> None:
            self.inst_id = inst_id
            self.closed = False
            self.writes = 0

        def write(self, _chunk: bytes) -> None:
            self.writes += 1
            if self.inst_id == 1:
                raise OSError(-9999, "Unanticipated host error")

        def stop_stream(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    class _FakePyAudio:
        def __init__(self) -> None:
            self.inst_id = len(instances) + 1
            self.terminated = False
            self.opened_device_idx = None
            self.stream = _FakeStream(self.inst_id)
            instances.append(self)

        def get_default_output_device_info(self) -> Dict[str, Any]:
            return {
                "index": self.inst_id,
                "name": f"Output Device #{self.inst_id}",
            }

        def open(self, **kwargs) -> _FakeStream:
            self.opened_device_idx = kwargs.get("output_device_index")
            return self.stream

        def terminate(self) -> None:
            self.terminated = True

    monkeypatch.setattr(main_mod.pyaudio, "PyAudio", _FakePyAudio)
    player = main_mod.AudioSpeakerPlayer(
        sample_rate=24000,
        on_disconnect=lambda exc: disconnects.append(exc),
        log_fn=lambda msg: logs.append(msg),
    )
    try:
        # Wait for initial open
        deadline = time.monotonic() + 2.0
        while not instances and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(instances) == 1

        # Enqueue PCM -> triggers -9999 on stream #1 -> terminates #1 and reopens #2
        player.enqueue(b"\x00\x01" * 16)
        deadline = time.monotonic() + 2.0
        while len(instances) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(instances) >= 2
        assert instances[0].terminated is True
        assert instances[0].stream.closed is True
        assert instances[1].opened_device_idx == 2
        assert len(disconnects) == 1

        # Explicit hot-swap stop -> reopen terminates #2 and opens #3
        player.stop_for_hotswap()
        assert instances[1].terminated is True
        assert player.reopen_after_hotswap() is True
        assert len(instances) >= 3
        assert instances[-1].opened_device_idx == len(instances)
        assert any("Output Device #3" in line for line in logs)
    finally:
        player._stop.set()
        player._thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 2. Persistent active chat across Sleep/Wake + Live session resumption
# ---------------------------------------------------------------------------

def _make_fake_live_client(
    recorded_configs: List[Any],
    recorded_client_content: List[Dict[str, Any]],
    scripted_batches: List[List[Any]],
):
    call_idx = {"i": 0}

    class _FakeSession:
        def __init__(self, idx: int) -> None:
            self._idx = idx
            self._delivered = False

        async def send_client_content(self, **kwargs) -> None:
            recorded_client_content.append({"session_idx": self._idx, **kwargs})

        async def receive(self):
            if self._delivered:
                return
            self._delivered = True
            batch = scripted_batches[self._idx] if self._idx < len(scripted_batches) else []
            for item in batch:
                yield item

    class _FakeConnectCM:
        def __init__(self, model: str, config: Any) -> None:
            recorded_configs.append({"model": model, "config": config})
            self._idx = call_idx["i"]
            call_idx["i"] += 1

        async def __aenter__(self):
            return _FakeSession(self._idx)

        async def __aexit__(self, *_exc):
            return False

    fake_live = SimpleNamespace(connect=lambda model, config: _FakeConnectCM(model, config))
    return SimpleNamespace(aio=SimpleNamespace(live=fake_live))


def test_sleep_wake_preserves_chat_id_resumption_handle_and_hydrates_sqlite(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory._init_sqlite()
    monkeypatch.setattr(memory, "consolidate_session_memory", lambda *_a, **_kw: None)
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.setup_required = False
    j.api_key_ready = True
    j.load_modules()

    try:
        _run_sleep_wake_assertions(j, monkeypatch)
    finally:
        j.speaker._stop.set()
        j.speaker._thread.join(timeout=1.5)


def _run_sleep_wake_assertions(j: JarvisCore, monkeypatch: pytest.MonkeyPatch) -> None:

    initial_chat_id = j.get_active_chat_id()
    assert initial_chat_id

    recorded_configs: List[Any] = []
    recorded_client_content: List[Dict[str, Any]] = []

    turn_1_resp = SimpleNamespace(
        session_resumption_update=SimpleNamespace(new_handle="handle-abc-123", resumable=True),
        server_content=SimpleNamespace(
            interrupted=False,
            input_transcription=SimpleNamespace(text="My robot prototype is named Atlas Nine."),
            output_transcription=SimpleNamespace(text="Got it, I will remember Atlas Nine."),
            model_turn=None,
            turn_complete=True,
        ),
        tool_call=None,
    )
    turn_2_resp = SimpleNamespace(
        session_resumption_update=SimpleNamespace(new_handle="handle-def-456", resumable=True),
        server_content=SimpleNamespace(
            interrupted=False,
            input_transcription=SimpleNamespace(text="What color should we paint it?"),
            output_transcription=SimpleNamespace(text="Matte graphite suits Atlas Nine."),
            model_turn=None,
            turn_complete=True,
        ),
        tool_call=None,
    )
    sleep_mid_turn_resp = SimpleNamespace(
        server_content=SimpleNamespace(
            interrupted=False,
            input_transcription=SimpleNamespace(text="Okay thanks, go to sleep"),
            output_transcription=SimpleNamespace(text="Going to sleep."),
            model_turn=None,
            turn_complete=False,
        ),
        tool_call=None,
    )

    j.client = _make_fake_live_client(
        recorded_configs,
        recorded_client_content,
        [[turn_1_resp], [turn_2_resp], [sleep_mid_turn_resp]],
    )

    # 1) Wake #1 -> records transcript + captures resumption handle
    asyncio.run(j._run_live_session(text_mode=False))
    assert j.active_chat_session_id == initial_chat_id
    assert j.live_resumption_handle == "handle-abc-123"
    assert recorded_configs[0]["config"].session_resumption is not None
    assert recorded_configs[0]["config"].session_resumption.handle is None

    saved_after_1 = memory.get_chat_session_messages(initial_chat_id)
    assert saved_after_1 is not None
    assert [m["content"] for m in saved_after_1["messages"]] == [
        "My robot prototype is named Atlas Nine.",
        "Got it, I will remember Atlas Nine.",
    ]

    # 2) Wake #2 (handle still valid) -> preserves SAME chat_id & passes saved handle
    asyncio.run(j._run_live_session(text_mode=False))
    assert j.active_chat_session_id == initial_chat_id
    assert recorded_configs[1]["config"].session_resumption.handle == "handle-abc-123"
    assert j.live_resumption_handle == "handle-def-456"
    # Valid handle did NOT duplicate history replay
    assert not any(
        c["session_idx"] == 1 and c.get("turn_complete") is False
        for c in recorded_client_content
    )

    # 3) Expire handle (>2 hours) -> Wake #3 keeps SAME chat_id, drops handle, hydrates from SQLite
    j.live_resumption_handle_ts = time.time() - (2 * 3600 + 60)
    asyncio.run(j._run_live_session(text_mode=False))
    assert j.active_chat_session_id == initial_chat_id
    assert recorded_configs[2]["config"].session_resumption.handle is None

    hydration_calls = [
        c for c in recorded_client_content
        if c["session_idx"] == 2 and c.get("turn_complete") is False
    ]
    assert len(hydration_calls) >= 1
    hydrated_blob = " ".join(
        part.text
        for turn in hydration_calls[0]["turns"]
        for part in (turn.parts or [])
        if getattr(part, "text", None)
    )
    assert "Atlas Nine" in hydrated_blob
    assert "Matte graphite" in hydrated_blob

    # Even mid-turn VOICE_SLEEP_RE flushed its transcript immediately under initial_chat_id
    saved_after_3 = memory.get_chat_session_messages(initial_chat_id)
    assert saved_after_3 is not None
    all_contents = [m["content"] for m in saved_after_3["messages"]]
    assert any("go to sleep" in txt.lower() for txt in all_contents)

    # 4) Explicit HUD wake/sleep routes NEVER rotate active_chat_session_id
    client = TestClient(create_app(j), headers={"X-Jarvis-Session-Token": j.hud_session_token})
    monkeypatch.setattr(j, "emit", lambda *_a, **_kw: asyncio.sleep(0))
    assert client.post("/sleep").status_code == 200
    assert client.post("/wake").status_code == 200
    assert client.post("/api/hud/action", json={"action": "wake_or_sleep"}).status_code == 200
    assert j.active_chat_session_id == initial_chat_id

    # 5) Explicit "+ New Chat" (activate=True) rotates chat_id and clears handle; auth enforced
    unauth = TestClient(create_app(j))
    assert unauth.post(f"/api/chats/{initial_chat_id}/activate").status_code == 401
    r_new = client.post("/api/chats", json={"mode": "cloud", "activate": True})
    assert r_new.status_code == 200
    new_sid = r_new.json()["id"]
    assert new_sid != initial_chat_id
    assert j.active_chat_session_id == new_sid
    assert j.live_resumption_handle is None

    # Switching back via /activate works
    r_act = client.post(f"/api/chats/{initial_chat_id}/activate")
    assert r_act.status_code == 200
    assert j.active_chat_session_id == initial_chat_id


# ---------------------------------------------------------------------------
# 3. Cold restart creates new chat_id + Cross-chat FTS5 recall & strict empty result
# ---------------------------------------------------------------------------

def test_cold_restart_cross_chat_recall_and_no_hallucination(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory._init_sqlite()
    mem_json = isolated_data_dir / "memory.json"

    # Process #1: store a memorable detail in chat 1 and summarize on sleep/close
    j1 = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    try:
        sid_1 = j1.get_active_chat_id()
    finally:
        j1.speaker._stop.set()
        j1.speaker._thread.join(timeout=1.5)
    memory.append_session_turn(
        mem_json,
        sid_1,
        "Remember our satellite launch codename is Copper Falcon 42",
        "Stored: Copper Falcon 42 is the launch codename.",
    )
    summary_row = memory.upsert_chat_summary(sid_1)
    assert summary_row is not None
    assert "Copper Falcon 42" in summary_row["summary"]

    # Process #2 (cold restart): gets a brand-new active_chat_session_id
    j2 = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    try:
        j2.setup_required = False
        j2.api_key_ready = True
        j2.load_modules()
        sid_2 = j2.get_active_chat_id()
        assert sid_2 != sid_1

        # Verify search_past_chats tool is registered in both Cloud & Offline maps
        assert "search_past_chats" in j2.tool_registry
        assert "search_past_chats" in j2.get_offline_tool_map()

        # Context injected into new chat includes compact past chat summary
        ctx_prompt = memory.load_user_context_prompt(mem_json, session_id=sid_2, max_turns=10)
        assert "PAST CHATS SUMMARY" in ctx_prompt
        assert "Copper Falcon 42" in ctx_prompt

        # FTS5 cross-chat search finds exact prior turn
        found = memory.search_past_chats("Copper Falcon", limit=5)
        assert found["found"] is True
        assert found["count"] >= 1
        assert any(m["session_id"] == sid_1 and "Copper Falcon 42" in m["snippet"] for m in found["matches"])

        # Empty search returns strict non-hallucination message
        missing = memory.search_past_chats("nonexistent quantum xylophone", limit=5)
        assert missing["found"] is False
        assert missing["matches"] == []
        assert "no matching messages were found" in missing["message"].lower()

        # Pre-turn recall lookup triggers on recall phrases for both hit & miss
        hit_block = memory.build_recall_context_block(
            "Earlier we discussed the Copper Falcon codename, what was it?",
            exclude_session_id=sid_2,
        )
        assert "<past_chat_recall>" in hit_block
        assert "Copper Falcon 42" in hit_block

        miss_block = memory.build_recall_context_block(
            "Yesterday did we discuss nonexistent quantum xylophone?",
            exclude_session_id=sid_2,
        )
        assert "<past_chat_recall>" in miss_block
        assert "nothing matching was found" in miss_block.lower()

        # Cloud text turn injects both past chats summary & pre-turn recall block into system_instruction
        captured_prompts: List[str] = []

        def _fake_generate(_client, _contents, **kwargs):
            cfg_kw = kwargs.get("config_kwargs") or {}
            captured_prompts.append(str(cfg_kw.get("system_instruction") or ""))
            return SimpleNamespace(function_calls=[], text="It was Copper Falcon 42."), "gemini-3.5-flash-lite"

        j2.client = object()
        monkeypatch.setattr("jarvis.core.model_router.generate_content_with_routing", _fake_generate)

        reply = asyncio.run(
            j2._run_cloud_text_turn("Remember when we talked about Copper Falcon in our previous chat?")
        )
        assert reply == "It was Copper Falcon 42."
        assert j2.active_chat_session_id == sid_2
        assert captured_prompts
        assert "PAST CHATS SUMMARY" in captured_prompts[0]
        assert "<memory_waterfall_recall" in captured_prompts[0]
        assert "Copper Falcon 42" in captured_prompts[0]

        # Forgetting the secret removes it from turns_fts and chat_summaries too
        memory.forget_memory("copper falcon")
        after_forget = memory.search_past_chats("Copper Falcon", limit=5)
        assert after_forget["found"] is False
        ctx_after_forget = memory.load_user_context_prompt(mem_json, session_id=sid_2, max_turns=10)
        assert "copper falcon" not in ctx_after_forget.lower()
    finally:
        j2.speaker._stop.set()
        j2.speaker._thread.join(timeout=1.5)
