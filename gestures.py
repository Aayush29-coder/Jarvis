import math
from pathlib import Path
import threading
import time
from typing import Any, Dict, List, Optional, Tuple, Union
import urllib.request

import cv2
import numpy as np
import pyautogui

from actions import (
    MOUSEEVENTF_WHEEL,
    _get_active_app_info,
    _get_screen_size,
    _hw_mouse_button,
    _hw_mouse_move,
    _hw_send_mouse,
)

BASE_DIR = Path(__file__).resolve().parent
MODEL_DIR = BASE_DIR / "models"
MODEL_PATH = MODEL_DIR / "hand_landmarker.task"
MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/hand_landmarker/"
    "hand_landmarker/float16/1/hand_landmarker.task"
)

CAD_WINDOW_KEYWORDS = (
    "onshape",
    "blender",
    "fusion",
    "solidworks",
    "freecad",
    "autocad",
    "sketchup",
    "sketchfab",
    "grabcad",
    "3d viewer",
    "3d",
    "cad",
    "tinkercad",
    "shapr3d",
    "meshlab",
    "three.js",
    "unity",
    "unreal",
    "rhino",
    "maya",
    "catia",
    "inventor",
)

# CAD viewport mouse bindings per app profile
CAD_PROFILES: Dict[str, Dict[str, Tuple[str, Optional[str]]]] = {
    "onshape": {
        "orbit": ("right", None),
        "pan": ("middle", None),
    },
    "blender": {
        "orbit": ("middle", None),
        "pan": ("middle", "shift"),
    },
    "fusion": {
        "orbit": ("middle", "shift"),
        "pan": ("middle", None),
    },
    "viewer": {
        "orbit": ("left", None),
        "pan": ("right", None),
    },
}

HAND_EDGES = (
    (0, 1), (1, 2), (2, 3), (3, 4),
    (0, 5), (5, 6), (6, 7), (7, 8),
    (5, 9), (9, 10), (10, 11), (11, 12),
    (9, 13), (13, 14), (14, 15), (15, 16),
    (13, 17), (17, 18), (18, 19), (19, 20), (0, 17),
)


class OneEuroFilter:
    """Adaptive low-pass filter: steady when still, low-lag when moving fast."""

    def __init__(self, min_cutoff: float = 1.1, beta: float = 0.015, d_cutoff: float = 1.0):
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        self.x_prev: Optional[float] = None
        self.dx_prev: float = 0.0
        self.t_prev: Optional[float] = None

    def reset(self):
        self.x_prev = None
        self.dx_prev = 0.0
        self.t_prev = None

    @staticmethod
    def _alpha(cutoff: float, dt: float) -> float:
        tau = 1.0 / (2.0 * math.pi * max(1e-5, cutoff))
        return 1.0 / (1.0 + tau / max(1e-5, dt))

    def filter(self, x: float, t: float) -> float:
        if self.t_prev is None or self.x_prev is None:
            self.t_prev = t
            self.x_prev = x
            self.dx_prev = 0.0
            return x

        dt = max(1e-4, t - self.t_prev)
        dx = (x - self.x_prev) / dt
        a_d = self._alpha(self.d_cutoff, dt)
        dx_hat = a_d * dx + (1.0 - a_d) * self.dx_prev

        cutoff = self.min_cutoff + self.beta * abs(dx_hat)
        a = self._alpha(cutoff, dt)
        x_hat = a * x + (1.0 - a) * self.x_prev

        self.x_prev = x_hat
        self.dx_prev = dx_hat
        self.t_prev = t
        return x_hat


def _ensure_landmarker_model() -> Path:
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    if not MODEL_PATH.exists() or MODEL_PATH.stat().st_size < 1_000_000:
        urllib.request.urlretrieve(MODEL_URL, str(MODEL_PATH))
    return MODEL_PATH


def _dist2d(a, b) -> float:
    return math.hypot(a.x - b.x, a.y - b.y)


def _is_finger_extended(lm: list, mcp_i: int, pip_i: int, tip_i: int) -> bool:
    """Checks finger extension using both wrist-to-PIP and wrist-to-MCP ratios."""
    wrist = lm[0]
    d_tip = _dist2d(wrist, lm[tip_i])
    d_pip = _dist2d(wrist, lm[pip_i])
    d_mcp = _dist2d(wrist, lm[mcp_i])
    return (d_tip > d_pip * 1.20) and (d_tip > d_mcp * 1.32)


def _analyze_hand(lm: list) -> Dict[str, Any]:
    """Extracts robust, scale-invariant finger states and palm anchor from 21 landmarks."""
    wrist = lm[0]
    palm_size = max(0.04, _dist2d(wrist, lm[9]))

    idx_ext = _is_finger_extended(lm, 5, 6, 8)
    mid_ext = _is_finger_extended(lm, 9, 10, 12)
    rng_ext = _is_finger_extended(lm, 13, 14, 16)
    pnk_ext = _is_finger_extended(lm, 17, 18, 20)

    # Secondary curl check using fingertip distance from palm center (handles angled hands)
    idx_curled = (not idx_ext) or (_dist2d(lm[8], lm[9]) / palm_size < 0.72)
    mid_curled = (not mid_ext) or (_dist2d(lm[12], lm[9]) / palm_size < 0.72)
    rng_curled = (not rng_ext) or (_dist2d(lm[16], lm[9]) / palm_size < 0.75)
    pnk_curled = (not pnk_ext) or (_dist2d(lm[20], lm[9]) / palm_size < 0.80)

    pinch_idx_ratio = _dist2d(lm[4], lm[8]) / palm_size
    pinch_mid_ratio = _dist2d(lm[4], lm[12]) / palm_size

    is_fist = idx_curled and mid_curled and rng_curled and pnk_curled
    is_open_palm = idx_ext and mid_ext and rng_ext and pnk_ext and (pinch_idx_ratio > 0.45)
    is_peace = idx_ext and mid_ext and rng_curled and pnk_curled

    return {
        "palm_size": palm_size,
        "palm_xy": (lm[9].x, lm[9].y),
        "index_xy": (lm[8].x, lm[8].y),
        "pinch_idx_ratio": pinch_idx_ratio,
        "pinch_mid_ratio": pinch_mid_ratio,
        "is_fist": is_fist,
        "is_open_palm": is_open_palm,
        "is_peace": is_peace,
        "idx_ext": idx_ext,
        "mid_ext": mid_ext,
        "rng_ext": rng_ext,
        "pnk_ext": pnk_ext,
    }


def _parse_camera_source(src: Union[int, str]) -> Union[int, str]:
    if isinstance(src, int):
        return src
    s = str(src).strip()
    if s.isdigit():
        return int(s)
    return s


def _open_gesture_camera(source: Union[int, str], width: int = 640, height: int = 480, fps: int = 60) -> cv2.VideoCapture:
    parsed = _parse_camera_source(source)
    cap = cv2.VideoCapture(parsed)
    if not cap.isOpened() and isinstance(parsed, int):
        cap = cv2.VideoCapture(parsed, cv2.CAP_DSHOW)

    if cap.isOpened():
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        cap.set(cv2.CAP_PROP_FPS, fps)
    return cap


class HandGestureController:
    """Real-time local MediaPipe Tasks 60 FPS hand-gesture controller for Windows + 3D CAD."""

    def __init__(self, jarvis):
        self.jarvis = jarvis
        cfg = jarvis.config.get("gestures", {})

        self.camera_source: Union[int, str] = cfg.get("camera_source", 1)
        self.mode: str = str(cfg.get("mode", "auto")).lower()  # 'auto' | 'desktop' | 'cad'
        self.cad_profile: str = str(cfg.get("cad_profile", "onshape")).lower()
        self.show_preview: bool = bool(cfg.get("show_preview", True))
        self.orbit_sensitivity: float = float(cfg.get("orbit_sensitivity", 1.8))
        self.pan_sensitivity: float = float(cfg.get("pan_sensitivity", 1.5))
        self.zoom_sensitivity: float = float(cfg.get("zoom_sensitivity", 2400.0))
        self.scroll_sensitivity: float = float(cfg.get("scroll_sensitivity", 2600.0))
        self.mirror_feed: bool = bool(cfg.get("mirror_feed", True))

        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()

        self._fx = OneEuroFilter(min_cutoff=1.2, beta=0.02)
        self._fy = OneEuroFilter(min_cutoff=1.2, beta=0.02)

        self._held_button: Optional[str] = None
        self._held_modifier: Optional[str] = None
        self._idx_pinched = False
        self._mid_pinched = False
        self._anchor_hand_xy: Optional[Tuple[float, float]] = None
        self._anchor_cursor_px: Optional[Tuple[int, int]] = None
        self._prev_scroll_y: Optional[float] = None
        self._prev_two_hand_dist: Optional[float] = None
        self._wheel_accum: float = 0.0
        self._last_right_click_ts: float = 0.0
        self._last_mode_check_ts: float = 0.0
        self._effective_mode: str = "desktop"
        self.current_action_label: str = "IDLE"

    @property
    def active(self) -> bool:
        return self._running

    def _release_all_inputs(self):
        if self._held_button:
            try:
                _hw_mouse_button(self._held_button, False)
            except Exception:
                pass
            self._held_button = None
        if self._held_modifier:
            try:
                pyautogui.keyUp(self._held_modifier)
            except Exception:
                pass
            self._held_modifier = None
        self._anchor_hand_xy = None
        self._anchor_cursor_px = None
        self._prev_scroll_y = None
        self._prev_two_hand_dist = None
        self._wheel_accum = 0.0

    def _emit_wheel_smooth(self, raw_delta: float, ctrl_zoom: bool = False):
        """Accumulates small frame deltas and fires clean Windows WHEEL_DELTA steps."""
        self._wheel_accum += raw_delta
        step = 60.0  # Half-notch steps register smoothly across browsers and 3D CAD
        if abs(self._wheel_accum) >= step:
            ticks = int(self._wheel_accum)
            self._wheel_accum -= ticks
            if ctrl_zoom:
                pyautogui.keyDown("ctrl")
                _hw_send_mouse(MOUSEEVENTF_WHEEL, mouse_data=ticks)
                pyautogui.keyUp("ctrl")
            else:
                _hw_send_mouse(MOUSEEVENTF_WHEEL, mouse_data=ticks)

    def _engage_drag(self, button: str, modifier: Optional[str], hand_xy: Tuple[float, float]):
        if self._held_button != button or self._held_modifier != modifier:
            self._release_all_inputs()
            if modifier:
                pyautogui.keyDown(modifier)
                self._held_modifier = modifier
            cx, cy = pyautogui.position()
            self._anchor_cursor_px = (int(cx), int(cy))
            self._anchor_hand_xy = hand_xy
            _hw_mouse_button(button, True)
            self._held_button = button

    def _detect_effective_mode(self, now: float) -> str:
        if self.mode in ("desktop", "cad"):
            return self.mode
        if (now - self._last_mode_check_ts) > 0.6:
            self._last_mode_check_ts = now
            info = _get_active_app_info()
            title_low = info.get("title_low", "")
            # Ignore our own preview / HUD windows so they never overwrite CAD detection
            if "jarvis //" in title_low:
                return self._effective_mode

            haystack = f"{title_low} {info.get('exe', '')}"
            if any(k in haystack for k in CAD_WINDOW_KEYWORDS):
                self._effective_mode = "cad"
                if "blender" in haystack:
                    self.cad_profile = "blender"
                elif "fusion" in haystack:
                    self.cad_profile = "fusion"
                elif "onshape" in haystack:
                    self.cad_profile = "onshape"
                elif "3d viewer" in haystack or "sketchfab" in haystack:
                    self.cad_profile = "viewer"
            else:
                self._effective_mode = "desktop"
        return self._effective_mode

    def start(
        self,
        mode: Optional[str] = None,
        show_preview: Optional[bool] = None,
        camera_source: Optional[Union[int, str]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if mode:
                self.mode = mode.lower().strip()
            if show_preview is not None:
                self.show_preview = bool(show_preview)
            if camera_source is not None and str(camera_source).strip() != "":
                self.camera_source = _parse_camera_source(camera_source)

            if self._running:
                return {
                    "status": "already_running",
                    "mode": self.mode,
                    "cad_profile": self.cad_profile,
                    "camera_source": self.camera_source,
                }

            try:
                import mediapipe  # noqa: F401
            except ImportError:
                return {"error": "mediapipe is not installed. Run: pip install mediapipe"}

            self._stop_event.clear()
            self._running = True
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()

        self.jarvis.log_and_broadcast(
            "Gestures",
            f"Hand control ONLINE (camera={self.camera_source}, mode={self.mode}, cad={self.cad_profile}).",
        )
        return {
            "status": "started",
            "mode": self.mode,
            "cad_profile": self.cad_profile,
            "camera_source": self.camera_source,
        }

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            if not self._running:
                return {"status": "already_stopped"}
            self._stop_event.set()
            self._running = False

        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._release_all_inputs()
        self.jarvis.log_and_broadcast("Gestures", "Hand control STOPPED (camera released).")
        return {"status": "stopped"}

    def _map_to_screen(self, nx: float, ny: float, sw: int, sh: int, now: float) -> Tuple[int, int]:
        mx1, mx2 = 0.14, 0.86
        my1, my2 = 0.14, 0.82
        u = max(0.0, min(1.0, (nx - mx1) / (mx2 - mx1)))
        v = max(0.0, min(1.0, (ny - my1) / (my2 - my1)))
        sx = self._fx.filter(u * sw, now)
        sy = self._fy.filter(v * sh, now)
        return int(max(1, min(sw - 2, sx))), int(max(1, min(sh - 2, sy)))

    def _draw_overlay(
        self,
        frame,
        hands_landmarks: list,
        mode_label: str,
        action_label: str,
        finger_flags: str,
        fps: float,
    ):
        h, w = frame.shape[:2]
        cv2.rectangle(frame, (int(w * 0.14), int(h * 0.14)), (int(w * 0.86), int(h * 0.82)), (56, 189, 248), 1)
        for lm in hands_landmarks:
            pts = [(int(p.x * w), int(p.y * h)) for p in lm]
            for a, b in HAND_EDGES:
                cv2.line(frame, pts[a], pts[b], (56, 189, 248), 2)
            for idx, pt in enumerate(pts):
                col = (34, 197, 94) if idx in (4, 8, 12) else (226, 232, 240)
                cv2.circle(frame, pt, 4 if idx in (4, 8, 12) else 2, col, -1)

        cv2.rectangle(frame, (0, 0), (w, 48), (7, 11, 18), -1)
        top_txt = f"{mode_label.upper()} ({self.cad_profile}) | {action_label} | {int(fps)} FPS"
        bot_txt = f"Fingers:[{finger_flags}] | Keys: M=Mode P=CAD-App Q=Quit"
        cv2.putText(frame, top_txt, (8, 19), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (56, 189, 248), 1, cv2.LINE_AA)
        cv2.putText(frame, bot_txt, (8, 39), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (148, 163, 184), 1, cv2.LINE_AA)

    def _run_loop(self):
        import mediapipe as mp
        from mediapipe.tasks import python as mp_python
        from mediapipe.tasks.python import vision as mp_vision

        cap = None
        landmarker = None
        window_name = "JARVIS // Hand Control"
        preview_created = False

        try:
            model_path = _ensure_landmarker_model()
            options = mp_vision.HandLandmarkerOptions(
                base_options=mp_python.BaseOptions(model_asset_path=str(model_path)),
                running_mode=mp_vision.RunningMode.VIDEO,
                num_hands=2,
                min_hand_detection_confidence=0.55,
                min_hand_presence_confidence=0.55,
                min_tracking_confidence=0.50,
            )
            landmarker = mp_vision.HandLandmarker.create_from_options(options)

            cap = _open_gesture_camera(self.camera_source)
            if not cap.isOpened():
                self.jarvis.log_and_broadcast(
                    "Gestures",
                    f"Camera '{self.camera_source}' unavailable; falling back to camera 0.",
                )
                cap = _open_gesture_camera(0)
            if not cap.isOpened():
                self.jarvis.log_and_broadcast("Gestures", "No webcam available for hand gestures.")
                return

            sw, sh = _get_screen_size()
            last_ts_ms = 0
            fps_ema = 30.0
            prev_frame_t = time.perf_counter()

            while not self._stop_event.is_set():
                ok, frame = cap.read()
                if not ok or frame is None:
                    time.sleep(0.01)
                    continue

                if self.mirror_feed:
                    frame = cv2.flip(frame, 1)

                now = time.perf_counter()
                dt = max(1e-4, now - prev_frame_t)
                prev_frame_t = now
                fps_ema = 0.85 * fps_ema + 0.15 * (1.0 / dt)

                ts_ms = int(now * 1000)
                if ts_ms <= last_ts_ms:
                    ts_ms = last_ts_ms + 1
                last_ts_ms = ts_ms

                rgb = np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
                res = landmarker.detect_for_video(mp_img, ts_ms)

                hands = res.hand_landmarks or []
                eff_mode = self._detect_effective_mode(now)
                action_label = "IDLE"
                finger_flags = "- - - -"

                if not hands:
                    self._release_all_inputs()
                    self._idx_pinched = False
                    self._mid_pinched = False
                    self._fx.reset()
                    self._fy.reset()
                else:
                    analyses = [_analyze_hand(h) for h in hands]
                    h0 = analyses[0]
                    finger_flags = (
                        f"{'I' if h0['idx_ext'] else '-'} "
                        f"{'M' if h0['mid_ext'] else '-'} "
                        f"{'R' if h0['rng_ext'] else '-'} "
                        f"{'P' if h0['pnk_ext'] else '-'}"
                    )

                    # ----------------------------------------------------------
                    # TWO-HAND ZOOM (both hands pinching OR both fists)
                    # ----------------------------------------------------------
                    two_hand_active = (
                        len(analyses) == 2
                        and (
                            (analyses[0]["pinch_idx_ratio"] < 0.52 and analyses[1]["pinch_idx_ratio"] < 0.52)
                            or (analyses[0]["is_fist"] and analyses[1]["is_fist"])
                        )
                    )

                    if two_hand_active:
                        if self._held_button or self._held_modifier:
                            self._release_all_inputs()
                        p0, p1 = analyses[0]["palm_xy"], analyses[1]["palm_xy"]
                        cur_dist = math.hypot(p0[0] - p1[0], p0[1] - p1[1])
                        if self._prev_two_hand_dist is not None:
                            delta_d = cur_dist - self._prev_two_hand_dist
                            if abs(delta_d) > 0.002:
                                self._emit_wheel_smooth(
                                    delta_d * self.zoom_sensitivity,
                                    ctrl_zoom=(eff_mode == "desktop"),
                                )
                                action_label = "2-HAND ZOOM IN" if delta_d > 0 else "2-HAND ZOOM OUT"
                            else:
                                action_label = "2-HAND ZOOM READY"
                        else:
                            action_label = "2-HAND ZOOM LOCKED"
                        self._prev_two_hand_dist = cur_dist
                    else:
                        self._prev_two_hand_dist = None

                        # Hysteresis on thumb-index & thumb-middle pinches
                        if not self._idx_pinched and h0["pinch_idx_ratio"] < 0.36:
                            self._idx_pinched = True
                        elif self._idx_pinched and h0["pinch_idx_ratio"] > 0.50:
                            self._idx_pinched = False

                        if not self._mid_pinched and h0["pinch_mid_ratio"] < 0.37:
                            self._mid_pinched = True
                        elif self._mid_pinched and h0["pinch_mid_ratio"] > 0.52:
                            self._mid_pinched = False

                        # 1. OPEN PALM = CLUTCH (freeze cursor & release all held buttons)
                        if h0["is_open_palm"]:
                            self._release_all_inputs()
                            action_label = "CLUTCH (PAUSED)"

                        # 2. CLOSED FIST = 3D ORBIT (in CAD) OR GRAB-SCROLL (in Desktop)
                        elif h0["is_fist"]:
                            if eff_mode == "cad":
                                prof = CAD_PROFILES.get(self.cad_profile, CAD_PROFILES["onshape"])
                                btn, mod = prof["orbit"]
                                self._engage_drag(btn, mod, h0["palm_xy"])
                                if self._anchor_hand_xy and self._anchor_cursor_px:
                                    dx = (h0["palm_xy"][0] - self._anchor_hand_xy[0]) * sw * self.orbit_sensitivity
                                    dy = (h0["palm_xy"][1] - self._anchor_hand_xy[1]) * sh * self.orbit_sensitivity
                                    tx = int(max(5, min(sw - 6, self._anchor_cursor_px[0] + dx)))
                                    ty = int(max(5, min(sh - 6, self._anchor_cursor_px[1] + dy)))
                                    _hw_mouse_move(tx, ty)
                                action_label = "3D ORBIT"
                            else:
                                # In desktop mode, moving a closed fist up/down smoothly scrolls
                                if self._held_button or self._held_modifier:
                                    self._release_all_inputs()
                                cur_y = h0["palm_xy"][1]
                                if self._prev_scroll_y is not None:
                                    dy = self._prev_scroll_y - cur_y
                                    if abs(dy) > 0.002:
                                        self._emit_wheel_smooth(dy * self.scroll_sensitivity, ctrl_zoom=False)
                                self._prev_scroll_y = cur_y
                                action_label = "FIST SCROLL (M=CAD)"

                        # 3. PEACE SIGN = SMOOTH SCROLL (Desktop) OR 1-HAND ZOOM (CAD)
                        elif h0["is_peace"] and not self._idx_pinched and not self._mid_pinched:
                            if self._held_button or self._held_modifier:
                                self._release_all_inputs()
                            cur_y = h0["palm_xy"][1]
                            if self._prev_scroll_y is not None:
                                dy = self._prev_scroll_y - cur_y
                                if abs(dy) > 0.002:
                                    self._emit_wheel_smooth(dy * self.scroll_sensitivity, ctrl_zoom=False)
                                    action_label = "1-HAND ZOOM" if eff_mode == "cad" else "PEACE SCROLL"
                                else:
                                    action_label = "PEACE READY"
                            else:
                                action_label = "PEACE LOCKED"
                            self._prev_scroll_y = cur_y

                        # 4. MIDDLE PINCH = 3D PAN (CAD) OR RIGHT CLICK (Desktop)
                        elif self._mid_pinched and not self._idx_pinched:
                            self._prev_scroll_y = None
                            if eff_mode == "cad":
                                prof = CAD_PROFILES.get(self.cad_profile, CAD_PROFILES["onshape"])
                                btn, mod = prof["pan"]
                                self._engage_drag(btn, mod, h0["palm_xy"])
                                if self._anchor_hand_xy and self._anchor_cursor_px:
                                    dx = (h0["palm_xy"][0] - self._anchor_hand_xy[0]) * sw * self.pan_sensitivity
                                    dy = (h0["palm_xy"][1] - self._anchor_hand_xy[1]) * sh * self.pan_sensitivity
                                    tx = int(max(5, min(sw - 6, self._anchor_cursor_px[0] + dx)))
                                    ty = int(max(5, min(sh - 6, self._anchor_cursor_px[1] + dy)))
                                    _hw_mouse_move(tx, ty)
                                action_label = "3D PAN"
                            else:
                                self._release_all_inputs()
                                if (now - self._last_right_click_ts) > 0.45:
                                    self._last_right_click_ts = now
                                    _hw_mouse_button("right", True)
                                    _hw_mouse_button("right", False)
                                action_label = "RIGHT CLICK"

                        # 5. POINTER + LEFT PINCH CLICK/DRAG
                        else:
                            self._prev_scroll_y = None
                            self._wheel_accum = 0.0
                            px, py = self._map_to_screen(h0["index_xy"][0], h0["index_xy"][1], sw, sh, now)
                            _hw_mouse_move(px, py)
                            if self._idx_pinched:
                                if self._held_button != "left":
                                    self._release_all_inputs()
                                    _hw_mouse_button("left", True)
                                    self._held_button = "left"
                                action_label = "LEFT DRAG / CLICK"
                            else:
                                if self._held_button is not None:
                                    self._release_all_inputs()
                                action_label = "POINTER"

                self.current_action_label = action_label

                if self.show_preview:
                    small = cv2.resize(frame, (440, 275))
                    self._draw_overlay(small, hands, eff_mode, action_label, finger_flags, fps_ema)
                    cv2.imshow(window_name, small)
                    if not preview_created:
                        preview_created = True
                        try:
                            cv2.setWindowProperty(window_name, cv2.WND_PROP_TOPMOST, 1)
                        except Exception:
                            pass
                    key = cv2.waitKey(1) & 0xFF
                    if key == 27 or key == ord("q"):
                        self._stop_event.set()
                        break
                    elif key in (ord("m"), ord("M")):
                        order = ("auto", "cad", "desktop")
                        self.mode = order[(order.index(self.mode) + 1) % len(order)]
                        self._release_all_inputs()
                    elif key in (ord("p"), ord("P")):
                        profs = list(CAD_PROFILES.keys())
                        cur_i = profs.index(self.cad_profile) if self.cad_profile in profs else 0
                        self.cad_profile = profs[(cur_i + 1) % len(profs)]
                        self._release_all_inputs()
                elif preview_created:
                    cv2.destroyWindow(window_name)
                    preview_created = False

        except Exception as exc:
            self.jarvis.log_and_broadcast("Gestures", f"Gesture loop error: {exc}")
        finally:
            self._running = False
            self._release_all_inputs()
            if landmarker is not None:
                try:
                    landmarker.close()
                except Exception:
                    pass
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            if preview_created:
                try:
                    cv2.destroyWindow(window_name)
                except Exception:
                    pass


def register_tools(jarvis) -> List:
    controller = HandGestureController(jarvis)
    jarvis.gesture_controller = controller

    def toggle_hand_gestures(
        enable: bool,
        mode: str = "auto",
        show_preview: bool = True,
        camera_source: str = "",
    ) -> Dict[str, Any]:
        """Turns 60 FPS local hand-gesture PC and 3D CAD control ON or OFF (0 API tokens)."""
        if enable:
            src = camera_source.strip() if camera_source else None
            return controller.start(mode=mode, show_preview=show_preview, camera_source=src)
        return controller.stop()

    def set_gesture_mode(mode: str = "auto", cad_profile: str = "") -> Dict[str, Any]:
        """Switches active hand-gesture mode ('auto', 'desktop', or 'cad') and CAD mouse profile ('onshape', 'blender', 'fusion', 'viewer')."""
        m = mode.strip().lower()
        if m in ("auto", "desktop", "cad"):
            controller.mode = m
        cp = cad_profile.strip().lower()
        if cp in CAD_PROFILES:
            controller.cad_profile = cp
        return {
            "status": "updated",
            "mode": controller.mode,
            "cad_profile": controller.cad_profile,
            "running": controller.active,
        }

    def list_cameras() -> Dict[str, Any]:
        """Detects available Windows webcam indices."""
        found: List[int] = []
        for idx in range(6):
            cap = cv2.VideoCapture(idx)
            if cap.isOpened():
                found.append(idx)
                cap.release()
        return {"available_camera_indices": found, "configured_gesture_source": controller.camera_source}

    return [toggle_hand_gestures, set_gesture_mode, list_cameras]