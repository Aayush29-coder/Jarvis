import asyncio
import queue
import threading
import time
from typing import Optional

import numpy as np
import pyaudio

from main import JarvisCore, Priority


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
        pa = pyaudio.PyAudio()
        stream: Optional[pyaudio.Stream] = None
        last_wake_ts = 0.0
        try:
            stream = pa.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=sample_rate,
                input=True,
                frames_per_buffer=chunk_samples,
            )
            while not stop_flag.is_set():
                try:
                    raw_pcm = stream.read(chunk_samples, exception_on_overflow=False)
                except Exception:
                    time.sleep(0.05)
                    continue

                if getattr(jarvis, "muted", False):
                    continue

                if jarvis.live_active:
                    try:
                        jarvis.mic_queue.put_nowait(raw_pcm)
                    except queue.Full:
                        try:
                            jarvis.mic_queue.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            jarvis.mic_queue.put_nowait(raw_pcm)
                        except queue.Full:
                            pass
                elif oww_model is not None:
                    now = time.time()
                    if (now - last_wake_ts) < 2.5:
                        continue
                    audio_np = np.frombuffer(raw_pcm, dtype=np.int16)
                    preds = oww_model.predict(audio_np)
                    best_score = 0.0
                    for k, val in preds.items():
                        if wake_word in k.lower() or len(preds) == 1:
                            best_score = max(best_score, float(val))
                    if best_score >= threshold:
                        last_wake_ts = now
                        try:
                            oww_model.reset()
                        except Exception:
                            pass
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
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            try:
                pa.terminate()
            except Exception:
                pass

    worker_thread = threading.Thread(target=_mic_worker, daemon=True)
    worker_thread.start()

    try:
        while True:
            await asyncio.sleep(1.0)
    finally:
        stop_flag.set()
