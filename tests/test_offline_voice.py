"""Fast mocked unit tests for voice_offline.py and offline conversational voice turns."""

import asyncio
from pathlib import Path
import sys
import types

import numpy as np
import pytest

from jarvis.core import local_llm
from jarvis.memory import procedures
from jarvis.voice import voice_offline
from main import JarvisCore


def test_prepare_for_speech_cleans_markdown_and_urls() -> None:
    raw = (
        "**Done!** Check https://example.com/docs for details.\n"
        "- First `item` here.\n"
        "```json\n{\"secret\": 1}\n```\n"
        "All set?"
    )
    sentences = voice_offline.prepare_for_speech(raw)
    joined = " ".join(sentences)
    assert "**" not in joined
    assert "`" not in joined
    assert "https://" not in joined
    assert "a link" in joined
    assert "secret" not in joined
    assert len(sentences) >= 2


def test_offline_tts_streaming_custom_cache_fallback_and_barge_in(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    voices_dir = voice_offline.get_voices_dir()
    custom_wav = voices_dir / "custom.wav"
    custom_wav.write_bytes(b"RIFF0000WAVE")

    written_chunks = []

    class FakeOutputStream:
        def __init__(self, samplerate, channels, dtype):
            self.samplerate = samplerate

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def write(self, arr):
            written_chunks.append(arr)

    monkeypatch.setitem(
        sys.modules,
        "sounddevice",
        types.SimpleNamespace(OutputStream=FakeOutputStream),
    )

    exported = []

    class FakeModel:
        sample_rate = 24000

        def cpu(self):
            return self

        def get_state_for_audio_prompt(self, prompt):
            if str(prompt).endswith("fail_clone.wav"):
                raise RuntimeError("gated HF weights")
            return {"state": str(prompt)}

        def generate_audio_stream(self, state, sentence):
            yield np.ones(128, dtype=np.float32)
            yield np.ones(128, dtype=np.float32)

    fake_pt = types.SimpleNamespace(
        TTSModel=types.SimpleNamespace(load_model=lambda: FakeModel()),
        export_model_state=lambda state, dest: (
            Path(dest).write_bytes(b"SAFETENSORS"),
            exported.append(dest),
        ),
    )
    monkeypatch.setitem(sys.modules, "pocket_tts", fake_pt)

    tts = voice_offline.OfflineTTS()
    tts.speak("Hello world. Second sentence.", voice="custom.wav")
    assert len(written_chunks) == 4
    assert custom_wav.with_suffix(".safetensors").exists()
    assert len(exported) == 1

    # Missing/gated custom voice falls back safely to 'alba'
    fail_wav = voices_dir / "fail_clone.wav"
    fail_wav.write_bytes(b"RIFF0000WAVE")
    written_chunks.clear()
    tts.speak("Fallback test.", voice="fail_clone.wav")
    assert len(written_chunks) == 2

    # Instant barge-in aborts streaming loop immediately
    class InterruptModel(FakeModel):
        def generate_audio_stream(self, state, sentence):
            yield np.ones(64, dtype=np.float32)
            tts.stop_speaking()
            yield np.ones(64, dtype=np.float32)

    tts._model = InterruptModel()
    written_chunks.clear()
    tts.speak("First sentence. Second sentence.", voice="alba")
    assert len(written_chunks) == 1


def test_offline_voice_turn_routes_procedures_then_local_llm_voice_mode(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.load_modules()
    j.offline_mode = True
    j.setup_required = False

    spoken = []
    monkeypatch.setattr(j, "speak_offline", lambda txt: spoken.append(txt))

    class FakeSTT:
        def listen_and_transcribe(self, model_size="base.en"):
            return "what is the status right now"

    monkeypatch.setattr(j, "_get_offline_stt", lambda: FakeSTT())
    monkeypatch.setattr(procedures, "try_execute_procedure", lambda *a, **kw: None)

    seen_voice_mode = []

    def fake_agent(prompt: str, **kwargs):
        seen_voice_mode.append(kwargs.get("voice_mode"))
        return {"reply": "Everything is running smoothly.", "tools_used": []}

    monkeypatch.setattr(local_llm, "run_local_agent", fake_agent)

    reply = asyncio.run(j._run_offline_voice_turn())
    assert reply == "Everything is running smoothly."
    assert seen_voice_mode == [True]
    assert spoken == ["Everything is running smoothly."]
