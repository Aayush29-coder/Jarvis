import asyncio
import threading
import time
from typing import Any, Dict, List, Optional

import cv2
from google.genai import types

from jarvis.tools.actions import _call_vision_resilient

_CAMERA_LOCK = threading.Lock()


def _encode_frame_jpeg(frame, max_width: int = 800, quality: int = 80) -> bytes:
    h, w = frame.shape[:2]
    if w > max_width:
        scale = max_width / float(w)
        frame = cv2.resize(frame, (int(w * scale), int(h * scale)))
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise RuntimeError("Failed to encode webcam frame to JPEG.")
    return buf.tobytes()


def _open_webcam(explicit_source=None) -> Optional[cv2.VideoCapture]:
    try:
        from jarvis.vision.gestures import resolve_gesture_camera
        cam_info = resolve_gesture_camera(explicit_source=explicit_source)
    except Exception:
        cam_info = None

    if cam_info is not None:
        idx = int(cam_info.get("index", 0))
        backend = cam_info.get("backend")
        cap = cv2.VideoCapture(idx, int(backend)) if backend is not None else cv2.VideoCapture(idx)
        if cap.isOpened():
            return cap
        try:
            cap.release()
        except Exception:
            pass
        cap = cv2.VideoCapture(idx)
        if cap.isOpened():
            return cap
        try:
            cap.release()
        except Exception:
            pass
        return None

    fallback_idx = int(explicit_source) if isinstance(explicit_source, int) else 0
    cap = cv2.VideoCapture(fallback_idx, cv2.CAP_DSHOW)
    if not cap.isOpened():
        cap = cv2.VideoCapture(fallback_idx)
    return cap if cap.isOpened() else None


def _capture_single_webcam_jpeg(camera_index: Optional[int] = None) -> bytes:
    """Opens the Windows webcam, stabilizes exposure, captures 1 frame, and releases immediately."""
    with _CAMERA_LOCK:
        cap = _open_webcam(explicit_source=camera_index)
        if cap is None or not cap.isOpened():
            raise RuntimeError("Could not access laptop webcam. Check Windows Camera privacy settings.")
        try:
            frame = None
            for _ in range(5):
                ret, frm = cap.read()
                if ret and frm is not None:
                    frame = frm
                time.sleep(0.04)
            if frame is None:
                raise RuntimeError("Webcam opened but returned an empty frame.")
            return _encode_frame_jpeg(frame, max_width=960, quality=85)
        finally:
            cap.release()


async def camera_stream_loop(jarvis):
    """Streams 1 FPS webcam video into the active Gemini Live session whenever live camera mode is enabled."""
    cap: Optional[cv2.VideoCapture] = None
    cam_cfg = jarvis.config.get("camera", {})
    cam_idx = cam_cfg.get("device_index")

    try:
        while True:
            should_stream = bool(jarvis.live_active and getattr(jarvis, "camera_live_enabled", False))

            if not should_stream:
                if cap is not None:
                    with _CAMERA_LOCK:
                        try:
                            cap.release()
                        except Exception:
                            pass
                        cap = None
                    jarvis.latest_camera_jpeg = None
                    jarvis.log_and_broadcast("Camera", "Live camera stream stopped (webcam released).")
                await asyncio.sleep(0.3)
                continue

            if cap is None:
                def _open_cam():
                    with _CAMERA_LOCK:
                        return _open_webcam(explicit_source=cam_idx)

                cap = await asyncio.to_thread(_open_cam)
                if not cap or not cap.isOpened():
                    jarvis.camera_live_enabled = False
                    cap = None
                    jarvis.log_and_broadcast("Camera", "Failed to open webcam for live stream.")
                    await asyncio.sleep(1.0)
                    continue
                jarvis.log_and_broadcast("Camera", "Live camera feed ONLINE (1 FPS).")

            def _read_jpeg() -> Optional[bytes]:
                with _CAMERA_LOCK:
                    if cap is None:
                        return None
                    ret, frm = cap.read()
                    if not ret or frm is None:
                        return None
                    return _encode_frame_jpeg(frm, max_width=768, quality=75)

            jpeg_bytes = await asyncio.to_thread(_read_jpeg)
            if jpeg_bytes:
                jarvis.latest_camera_jpeg = jpeg_bytes
                jarvis.latest_camera_ts = time.time()
                session = getattr(jarvis, "active_live_session", None)
                if session is not None:
                    try:
                        if hasattr(session, "send_realtime_input"):
                            await session.send_realtime_input(
                                video=types.Blob(data=jpeg_bytes, mime_type="image/jpeg")
                            )
                        else:
                            await session.send(
                                input={"data": jpeg_bytes, "mime_type": "image/jpeg"},
                                end_of_turn=False,
                            )
                    except Exception:
                        pass

            await asyncio.sleep(1.0)
    finally:
        if cap is not None:
            with _CAMERA_LOCK:
                try:
                    cap.release()
                except Exception:
                    pass


def register_tools(jarvis) -> List:
    """Registers live camera vision tools with JarvisCore."""
    cam_idx = jarvis.config.get("camera", {}).get("device_index")

    def look_at_camera(
        question: str = "Describe clearly what you see in front of the camera right now.",
    ) -> Dict[str, Any]:
        """Captures a live frame from the laptop webcam and answers questions about objects, notebooks, or gestures."""
        try:
            if (
                getattr(jarvis, "camera_live_enabled", False)
                and getattr(jarvis, "latest_camera_jpeg", None)
                and (time.time() - getattr(jarvis, "latest_camera_ts", 0.0)) < 3.0
            ):
                jpeg_bytes = jarvis.latest_camera_jpeg
            else:
                jpeg_bytes = _capture_single_webcam_jpeg(cam_idx)

            answer = _call_vision_resilient(
                jarvis,
                [
                    types.Part.from_bytes(data=jpeg_bytes, mime_type="image/jpeg"),
                    f"{question} Be direct, accurate, and concise.",
                ],
                json_mode=False,
                temperature=0.1,
                timeout_sec=8.0,
            )
            return {"status": "ok", "observation": answer.strip()}
        except Exception as exc:
            return {"error": f"Camera vision error: {exc}"}

    def toggle_live_camera(enable: bool) -> Dict[str, Any]:
        """Turns continuous live webcam vision streaming ON or OFF during the active conversation."""
        jarvis.camera_live_enabled = bool(enable)
        return {
            "status": "live_camera_on" if enable else "live_camera_off",
            "message": "Live camera feed activated." if enable else "Live camera feed turned off.",
        }

    return [look_at_camera, toggle_live_camera]
