from collections import deque
import math
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple, Union
import urllib.request

import cv2
import numpy as np
import pyautogui

try:
    import cv2_enumerate_cameras  # type: ignore
except Exception:
    cv2_enumerate_cameras = None  # type: ignore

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

MIN_HAND_CONFIDENCE = 0.75
MIN_PALM_SIZE = 0.05

SENSITIVITY_PRESETS: Dict[str, Dict[str, Any]] = {
    "strict": {
        "ema_alpha": 0.35,
        "min_consecutive": 6,
        "cooldown_sec": 0.90,
        "cursor_deadzone": 0.004,
    },
    "balanced": {
        "ema_alpha": 0.40,
        "min_consecutive": 5,
        "cooldown_sec": 0.70,
        "cursor_deadzone": 0.003,
    },
    "fast": {
        "ema_alpha": 0.45,
        "min_consecutive": 5,
        "cooldown_sec": 0.60,
        "cursor_deadzone": 0.002,
    },
}


class LandmarkSmoother:
    """Lightweight per-landmark 3D Exponential Moving Average filter (alpha 0.35-0.45)."""

    def __init__(self, alpha: float = 0.40) -> None:
        self.alpha = max(0.10, min(0.95, float(alpha)))
        self._state: Optional[List[Tuple[float, float, float]]] = None

    def reset(self) -> None:
        self._state = None

    def smooth(self, lm: list) -> List[SimpleNamespace]:
        if not lm:
            self.reset()
            return []
        coords = [
            (float(p.x), float(p.y), float(getattr(p, "z", 0.0) or 0.0))
            for p in lm
        ]
        if self._state is None or len(self._state) != len(coords):
            self._state = coords
        else:
            a = self.alpha
            b = 1.0 - a
            self._state = [
                (
                    a * x + b * px,
                    a * y + b * py,
                    a * z + b * pz,
                )
                for (x, y, z), (px, py, pz) in zip(coords, self._state)
            ]
        return [SimpleNamespace(x=x, y=y, z=z) for x, y, z in self._state]


class GestureStabilizer:
    """Temporal sliding-window voter (min 5 steady frames) + per-action cooldown."""

    def __init__(self, min_consecutive: int = 5, cooldown_sec: float = 0.70) -> None:
        self.min_consecutive = max(1, int(min_consecutive))
        self.cooldown_sec = max(0.0, float(cooldown_sec))
        self._window: deque[str] = deque(maxlen=self.min_consecutive)
        self._streak_label: str = ""
        self._streak_count: int = 0
        self.stable_label: str = "IDLE"
        self._last_action_ts: Dict[str, float] = {}

    def reset(self) -> None:
        self._window.clear()
        self._streak_label = ""
        self._streak_count = 0
        self.stable_label = "IDLE"

    def update(self, raw_label: Optional[str], now: Optional[float] = None) -> str:
        cur_t = time.perf_counter() if now is None else float(now)
        _ = cur_t
        label = str(raw_label or "").strip()
        if not label or label == "LOW_CONFIDENCE":
            self._streak_label = ""
            self._streak_count = 0
            self._window.clear()
            return self.stable_label

        self._window.append(label)
        if label == self._streak_label:
            self._streak_count += 1
        else:
            self._streak_label = label
            self._streak_count = 1

        if (
            self._streak_count >= self.min_consecutive
            and len(self._window) == self.min_consecutive
            and all(item == label for item in self._window)
        ):
            self.stable_label = label

        return self.stable_label

    def can_trigger(self, action_name: str, now: Optional[float] = None) -> bool:
        cur_t = time.perf_counter() if now is None else float(now)
        last = self._last_action_ts.get(action_name)
        if last is not None and (cur_t - last) < self.cooldown_sec:
            return False
        self._last_action_ts[action_name] = cur_t
        return True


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


def _dist3d(a, b) -> float:
    az = float(getattr(a, "z", 0.0) or 0.0)
    bz = float(getattr(b, "z", 0.0) or 0.0)
    return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (az - bz) ** 2)


def _joint_angle_deg(a, b, c) -> float:
    """Return 3D vertex angle at point `b` in degrees [0..180] via vector dot product."""
    az = float(getattr(a, "z", 0.0) or 0.0)
    bz = float(getattr(b, "z", 0.0) or 0.0)
    cz = float(getattr(c, "z", 0.0) or 0.0)
    bax, bay, baz = float(a.x) - float(b.x), float(a.y) - float(b.y), az - bz
    bcx, bcy, bcz = float(c.x) - float(b.x), float(c.y) - float(b.y), cz - bz
    mag_ba = math.sqrt(bax * bax + bay * bay + baz * baz)
    mag_bc = math.sqrt(bcx * bcx + bcy * bcy + bcz * bcz)
    if mag_ba < 1e-6 or mag_bc < 1e-6:
        return 0.0
    cos_theta = (bax * bcx + bay * bcy + baz * bcz) / (mag_ba * mag_bc)
    cos_theta = max(-1.0, min(1.0, cos_theta))
    return math.degrees(math.acos(cos_theta))


def _finger_extension_state(lm: list, mcp_i: int, pip_i: int, tip_i: int, palm_size: float) -> Tuple[bool, bool]:
    """Return (is_extended, is_curled) using rotation-invariant 3D joint angles."""
    ang_wmp = _joint_angle_deg(lm[0], lm[mcp_i], lm[pip_i])
    ang_mpt = _joint_angle_deg(lm[mcp_i], lm[pip_i], lm[tip_i])

    is_ext = (ang_mpt > 155.0) and (ang_wmp > 155.0)
    is_curled = (ang_mpt < 115.0) or (ang_wmp < 115.0)
    if not is_ext and not is_curled:
        # Neutral angle zone: normalize tip-to-palm spread by palm_size
        tip_palm_ratio = _dist3d(lm[tip_i], lm[9]) / max(MIN_PALM_SIZE, palm_size)
        is_curled = tip_palm_ratio < 0.85
    return is_ext, is_curled


def _analyze_hand(lm: list, confidence: float = 1.0) -> Dict[str, Any]:
    """Extract scale- and rotation-invariant finger states, palm anchor, and raw gesture label."""
    if not lm or len(lm) < 21:
        return {
            "valid": False,
            "confidence": float(confidence),
            "palm_size": 0.0,
            "palm_xy": (0.5, 0.5),
            "index_xy": (0.5, 0.5),
            "pinch_idx_ratio": 9.9,
            "pinch_mid_ratio": 9.9,
            "is_fist": False,
            "is_open_palm": False,
            "is_peace": False,
            "idx_ext": False,
            "mid_ext": False,
            "rng_ext": False,
            "pnk_ext": False,
            "label": "LOW_CONFIDENCE",
        }

    wrist = lm[0]
    raw_palm_size = _dist2d(wrist, lm[9])
    if float(confidence) < MIN_HAND_CONFIDENCE or raw_palm_size < MIN_PALM_SIZE:
        return {
            "valid": False,
            "confidence": float(confidence),
            "palm_size": raw_palm_size,
            "palm_xy": (float(lm[9].x), float(lm[9].y)),
            "index_xy": (float(lm[8].x), float(lm[8].y)),
            "pinch_idx_ratio": 9.9,
            "pinch_mid_ratio": 9.9,
            "is_fist": False,
            "is_open_palm": False,
            "is_peace": False,
            "idx_ext": False,
            "mid_ext": False,
            "rng_ext": False,
            "pnk_ext": False,
            "label": "LOW_CONFIDENCE",
        }

    palm_size = max(MIN_PALM_SIZE, raw_palm_size)
    idx_ext, idx_curled = _finger_extension_state(lm, 5, 6, 8, palm_size)
    mid_ext, mid_curled = _finger_extension_state(lm, 9, 10, 12, palm_size)
    rng_ext, rng_curled = _finger_extension_state(lm, 13, 14, 16, palm_size)
    pnk_ext, pnk_curled = _finger_extension_state(lm, 17, 18, 20, palm_size)

    pinch_idx_ratio = _dist2d(lm[4], lm[8]) / palm_size
    pinch_mid_ratio = _dist2d(lm[4], lm[12]) / palm_size

    is_fist = idx_curled and mid_curled and rng_curled and pnk_curled
    is_open_palm = idx_ext and mid_ext and rng_ext and pnk_ext and (pinch_idx_ratio > 0.45)
    is_peace = idx_ext and mid_ext and rng_curled and pnk_curled

    if is_open_palm:
        label = "OPEN_PALM"
    elif is_fist:
        label = "CLOSED_FIST"
    elif is_peace:
        label = "PEACE"
    elif pinch_mid_ratio < 0.37 and pinch_idx_ratio >= 0.42:
        label = "PINCH_MID"
    elif pinch_idx_ratio < 0.36:
        label = "PINCH_IDX"
    else:
        label = "POINTER"

    return {
        "valid": True,
        "confidence": float(confidence),
        "palm_size": palm_size,
        "palm_xy": (float(lm[9].x), float(lm[9].y)),
        "index_xy": (float(lm[8].x), float(lm[8].y)),
        "pinch_idx_ratio": pinch_idx_ratio,
        "pinch_mid_ratio": pinch_mid_ratio,
        "is_fist": is_fist,
        "is_open_palm": is_open_palm,
        "is_peace": is_peace,
        "idx_ext": idx_ext,
        "mid_ext": mid_ext,
        "rng_ext": rng_ext,
        "pnk_ext": pnk_ext,
        "label": label,
    }


def classify_hand_landmarks(lm: list, confidence: float = 1.0) -> Dict[str, Any]:
    """Public helper returning rotation- and scale-invariant classification for 21 hand landmarks."""
    return _analyze_hand(lm, confidence=confidence)


def _camera_dedupe_key(name: str, path: str) -> str:
    raw_path = str(path or "").strip().lower()
    if raw_path:
        # Windows DSHOW and MSMF share device instance prefix before interface GUID `#{...}`
        base_instance = raw_path.split("#{", 1)[0]
        if base_instance:
            return base_instance
    return str(name or "").strip().lower()


def list_available_cameras(probe_fallback: bool = True) -> List[Dict[str, Any]]:
    """Enumerate cameras via DirectShow + Media Foundation (deduplicated), falling back to indices 0..4."""
    cameras: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    seen_names: set[str] = set()

    if cv2_enumerate_cameras is not None:
        for backend in (cv2.CAP_DSHOW, cv2.CAP_MSMF):
            try:
                found = cv2_enumerate_cameras.enumerate_cameras(backend)
            except Exception:
                found = []
            for cam in found:
                name = str(getattr(cam, "name", "") or "").strip()
                path = str(getattr(cam, "path", "") or "").strip()
                idx = int(getattr(cam, "index", 0))
                b_end = int(getattr(cam, "backend", backend) or backend)
                if not name:
                    name = f"Camera {idx}"
                dkey = _camera_dedupe_key(name, path)
                nkey = name.lower()
                if dkey in seen_keys or nkey in seen_names:
                    continue
                seen_keys.add(dkey)
                seen_names.add(nkey)
                cameras.append(
                    {
                        "index": idx,
                        "backend": b_end,
                        "name": name,
                        "path": path,
                    }
                )

    if not cameras and probe_fallback:
        for idx in range(5):
            opened_backend = None
            for backend in (cv2.CAP_DSHOW, cv2.CAP_ANY):
                cap = None
                try:
                    cap = cv2.VideoCapture(idx, backend)
                    if cap is not None and cap.isOpened():
                        opened_backend = int(backend)
                        break
                except Exception:
                    pass
                finally:
                    if cap is not None:
                        try:
                            cap.release()
                        except Exception:
                            pass
            if opened_backend is not None:
                cameras.append(
                    {
                        "index": idx,
                        "backend": opened_backend,
                        "name": f"Camera {idx}",
                        "path": "",
                    }
                )

    return cameras


def resolve_gesture_camera(
    settings: Optional[Dict[str, Any]] = None,
    explicit_source: Optional[Union[int, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve saved or explicit camera against live cameras (name first, then index fallback)."""
    cameras = list_available_cameras()

    if explicit_source is not None and str(explicit_source).strip() != "":
        raw = str(explicit_source).strip()
        if isinstance(explicit_source, int) or raw.isdigit():
            want_idx = int(raw)
            for cam in cameras:
                if cam["index"] == want_idx:
                    return cam
            if cameras:
                return cameras[0]
            return {"index": want_idx, "backend": int(cv2.CAP_DSHOW), "name": f"Camera {want_idx}", "path": ""}

        low = raw.lower()
        for cam in cameras:
            if cam["name"].lower() == low:
                return cam
        for cam in cameras:
            if low in cam["name"].lower():
                return cam
        return {"index": 0, "backend": int(cv2.CAP_ANY), "name": raw, "path": raw}

    if not cameras:
        return None

    cfg = settings
    if cfg is None:
        try:
            from settings_store import load_settings
            cfg = load_settings()
        except Exception:
            cfg = {}

    saved_name = str(cfg.get("gesture_camera_name") or "").strip().lower()
    saved_idx = cfg.get("gesture_camera_index")
    saved_backend = cfg.get("gesture_camera_backend")

    if saved_name:
        for cam in cameras:
            if cam["name"].lower() == saved_name:
                return cam
        for cam in cameras:
            if saved_name in cam["name"].lower():
                return cam

    if saved_idx is not None:
        try:
            want_idx = int(saved_idx)
            want_backend = int(saved_backend) if saved_backend is not None else None
            if want_backend is not None:
                for cam in cameras:
                    if cam["index"] == want_idx and cam["backend"] == want_backend:
                        return cam
            for cam in cameras:
                if cam["index"] == want_idx:
                    return cam
        except Exception:
            pass

    return cameras[0]


def _parse_camera_source(src: Union[int, str]) -> Union[int, str]:
    if isinstance(src, int):
        return src
    s = str(src).strip()
    if s.isdigit():
        return int(s)
    return s


def _open_gesture_camera(
    source: Optional[Union[int, str, Dict[str, Any]]] = None,
    width: int = 640,
    height: int = 480,
    fps: int = 30,
) -> Optional[cv2.VideoCapture]:
    if isinstance(source, dict):
        cam_info: Optional[Dict[str, Any]] = source
    else:
        cam_info = resolve_gesture_camera(explicit_source=source)

    if cam_info is None:
        return None

    idx_or_path: Union[int, str] = cam_info.get("index", 0)
    if cam_info.get("path") and not str(idx_or_path).isdigit() and not isinstance(idx_or_path, int):
        idx_or_path = str(cam_info["path"])
    backend = cam_info.get("backend")

    cap: Optional[cv2.VideoCapture] = None
    if isinstance(idx_or_path, int) and backend is not None:
        cap = cv2.VideoCapture(idx_or_path, int(backend))
        if not cap.isOpened():
            try:
                cap.release()
            except Exception:
                pass
            cap = cv2.VideoCapture(idx_or_path)
    else:
        parsed = _parse_camera_source(idx_or_path)
        cap = cv2.VideoCapture(parsed)
        if not cap.isOpened() and isinstance(parsed, int):
            cap = cv2.VideoCapture(parsed, cv2.CAP_DSHOW)

    if cap is not None and cap.isOpened():
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        cap.set(cv2.CAP_PROP_FPS, fps)
    return cap


class HandGestureController:
    """Real-time local MediaPipe Tasks hand-gesture controller for Windows + 3D CAD."""

    def __init__(self, jarvis):
        self.jarvis = jarvis
        cfg = jarvis.config.get("gestures", {})

        self.camera_source: Optional[Union[int, str]] = cfg.get("camera_source") or None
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
        self._ready_event = threading.Event()
        self._start_error: Optional[str] = None
        self._lock = threading.Lock()

        self._fx = OneEuroFilter(min_cutoff=1.2, beta=0.02)
        self._fy = OneEuroFilter(min_cutoff=1.2, beta=0.02)
        self._sensitivity = "balanced"
        self._smoother = LandmarkSmoother(alpha=SENSITIVITY_PRESETS["balanced"]["ema_alpha"])
        self._smoother2 = LandmarkSmoother(alpha=SENSITIVITY_PRESETS["balanced"]["ema_alpha"])
        self._stabilizer = GestureStabilizer(
            min_consecutive=SENSITIVITY_PRESETS["balanced"]["min_consecutive"],
            cooldown_sec=SENSITIVITY_PRESETS["balanced"]["cooldown_sec"],
        )
        self._cursor_deadzone: float = SENSITIVITY_PRESETS["balanced"]["cursor_deadzone"]
        self._last_cursor_norm: Optional[Tuple[float, float]] = None

        self._held_button: Optional[str] = None
        self._held_modifier: Optional[str] = None
        self._idx_pinched = False
        self._mid_pinched = False
        self._anchor_hand_xy: Optional[Tuple[float, float]] = None
        self._anchor_cursor_px: Optional[Tuple[int, int]] = None
        self._prev_scroll_y: Optional[float] = None
        self._prev_two_hand_dist: Optional[float] = None
        self._wheel_accum: float = 0.0
        self._last_mode_check_ts: float = 0.0
        self._effective_mode: str = "desktop"
        self.current_action_label: str = "IDLE"
        self._apply_runtime_settings()

    def _apply_runtime_settings(self) -> None:
        sens = "balanced"
        try:
            from settings_store import load_settings
            s = load_settings()
            cand = str(s.get("gesture_sensitivity") or "balanced").strip().lower()
            if cand in SENSITIVITY_PRESETS:
                sens = cand
        except Exception:
            pass
        self._sensitivity = sens
        preset = SENSITIVITY_PRESETS[sens]
        self._smoother = LandmarkSmoother(alpha=preset["ema_alpha"])
        self._smoother2 = LandmarkSmoother(alpha=preset["ema_alpha"])
        self._stabilizer = GestureStabilizer(
            min_consecutive=preset["min_consecutive"],
            cooldown_sec=preset["cooldown_sec"],
        )
        self._cursor_deadzone = float(preset["cursor_deadzone"])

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
            self._apply_runtime_settings()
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

            cam_info = resolve_gesture_camera(explicit_source=self.camera_source)
            if cam_info is None:
                self.jarvis.log_and_broadcast("Gestures", "No camera detected; hand gestures kept disabled.")
                return {
                    "status": "disabled",
                    "mode": self.mode,
                    "cad_profile": self.cad_profile,
                    "message": "No camera detected; hand gestures disabled.",
                }

            self._stop_event.clear()
            self._ready_event.clear()
            self._start_error = None
            self._running = True
            self._thread = threading.Thread(target=self._run_loop, daemon=True)
            self._thread.start()

        if not self._ready_event.wait(timeout=8.0):
            self._stop_event.set()
            self._running = False
            err_msg = "Timed out opening camera / MediaPipe hand landmarker."
            if hasattr(self.jarvis, "log_and_broadcast"):
                self.jarvis.log_and_broadcast("Gestures", err_msg)
            return {"error": err_msg}

        if self._start_error:
            self._running = False
            return {"error": self._start_error}

        if hasattr(self.jarvis, "log_and_broadcast"):
            self.jarvis.log_and_broadcast(
                "Gestures",
                f"Hand control ONLINE (camera={cam_info['name']}, mode={self.mode}, sensitivity={self._sensitivity}).",
            )
        return {
            "status": "started",
            "mode": self.mode,
            "cad_profile": self.cad_profile,
            "camera_source": cam_info["name"],
            "camera": cam_info,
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
                min_hand_detection_confidence=0.65,
                min_hand_presence_confidence=0.65,
                min_tracking_confidence=0.60,
            )
            landmarker = mp_vision.HandLandmarker.create_from_options(options)

            cam_info = resolve_gesture_camera(explicit_source=self.camera_source)
            cap = _open_gesture_camera(cam_info)
            if (cap is None or not cap.isOpened()) and self.camera_source is not None:
                cam_info = resolve_gesture_camera(explicit_source=None)
                cap = _open_gesture_camera(cam_info)
            if cap is None or not cap.isOpened():
                self._start_error = "Failed to open camera (in use by another app or blocked by Windows Camera privacy)."
                self._running = False
                if hasattr(self.jarvis, "log_and_broadcast"):
                    self.jarvis.log_and_broadcast("Gestures", self._start_error)
                self._ready_event.set()
                return

            self._ready_event.set()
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
                handedness = getattr(res, "handedness", None) or []
                eff_mode = self._detect_effective_mode(now)
                action_label = "IDLE"
                finger_flags = "- - - -"

                if not hands:
                    self._release_all_inputs()
                    self._idx_pinched = False
                    self._mid_pinched = False
                    self._fx.reset()
                    self._fy.reset()
                    self._smoother.reset()
                    self._smoother2.reset()
                    self._stabilizer.reset()
                    self._last_cursor_norm = None
                else:
                    analyses: List[Dict[str, Any]] = []
                    for idx_h, raw_hand in enumerate(hands):
                        conf = 1.0
                        if idx_h < len(handedness) and handedness[idx_h]:
                            conf = float(getattr(handedness[idx_h][0], "score", 1.0) or 1.0)
                        smoother = self._smoother if idx_h == 0 else self._smoother2
                        smoothed_hand = smoother.smooth(raw_hand)
                        item = _analyze_hand(smoothed_hand, confidence=conf)
                        if item["valid"]:
                            analyses.append(item)

                    if not analyses:
                        self._release_all_inputs()
                        self._stabilizer.update("LOW_CONFIDENCE", now)
                        action_label = "LOW CONFIDENCE"
                    else:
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
                                if abs(delta_d) > self._cursor_deadzone:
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
                            stable_label = self._stabilizer.update(h0["label"], now)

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
                            if stable_label == "OPEN_PALM" or h0["is_open_palm"]:
                                self._release_all_inputs()
                                action_label = "CLUTCH (PAUSED)"

                            # 2. CLOSED FIST = 3D ORBIT (CAD) OR GRAB-SCROLL (Desktop)
                            elif stable_label == "CLOSED_FIST":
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
                                    if self._held_button or self._held_modifier:
                                        self._release_all_inputs()
                                    cur_y = h0["palm_xy"][1]
                                    if self._prev_scroll_y is not None:
                                        dy = self._prev_scroll_y - cur_y
                                        if abs(dy) > self._cursor_deadzone:
                                            self._emit_wheel_smooth(dy * self.scroll_sensitivity, ctrl_zoom=False)
                                    self._prev_scroll_y = cur_y
                                    action_label = "FIST SCROLL (M=CAD)"

                            # 3. PEACE SIGN = SMOOTH SCROLL (Desktop) OR 1-HAND ZOOM (CAD)
                            elif stable_label == "PEACE" and not self._idx_pinched and not self._mid_pinched:
                                if self._held_button or self._held_modifier:
                                    self._release_all_inputs()
                                cur_y = h0["palm_xy"][1]
                                if self._prev_scroll_y is not None:
                                    dy = self._prev_scroll_y - cur_y
                                    if abs(dy) > self._cursor_deadzone:
                                        self._emit_wheel_smooth(dy * self.scroll_sensitivity, ctrl_zoom=False)
                                        action_label = "1-HAND ZOOM" if eff_mode == "cad" else "PEACE SCROLL"
                                    else:
                                        action_label = "PEACE READY"
                                else:
                                    action_label = "PEACE LOCKED"
                                self._prev_scroll_y = cur_y

                            # 4. MIDDLE PINCH = 3D PAN (CAD) OR RIGHT CLICK (Desktop)
                            elif stable_label == "PINCH_MID" and self._mid_pinched and not self._idx_pinched:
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
                                    if self._stabilizer.can_trigger("right_click", now):
                                        _hw_mouse_button("right", True)
                                        _hw_mouse_button("right", False)
                                    action_label = "RIGHT CLICK"

                            # 5. POINTER + LEFT PINCH CLICK/DRAG (with deadzone hysteresis)
                            else:
                                self._prev_scroll_y = None
                                self._wheel_accum = 0.0
                                ix, iy = h0["index_xy"]
                                prev_cur = self._last_cursor_norm
                                moved = (
                                    prev_cur is None
                                    or math.hypot(ix - prev_cur[0], iy - prev_cur[1]) >= self._cursor_deadzone
                                )
                                if moved:
                                    self._last_cursor_norm = (ix, iy)
                                    px, py = self._map_to_screen(ix, iy, sw, sh, now)
                                    _hw_mouse_move(px, py)
                                if self._idx_pinched and stable_label == "PINCH_IDX":
                                    if self._held_button != "left" and self._stabilizer.can_trigger("left_drag", now):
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
            if not self._ready_event.is_set():
                self._start_error = str(exc)
            if hasattr(self.jarvis, "log_and_broadcast"):
                self.jarvis.log_and_broadcast("Gestures", f"Gesture loop error: {exc}")
        finally:
            self._ready_event.set()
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
        """Detect available Windows webcams dynamically with backend metadata."""
        cams = list_available_cameras()
        selected = resolve_gesture_camera(explicit_source=controller.camera_source)
        return {
            "cameras": cams,
            "selected": selected,
            "available_camera_indices": [c["index"] for c in cams],
            "configured_gesture_source": controller.camera_source,
        }

    return [toggle_hand_gestures, set_gesture_mode, list_cameras]