import asyncio
import queue
import threading
import time
from typing import Any, Optional, Tuple

import numpy as np
import sounddevice as sd

from main import JarvisCore, Priority
from jarvis.voice.voice_offline import resolve_input_microphone


def _flush_mic_queue(jarvis: Any) -> None:
    mq = getattr(jarvis, "mic_queue", None)
    if mq is None:
        return
    while True:
        try:
            mq.get_nowait()
        except Exception:
            break


def _safe_reset_oww(oww_model: Any) -> None:
    if oww_model is None:
        return
    try:
        oww_model.reset()
    except Exception:
        pass


def _is_tts_or_tail_suppressed(jarvis: Any, now_mono: float) -> bool:
    """Return True if any TTS/speaker output is active or within tts_tail_cooldown_sec."""
    suppressed_fn = getattr(jarvis, "is_approval_mic_suppressed", None)
    paused_fn = getattr(jarvis, "is_live_mic_paused", None)
    if bool(suppressed_fn()) if callable(suppressed_fn) else False:
        return True
    if bool(paused_fn()) if callable(paused_fn) else False:
        return True

    cooldown = float(getattr(jarvis, "tts_tail_cooldown_sec", 0.50) or 0.0)

    pocket = getattr(jarvis, "_pocket_tts", None)
    if pocket is not None:
        if getattr(pocket, "is_speaking", False):
            return True
        last_ts = float(getattr(pocket, "last_speaking_ts", 0.0) or 0.0)
        if last_ts > 0.0 and (now_mono - last_ts) < cooldown:
            return True

    sapi = getattr(jarvis, "offline_tts", None)
    if sapi is not None:
        is_busy = getattr(sapi, "is_busy", None)
        if callable(is_busy) and is_busy():
            return True
        last_ts = float(getattr(sapi, "last_speaking_ts", 0.0) or 0.0)
        if last_ts > 0.0 and (now_mono - last_ts) < cooldown:
            return True

    speaker = getattr(jarvis, "speaker", None)
    if speaker is not None:
        is_busy = getattr(speaker, "is_busy", None)
        if callable(is_busy) and is_busy():
            return True
        last_ts = float(getattr(speaker, "last_active_ts", 0.0) or 0.0)
        if last_ts > 0.0 and (now_mono - last_ts) < cooldown:
            return True

    return False


def process_audio_chunk(
    jarvis: Any,
    audio_np: np.ndarray,
    *,
    oww_model: Any = None,
    wake_word: str = "hey_jarvis",
    threshold: float = 0.5,
    last_wake_ts: float = 0.0,
    now: Optional[float] = None,
    was_suppressed: bool = False,
) -> Tuple[str, float, bool, float]:
    """Process one 16kHz int16 mic chunk with mute, TTS, and tail-cooldown suppression.

    Returns: (status, last_wake_ts, was_suppressed, wake_score)
    """
    cur_t = time.monotonic() if now is None else float(now)
    muted = bool(getattr(jarvis, "muted", False))
    suppressed = muted or _is_tts_or_tail_suppressed(jarvis, cur_t)

    if suppressed:
        _flush_mic_queue(jarvis)
        if not was_suppressed:
            _safe_reset_oww(oww_model)
        return "suppressed", last_wake_ts, True, 0.0

    if was_suppressed:
        _safe_reset_oww(oww_model)

    arr = np.asarray(audio_np, dtype=np.int16).reshape(-1)
    if getattr(jarvis, "live_active", False):
        raw_pcm = arr.tobytes()
        mq = jarvis.mic_queue
        try:
            mq.put_nowait(raw_pcm)
        except queue.Full:
            try:
                mq.get_nowait()
            except queue.Empty:
                pass
            try:
                mq.put_nowait(raw_pcm)
            except queue.Full:
                pass
        return "forwarded", last_wake_ts, False, 0.0

    if oww_model is None:
        return "idle", last_wake_ts, False, 0.0

    if last_wake_ts > 0.0 and (cur_t - last_wake_ts) < 2.5:
        return "cooldown", last_wake_ts, False, 0.0

    preds = oww_model.predict(arr) or {}
    best_score = 0.0
    for k, val in preds.items():
        if wake_word in k.lower() or len(preds) == 1:
            best_score = max(best_score, float(val))
    if best_score >= threshold:
        _safe_reset_oww(oww_model)
        return "wake_triggered", cur_t, False, best_score
    return "listening", last_wake_ts, False, best_score


def _init_wake_model(wake_word: str):
    """Loads the offline openwakeword ONNX model, downloading it on first run if needed."""
    import openwakeword
    from openwakeword.model import Model

    try:
        return Model(wakeword_models=[wake_word], inference_framework="onnx")
    except Exception:
        try:
            openwakeword.utils.download_models([wake_word])
            return Model(wakeword_models=[wake_word], inference_framework="onnx")
        except Exception:
            openwakeword.utils.download_models()
            return Model(inference_framework="onnx")


async def start_audio_gate(jarvis: JarvisCore):
    """Runs offline wake-word detection while ASLEEP (0 tokens) and feeds mic PCM chunks when AWAKE."""
    audio_cfg = jarvis.config.get("audio", {})
    sample_rate = int(audio_cfg.get("sample_rate", 16000))
    wake_word = str(audio_cfg.get("wake_word", "hey_jarvis"))
    threshold = float(audio_cfg.get("wake_threshold", 0.5))
    chunk_samples = 1280  # 80ms @ 16kHz (required by openWakeWord)

    jarvis.log_and_broadcast("AudioGate", f"Loading offline ONNX wake model ({wake_word})...")
    oww_model = None
    try:
        oww_model = await asyncio.to_thread(_init_wake_model, wake_word)
        jarvis.log_and_broadcast("AudioGate", "Offline wake-word detector armed (0 tokens).")
    except Exception as exc:
        jarvis.log_and_broadcast("AudioGate", f"Wake model load warning (HUD wake still works): {exc}")

    loop = asyncio.get_running_loop()
    stop_flag = threading.Event()

    def _mic_worker():
        stream: Optional[sd.InputStream] = None
        last_wake_ts = 0.0
        was_suppressed = False
        active_mic_name: Optional[str] = None

        def _open_input_stream(mic_name: str) -> sd.InputStream:
            dev_idx = resolve_input_microphone(mic_name)
            try:
                s = sd.InputStream(
                    samplerate=sample_rate,
                    channels=1,
                    dtype="int16",
                    blocksize=chunk_samples,
                    device=dev_idx,
                )
                s.start()
                return s
            except Exception:
                if dev_idx is not None:
                    jarvis.log_and_broadcast(
                        "AudioGate",
                        f"Microphone '{mic_name}' unavailable; falling back to system default.",
                    )
                    s = sd.InputStream(
                        samplerate=sample_rate,
                        channels=1,
                        dtype="int16",
                        blocksize=chunk_samples,
                        device=None,
                    )
                    s.start()
                    return s
                raise

        try:
            active_mic_name = str(getattr(jarvis, "settings", {}).get("microphone_device_name") or "").strip()
            stream = _open_input_stream(active_mic_name)
            jarvis.voice_listener_active = True
            while not stop_flag.is_set():
                desired_mic = str(getattr(jarvis, "settings", {}).get("microphone_device_name") or "").strip()
                if desired_mic != active_mic_name:
                    try:
                        if stream is not None:
                            stream.stop()
                            stream.close()
                    except Exception:
                        pass
                    active_mic_name = desired_mic
                    stream = _open_input_stream(active_mic_name)

                try:
                    frames, _ = stream.read(chunk_samples)
                    audio_np = np.asarray(frames, dtype=np.int16).reshape(-1).copy()
                except Exception:
                    time.sleep(0.05)
                    continue

                status, last_wake_ts, was_suppressed, best_score = process_audio_chunk(
                    jarvis,
                    audio_np,
                    oww_model=oww_model,
                    wake_word=wake_word,
                    threshold=threshold,
                    last_wake_ts=last_wake_ts,
                    was_suppressed=was_suppressed,
                )
                if status == "wake_triggered":
                    asyncio.run_coroutine_threadsafe(
                        jarvis.emit(
                            Priority.USER_WAKE,
                            "WAKE_WORD",
                            {"score": round(best_score, 3)},
                        ),
                        loop,
                    )
        except Exception as exc:
            jarvis.log_and_broadcast("AudioGate", f"Microphone stream error: {exc}")
        finally:
            jarvis.voice_listener_active = False
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass

    worker_thread = threading.Thread(target=_mic_worker, daemon=True)
    worker_thread.start()

    try:
        while True:
            await asyncio.sleep(1.0)
    finally:
        stop_flag.set()
