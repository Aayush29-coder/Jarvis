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

from jarvis.core.paths import DATA_DIR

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


_MAPPER_MIC_NAMES = {
    "microsoft sound mapper - input",
    "primary sound capture driver",
}


def list_input_microphones() -> List[Dict[str, Any]]:
    """Return deduplicated input microphones prioritizing Windows WASAPI and DirectSound."""
    try:
        import sounddevice as sd
        apis = list(sd.query_hostapis())
        devices = list(sd.query_devices())
    except Exception:
        return []

    def _api_priority(api_name: str, is_default_api: bool) -> int:
        low = api_name.lower()
        if "wasapi" in low:
            return 0
        if "directsound" in low:
            return 1
        if is_default_api:
            return 2
        if "mme" in low:
            return 3
        if "wdm" in low:
            return 5
        return 4

    default_api_idx = -1
    try:
        import sounddevice as sd
        default_api_idx = int(getattr(sd.default, "hostapi", -1) or -1)
    except Exception:
        default_api_idx = -1

    candidates = []
    for raw_idx, dev in enumerate(devices):
        try:
            in_ch = int(dev.get("max_input_channels") or 0)
        except Exception:
            in_ch = 0
        if in_ch <= 0:
            continue
        name = str(dev.get("name") or "").strip()
        if not name or name.lower() in _MAPPER_MIC_NAMES:
            continue
        api_idx = int(dev.get("hostapi") or 0)
        api_name = str(apis[api_idx].get("name") if 0 <= api_idx < len(apis) else "Unknown")
        dev_index = int(dev.get("index") if dev.get("index") is not None else raw_idx)
        sr = int(dev.get("default_samplerate") or 16000)
        rank = _api_priority(api_name, api_idx == default_api_idx)
        candidates.append((rank, dev_index, name, api_name, in_ch, sr))

    candidates.sort(key=lambda item: (item[0], item[1]))

    results: List[Dict[str, Any]] = []
    seen_names: List[str] = []
    for rank, dev_index, name, api_name, in_ch, sr in candidates:
        low = name.lower()
        if low in seen_names:
            continue
        # Windows MME truncates long device names to 30-31 characters
        if ("mme" in api_name.lower() or len(name) == 31) and len(name) >= 30 and any(prev.startswith(low) for prev in seen_names):
            continue
        seen_names.append(low)
        results.append(
            {
                "index": dev_index,
                "name": name,
                "hostapi": api_name,
                "channels": in_ch,
                "default_samplerate": sr,
            }
        )
    return results


def resolve_input_microphone(device_name: Optional[str] = None) -> Optional[int]:
    """Resolve saved or explicit microphone name to a sounddevice index, or None for system default."""
    target = device_name
    if target is None:
        try:
            from jarvis.core.settings_store import load_settings
            target = str(load_settings().get("microphone_device_name") or "").strip()
        except Exception:
            target = ""
    target = str(target or "").strip()
    if not target:
        return None

    mics = list_input_microphones()
    low = target.lower()
    for m in mics:
        if m["name"].lower() == low:
            return int(m["index"])
    for m in mics:
        if low in m["name"].lower() or m["name"].lower().startswith(low):
            return int(m["index"])
    return None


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

    def __init__(
        self,
        model_size: str = "base.en",
        *,
        audio_lock: Optional[threading.RLock] = None,
        on_audio_disconnect: Optional[Callable[[BaseException], Any]] = None,
    ) -> None:
        self.model_size = (model_size or "base.en").strip() or "base.en"
        self._model: Any = None
        self._lock = threading.Lock()
        self._audio_lock = audio_lock or threading.RLock()
        self._on_audio_disconnect = on_audio_disconnect
        self._stream_lock = threading.Lock()
        self._active_stream: Any = None
        self._abort_stream_event = threading.Event()
        self.last_stt_meta: Dict[str, Any] = {}

    def abort_active_stream(self) -> None:
        """Cleanly stop and close any active STT capture stream (used during audio hot-swap)."""
        self._abort_stream_event.set()
        with self._stream_lock:
            stream = self._active_stream
            self._active_stream = None
        if stream is not None:
            for meth in ("stop", "abort", "close"):
                fn = getattr(stream, meth, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass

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
        """Transcribe a 1D float32 16kHz numpy array with energy and hallucination filtering."""
        from jarvis.core.flight_recorder import get_flight_recorder
        from jarvis.voice.stt_filter import (
            MIN_PEAK_FRAME_RMS,
            compute_audio_energy_metrics,
            filter_stt_transcript,
        )

        arr = np.asarray(audio, dtype=np.float32).reshape(-1) if audio is not None else np.empty(0, dtype=np.float32)
        if arr.size == 0:
            self.last_stt_meta = {"raw_text": "", "text": "", "dropped_reason": "blank", "audio_rms": 0.0, "peak_rms": 0.0}
            get_flight_recorder().record_stt_transcript("", dropped_reason="blank", audio_rms=0.0, source="offline_stt")
            return ""

        audio_rms, peak_rms = compute_audio_energy_metrics(arr, sample_rate=16000)
        if peak_rms < MIN_PEAK_FRAME_RMS:
            self.last_stt_meta = {
                "raw_text": "",
                "text": "",
                "dropped_reason": "low_energy",
                "audio_rms": audio_rms,
                "peak_rms": peak_rms,
            }
            get_flight_recorder().record_stt_transcript("", dropped_reason="low_energy", audio_rms=audio_rms, source="offline_stt")
            return ""

        model = self._ensure_model()
        segments_iter, _ = model.transcribe(
            arr,
            vad_filter=True,
            beam_size=3,
            condition_on_previous_text=False,
        )
        segments = list(segments_iter or [])
        raw_text = " ".join(
            getattr(seg, "text", "").strip() for seg in segments if getattr(seg, "text", "").strip()
        ).strip()

        nsp_vals = [float(s.no_speech_prob) for s in segments if getattr(s, "no_speech_prob", None) is not None]
        lp_vals = [float(s.avg_logprob) for s in segments if getattr(s, "avg_logprob", None) is not None]
        cr_vals = [float(s.compression_ratio) for s in segments if getattr(s, "compression_ratio", None) is not None]
        max_nsp = max(nsp_vals) if nsp_vals else None
        min_lp = min(lp_vals) if lp_vals else None
        max_cr = max(cr_vals) if cr_vals else None

        res = filter_stt_transcript(
            raw_text,
            audio_rms=audio_rms,
            peak_rms=peak_rms,
            no_speech_prob=max_nsp,
            avg_logprob=min_lp,
            compression_ratio=max_cr,
            language="en",
        )
        self.last_stt_meta = {
            "raw_text": raw_text,
            "text": res.text,
            "dropped_reason": res.dropped_reason,
            "audio_rms": audio_rms,
            "peak_rms": peak_rms,
            "no_speech_prob": max_nsp,
            "avg_logprob": min_lp,
            "compression_ratio": max_cr,
        }
        get_flight_recorder().record_stt_transcript(
            raw_text,
            dropped_reason=res.dropped_reason,
            audio_rms=audio_rms,
            source="offline_stt",
        )
        return res.text

    def listen_and_transcribe(
        self,
        model_size: Optional[str] = None,
        sample_rate: int = 16000,
        max_seconds: float = 15.0,
        silence_sec: float = 1.1,
        min_speech_sec: float = 0.35,
        rms_threshold: float = 0.015,
        microphone_name: Optional[str] = None,
    ) -> str:
        """Capture mic audio via sounddevice until trailing silence, then transcribe on CPU."""
        if model_size and model_size.strip():
            self.model_size = model_size.strip()

        import sounddevice as sd
        from jarvis.audio.device_watcher import is_audio_disconnect_error, reinitialize_sounddevice

        block_sec = 0.1
        block_samples = int(sample_rate * block_sec)
        chunks: List[np.ndarray] = []
        heard_speech = False
        speech_elapsed = 0.0
        silence_elapsed = 0.0
        total_elapsed = 0.0
        self._abort_stream_event.clear()

        dev_idx = resolve_input_microphone(microphone_name)

        def _open_stream(device: Optional[int]):
            return sd.InputStream(
                samplerate=sample_rate,
                channels=1,
                dtype="float32",
                blocksize=block_samples,
                device=device,
            )

        def _record_loop(stream_cm: Any) -> None:
            nonlocal heard_speech, speech_elapsed, silence_elapsed, total_elapsed
            with stream_cm as stream:
                with self._stream_lock:
                    self._active_stream = stream
                try:
                    while total_elapsed < max_seconds and not self._abort_stream_event.is_set():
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
                finally:
                    with self._stream_lock:
                        if self._active_stream is stream:
                            self._active_stream = None

        try:
            ctx = _open_stream(dev_idx)
        except Exception as exc:
            if is_audio_disconnect_error(exc) and self._on_audio_disconnect is not None:
                try:
                    self._on_audio_disconnect(exc)
                except Exception:
                    pass
            if is_audio_disconnect_error(exc):
                reinitialize_sounddevice(sd, audio_lock=self._audio_lock)
            ctx = _open_stream(None)

        try:
            _record_loop(ctx)
        except Exception as exc:
            if self._abort_stream_event.is_set():
                return ""
            if is_audio_disconnect_error(exc):
                if self._on_audio_disconnect is not None:
                    try:
                        self._on_audio_disconnect(exc)
                    except Exception:
                        pass
                reinitialize_sounddevice(sd, audio_lock=self._audio_lock)
                _record_loop(_open_stream(None))
            elif dev_idx is not None:
                # Retry cleanly with system default if selected mic vanished mid-open
                _record_loop(_open_stream(None))
            else:
                raise

        if not heard_speech or speech_elapsed < min_speech_sec:
            return ""

        audio = np.concatenate(chunks) if chunks else np.empty(0, dtype=np.float32)
        return self.transcribe_array(audio)


class OfflineTTS:
    """CPU streaming Kyutai Pocket TTS with custom .wav cloning cache and barge-in."""

    def __init__(
        self,
        *,
        audio_lock: Optional[threading.RLock] = None,
        on_audio_disconnect: Optional[Callable[[BaseException], Any]] = None,
    ) -> None:
        self._model: Any = None
        self._load_lock = threading.Lock()
        self._synth_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._audio_lock = audio_lock or threading.RLock()
        self._on_audio_disconnect = on_audio_disconnect
        self._stream_lock = threading.Lock()
        self._active_stream: Any = None
        self._voice_cache: Dict[str, Any] = {}
        self.is_speaking: bool = False
        self.last_speaking_ts: float = 0.0
        self._thread: Optional[threading.Thread] = None

    def abort_active_stream(self) -> None:
        """Stop active TTS playback and close its OutputStream (for hot-swap or barge-in)."""
        self._stop_event.set()
        with self._stream_lock:
            stream = self._active_stream
            self._active_stream = None
        if stream is not None:
            for meth in ("stop", "abort", "close"):
                fn = getattr(stream, meth, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass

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
                from jarvis.security.secrets_manager import get_secret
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
        from jarvis.audio.device_watcher import is_audio_disconnect_error, reinitialize_sounddevice

        with self._synth_lock:
            self._stop_event.clear()
            try:
                model = self._ensure_model()
                voice_state = self._load_voice_state(voice)
                sample_rate = int(getattr(model, "sample_rate", 24000))

                self.is_speaking = True
                self.last_speaking_ts = time.monotonic()
                if on_speaking_change:
                    try:
                        on_speaking_change(True)
                    except Exception:
                        pass

                retried_after_disconnect = False
                sentence_idx = 0
                while sentence_idx < len(sentences) and not self._stop_event.is_set():
                    try:
                        with sd.OutputStream(samplerate=sample_rate, channels=1, dtype="float32") as stream:
                            with self._stream_lock:
                                self._active_stream = stream
                            try:
                                while sentence_idx < len(sentences):
                                    if self._stop_event.is_set():
                                        break
                                    sentence = sentences[sentence_idx]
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
                                    sentence_idx += 1
                            finally:
                                with self._stream_lock:
                                    if self._active_stream is stream:
                                        self._active_stream = None
                    except Exception as stream_exc:
                        if self._stop_event.is_set():
                            break
                        if is_audio_disconnect_error(stream_exc) and not retried_after_disconnect:
                            retried_after_disconnect = True
                            if self._on_audio_disconnect is not None:
                                try:
                                    self._on_audio_disconnect(stream_exc)
                                except Exception:
                                    pass
                            reinitialize_sounddevice(sd, audio_lock=self._audio_lock)
                            continue
                        raise
            except Exception as exc:
                from jarvis.security.secrets_manager import redact_secrets

                safe_exc = redact_secrets(str(exc))
                try:
                    err_path = _data_dir() / "hud_error.log"
                    err_path.parent.mkdir(parents=True, exist_ok=True)
                    safe_tb = redact_secrets(traceback.format_exc())
                    with open(err_path, "a", encoding="utf-8") as f:
                        f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] OfflineTTS error: {safe_exc}\n{safe_tb}")
                except Exception:
                    pass
                if on_error:
                    try:
                        on_error(f"Offline TTS error: {safe_exc}")
                    except Exception:
                        pass
            finally:
                self.is_speaking = False
                self.last_speaking_ts = time.monotonic()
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
