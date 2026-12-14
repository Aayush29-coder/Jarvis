"""Unit & integration tests for FlightRecorder, STT filter, audio_gate TTS suppression, gesture debounce, and error handling."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import time

import numpy as np
import pytest

from jarvis.core import flight_recorder as fr
from jarvis.core import local_llm
from jarvis.core.behavioral_router import is_tool_failure_result, validate_tool_call_targets
from jarvis.security import permission_broker as pb
from jarvis.vision import gestures
from jarvis.voice import audio_gate
from jarvis.voice.stt_filter import filter_stt_transcript
from jarvis.voice.voice_offline import OfflineSTT
from main import JarvisCore
from scripts import dump_last_glitch


def test_flight_recorder_events_rotation_redaction_and_dump_cli(
    isolated_data_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rec = fr.FlightRecorder(max_bytes=4096, max_backups=2)
    fr.set_flight_recorder(rec)

    tid = fr.begin_turn("turn_test12345")
    try:
        rec.record_stt_transcript("Thank you.", dropped_reason="whisper_hallucination", audio_rms=0.002, source="offline_stt")
        rec.record_gesture_event("PINCH_IDX", confidence=0.92, accepted=False, reason="pinch_debounce", mode="desktop")
        rec.record_llm_tool_call(
            "send_email",
            {
                "to_email": "alice@example.com",
                "api_key": "AIzaSyDummyGoogleKey1234567890abcdefg",
                "auth_header": "Bearer supersecrettoken12345",
            },
            source="local_llm",
        )
        rec.record_permission_decision(
            "send_email",
            tier="CONFIRM",
            approved=True,
            source="hud",
            reason="user_approved",
            target="alice@example.com",
        )
        rec.record_tool_result("send_email", status="ok", duration_ms=42)
        rec.record_tts_output("Email sent with token sk-1234567890abcdef123456.", engine="pocket_tts")
    finally:
        fr.end_turn()

    log_path = isolated_data_dir / "flight_recorder.jsonl"
    assert log_path.exists()
    raw_text = log_path.read_text(encoding="utf-8")
    assert "AIzaSyDummyGoogleKey" not in raw_text
    assert "supersecrettoken12345" not in raw_text
    assert "sk-1234567890abcdef123456" not in raw_text
    assert "[REDACTED]" in raw_text

    records = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    assert [r["event"] for r in records] == [
        "stt_transcript",
        "gesture_event",
        "llm_tool_call",
        "permission_decision",
        "tool_result",
        "tts_output",
    ]
    assert all(r["turn_id"] == tid for r in records)

    # Verify dump_last_glitch CLI formatting while turn is in active log
    rc = dump_last_glitch.main(["--minutes", "2", "--turn", tid])
    assert rc == 0
    out = capsys.readouterr().out
    assert "JARVIS FLIGHT RECORDER" in out
    assert tid in out
    assert "STT(offline_stt) DROPPED(whisper_hallucination)" in out
    assert "GESTURE gesture=PINCH_IDX DEBOUNCED(pinch_debounce)" in out
    assert "PERMISSION APPROVED" in out
    assert "TOOL_RESULT send_email status=ok" in out

    # Trigger 1 rotation into .1 and confirm dump_last_glitch still finds tid across backups
    for idx in range(18):
        rec.record_tts_output(f"Rotation check message number {idx} with padding " + ("x" * 160), engine="sapi")
    assert Path(f"{log_path}.1").exists()
    rc2 = dump_last_glitch.main(["--minutes", "2", "--turn", tid])
    assert rc2 == 0
    assert tid in capsys.readouterr().out

    # Trigger additional rotations to verify max_backups=2 cap (never grows past .2)
    for idx in range(25):
        rec.record_tts_output(f"Overflow check {idx} " + ("y" * 200), engine="sapi")
    assert Path(f"{log_path}.2").exists()
    assert not Path(f"{log_path}.3").exists()


def test_stt_hallucination_filter_and_offline_voice_turn_drop(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Hallucinations, blank/punctuation, stray fillers, low energy MUST be dropped
    bad_inputs = [
        ("", None, "blank"),
        ("   ", None, "blank"),
        ("...", None, "punctuation_only"),
        ("?!—", None, "punctuation_only"),
        ("[BLANK_AUDIO]", None, "non_speech_tag"),
        ("(music)", None, "non_speech_tag"),
        ("Thank you.", None, "whisper_hallucination"),
        ("Thanks for watching!", None, "whisper_hallucination"),
        ("you", None, "whisper_hallucination"),
        ("MBC", None, "whisper_hallucination"),
        ("MBC 뉴스", None, "non_english_hallucination"),
        ("uh", None, "single_noise_word"),
        ("hmm", None, "single_noise_word"),
        ("you you you", None, "repeated_hallucination"),
        ("open notepad", 0.002, "low_energy"),
    ]
    for raw, peak_rms, expected_reason in bad_inputs:
        res = filter_stt_transcript(raw, peak_rms=peak_rms)
        assert res.accepted is False, f"Expected {raw!r} to be rejected"
        assert res.dropped_reason == expected_reason

    # Valid commands and short approvals MUST pass
    for good in ("yes", "approve", "confirm approve", "cancel", "no", "open notepad", "Thank you, open chrome"):
        res = filter_stt_transcript(good, peak_rms=0.05)
        assert res.accepted is True, f"Expected {good!r} to be accepted"

    # OfflineSTT.transcribe_array rejects silent audio and high no_speech_prob hallucinations
    stt = OfflineSTT("base.en")
    silent = np.zeros(16000, dtype=np.float32)
    assert stt.transcribe_array(silent) == ""
    assert stt.last_stt_meta["dropped_reason"] == "low_energy"

    class FakeModel:
        def transcribe(self, audio, **_kw):
            return (
                [SimpleNamespace(text="Thank you.", no_speech_prob=0.92, avg_logprob=-1.4, compression_ratio=1.1)],
                None,
            )

    stt._model = FakeModel()
    stt._loaded_size = "base.en"
    loud_noise = np.full(16000, 0.04, dtype=np.float32)
    assert stt.transcribe_array(loud_noise) == ""
    assert stt.last_stt_meta["dropped_reason"] is not None

    # End-to-end: _run_offline_voice_turn drops hallucinated transcript BEFORE calling local LLM
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.load_modules()
    j.offline_mode = True
    j.setup_required = False

    monkeypatch.setattr(j, "_get_offline_stt", lambda: SimpleNamespace(listen_and_transcribe=lambda **_kw: "Thank you."))
    llm_called = []
    monkeypatch.setattr(local_llm, "run_local_agent", lambda *a, **kw: llm_called.append(a) or {"reply": "bad"})
    reply = asyncio.run(j._run_offline_voice_turn())
    assert reply is None
    assert llm_called == []


def test_audio_gate_suppresses_mic_during_all_tts_and_tail_cooldown(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.tts_tail_cooldown_sec = 0.50
    j.live_active = True

    fake_now = {"t": 100.0}
    monkeypatch.setattr(time, "monotonic", lambda: fake_now["t"])

    reset_calls: list[bool] = []
    fake_oww = SimpleNamespace(
        reset=lambda: reset_calls.append(True),
        predict=lambda _arr: {"hey_jarvis": 0.99},
    )
    chunk = np.ones(1280, dtype=np.int16)

    # 1) Normal OfflineTTS speaking -> mic suppressed + mic_queue flushed
    j.mic_queue.put_nowait(b"stale")
    j._pocket_tts = SimpleNamespace(is_speaking=True, last_speaking_ts=100.0)
    status, _, was_sup, _ = audio_gate.process_audio_chunk(j, chunk, oww_model=fake_oww, was_suppressed=False)
    assert status == "suppressed"
    assert was_sup is True
    assert j.mic_queue.empty()
    assert reset_calls == [True]

    # 2) Immediately after OfflineTTS finishes (within 0.50s tail cooldown) -> STILL suppressed
    j._pocket_tts.is_speaking = False
    fake_now["t"] = 100.25
    status2, _, was_sup, _ = audio_gate.process_audio_chunk(j, chunk, oww_model=fake_oww, was_suppressed=was_sup)
    assert status2 == "suppressed"
    assert was_sup is True

    # 3) After tail cooldown expires -> mic resumes cleanly & resets wake buffer once
    fake_now["t"] = 100.60
    j.live_active = False
    status3, _, was_sup, score = audio_gate.process_audio_chunk(
        j, chunk, oww_model=fake_oww, now=100.60, was_suppressed=was_sup
    )
    assert status3 == "wake_triggered"
    assert was_sup is False
    assert score == 0.99
    assert len(reset_calls) == 3

    # 4) Gemini Live AudioSpeakerPlayer active -> mic suppressed
    j.live_active = True
    j.speaker = SimpleNamespace(is_busy=lambda: True, last_active_ts=100.60, flush=lambda: None)
    status4, _, _, _ = audio_gate.process_audio_chunk(j, chunk, oww_model=fake_oww)
    assert status4 == "suppressed"


def test_gesture_stability_debounce_and_idle_toggle(isolated_data_dir: Path) -> None:
    def _hand2d(idx_mcp=(0.50, 0.45), mid_mcp=(0.54, 0.45), wrist=(0.50, 0.58)):
        pts = [SimpleNamespace(x=0.50, y=0.50, z=0.0) for _ in range(21)]
        pts[0] = SimpleNamespace(x=wrist[0], y=wrist[1], z=0.0)
        pts[4] = SimpleNamespace(x=0.44, y=0.45, z=0.0)
        pts[5] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1], z=0.0)
        pts[8] = SimpleNamespace(x=idx_mcp[0], y=idx_mcp[1] - 0.15, z=0.0)
        pts[9] = SimpleNamespace(x=mid_mcp[0], y=mid_mcp[1], z=0.0)
        pts[12] = SimpleNamespace(x=mid_mcp[0], y=mid_mcp[1] - 0.15, z=0.0)
        return pts

    def _world(left_ratio=0.90, right_ratio=0.90):
        w = [SimpleNamespace(x=0.0, y=0.0, z=0.0) for _ in range(21)]
        w[9] = SimpleNamespace(x=0.0, y=0.10, z=0.0)
        w[8] = SimpleNamespace(x=0.10 * left_ratio, y=0.0, z=0.0)
        w[12] = SimpleNamespace(x=0.0, y=0.0, z=0.10 * right_ratio)
        return w

    ctrl = gestures.HandGestureController(SimpleNamespace(config={}))
    ctrl._apply_runtime_settings()
    moves, clicks, vks = [], [], []
    move_fn = lambda x, y: moves.append((x, y))
    move_rel_fn = lambda dx, dy: moves.append((dx, dy))
    btn_fn = lambda b, d: clicks.append((b, d))
    vk_fn = lambda vk: vks.append(vk)

    # 1) Low confidence hand MUST be ignored completely
    lbl_lc, _ = ctrl.process_live_frame(
        _hand2d(),
        _world(0.10, 0.90),
        handedness=[[SimpleNamespace(score=0.35)]],
        now=1.0,
        mouse_move_fn=move_fn,
        mouse_move_rel_fn=move_rel_fn,
        mouse_btn_fn=btn_fn,
        vk_tap_fn=vk_fn,
    )
    assert lbl_lc == "IDLE (LOW CONFIDENCE)"
    assert moves == [] and clicks == []

    # 2) Entry warmup suppresses first (N-1) frames so passing waves don't move/click
    ptr_cls = [[SimpleNamespace(category_name="Pointing_Up", score=0.95)]]
    for i in range(gestures.ENTRY_WARMUP_FRAMES - 1):
        lbl_w, _ = ctrl.process_live_frame(
            _hand2d(idx_mcp=(0.50 + i * 0.05, 0.45)),
            _world(),
            gestures_cls=ptr_cls,
            now=2.0 + i * 0.03,
            mouse_move_fn=move_fn,
            mouse_move_rel_fn=move_rel_fn,
            mouse_btn_fn=btn_fn,
        )
        assert lbl_w == "IDLE (STABILIZING)"
    assert moves == []

    # 3) Single-frame pinch glitch MUST NOT trigger left click
    ctrl.process_live_frame(
        _hand2d(),
        _world(0.10, 0.90),
        gestures_cls=ptr_cls,
        now=2.10,
        mouse_move_fn=move_fn,
        mouse_move_rel_fn=move_rel_fn,
        mouse_btn_fn=btn_fn,
    )
    assert clicks == []

    # 4) Transient 2-frame THUMB_UP glitch in live mode MUST NOT trigger volume up
    thumb_cls = [[SimpleNamespace(category_name="Thumb_Up", score=0.95)]]
    for i in range(2):
        lbl_t, _ = ctrl.process_live_frame(
            _hand2d(),
            _world(),
            gestures_cls=thumb_cls,
            now=3.0 + i * 0.35,
            mouse_move_fn=move_fn,
            mouse_move_rel_fn=move_rel_fn,
            mouse_btn_fn=btn_fn,
            vk_tap_fn=vk_fn,
        )
        assert "STABILIZING" in lbl_t
    assert vks == []

    # 5) Clean IDLE/PAUSED toggle blocks all cursor/actions until resumed
    assert ctrl.toggle_paused() is True
    lbl_p, _ = ctrl.process_live_frame(
        _hand2d(idx_mcp=(0.70, 0.45)),
        _world(0.10, 0.90),
        gestures_cls=ptr_cls,
        now=4.0,
        mouse_move_fn=move_fn,
        mouse_move_rel_fn=move_rel_fn,
        mouse_btn_fn=btn_fn,
    )
    assert lbl_p == "IDLE (PAUSED)"
    assert clicks == []
    assert ctrl.toggle_paused() is False


def test_tool_guards_failure_status_and_malformed_json_args(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Malformed JSON arguments in local_llm must NOT silently invoke tool with {}
    monkeypatch.setattr(local_llm, "is_ollama_available", lambda **kwargs: True)
    invoked = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.step = 0

        def chat(self, **kwargs):
            self.step += 1
            if self.step == 1:
                fn = SimpleNamespace(name="organize_folder", arguments="{bad json")
                return SimpleNamespace(message=SimpleNamespace(role="assistant", content="", tool_calls=[SimpleNamespace(function=fn)]))
            return SimpleNamespace(message=SimpleNamespace(role="assistant", content="Could not parse arguments.", tool_calls=[]))

    monkeypatch.setattr(local_llm.ollama, "Client", FakeClient)

    def organize_folder(folder_name: str = "Downloads"):
        """Organize folder."""
        invoked.append(folder_name)
        return {"status": "organized"}

    res = local_llm.run_local_agent("organize", tool_map={"organize_folder": organize_folder}, max_steps=2)
    assert invoked == []
    assert res["tools_used"][0]["status"] == "error"

    # 2) Non-zero script returncode and not_found normalize to failed, never completed
    assert is_tool_failure_result({"returncode": 1, "stderr": "boom"})[0] is True
    assert is_tool_failure_result({"status": "not_found", "target": "foo"})[0] is True
    assert is_tool_failure_result({"ok": False, "error": "bad"})[0] is True
    assert JarvisCore._format_live_tool_response({"returncode": 1, "stderr": "boom"}, "error")["status"] == "failed"

    # 3) Missing/vague targets are blocked cleanly before execution
    assert validate_tool_call_targets("send_email", {"to_email": "bob", "subject": "Hi", "body": "Yo"}) is not None
    assert validate_tool_call_targets("find_and_open_file", {"query": "that file"}) is not None
    assert validate_tool_call_targets("organize_folder", {"folder_name": "that folder"}) is not None

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.load_modules()
    res_org = j.tool_registry["organize_folder"](folder_name="nonexistent_random_dir_xyz")
    assert "error" in res_org
    res_open = j.tool_registry["open_app_or_url"](target="")
    assert "error" in res_open
    res_mail = j.tool_registry["send_email"](to_email="not-an-email", subject="Hi", body="Test")
    assert "error" in res_mail
