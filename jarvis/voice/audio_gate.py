import asyncio
import queue
import threading
import time
from typing import Any, Optional, Tuple

import numpy as np
import sounddevice as sd

from main import JarvisCore, Priority
from jarvis.audio.device_watcher import is_audio_disconnect_error, reinitialize_sounddevice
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
        stream_lock = threading.Lock()
        hotswap_paused = threading.Event()
        last_wake_ts = 0.0
        was_suppressed = False
        last_settings_mic: Optional[str] = None
        watcher = getattr(jarvis, "audio_device_watcher", None)
        audio_lock = getattr(jarvis, "audio_lock", None) or threading.RLock()

        def _close_stream_locked() -> None:
            nonlocal stream
            s = stream
            stream = None
            if s is not None:
                try:
                    s.stop()
                except Exception:
                    pass
                try:
                    s.close()
                except Exception:
                    pass

        def _open_input_stream(mic_name: str, *, force_default: bool = False) -> sd.InputStream:
            dev_idx = None if force_default else resolve_input_microphone(mic_name)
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

        def _hotswap_stop() -> None:
            hotswap_paused.set()
            with stream_lock:
                _close_stream_locked()
            _flush_mic_queue(jarvis)

        def _hotswap_reopen() -> None:
            nonlocal stream
            if stop_flag.is_set():
                return
            try:
                with stream_lock:
                    _close_stream_locked()
                    # Reopen using system default (device=None) after OS default change
                    stream = _open_input_stream("", force_default=True)
                jarvis.voice_listener_active = True
            except Exception as exc:
                jarvis.voice_listener_active = False
                jarvis.log_and_broadcast("AudioGate", f"Audio hot-swap mic reopen failed: {exc}")
            finally:
                hotswap_paused.clear()

        if watcher is not None and hasattr(watcher, "register_stream_handler"):
            watcher.register_stream_handler(
                "audio_gate",
                stop_fn=_hotswap_stop,
                reopen_fn=_hotswap_reopen,
            )

        try:
            last_settings_mic = str(getattr(jarvis, "settings", {}).get("microphone_device_name") or "").strip()
            with audio_lock:
                with stream_lock:
                    stream = _open_input_stream(last_settings_mic)
            jarvis.voice_listener_active = True
            while not stop_flag.is_set():
                if hotswap_paused.is_set():
                    time.sleep(0.05)
                    continue

                desired_mic = str(getattr(jarvis, "settings", {}).get("microphone_device_name") or "").strip()
                if desired_mic != last_settings_mic:
                    last_settings_mic = desired_mic
                    with audio_lock:
                        with stream_lock:
                            _close_stream_locked()
                            try:
                                stream = _open_input_stream(desired_mic)
                                jarvis.voice_listener_active = True
                            except Exception as exc:
                                jarvis.voice_listener_active = False
                                jarvis.log_and_broadcast("AudioGate", f"Microphone switch error: {exc}")
                                time.sleep(0.2)
                                continue

                with stream_lock:
                    cur_stream = stream
                if cur_stream is None:
                    time.sleep(0.05)
                    continue

                try:
                    frames, _ = cur_stream.read(chunk_samples)
                    audio_np = np.asarray(frames, dtype=np.int16).reshape(-1).copy()
                except Exception as exc:
                    if hotswap_paused.is_set() or stop_flag.is_set():
                        time.sleep(0.03)
                        continue
                    if is_audio_disconnect_error(exc):
                        jarvis.log_and_broadcast("AudioGate", f"Mic stream disconnected ({exc}); recovering...")
                        with stream_lock:
                            _close_stream_locked()
                        if watcher is not None and hasattr(watcher, "notify_disconnect"):
                            watcher.notify_disconnect(exc, source="audio_gate")
                            time.sleep(0.15)
                            continue
                        with audio_lock:
                            reinitialize_sounddevice(sd, audio_lock=audio_lock)
                            try:
                                with stream_lock:
                                    stream = _open_input_stream("", force_default=True)
                                jarvis.voice_listener_active = True
                            except Exception as reopen_exc:
                                jarvis.voice_listener_active = False
                                jarvis.log_and_broadcast("AudioGate", f"Mic recovery failed: {reopen_exc}")
                        time.sleep(0.2)
                        continue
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
            if watcher is not None and hasattr(watcher, "unregister_stream_handler"):
                watcher.unregister_stream_handler("audio_gate")
            jarvis.voice_listener_active = False
            with stream_lock:
                _close_stream_locked()

    worker_thread = threading.Thread(target=_mic_worker, daemon=True)
    worker_thread.start()

    try:
        while True:
            await asyncio.sleep(1.0)
    finally:
        stop_flag.set()
