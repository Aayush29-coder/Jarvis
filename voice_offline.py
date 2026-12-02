"""
voice_offline.py — 100% offline, CPU-only low-latency STT & streaming TTS for Jarvis.

- OfflineSTT: faster-whisper (CPU int8) + sounddevice 16kHz mic capture with silence auto-stop.
- OfflineTTS: Kyutai Pocket TTS (CPU streaming) + sounddevice chunk playback + barge-in abort.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import threading
from typing import Any, Callable, Dict, List, Optional

import numpy as np

from paths import DATA_DIR

BUILTIN_VOICES = ("alba", "marius", "javert", "jean", "fantine", "cosette", "eponine", "azelma")

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_JSON_BLOCK_RE = re.compile(r"\{[\s\S]{10,}\}")


def _data_dir() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    return Path(override) if override else DATA_DIR


def get_whisper_dir() -> Path:
    p = _data_dir() / "models" / "whisper"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_voices_dir() -> Path:
    p = _data_dir() / "voices"
    p.mkdir(parents=True, exist_ok=True)
    return p


def list_available_voices() -> List[str]:
    """Return built-in Pocket TTS presets plus custom .wav filenames in DATA_DIR / 'voices'."""
    vdir = get_voices_dir()
    custom = sorted(p.name for p in vdir.glob("*.wav") if p.is_file())
    return list(BUILTIN_VOICES) + custom


def prepare_for_speech(text: str) -> List[str]:
    """Clean markdown/URLs/JSON and split text into natural conversational sentences."""
    raw = (text or "").strip()
    if not raw:
        return []

    cleaned = _CODE_BLOCK_RE.sub(" ", raw)
    cleaned = _JSON_BLOCK_RE.sub(" ", cleaned)
    cleaned = _URL_RE.sub("a link", cleaned)
    # Strip markdown links [label](url) -> label
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    # Remove bullet prefixes and markdown emphasis/headers/ticks
    cleaned = re.sub(r"(?m)^\s*(?:[•\-\*]|\d+\.)\s+", "", cleaned)
    cleaned = re.sub(r"[*`#_~]+", "", cleaned)
    cleaned = cleaned.replace("•", ". ").replace("—", ", ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return []

    parts = re.split(r"(?<=[.!?])\s+", cleaned)
    return [p.strip() for p in parts if p and p.strip()]


class OfflineSTT:
    """CPU int8 faster-whisper speech-to-text with RMS silence auto-stop."""

    def __init__(self, model_size: str = "base.en") -> None:
        self.model_size = (model_size or "base.en").strip() or "base.en"
        self._model: Any = None
        self._lock = threading.Lock()

    def _ensure_model(self) -> Any:
        with self._lock:
            if self._model is not None and getattr(self, "_loaded_size", None) == self.model_size:
                return self._model
            from faster_whisper import WhisperModel

            self._model = WhisperModel(
                self.model_size,
                device="cpu",
                compute_type="int8",
                download_root=str(get_whisper_dir()),
            )
            self._loaded_size = self.model_size
            return self._model

    def transcribe_array(self, audio: np.ndarray) -> str:
        """Transcribe a 1D float32 16kHz numpy array."""
        if audio.size == 0:
            return ""
        model = self._ensure_model()
        segments, _ = model.transcribe(
            audio,
            vad_filter=True,
            beam_size=3,
            condition_on_previous_text=False,
        )
        return " ".join(seg.text.strip() for seg in segments if getattr(seg, "text", "").strip()).strip()

    def listen_and_transcribe(
        self,
        model_size: Optional[str] = None,
        sample_rate: int = 16000,
        max_seconds: float = 15.0,
        silence_sec: float = 1.1,
        min_speech_sec: float = 0.35,
        rms_threshold: float = 0.015,
    ) -> str:
        """Capture mic audio via sounddevice until trailing silence, then transcribe on CPU."""
        if model_size and model_size.strip():
            self.model_size = model_size.strip()

        import sounddevice as sd

        block_sec = 0.1
        block_samples = int(sample_rate * block_sec)
        chunks: List[np.ndarray] = []
        heard_speech = False
        speech_elapsed = 0.0
        silence_elapsed = 0.0
        total_elapsed = 0.0

        with sd.InputStream(
            samplerate=sample_rate,
            channels=1,
            dtype="float32",
            blocksize=block_samples,
        ) as stream:
            while total_elapsed < max_seconds:
                data, _ = stream.read(block_samples)
                mono = np.asarray(data, dtype=np.float32).reshape(-1).copy()
                chunks.append(mono)
                total_elapsed += block_sec

                rms = float(np.sqrt(np.mean(mono * mono))) if mono.size else 0.0
                if rms >= rms_threshold:
                    heard_speech = True
                    speech_elapsed += block_sec
                    silence_elapsed = 0.0
                elif heard_speech:
                    silence_elapsed += block_sec
                    if silence_elapsed >= silence_sec:
                        break
                elif total_elapsed >= 4.0:
                    # No speech started within initial window
                    break

        if not heard_speech or speech_elapsed < min_speech_sec:
            return ""

        audio = np.concatenate(chunks) if chunks else np.empty(0, dtype=np.float32)
        return self.transcribe_array(audio)


class OfflineTTS:
    """CPU streaming Kyutai Pocket TTS with custom .wav cloning cache and barge-in."""

    def __init__(self) -> None:
        self._model: Any = None
        self._load_lock = threading.Lock()
        self._synth_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._voice_cache: Dict[str, Any] = {}
        self.is_speaking: bool = False
        self._thread: Optional[threading.Thread] = None

    def _ensure_model(self) -> Any:
        with self._load_lock:
            if self._model is not None:
                return self._model
            from pocket_tts import TTSModel

            model = TTSModel.load_model()
            if hasattr(model, "cpu"):
                model = model.cpu()
            self._model = model
            return self._model

    def _load_voice_state(self, voice: str) -> Any:
        target = (voice or "alba").strip() or "alba"
        if target in self._voice_cache:
            return self._voice_cache[target]

        model = self._ensure_model()

        if target in BUILTIN_VOICES:
            state = model.get_state_for_audio_prompt(target)
            self._voice_cache[target] = state
            return state

        vdir = get_voices_dir()
        wav_path = vdir / target
        if not wav_path.exists() and not target.lower().endswith(".wav"):
            wav_path = vdir / f"{target}.wav"

        if wav_path.exists():
            sf_path = wav_path.with_suffix(".safetensors")
            if sf_path.exists():
                try:
                    state = model.get_state_for_audio_prompt(str(sf_path))
                    self._voice_cache[target] = state
                    return state
                except Exception as exc:
                    logging.warning("Cached safetensors load failed (%s); re-encoding.", exc)

            # Inject optional HF_TOKEN from DPAPI vault only during custom cloning load
            prev_hf = os.environ.get("HF_TOKEN")
            injected = False
            try:
                from secrets_manager import get_secret
                hf_tok = get_secret("hf_token").strip()
                if hf_tok:
                    os.environ["HF_TOKEN"] = hf_tok
                    injected = True
            except Exception:
                pass

            try:
                import pocket_tts
                state = model.get_state_for_audio_prompt(str(wav_path))
                try:
                    pocket_tts.export_model_state(state, str(sf_path))
                except Exception as exc:
                    logging.warning("Could not export voice state cache: %s", exc)
                self._voice_cache[target] = state
                return state
            except Exception as exc:
                logging.warning(
                    "Custom voice cloning failed for '%s' (%s) — falling back to 'alba'.",
                    target,
                    exc,
                )
            finally:
                if injected:
                    if prev_hf is None:
                        os.environ.pop("HF_TOKEN", None)
                    else:
                        os.environ["HF_TOKEN"] = prev_hf

        # Safe fallback to built-in 'alba'
        if "alba" not in self._voice_cache:
            self._voice_cache["alba"] = model.get_state_for_audio_prompt("alba")
        return self._voice_cache["alba"]

    def stop_speaking(self) -> None:
        """Immediately abort active audio playback and remaining queued sentences."""
        self._stop_event.set()

    def speak(
        self,
        text: str,
        voice: str = "alba",
        on_speaking_change: Optional[Callable[[bool], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Stream `text` sentence-by-sentence through Pocket TTS into sounddevice OutputStream."""
        sentences = prepare_for_speech(text)
        if not sentences:
            return

        import time
        import traceback
        import sounddevice as sd

        with self._synth_lock:
            self._stop_event.clear()
            try:
                model = self._ensure_model()
                voice_state = self._load_voice_state(voice)
                sample_rate = int(getattr(model, "sample_rate", 24000))

                self.is_speaking = True
                if on_speaking_change:
                    try:
                        on_speaking_change(True)
                    except Exception:
                        pass

                with sd.OutputStream(samplerate=sample_rate, channels=1, dtype="float32") as stream:
                    for sentence in sentences:
                        if self._stop_event.is_set():
                            break
                        for chunk in model.generate_audio_stream(voice_state, sentence):
                            if self._stop_event.is_set():
                                break
                            if hasattr(chunk, "detach"):
                                arr = chunk.detach().cpu().numpy()
                            else:
                                arr = np.asarray(chunk)
                            arr = np.asarray(arr, dtype=np.float32).reshape(-1)
                            if arr.size:
                                stream.write(arr)
            except Exception as exc:
                try:
                    err_path = _data_dir() / "hud_error.log"
                    err_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(err_path, "a", encoding="utf-8") as f:
                        f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] OfflineTTS error: {exc}\n{traceback.format_exc()}")
                except Exception:
                    pass
                if on_error:
                    try:
                        on_error(f"Offline TTS error: {exc}")
                    except Exception:
                        pass
            finally:
                self.is_speaking = False
                if on_speaking_change:
                    try:
                        on_speaking_change(False)
                    except Exception:
                        pass

    def speak_sync(self, text: str, voice: str = "alba") -> None:
        """Synchronously speak `text` via Pocket TTS."""
        self.speak(text, voice=voice)

    def speak_async(
        self,
        text: str,
        voice: str = "alba",
        on_speaking_change: Optional[Callable[[bool], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Interrupt any current speech and stream `text` in a daemon thread."""
        self.stop_speaking()
        t = threading.Thread(
            target=self.speak,
            args=(text, voice, on_speaking_change, on_error),
            daemon=True,
            name="pocket-tts-stream",
        )
        self._thread = t
        t.start()
