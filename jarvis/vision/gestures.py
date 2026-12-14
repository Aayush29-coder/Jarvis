from collections import deque
import math
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
import urllib.request

import cv2
import numpy as np
import pyautogui

try:
    import cv2_enumerate_cameras  # type: ignore
except Exception:
    cv2_enumerate_cameras = None  # type: ignore

from jarvis.tools.actions import (
    MOUSEEVENTF_WHEEL,
    VK_BROWSER_BACK,
    VK_BROWSER_FORWARD,
    VK_LEFT,
    VK_MEDIA_NEXT_TRACK,
    VK_MEDIA_PLAY_PAUSE,
    VK_MEDIA_PREV_TRACK,
    VK_RIGHT,
    VK_VOLUME_DOWN,
    VK_VOLUME_MUTE,
    VK_VOLUME_UP,
    _get_active_app_info,
    _get_screen_size,
    _hw_mouse_button,
    _hw_mouse_move,
    _hw_mouse_move_rel,
    _hw_send_mouse,
    send_vk_tap,
)
from jarvis.core.paths import APP_DIR

MODEL_DIR = APP_DIR / "models"
GESTURE_MODEL_PATH = MODEL_DIR / "gesture_recognizer.task"
MODEL_PATH = GESTURE_MODEL_PATH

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

MIN_HAND_CONFIDENCE = 0.70
MIN_PALM_SIZE = 0.05
ENTRY_WARMUP_FRAMES = 4
PINCH_CONFIRM_FRAMES = 2
DISCRETE_POSE_CONFIRM_FRAMES = 3
ACTIVE_ZONE_MARGIN = 0.07
ACTIVE_ZONE_MIN = ACTIVE_ZONE_MARGIN
ACTIVE_ZONE_MAX = 1.0 - ACTIVE_ZONE_MARGIN
ABS_ZONE_MARGIN = 0.16
ABS_ZONE_MIN = ABS_ZONE_MARGIN
ABS_ZONE_MAX = 1.0 - ABS_ZONE_MARGIN
RELATIVE_JITTER_DEADZONE = 0.0015
RELATIVE_MIN_GAIN = 0.65
RELATIVE_MAX_GAIN = 4.60
RELATIVE_SPEED_LOW = 0.15
RELATIVE_SPEED_HIGH = 0.90
HAND_LOSS_PAUSE_SEC = 0.30
PRE_PINCH_FREEZE_RATIO = 0.45
PINCH_ENGAGE_RATIO = 0.28
PINCH_RELEASE_RATIO = 0.38
POST_CLICK_LOCK_SEC = 0.150
DRAG_HOLD_THRESHOLD_SEC = 0.350
TELEPORT_MAX_FRACTION = 0.20
TELEPORT_WINDOW_SEC = 0.060
TELEPORT_CONFIRM_FRAMES = 2

# Timed pose thresholds & cooldowns for Desktop and Media modes
OPEN_PALM_CLUTCH_SEC = 0.35
VICTORY_STABILITY_SEC = 0.12
VICTORY_AXIS_DEADZONE = 0.025
VICTORY_NAV_COOLDOWN_SEC = 0.90
VOLUME_HOLD_SEC = 0.30
VOLUME_REPEAT_SEC = 0.250
VOICE_HOLD_SEC = 0.50
VOICE_COOLDOWN_SEC = 1.50
FIST_MODE_HOLD_SEC = 0.85
FIST_MODE_COOLDOWN_SEC = 1.50
FIST_MUTE_MIN_SEC = 0.25
FIST_MUTE_MAX_SEC = 0.75
FIST_MUTE_COOLDOWN_SEC = 1.00
MEDIA_PLAY_HOLD_SEC = 0.35
MEDIA_PLAY_COOLDOWN_SEC = 1.00
MEDIA_SEEK_HOLD_SEC = 0.35
MEDIA_SEEK_COOLDOWN_SEC = 0.80

_BLOCKING_DESKTOP_POSES = frozenset({
    "OPEN_PALM",
    "CLOSED_FIST",
    "PEACE",
    "THUMB_UP",
    "THUMB_DOWN",
    "I_LOVE_YOU",
})

SENSITIVITY_PRESETS: Dict[str, Dict[str, Any]] = {
    "strict": {
        "min_cutoff": 0.75,
        "beta": 0.025,
        "d_cutoff": 1.0,
        "ema_alpha": 0.35,
        "min_consecutive": 7,
        "cooldown_sec": 0.70,
        "cursor_deadzone": 0.004,
    },
    "balanced": {
        "min_cutoff": 1.0,
        "beta": 0.04,
        "d_cutoff": 1.0,
        "ema_alpha": 0.40,
        "min_consecutive": 5,
        "cooldown_sec": 0.70,
        "cursor_deadzone": 0.003,
    },
    "fast": {
        "min_cutoff": 1.4,
        "beta": 0.07,
        "d_cutoff": 1.0,
        "ema_alpha": 0.45,
        "min_consecutive": 3,
        "cooldown_sec": 0.70,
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
    """Adaptive low-pass filter: steady when still, low-lag on fast motion."""

    def __init__(self, min_cutoff: float = 1.0, beta: float = 0.04, d_cutoff: float = 1.0) -> None:
        self.min_cutoff = float(min_cutoff)
        self.beta = float(beta)
        self.d_cutoff = float(d_cutoff)
        self.x_prev: Optional[float] = None
        self.dx_prev: float = 0.0
        self.t_prev: Optional[float] = None

    def reset(self) -> None:
        self.x_prev = None
        self.dx_prev = 0.0
        self.t_prev = None

    @staticmethod
    def _alpha(cutoff: float, dt: float) -> float:
        tau = 1.0 / (2.0 * math.pi * max(1e-5, cutoff))
        return 1.0 / (1.0 + tau / max(1e-5, dt))

    def filter(self, value: float, timestamp_s: float) -> float:
        x = float(value)
        t = float(timestamp_s)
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


def next_monotonic_timestamp_ms(last_ts_ms: int, now_s: Optional[float] = None) -> int:
    """Return a strictly increasing integer millisecond timestamp for MediaPipe LIVE_STREAM."""
    raw = int((time.monotonic() if now_s is None else float(now_s)) * 1000.0)
    return max(int(last_ts_ms) + 1, raw)


def compute_metric_pinch_ratio(world_lm: list, tip_a: int = 4, tip_b: int = 8) -> Optional[float]:
    """Compute metric 3D distance ratio between two tips normalized by palm size (wrist[0]..middle_mcp[9])."""
    if not world_lm or len(world_lm) <= max(9, tip_a, tip_b):
        return None
    palm_scale = _dist3d(world_lm[0], world_lm[9])
    if palm_scale < 1e-4:
        return None
    return _dist3d(world_lm[tip_a], world_lm[tip_b]) / palm_scale


class MetricPinchDetector:
    """Scale- and rotation-invariant 3D pinch detector with hysteresis."""

    def __init__(
        self,
        engage_thresh: float = PINCH_ENGAGE_RATIO,
        release_thresh: float = PINCH_RELEASE_RATIO,
    ) -> None:
        self.engage_thresh = float(engage_thresh)
        self.release_thresh = max(self.engage_thresh + 0.01, float(release_thresh))
        self.pinched: bool = False
        self.last_ratio: Optional[float] = None

    def reset(self) -> None:
        self.pinched = False
        self.last_ratio = None

    def update(
        self,
        ratio: Optional[float],
        timestamp_s: Optional[float] = None,
        smoother: Optional[OneEuroFilter] = None,
    ) -> bool:
        if ratio is None:
            return self.pinched
        val = float(ratio)
        if smoother is not None:
            t = time.monotonic() if timestamp_s is None else float(timestamp_s)
            val = smoother.filter(val, t)
        self.last_ratio = val
        if not self.pinched and val < self.engage_thresh:
            self.pinched = True
        elif self.pinched and val > self.release_thresh:
            self.pinched = False
        return self.pinched


def compute_relative_gain(speed_norm_per_sec: float) -> float:
    """Smooth velocity-based pointer acceleration: low gain for 1px precision, high gain on fast sweeps."""
    span = max(1e-4, RELATIVE_SPEED_HIGH - RELATIVE_SPEED_LOW)
    t = max(0.0, min(1.0, (float(speed_norm_per_sec) - RELATIVE_SPEED_LOW) / span))
    smooth_t = t * t * (3.0 - 2.0 * t)
    return RELATIVE_MIN_GAIN + (RELATIVE_MAX_GAIN - RELATIVE_MIN_GAIN) * smooth_t


def get_cursor_anchor_xy(lm: list) -> Tuple[float, float]:
    """Return pinch-stable index_mcp[5] cursor anchor clamped cleanly to [0.0, 1.0]."""
    return (
        max(0.0, min(1.0, float(lm[5].x))),
        max(0.0, min(1.0, float(lm[5].y))),
    )


class CursorMotionGuard:
    """Enforces pre-pinch freeze, post-click lock, 350ms drag unlock, and single-frame teleport rejection."""

    def __init__(
        self,
        active_span: float = ACTIVE_ZONE_MAX - ACTIVE_ZONE_MIN,
        pre_pinch_thresh: float = PRE_PINCH_FREEZE_RATIO,
        post_click_lock_sec: float = POST_CLICK_LOCK_SEC,
        drag_hold_sec: float = DRAG_HOLD_THRESHOLD_SEC,
        teleport_frac: float = TELEPORT_MAX_FRACTION,
        teleport_window_sec: float = TELEPORT_WINDOW_SEC,
        confirm_frames: int = TELEPORT_CONFIRM_FRAMES,
    ) -> None:
        self.active_span = float(active_span)
        self.pre_pinch_thresh = float(pre_pinch_thresh)
        self.post_click_lock_sec = float(post_click_lock_sec)
        self.drag_hold_sec = float(drag_hold_sec)
        self.teleport_frac = float(teleport_frac)
        self.teleport_window_sec = float(teleport_window_sec)
        self.confirm_frames = max(2, int(confirm_frames))

        self._prev_left_pinched: bool = False
        self._prev_right_pinched: bool = False
        self._left_pinch_start_t: Optional[float] = None
        self._post_click_until_t: float = 0.0
        self._accepted_xy: Optional[Tuple[float, float]] = None
        self._accepted_t: Optional[float] = None
        self._pending_jump_xy: Optional[Tuple[float, float]] = None
        self._pending_jump_count: int = 0

    def reset(self) -> None:
        self._prev_left_pinched = False
        self._prev_right_pinched = False
        self._left_pinch_start_t = None
        self._post_click_until_t = 0.0
        self._accepted_xy = None
        self._accepted_t = None
        self._pending_jump_xy = None
        self._pending_jump_count = 0

    def filter_motion(
        self,
        anchor_xy: Tuple[float, float],
        left_ratio: Optional[float],
        right_ratio: Optional[float],
        left_pinched: bool,
        right_pinched: bool,
        now: float,
    ) -> Tuple[Optional[Tuple[float, float]], str]:
        if left_pinched and not self._prev_left_pinched:
            self._left_pinch_start_t = now
        elif not left_pinched and self._prev_left_pinched:
            self._left_pinch_start_t = None
            self._post_click_until_t = max(self._post_click_until_t, now + self.post_click_lock_sec)

        if right_pinched and not self._prev_right_pinched:
            self._post_click_until_t = max(self._post_click_until_t, now + self.post_click_lock_sec)
        elif not right_pinched and self._prev_right_pinched:
            self._post_click_until_t = max(self._post_click_until_t, now + self.post_click_lock_sec)

        self._prev_left_pinched = left_pinched
        self._prev_right_pinched = right_pinched

        in_left_pre_pinch = left_ratio is not None and left_ratio < self.pre_pinch_thresh
        in_right_pre_pinch = right_ratio is not None and right_ratio < self.pre_pinch_thresh

        if right_pinched or in_right_pre_pinch:
            return None, "frozen_right_pre_pinch"

        if now < self._post_click_until_t:
            return None, "frozen_post_click_lock"

        if left_pinched:
            held_dur = (now - self._left_pinch_start_t) if self._left_pinch_start_t is not None else 0.0
            if held_dur < self.drag_hold_sec:
                return None, "frozen_left_tap_lock"
            if left_ratio is not None and left_ratio > PINCH_RELEASE_RATIO:
                return None, "frozen_left_release_lock"
        elif in_left_pre_pinch:
            return None, "frozen_left_pre_pinch"

        max_jump = self.teleport_frac * self.active_span
        if self._accepted_xy is not None and self._accepted_t is not None:
            dt = now - self._accepted_t
            dx = abs(anchor_xy[0] - self._accepted_xy[0])
            dy = abs(anchor_xy[1] - self._accepted_xy[1])
            if dt < self.teleport_window_sec and (dx > max_jump or dy > max_jump):
                if (
                    self._pending_jump_xy is not None
                    and abs(anchor_xy[0] - self._pending_jump_xy[0]) <= max_jump
                    and abs(anchor_xy[1] - self._pending_jump_xy[1]) <= max_jump
                ):
                    self._pending_jump_count += 1
                else:
                    self._pending_jump_xy = anchor_xy
                    self._pending_jump_count = 1
                if self._pending_jump_count < self.confirm_frames:
                    return None, "teleport_blocked"

        self._pending_jump_xy = None
        self._pending_jump_count = 0
        self._accepted_xy = anchor_xy
        self._accepted_t = now
        return anchor_xy, ("drag_move" if left_pinched else "move")


def is_in_active_zone(wrist_lm: Any) -> bool:
    """Return True when the wrist landmark sits within the active margin (ACTIVE_ZONE_MIN..ACTIVE_ZONE_MAX)."""
    if wrist_lm is None:
        return False
    x = float(getattr(wrist_lm, "x", -1.0))
    y = float(getattr(wrist_lm, "y", -1.0))
    return (ACTIVE_ZONE_MIN <= x <= ACTIVE_ZONE_MAX) and (ACTIVE_ZONE_MIN <= y <= ACTIVE_ZONE_MAX)


def _get_gesture_model_bytes() -> bytes:
    if not GESTURE_MODEL_PATH.exists() or GESTURE_MODEL_PATH.stat().st_size < 100_000:
        raise FileNotFoundError(
            f"Gesture recognizer model missing at {GESTURE_MODEL_PATH}. "
            "Place gesture_recognizer.task inside models/."
        )
    return GESTURE_MODEL_PATH.read_bytes()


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
    is_ily = idx_ext and mid_curled and rng_curled and pnk_ext and ((_dist2d(lm[4], lm[5]) / palm_size) > 0.45)
    idx_only_ext = idx_ext and mid_curled and rng_curled and pnk_curled

    if is_open_palm:
        label = "OPEN_PALM"
    elif is_fist:
        label = "CLOSED_FIST"
    elif is_peace:
        label = "PEACE"
    elif is_ily:
        label = "I_LOVE_YOU"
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
        "is_ily": is_ily,
        "idx_only_ext": idx_only_ext,
        "idx_ext": idx_ext,
        "mid_ext": mid_ext,
        "rng_ext": rng_ext,
        "pnk_ext": pnk_ext,
        "label": label,
    }


def classify_hand_landmarks(lm: list, confidence: float = 1.0) -> Dict[str, Any]:
    """Public helper returning rotation- and scale-invariant classification for 21 hand landmarks."""
    return _analyze_hand(lm, confidence=confidence)


_CAMERA_CACHE_LOCK = threading.Lock()
_CAMERA_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "cameras": None,
    "backend_obj_id": None,
}
CAMERA_CACHE_TTL_SEC = 15.0


def _camera_dedupe_key(name: str, path: str) -> str:
    raw_path = str(path or "").strip().lower()
    if raw_path:
        # Windows DSHOW and MSMF share device instance prefix before interface GUID `#{...}`
        base_instance = raw_path.split("#{", 1)[0]
        if base_instance:
            return base_instance
    return str(name or "").strip().lower()


def _log_camera_error(context: str) -> None:
    import traceback
    try:
        from jarvis.core.paths import DATA_DIR
        from jarvis.security.secrets_manager import redact_secrets
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tb = redact_secrets(traceback.format_exc())
        with open(DATA_DIR / "crash.log", "a", encoding="utf-8") as f:
            f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {context}:\n{tb}")
    except Exception:
        pass


_VIRTUAL_CAMERA_KEYWORDS = ("droidcam", "virtual", "obs", "iriun", "epoccam", "camo")


def _is_virtual_camera(name: str) -> bool:
    low = str(name or "").strip().lower()
    return any(k in low for k in _VIRTUAL_CAMERA_KEYWORDS)


def _infer_backend_name(index: int, backend: Optional[int], enum_backend: Optional[int] = None) -> str:
    if backend is not None:
        if int(backend) == int(cv2.CAP_MSMF):
            return "MSMF"
        if int(backend) == int(cv2.CAP_DSHOW):
            return "DSHOW"
    idx = int(index)
    if 1400 <= idx < 1500:
        return "MSMF"
    if 700 <= idx < 800:
        return "DSHOW"
    if enum_backend == int(cv2.CAP_MSMF):
        return "MSMF"
    if enum_backend == int(cv2.CAP_DSHOW):
        return "DSHOW"
    return "ANY" if backend in (None, 0) else f"BACKEND_{backend}"


def _sort_camera_candidates(name: str, candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    is_virt = _is_virtual_camera(name)

    def _rank(cand: Dict[str, Any]) -> Tuple[int, int]:
        bname = str(cand.get("backend_name") or "").upper()
        if is_virt:
            order = {"MSMF": 0, "DSHOW": 1}
        else:
            order = {"DSHOW": 0, "MSHOW": 2, "MSMF": 1}
        return (order.get(bname, 2), int(cand.get("index", 0)))

    return sorted(candidates, key=_rank)


def list_available_cameras(probe_fallback: bool = True, force_refresh: bool = False) -> List[Dict[str, Any]]:
    """Enumerate cameras across both CAP_MSMF and CAP_DSHOW, keeping all backend candidates per camera name."""
    cur_backend_id = id(cv2_enumerate_cameras)
    now = time.monotonic()

    if not force_refresh:
        with _CAMERA_CACHE_LOCK:
            cached = _CAMERA_CACHE.get("cameras")
            if (
                cached is not None
                and _CAMERA_CACHE.get("backend_obj_id") == cur_backend_id
                and (now - float(_CAMERA_CACHE.get("ts") or 0.0)) < CAMERA_CACHE_TTL_SEC
            ):
                return [{**c, "candidates": [dict(x) for x in c.get("candidates", [])]} for c in cached]

    grouped: Dict[str, Dict[str, Any]] = {}
    ordered_keys: List[str] = []

    try:
        if cv2_enumerate_cameras is not None:
            enum_groups: List[Tuple[int, list]] = []
            for enum_backend in (cv2.CAP_MSMF, cv2.CAP_DSHOW):
                try:
                    found = list(cv2_enumerate_cameras.enumerate_cameras(enum_backend))
                except Exception:
                    found = []
                enum_groups.append((int(enum_backend), found))

            for enum_backend, found in enum_groups:
                for cam in found:
                    idx = int(getattr(cam, "index", 0))
                    name = str(getattr(cam, "name", "") or "").strip() or f"Camera {idx}"
                    path = str(getattr(cam, "path", "") or "").strip()
                    raw_b = getattr(cam, "backend", None)
                    b_end = int(enum_backend if raw_b is None else raw_b)
                    b_name = _infer_backend_name(idx, b_end, enum_backend=enum_backend)

                    nkey = name.lower()
                    if nkey not in grouped:
                        grouped[nkey] = {
                            "name": name,
                            "path": path,
                            "is_virtual": _is_virtual_camera(name),
                            "candidates": [],
                            "_seen_cands": set(),
                        }
                        ordered_keys.append(nkey)

                    entry = grouped[nkey]
                    if not entry["path"] and path:
                        entry["path"] = path
                    cand_key = (idx, b_end)
                    if cand_key not in entry["_seen_cands"]:
                        entry["_seen_cands"].add(cand_key)
                        entry["candidates"].append(
                            {
                                "index": idx,
                                "backend": b_end,
                                "backend_name": b_name,
                            }
                        )

        cameras: List[Dict[str, Any]] = []
        for nkey in ordered_keys:
            entry = grouped[nkey]
            sorted_cands = _sort_camera_candidates(entry["name"], entry["candidates"])
            primary = sorted_cands[0]
            cameras.append(
                {
                    "index": int(primary["index"]),
                    "backend": int(primary["backend"]),
                    "backend_name": primary["backend_name"],
                    "name": entry["name"],
                    "path": entry["path"],
                    "is_virtual": bool(entry["is_virtual"]),
                    "candidates": sorted_cands,
                }
            )

        if not cameras and probe_fallback:
            for idx in range(5):
                cands: List[Dict[str, Any]] = []
                for backend, bname in ((int(cv2.CAP_DSHOW), "DSHOW"), (int(cv2.CAP_MSMF), "MSMF")):
                    cap = None
                    try:
                        cap = cv2.VideoCapture(idx, backend)
                        if cap is not None and cap.isOpened():
                            cands.append({"index": idx, "backend": backend, "backend_name": bname})
                    except Exception:
                        pass
                    finally:
                        if cap is not None:
                            try:
                                cap.release()
                            except Exception:
                                pass
                if cands:
                    cameras.append(
                        {
                            "index": int(cands[0]["index"]),
                            "backend": int(cands[0]["backend"]),
                            "backend_name": cands[0]["backend_name"],
                            "name": f"Camera {idx}",
                            "path": "",
                            "is_virtual": False,
                            "candidates": cands,
                        }
                    )
    except Exception:
        _log_camera_error("list_available_cameras error")
        return []

    with _CAMERA_CACHE_LOCK:
        _CAMERA_CACHE["ts"] = time.monotonic()
        _CAMERA_CACHE["cameras"] = [
            {**c, "candidates": [dict(x) for x in c.get("candidates", [])]} for c in cameras
        ]
        _CAMERA_CACHE["backend_obj_id"] = cur_backend_id

    return cameras


def resolve_gesture_camera(
    settings: Optional[Dict[str, Any]] = None,
    explicit_source: Optional[Union[int, str]] = None,
    cameras: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve saved or explicit camera strictly by identity; never silently switch to another camera."""
    if cameras is None:
        cameras = list_available_cameras()

    if explicit_source is not None and str(explicit_source).strip() != "":
        raw = str(explicit_source).strip()
        if isinstance(explicit_source, int) or raw.isdigit():
            want_idx = int(raw)
            for cam in cameras:
                cands = cam.get("candidates") or []
                if cam.get("index") == want_idx or any(int(c.get("index", -1)) == want_idx for c in cands):
                    return cam
            if not cameras:
                return None
            return None

        low = raw.lower()
        for cam in cameras:
            if cam["name"].lower() == low:
                return cam
        for cam in cameras:
            if low in cam["name"].lower():
                return cam
        return None

    if not cameras:
        return None

    cfg = settings
    if cfg is None:
        try:
            from jarvis.core.settings_store import load_settings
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
        return None

    if saved_idx is not None:
        try:
            want_idx = int(saved_idx)
            want_backend = int(saved_backend) if saved_backend is not None else None
            for cam in cameras:
                cands = cam.get("candidates") or []
                if want_backend is not None and (
                    (cam.get("index") == want_idx and cam.get("backend") == want_backend)
                    or any(int(c.get("index", -1)) == want_idx and c.get("backend") == want_backend for c in cands)
                ):
                    return cam
            for cam in cameras:
                cands = cam.get("candidates") or []
                if cam.get("index") == want_idx or any(int(c.get("index", -1)) == want_idx for c in cands):
                    return cam
        except Exception:
            pass
        return None

    return cameras[0]


def _parse_camera_source(src: Union[int, str]) -> Union[int, str]:
    if isinstance(src, int):
        return src
    s = str(src).strip()
    if s.isdigit():
        return int(s)
    return s


def prepare_mediapipe_frame(frame: np.ndarray, target_width: int = 640) -> np.ndarray:
    """Downscale wide 16:9 frame proportionally (e.g. 1280x720 -> 640x360) without cropping, then convert BGR->RGB."""
    h, w = frame.shape[:2]
    if w > target_width > 0:
        out_w = int(target_width)
        out_h = max(1, int(round(h * (float(out_w) / float(w)))))
        work = cv2.resize(frame, (out_w, out_h), interpolation=cv2.INTER_AREA)
    else:
        work = frame
    return np.ascontiguousarray(cv2.cvtColor(work, cv2.COLOR_BGR2RGB))


_CAPTURE_RES_CANDIDATES: Tuple[Tuple[int, int], ...] = (
    (1280, 720),
    (960, 540),
    (640, 480),
)


def _try_open_candidate_capture(
    idx_or_path: Union[int, str],
    backend: Optional[int],
    is_virtual: bool,
    width: int,
    height: int,
    fps: int,
) -> Optional[cv2.VideoCapture]:
    """Open one exact (index/path, backend) candidate, configure resolution/MJPG safely, and verify cap.read()."""

    def _attempt(configure_stream: bool) -> Tuple[Optional[cv2.VideoCapture], bool]:
        cap: Optional[cv2.VideoCapture] = None
        try:
            if isinstance(idx_or_path, int) and backend is not None:
                cap = cv2.VideoCapture(idx_or_path, int(backend))
            else:
                cap = cv2.VideoCapture(idx_or_path)
        except Exception:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            return None, False

        if cap is None or not cap.isOpened():
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            return None, False

        if configure_stream:
            if not is_virtual:
                try:
                    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
                except Exception:
                    pass
            candidates = [(int(width), int(height))] + [
                pair for pair in _CAPTURE_RES_CANDIDATES if pair != (int(width), int(height))
            ]
            for req_w, req_h in candidates:
                try:
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH, req_w)
                    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, req_h)
                    actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                    actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                    if actual_w >= int(req_w * 0.9) and actual_h >= int(req_h * 0.9):
                        break
                except Exception:
                    break
            try:
                cap.set(cv2.CAP_PROP_FPS, int(fps))
            except Exception:
                pass
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass

        if hasattr(cap, "read"):
            try:
                ok, frame = cap.read()
            except Exception:
                ok, frame = False, None
            if not ok or frame is None:
                try:
                    cap.release()
                except Exception:
                    pass
                return None, True
        return cap, False

    cap, read_failed = _attempt(configure_stream=True)
    if cap is not None:
        return cap
    if read_failed:
        # Setting 1280x720 or custom props broke frame delivery; reopen same candidate at native res
        cap_native, _ = _attempt(configure_stream=False)
        return cap_native
    return None


def _camera_candidates_for_entry(cam_info: Dict[str, Any]) -> List[Dict[str, Any]]:
    cands = list(cam_info.get("candidates") or [])
    if cands:
        return _sort_camera_candidates(str(cam_info.get("name") or ""), cands)
    idx = cam_info.get("index", 0)
    b = cam_info.get("backend")
    return [
        {
            "index": idx,
            "backend": b,
            "backend_name": _infer_backend_name(int(idx) if isinstance(idx, int) else 0, b),
        }
    ]


def open_gesture_camera_checked(
    explicit_source: Optional[Union[int, str, Dict[str, Any]]] = None,
    settings: Optional[Dict[str, Any]] = None,
    width: int = 1280,
    height: int = 720,
    fps: int = 30,
) -> Tuple[Optional[cv2.VideoCapture], Optional[Dict[str, Any]], Optional[str]]:
    """Open all backend candidates of the chosen camera only; never fall back to another camera."""
    if isinstance(explicit_source, dict):
        cam_info: Optional[Dict[str, Any]] = explicit_source
        requested_label = str(cam_info.get("name") or "").strip()
    else:
        requested_label = ""
        if explicit_source is not None and str(explicit_source).strip() != "":
            requested_label = str(explicit_source).strip()
        else:
            cfg = settings
            if cfg is None:
                try:
                    from jarvis.core.settings_store import load_settings
                    cfg = load_settings()
                except Exception:
                    cfg = {}
            requested_label = str((cfg or {}).get("gesture_camera_name") or "").strip()
        cam_info = resolve_gesture_camera(settings=settings, explicit_source=explicit_source)

    if cam_info is None:
        if requested_label:
            return (
                None,
                None,
                f"Could not open '{requested_label}'. Confirm the camera/app is streaming and not locked by another app.",
            )
        return None, None, "No camera detected on this PC."

    cam_name = str(cam_info.get("name") or requested_label or "camera")
    is_virt = bool(cam_info.get("is_virtual", _is_virtual_camera(cam_name)))
    for cand in _camera_candidates_for_entry(cam_info):
        cap = _try_open_candidate_capture(
            idx_or_path=cand.get("index", 0),
            backend=cand.get("backend"),
            is_virtual=is_virt,
            width=width,
            height=height,
            fps=fps,
        )
        if cap is not None:
            chosen = dict(cam_info)
            chosen["index"] = cand.get("index", cam_info.get("index"))
            chosen["backend"] = cand.get("backend", cam_info.get("backend"))
            chosen["backend_name"] = cand.get("backend_name", cam_info.get("backend_name", ""))
            return cap, chosen, None

    return (
        None,
        cam_info,
        f"Could not open '{cam_name}'. Confirm the camera/app is streaming and not locked by another app.",
    )


def _open_gesture_camera(
    source: Optional[Union[int, str, Dict[str, Any]]] = None,
    width: int = 1280,
    height: int = 720,
    fps: int = 30,
) -> Optional[cv2.VideoCapture]:
    cap, _, _ = open_gesture_camera_checked(
        explicit_source=source,
        width=width,
        height=height,
        fps=fps,
    )
    return cap


class HandGestureController:
    """Real-time local MediaPipe Tasks hand-gesture controller for Windows + 3D CAD."""

    def __init__(self, jarvis):
        self.jarvis = jarvis
        cfg = jarvis.config.get("gestures", {})

        self.camera_source: Optional[Union[int, str]] = cfg.get("camera_source") or None
        self._active_camera_name: str = ""
        self._active_camera_index: Optional[int] = None
        raw_cfg_mode = str(cfg.get("mode", "desktop")).lower().strip()
        self.mode: str = "desktop" if raw_cfg_mode in ("", "auto", "off") else raw_cfg_mode
        self.cursor_mode: str = str(cfg.get("cursor_mode", "relative")).lower().strip()
        if self.cursor_mode not in ("relative", "absolute"):
            self.cursor_mode = "relative"
        self.cad_profile: str = str(cfg.get("cad_profile", "onshape")).lower()
        self.media_seek_style: str = "arrows"
        self._enable_onshape: bool = False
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
        self._result_lock = threading.Lock()
        self._latest_result: Any = None
        self._latest_result_ts_ms: int = -1
        self._latest_result_wall: float = 0.0
        self._last_processed_ts_ms: int = -1

        self._sensitivity = "balanced"
        p0 = SENSITIVITY_PRESETS["balanced"]
        self._fx = OneEuroFilter(min_cutoff=p0["min_cutoff"], beta=p0["beta"], d_cutoff=p0["d_cutoff"])
        self._fy = OneEuroFilter(min_cutoff=p0["min_cutoff"], beta=p0["beta"], d_cutoff=p0["d_cutoff"])
        self._fpinch_idx = OneEuroFilter(min_cutoff=1.2, beta=p0["beta"], d_cutoff=1.0)
        self._fpinch_mid = OneEuroFilter(min_cutoff=1.2, beta=p0["beta"], d_cutoff=1.0)
        self._pinch_idx_det = MetricPinchDetector(PINCH_ENGAGE_RATIO, PINCH_RELEASE_RATIO)
        self._pinch_mid_det = MetricPinchDetector(PINCH_ENGAGE_RATIO, PINCH_RELEASE_RATIO)

        self._motion_guard = CursorMotionGuard()
        self._in_zone_prev: bool = False
        self._smoother = LandmarkSmoother(alpha=p0["ema_alpha"])
        self._stabilizer = GestureStabilizer(
            min_consecutive=p0["min_consecutive"],
            cooldown_sec=p0["cooldown_sec"],
        )
        self._cursor_deadzone: float = p0["cursor_deadzone"]
        self._last_cursor_norm: Optional[Tuple[float, float]] = None
        self._rel_clutch_offset: List[float] = [0.0, 0.0]
        self._rel_last_virtual: Optional[Tuple[float, float]] = None
        self._rel_prev_fx: Optional[float] = None
        self._rel_prev_fy: Optional[float] = None
        self._rel_prev_t: Optional[float] = None
        self._rel_subpx: List[float] = [0.0, 0.0]

        self._held_button: Optional[str] = None
        self._held_modifier: Optional[str] = None
        self._idx_pinched = False
        self._mid_pinched = False
        self._anchor_hand_xy: Optional[Tuple[float, float]] = None
        self._anchor_cursor_px: Optional[Tuple[int, int]] = None
        self._prev_scroll_y: Optional[float] = None
        self._wheel_accum: float = 0.0
        self._last_mode_check_ts: float = 0.0
        self._effective_mode: str = "desktop"
        self.current_action_label: str = "IDLE"
        self._active_pose: Optional[str] = None
        self._active_pose_start_t: float = 0.0
        self._fist_hold_consumed: bool = False
        self._pose_cooldowns: Dict[str, float] = {}
        self._victory_anchor_xy: Optional[Tuple[float, float]] = None
        self._victory_axis: Optional[str] = None
        self._victory_prev_y: Optional[float] = None
        self._victory_nav_fired: bool = False
        self.paused: bool = False
        self._entry_frames: int = 0
        self._pinch_idx_streak: int = 0
        self._pinch_mid_streak: int = 0
        self._discrete_pose_label: str = ""
        self._discrete_pose_streak: int = 0
        self._apply_runtime_settings()

    def _apply_runtime_settings(self) -> None:
        sens = "balanced"
        gmode = "desktop"
        cmode = "relative"
        seek_style = "arrows"
        onshape_on = False
        try:
            from jarvis.core.settings_store import load_settings
            s = load_settings()
            onshape_on = bool(s.get("enable_onshape", False))
            cand = str(s.get("gesture_sensitivity") or "balanced").strip().lower()
            if cand in SENSITIVITY_PRESETS:
                sens = cand
            cand_mode = str(s.get("gesture_mode") or "desktop").strip().lower()
            if cand_mode == "cad" and onshape_on:
                gmode = "cad"
            elif cand_mode in ("desktop", "media"):
                gmode = cand_mode
            cand_cmode = str(s.get("gesture_cursor_mode") or "relative").strip().lower()
            if cand_cmode in ("relative", "absolute"):
                cmode = cand_cmode
            cand_seek = str(s.get("gesture_media_seek_style") or "arrows").strip().lower()
            if cand_seek in ("arrows", "tracks"):
                seek_style = cand_seek
        except Exception:
            pass
        self._enable_onshape = onshape_on
        self.mode = gmode
        self.cursor_mode = cmode
        self.media_seek_style = seek_style
        self._sensitivity = sens
        preset = SENSITIVITY_PRESETS[sens]
        self._fx = OneEuroFilter(min_cutoff=preset["min_cutoff"], beta=preset["beta"], d_cutoff=preset["d_cutoff"])
        self._fy = OneEuroFilter(min_cutoff=preset["min_cutoff"], beta=preset["beta"], d_cutoff=preset["d_cutoff"])
        self._fpinch_idx = OneEuroFilter(min_cutoff=1.2, beta=preset["beta"], d_cutoff=1.0)
        self._fpinch_mid = OneEuroFilter(min_cutoff=1.2, beta=preset["beta"], d_cutoff=1.0)
        self._pinch_idx_det.reset()
        self._pinch_mid_det.reset()
        self._motion_guard.reset()
        self._smoother = LandmarkSmoother(alpha=preset["ema_alpha"])
        self._stabilizer = GestureStabilizer(
            min_consecutive=preset["min_consecutive"],
            cooldown_sec=preset["cooldown_sec"],
        )
        self._cursor_deadzone = float(preset["cursor_deadzone"])

    def _reset_filters(self) -> None:
        self._fx.reset()
        self._fy.reset()
        self._fpinch_idx.reset()
        self._fpinch_mid.reset()
        self._pinch_idx_det.reset()
        self._pinch_mid_det.reset()
        self._motion_guard.reset()
        self._in_zone_prev = False
        self._smoother.reset()
        self._stabilizer.reset()
        self._idx_pinched = False
        self._mid_pinched = False
        self._last_cursor_norm = None
        self._rel_clutch_offset = [0.0, 0.0]
        self._rel_last_virtual = None
        self._rel_prev_fx = None
        self._rel_prev_fy = None
        self._rel_prev_t = None
        self._rel_subpx = [0.0, 0.0]
        self._entry_frames = 0
        self._pinch_idx_streak = 0
        self._pinch_mid_streak = 0
        self._discrete_pose_label = ""
        self._discrete_pose_streak = 0
        self._reset_pose_timers()

    def toggle_paused(self) -> bool:
        """Toggle IDLE/PAUSED gesture tracking mode without releasing the camera."""
        self.paused = not self.paused
        if self.paused:
            self._release_all_inputs()
            self._reset_filters()
            self.current_action_label = "IDLE (PAUSED)"
        return self.paused

    def _pause_relative_clutch(self, anchor_xy: Tuple[float, float], ts: Optional[float] = None) -> None:
        """Hold relative virtual offset invariant while hand moves under Open_Palm clutch or freeze."""
        if self._rel_prev_fx is not None and self._rel_prev_fy is not None:
            ref_x, ref_y = self._rel_prev_fx, self._rel_prev_fy
        elif self._rel_last_virtual is not None:
            ref_x, ref_y = self._rel_last_virtual
        else:
            ref_x, ref_y = anchor_xy
        if ts is not None and self.cursor_mode == "relative" and self._fx.t_prev is not None:
            ref_x = self._fx.filter(ref_x, ts)
            ref_y = self._fy.filter(ref_y, ts)
            self._rel_prev_fx = ref_x
            self._rel_prev_fy = ref_y
            self._rel_prev_t = ts
        self._rel_clutch_offset[0] = anchor_xy[0] - ref_x
        self._rel_clutch_offset[1] = anchor_xy[1] - ref_y
        self._rel_last_virtual = (ref_x, ref_y)
        self._rel_subpx = [0.0, 0.0]

    def _reset_pose_timers(self) -> None:
        """Clear pose hold timers and scroll/Victory state without wiping cursor filters."""
        self._active_pose = None
        self._active_pose_start_t = 0.0
        self._fist_hold_consumed = False
        self._prev_scroll_y = None
        self._wheel_accum = 0.0
        self._victory_anchor_xy = None
        self._victory_axis = None
        self._victory_prev_y = None
        self._victory_nav_fired = False

    def _can_fire_timed(self, action_name: str, now: float, cooldown_sec: float) -> bool:
        last = self._pose_cooldowns.get(action_name)
        if last is not None and (now - last) < cooldown_sec:
            return False
        self._pose_cooldowns[action_name] = now
        return True

    def _trigger_voice_hook(self) -> str:
        if self.jarvis is not None and hasattr(self.jarvis, "trigger_gesture_voice_or_barge_in"):
            return str(self.jarvis.trigger_gesture_voice_or_barge_in())
        return "unavailable"

    def set_mode(
        self,
        new_mode: str,
        persist: bool = True,
        broadcast: bool = True,
        mouse_btn_fn: Optional[Callable[[str, bool], None]] = None,
    ) -> str:
        """Switch gesture mode ('desktop', 'media', or 'cad' if Onshape enabled) cleanly."""
        target = (new_mode or "desktop").strip().lower()
        if target == "cad" and not self._enable_onshape:
            target = "desktop"
        if target not in ("desktop", "media", "cad"):
            target = "desktop"

        self._release_all_inputs(mouse_btn_fn=mouse_btn_fn)
        self._reset_pose_timers()
        self._motion_guard.reset()
        self._rel_clutch_offset = [0.0, 0.0]
        self._rel_last_virtual = None
        self._rel_prev_fx = None
        self._rel_prev_fy = None
        self._rel_prev_t = None
        self._rel_subpx = [0.0, 0.0]
        self._idx_pinched = False
        self._mid_pinched = False
        self.mode = target

        if persist:
            try:
                from jarvis.core.settings_store import save_settings
                saved = save_settings({"gesture_mode": target})
                if self.jarvis is not None and isinstance(getattr(self.jarvis, "settings", None), dict):
                    self.jarvis.settings.update(saved)
            except Exception:
                pass

        if broadcast and self.jarvis is not None:
            if hasattr(self.jarvis, "log_and_broadcast"):
                self.jarvis.log_and_broadcast("Gestures", f"Gesture mode switched to {target.upper()}.")
            if hasattr(self.jarvis, "_broadcast_async"):
                self.jarvis._broadcast_async({"type": "gesture_mode_changed", "mode": target})
                try:
                    from jarvis.core.telemetry import get_telemetry_snapshot
                    snap = get_telemetry_snapshot(self.jarvis)
                    self.jarvis._broadcast_async({"type": "telemetry", "data": snap})
                except Exception:
                    pass
        return target

    def _on_gesture_result(self, result: Any, output_image: Any, timestamp_ms: int) -> None:
        _ = output_image
        with self._result_lock:
            self._latest_result = result
            self._latest_result_ts_ms = int(timestamp_ms)
            self._latest_result_wall = time.monotonic()

    @property
    def active(self) -> bool:
        return self._running

    def _release_all_inputs(self, mouse_btn_fn: Optional[Callable[[str, bool], None]] = None):
        btn_fn = mouse_btn_fn or _hw_mouse_button
        if self._held_button:
            try:
                btn_fn(self._held_button, False)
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

    _GESTURE_ALIAS: Dict[str, str] = {
        "Open_Palm": "OPEN_PALM",
        "Closed_Fist": "CLOSED_FIST",
        "Victory": "PEACE",
        "Pointing_Up": "POINTER",
        "Thumb_Up": "THUMB_UP",
        "Thumb_Down": "THUMB_DOWN",
        "ILoveYou": "I_LOVE_YOU",
    }

    def _engage_drag(
        self,
        button: str,
        modifier: Optional[str],
        hand_xy: Tuple[float, float],
        mouse_btn_fn: Optional[Callable[[str, bool], None]] = None,
    ):
        btn_fn = mouse_btn_fn or _hw_mouse_button
        if self._held_button != button or self._held_modifier != modifier:
            self._release_all_inputs(mouse_btn_fn=btn_fn)
            if modifier:
                pyautogui.keyDown(modifier)
                self._held_modifier = modifier
            cx, cy = pyautogui.position()
            self._anchor_cursor_px = (int(cx), int(cy))
            self._anchor_hand_xy = hand_xy
            btn_fn(button, True)
            self._held_button = button

    def process_live_frame(
        self,
        lm2d: list,
        world_lm: Optional[list] = None,
        gestures_cls: Optional[list] = None,
        handedness: Optional[list] = None,
        eff_mode: Optional[str] = None,
        sw: int = 1920,
        sh: int = 1080,
        now: Optional[float] = None,
        mouse_move_fn: Optional[Callable[[int, int], None]] = None,
        mouse_btn_fn: Optional[Callable[[str, bool], None]] = None,
        vk_tap_fn: Optional[Callable[[int], None]] = None,
        wheel_fn: Optional[Callable[[float], None]] = None,
        voice_hook_fn: Optional[Callable[[], Any]] = None,
        mouse_move_rel_fn: Optional[Callable[[int, int], None]] = None,
    ) -> Tuple[str, str]:
        """Run confidence gating, entry warmup, pose/pinch debounce, and pause gate before tracking."""
        if self.paused:
            self._release_all_inputs(mouse_btn_fn=mouse_btn_fn)
            self.current_action_label = "IDLE (PAUSED)"
            return "IDLE (PAUSED)", "- - - -"

        hand_conf = 1.0
        if handedness and handedness[0]:
            hand_conf = float(getattr(handedness[0][0], "score", 1.0) or 1.0)
        if hand_conf < MIN_HAND_CONFIDENCE:
            self._entry_frames = 0
            self._pinch_idx_streak = 0
            self._pinch_mid_streak = 0
            self._discrete_pose_label = ""
            self._discrete_pose_streak = 0
            self.current_action_label = "IDLE (LOW CONFIDENCE)"
            return "IDLE (LOW CONFIDENCE)", "- - - -"

        self._entry_frames += 1
        if self._entry_frames < ENTRY_WARMUP_FRAMES:
            self.current_action_label = "IDLE (STABILIZING)"
            return "IDLE (STABILIZING)", "- - - -"

        neural_label = None
        if gestures_cls and gestures_cls[0]:
            top_cat = gestures_cls[0][0]
            cat_name = str(getattr(top_cat, "category_name", "") or "")
            cat_score = float(getattr(top_cat, "score", 0.0) or 0.0)
            if cat_score >= MIN_HAND_CONFIDENCE and cat_name in self._GESTURE_ALIAS:
                neural_label = self._GESTURE_ALIAS[cat_name]

        if neural_label in ("THUMB_UP", "THUMB_DOWN", "I_LOVE_YOU"):
            if neural_label == self._discrete_pose_label:
                self._discrete_pose_streak += 1
            else:
                self._discrete_pose_label = neural_label
                self._discrete_pose_streak = 1
            if self._discrete_pose_streak < DISCRETE_POSE_CONFIRM_FRAMES:
                self.current_action_label = "IDLE (STABILIZING)"
                return "IDLE (STABILIZING)", "- - - -"
        else:
            self._discrete_pose_label = ""
            self._discrete_pose_streak = 0

        label, flags = self._handle_tracked_hand(
            lm2d=lm2d,
            world_lm=world_lm,
            gestures_cls=gestures_cls,
            handedness=handedness,
            eff_mode=eff_mode,
            sw=sw,
            sh=sh,
            now=now,
            mouse_move_fn=mouse_move_fn,
            mouse_btn_fn=mouse_btn_fn,
            vk_tap_fn=vk_tap_fn,
            wheel_fn=wheel_fn,
            voice_hook_fn=voice_hook_fn,
            mouse_move_rel_fn=mouse_move_rel_fn,
            require_pinch_confirm=True,
        )
        self.current_action_label = label
        return label, flags

    def _handle_tracked_hand(
        self,
        lm2d: list,
        world_lm: Optional[list] = None,
        gestures_cls: Optional[list] = None,
        handedness: Optional[list] = None,
        eff_mode: Optional[str] = None,
        sw: int = 1920,
        sh: int = 1080,
        now: Optional[float] = None,
        mouse_move_fn: Optional[Callable[[int, int], None]] = None,
        mouse_btn_fn: Optional[Callable[[str, bool], None]] = None,
        vk_tap_fn: Optional[Callable[[int], None]] = None,
        wheel_fn: Optional[Callable[[float], None]] = None,
        voice_hook_fn: Optional[Callable[[], Any]] = None,
        mouse_move_rel_fn: Optional[Callable[[int, int], None]] = None,
        require_pinch_confirm: bool = False,
    ) -> Tuple[str, str]:
        """Process one tracked hand frame without resetting smooth filters on pose/click transitions."""
        ts = time.monotonic() if now is None else float(now)
        move_fn = mouse_move_fn or _hw_mouse_move
        move_rel_fn = mouse_move_rel_fn or _hw_mouse_move_rel
        btn_fn = mouse_btn_fn or _hw_mouse_button
        vk_fn = vk_tap_fn or send_vk_tap
        emit_wheel = wheel_fn or (lambda delta: self._emit_wheel_smooth(delta, ctrl_zoom=False))
        voice_fn = voice_hook_fn or self._trigger_voice_hook
        active_mode = (eff_mode if eff_mode is not None else self._detect_effective_mode(ts)).lower()

        hand_conf = 1.0
        if handedness and handedness[0]:
            hand_conf = float(getattr(handedness[0][0], "score", 1.0) or 1.0)

        # Gate strictly on index_mcp[5] clamped to [0.0, 1.0]; never drop frames for wrist overhang
        anchor_xy = get_cursor_anchor_xy(lm2d)
        self._in_zone_prev = True

        smoothed2d = self._smoother.smooth(lm2d)
        geom = _analyze_hand(smoothed2d, confidence=hand_conf)

        neural_label = None
        if gestures_cls and gestures_cls[0]:
            top_cat = gestures_cls[0][0]
            cat_name = str(getattr(top_cat, "category_name", "") or "")
            cat_score = float(getattr(top_cat, "score", 0.0) or 0.0)
            if cat_score >= MIN_HAND_CONFIDENCE and cat_name in self._GESTURE_ALIAS:
                neural_label = self._GESTURE_ALIAS[cat_name]

        explicit_pointing_up = (neural_label == "POINTER") or (
            neural_label is None and bool(geom.get("idx_only_ext"))
        )

        # Media Mode strictly disables all mouse movement, clicks, and drags
        if active_mode == "media":
            self._idx_pinched = False
            self._mid_pinched = False
            safe_xy = None
            motion_reason = "media_disabled"
            if self._held_button or self._held_modifier:
                self._release_all_inputs(mouse_btn_fn=btn_fn)
            raw_label = neural_label or geom["label"]
            pose_name = "POINTING_UP" if explicit_pointing_up else (
                raw_label if raw_label in _BLOCKING_DESKTOP_POSES else "IDLE"
            )
        else:
            ratio_idx = compute_metric_pinch_ratio(world_lm, 4, 8) if world_lm else geom["pinch_idx_ratio"]
            ratio_mid = compute_metric_pinch_ratio(world_lm, 4, 12) if world_lm else geom["pinch_mid_ratio"]
            raw_idx_pinch = self._pinch_idx_det.update(ratio_idx, ts, self._fpinch_idx)
            raw_mid_pinch = self._pinch_mid_det.update(ratio_mid, ts, self._fpinch_mid)
            if require_pinch_confirm:
                if raw_idx_pinch:
                    self._pinch_idx_streak += 1
                    self._idx_pinched = self._pinch_idx_streak >= PINCH_CONFIRM_FRAMES
                else:
                    self._pinch_idx_streak = 0
                    self._idx_pinched = False
                if raw_mid_pinch:
                    self._pinch_mid_streak += 1
                    self._mid_pinched = self._pinch_mid_streak >= PINCH_CONFIRM_FRAMES
                else:
                    self._pinch_mid_streak = 0
                    self._mid_pinched = False
            else:
                self._idx_pinched = raw_idx_pinch
                self._mid_pinched = raw_mid_pinch

            if self._idx_pinched and ratio_idx is not None and ratio_idx > PINCH_RELEASE_RATIO:
                eff_left_ratio = ratio_idx
            elif ratio_idx is not None and self._pinch_idx_det.last_ratio is not None:
                eff_left_ratio = min(ratio_idx, self._pinch_idx_det.last_ratio)
            else:
                eff_left_ratio = ratio_idx
            eff_right_ratio = (
                min(ratio_mid, self._pinch_mid_det.last_ratio)
                if ratio_mid is not None and self._pinch_mid_det.last_ratio is not None
                else ratio_mid
            )
            safe_xy, motion_reason = self._motion_guard.filter_motion(
                anchor_xy,
                eff_left_ratio,
                eff_right_ratio,
                self._idx_pinched,
                self._mid_pinched,
                ts,
            )

            raw_label = neural_label or geom["label"]
            if neural_label in _BLOCKING_DESKTOP_POSES:
                pose_name = neural_label
            elif self._idx_pinched:
                pose_name = "PINCH_IDX"
            elif self._mid_pinched:
                pose_name = "PINCH_MID"
            else:
                pose_name = raw_label

        finger_flags = (
            f"{'I' if geom['idx_ext'] else '-'}"
            f"{'M' if geom['mid_ext'] else '-'}"
            f"{'R' if geom['rng_ext'] else '-'}"
            f"{'P' if geom['pnk_ext'] else '-'}"
            f" {pose_name[:6]}"
        )

        # Pose transition handling (including Media-mode short Closed_Fist release -> Mute)
        released_action: Optional[str] = None
        if pose_name != self._active_pose:
            prev_pose = self._active_pose
            if (
                prev_pose == "CLOSED_FIST"
                and active_mode == "media"
                and not self._fist_hold_consumed
            ):
                held_for = ts - self._active_pose_start_t
                if FIST_MUTE_MIN_SEC <= held_for <= FIST_MUTE_MAX_SEC:
                    if self._can_fire_timed("media_mute", ts, FIST_MUTE_COOLDOWN_SEC):
                        vk_fn(VK_VOLUME_MUTE)
                        released_action = "MUTE TOGGLED"
            self._active_pose = pose_name
            self._active_pose_start_t = ts
            self._fist_hold_consumed = False
            if prev_pose == "PEACE" and pose_name != "PEACE":
                self._victory_anchor_xy = None
                self._victory_axis = None
                self._victory_prev_y = None
                self._victory_nav_fired = False

        hold_dur = ts - self._active_pose_start_t
        self._stabilizer.update(pose_name, ts)

        # ── SHARED VOICE / VOLUME POSES ───────────────────────────────────────
        if pose_name in _BLOCKING_DESKTOP_POSES and motion_reason != "teleport_blocked":
            self._pause_relative_clutch(anchor_xy, ts=ts)

        if pose_name == "I_LOVE_YOU":
            if active_mode != "media":
                self._release_all_inputs(mouse_btn_fn=btn_fn)
            if hold_dur >= VOICE_HOLD_SEC and self._can_fire_timed("gesture_voice_hook", ts, VOICE_COOLDOWN_SEC):
                voice_res = str(voice_fn() or "")
                return ("BARGE-IN (STOPPED)" if voice_res == "stop_speaking" else "VOICE LISTENING"), finger_flags
            return "ILOVEYOU (HOLD FOR VOICE)", finger_flags

        if pose_name in ("THUMB_UP", "THUMB_DOWN"):
            if active_mode != "media":
                self._release_all_inputs(mouse_btn_fn=btn_fn)
            if hold_dur >= VOLUME_HOLD_SEC and self._can_fire_timed("volume_repeat", ts, VOLUME_REPEAT_SEC):
                vk_fn(VK_VOLUME_UP if pose_name == "THUMB_UP" else VK_VOLUME_DOWN)
                return ("VOLUME UP" if pose_name == "THUMB_UP" else "VOLUME DOWN"), finger_flags
            return ("VOL UP (HOLD)" if pose_name == "THUMB_UP" else "VOL DOWN (HOLD)"), finger_flags

        # ── MEDIA MODE (ZERO CURSOR / CLICK / DRAG) ───────────────────────────
        if active_mode == "media":
            if pose_name == "OPEN_PALM":
                if hold_dur >= MEDIA_PLAY_HOLD_SEC and self._can_fire_timed("media_play_pause", ts, MEDIA_PLAY_COOLDOWN_SEC):
                    vk_fn(VK_MEDIA_PLAY_PAUSE)
                    return "PLAY / PAUSE", finger_flags
                return released_action or "OPEN PALM (PLAY/PAUSE)", finger_flags

            if pose_name == "PEACE":
                if hold_dur >= MEDIA_SEEK_HOLD_SEC and self._can_fire_timed("media_seek", ts, MEDIA_SEEK_COOLDOWN_SEC):
                    if self.media_seek_style == "tracks":
                        vk_fn(VK_MEDIA_NEXT_TRACK)
                        return "NEXT TRACK", finger_flags
                    vk_fn(VK_RIGHT)
                    return "SEEK FORWARD", finger_flags
                return released_action or "VICTORY (SEEK FWD)", finger_flags

            if pose_name == "POINTING_UP":
                if hold_dur >= MEDIA_SEEK_HOLD_SEC and self._can_fire_timed("media_seek", ts, MEDIA_SEEK_COOLDOWN_SEC):
                    if self.media_seek_style == "tracks":
                        vk_fn(VK_MEDIA_PREV_TRACK)
                        return "PREV TRACK", finger_flags
                    vk_fn(VK_LEFT)
                    return "SEEK BACK", finger_flags
                return released_action or "POINT UP (SEEK BACK)", finger_flags

            if pose_name == "CLOSED_FIST":
                if (
                    hold_dur >= FIST_MODE_HOLD_SEC
                    and not self._fist_hold_consumed
                    and self._can_fire_timed("mode_cycle", ts, FIST_MODE_COOLDOWN_SEC)
                ):
                    self._fist_hold_consumed = True
                    self.set_mode("desktop", mouse_btn_fn=btn_fn)
                    return "MODE -> DESKTOP", finger_flags
                return "FIST (SHORT=MUTE / HOLD=DESKTOP)", finger_flags

            return released_action or "MEDIA IDLE (NO CURSOR)", finger_flags

        # ── DESKTOP / CAD MODE ────────────────────────────────────────────────
        # 1. OPEN PALM = SAFE CLUTCH (freeze cursor & release held buttons immediately)
        if pose_name == "OPEN_PALM":
            self._release_all_inputs(mouse_btn_fn=btn_fn)
            return ("CLUTCH (PAUSED)" if hold_dur >= OPEN_PALM_CLUTCH_SEC else "OPEN PALM (FREEZE)"), finger_flags

        # 2. CLOSED FIST = CAD 3D ORBIT (when cad) OR HOLD >= 0.85s TO CYCLE MODE
        if pose_name == "CLOSED_FIST":
            palm_xy = geom["palm_xy"]
            if active_mode == "cad":
                prof = CAD_PROFILES.get(self.cad_profile, CAD_PROFILES["onshape"])
                btn, mod = prof["orbit"]
                self._engage_drag(btn, mod, palm_xy, mouse_btn_fn=btn_fn)
                if self._anchor_hand_xy and self._anchor_cursor_px:
                    dx = (palm_xy[0] - self._anchor_hand_xy[0]) * sw * self.orbit_sensitivity
                    dy = (palm_xy[1] - self._anchor_hand_xy[1]) * sh * self.orbit_sensitivity
                    tx = int(max(5, min(sw - 6, self._anchor_cursor_px[0] + dx)))
                    ty = int(max(5, min(sh - 6, self._anchor_cursor_px[1] + dy)))
                    move_fn(tx, ty)
                return "3D ORBIT", finger_flags
            self._release_all_inputs(mouse_btn_fn=btn_fn)
            if (
                hold_dur >= FIST_MODE_HOLD_SEC
                and not self._fist_hold_consumed
                and self._can_fire_timed("mode_cycle", ts, FIST_MODE_COOLDOWN_SEC)
            ):
                self._fist_hold_consumed = True
                order = ("desktop", "media", "cad") if self._enable_onshape else ("desktop", "media")
                cur_idx = order.index(active_mode) if active_mode in order else 0
                next_mode = order[(cur_idx + 1) % len(order)]
                self.set_mode(next_mode, mouse_btn_fn=btn_fn)
                return f"MODE -> {next_mode.upper()}", finger_flags
            return "FIST (HOLD FOR MODE)", finger_flags

        # 3. VICTORY / PEACE = AXIS-LOCKED SCROLL / BROWSER BACK-FORWARD (Desktop) OR 1-HAND ZOOM (CAD)
        if pose_name == "PEACE" and not self._idx_pinched and not self._mid_pinched:
            if self._held_button or self._held_modifier:
                self._release_all_inputs(mouse_btn_fn=btn_fn)
            cur_xy = geom["palm_xy"]
            if active_mode == "cad":
                if self._prev_scroll_y is not None:
                    dy = self._prev_scroll_y - cur_xy[1]
                    if abs(dy) > self._cursor_deadzone:
                        emit_wheel(dy * self.scroll_sensitivity)
                        action_label = "1-HAND ZOOM"
                    else:
                        action_label = "PEACE READY"
                else:
                    action_label = "PEACE LOCKED"
                self._prev_scroll_y = cur_xy[1]
                return action_label, finger_flags

            if hold_dur < VICTORY_STABILITY_SEC:
                return "VICTORY (HOLD)", finger_flags
            if self._victory_anchor_xy is None:
                self._victory_anchor_xy = cur_xy
                self._victory_axis = None
                self._victory_prev_y = cur_xy[1]
                self._victory_nav_fired = False
                return "VICTORY ANCHORED", finger_flags

            dx = cur_xy[0] - self._victory_anchor_xy[0]
            dy = cur_xy[1] - self._victory_anchor_xy[1]
            if self._victory_axis is None and max(abs(dx), abs(dy)) >= VICTORY_AXIS_DEADZONE:
                self._victory_axis = "vertical" if abs(dy) >= abs(dx) else "horizontal"

            if self._victory_axis == "vertical":
                step_dy = (self._victory_prev_y - cur_xy[1]) if self._victory_prev_y is not None else 0.0
                self._victory_prev_y = cur_xy[1]
                if abs(step_dy) > self._cursor_deadzone:
                    emit_wheel(step_dy * self.scroll_sensitivity)
                return "VICTORY SCROLL (VERTICAL)", finger_flags

            if self._victory_axis == "horizontal":
                if not self._victory_nav_fired and self._can_fire_timed("victory_browser_nav", ts, VICTORY_NAV_COOLDOWN_SEC):
                    vk_fn(VK_BROWSER_FORWARD if dx > 0 else VK_BROWSER_BACK)
                    self._victory_nav_fired = True
                    return ("BROWSER FORWARD" if dx > 0 else "BROWSER BACK"), finger_flags
                return "VICTORY HORIZONTAL (DONE)", finger_flags

            return "VICTORY READY", finger_flags

        # 4. MIDDLE PINCH = 3D PAN (CAD) OR RIGHT CLICK (Desktop — clicks strictly at current OS cursor)
        if self._mid_pinched and not self._idx_pinched:
            self._prev_scroll_y = None
            if active_mode == "cad":
                prof = CAD_PROFILES.get(self.cad_profile, CAD_PROFILES["onshape"])
                btn, mod = prof["pan"]
                self._engage_drag(btn, mod, geom["palm_xy"], mouse_btn_fn=btn_fn)
                if self._anchor_hand_xy and self._anchor_cursor_px:
                    dx = (geom["palm_xy"][0] - self._anchor_hand_xy[0]) * sw * self.pan_sensitivity
                    dy = (geom["palm_xy"][1] - self._anchor_hand_xy[1]) * sh * self.pan_sensitivity
                    tx = int(max(5, min(sw - 6, self._anchor_cursor_px[0] + dx)))
                    ty = int(max(5, min(sh - 6, self._anchor_cursor_px[1] + dy)))
                    move_fn(tx, ty)
                return "3D PAN", finger_flags
            self._release_all_inputs(mouse_btn_fn=btn_fn)
            if self._stabilizer.can_trigger("right_click", ts):
                btn_fn("right", True)
                btn_fn("right", False)
            return "RIGHT CLICK", finger_flags

        # 5. KNUCKLE POINTER + 3D METRIC LEFT PINCH CLICK/DRAG (frozen pre-pinch, tap, and 150ms post-click)
        self._prev_scroll_y = None
        self._wheel_accum = 0.0
        if safe_xy is not None:
            ax, ay = safe_xy
            if self.cursor_mode == "absolute":
                prev_cur = self._last_cursor_norm
                moved = (
                    prev_cur is None
                    or math.hypot(ax - prev_cur[0], ay - prev_cur[1]) >= self._cursor_deadzone
                )
                if moved:
                    self._last_cursor_norm = (ax, ay)
                    px, py = self._map_to_screen(ax, ay, sw, sh, ts)
                    move_fn(px, py)
            else:
                vx = ax - self._rel_clutch_offset[0]
                vy = ay - self._rel_clutch_offset[1]
                fx_val = self._fx.filter(vx, ts)
                fy_val = self._fy.filter(vy, ts)
                self._rel_last_virtual = (vx, vy)
                if self._rel_prev_fx is None or self._rel_prev_fy is None:
                    self._rel_prev_fx = fx_val
                    self._rel_prev_fy = fy_val
                    self._rel_prev_t = ts
                else:
                    dx_n = fx_val - self._rel_prev_fx
                    dy_n = fy_val - self._rel_prev_fy
                    dist_n = math.hypot(dx_n, dy_n)
                    if dist_n >= RELATIVE_JITTER_DEADZONE:
                        dt = max(1e-3, min(0.15, ts - (self._rel_prev_t or ts)))
                        gain = compute_relative_gain(dist_n / dt)
                        self._rel_subpx[0] += dx_n * sw * gain
                        self._rel_subpx[1] += dy_n * sh * gain
                        step_x = int(math.trunc(self._rel_subpx[0]))
                        step_y = int(math.trunc(self._rel_subpx[1]))
                        self._rel_subpx[0] -= step_x
                        self._rel_subpx[1] -= step_y
                        self._rel_prev_fx = fx_val
                        self._rel_prev_fy = fy_val
                        self._rel_prev_t = ts
                        if step_x != 0 or step_y != 0:
                            move_rel_fn(step_x, step_y)
                    else:
                        self._rel_prev_t = ts
        elif motion_reason != "teleport_blocked":
            self._pause_relative_clutch(anchor_xy, ts=ts)
        if self._idx_pinched:
            if self._held_button != "left" and self._stabilizer.can_trigger("left_drag", ts):
                self._release_all_inputs(mouse_btn_fn=btn_fn)
                btn_fn("left", True)
                self._held_button = "left"
            return ("LEFT DRAG / CLICK" if motion_reason == "drag_move" else "LEFT CLICK (LOCKED)"), finger_flags
        if self._held_button is not None:
            self._release_all_inputs(mouse_btn_fn=btn_fn)
        if motion_reason in ("frozen_left_pre_pinch", "frozen_right_pre_pinch", "frozen_post_click_lock"):
            return "POINTER (FROZEN)", finger_flags
        if motion_reason == "teleport_blocked":
            return "POINTER (SPIKE BLOCKED)", finger_flags
        return "POINTER", finger_flags

    def _detect_effective_mode(self, now: float) -> str:
        _ = now
        cur = str(self.mode or "desktop").strip().lower()
        if cur == "media":
            return "media"
        if cur == "cad" and self._enable_onshape:
            return "cad"
        return "desktop"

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

            requested_src = self.camera_source
            if requested_src is None or str(requested_src).strip() == "":
                try:
                    from jarvis.core.settings_store import load_settings
                    requested_src = str(load_settings().get("gesture_camera_name") or "").strip() or None
                except Exception:
                    requested_src = None

            cam_info = resolve_gesture_camera(explicit_source=requested_src)
            if cam_info is None:
                if requested_src:
                    err_msg = (
                        f"Could not open '{requested_src}'. Confirm the camera/app is streaming and not locked by another app."
                    )
                    if hasattr(self.jarvis, "log_and_broadcast"):
                        self.jarvis.log_and_broadcast("Gestures", err_msg)
                    return {"error": err_msg}
                self.jarvis.log_and_broadcast("Gestures", "No camera detected; hand gestures kept disabled.")
                return {
                    "status": "disabled",
                    "mode": self.mode,
                    "cad_profile": self.cad_profile,
                    "message": "No camera detected; hand gestures disabled.",
                }

            self._active_camera_name = str(cam_info.get("name") or "")
            self._active_camera_index = cam_info.get("index")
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
            self._active_camera_name = ""
            self._active_camera_index = None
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
        mx1, mx2 = ABS_ZONE_MIN, ABS_ZONE_MAX
        my1, my2 = ABS_ZONE_MIN, ABS_ZONE_MAX
        cx = max(0.0, min(1.0, float(nx)))
        cy = max(0.0, min(1.0, float(ny)))
        u = max(0.0, min(1.0, (cx - mx1) / (mx2 - mx1)))
        v = max(0.0, min(1.0, (cy - my1) / (my2 - my1)))
        sx = self._fx.filter(u * max(1, sw - 1), now)
        sy = self._fy.filter(v * max(1, sh - 1), now)
        return int(max(0, min(sw - 1, round(sx)))), int(max(0, min(sh - 1, round(sy))))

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
        scale = max(0.55, float(w) / 960.0)
        bar_h = max(52, int(round(62 * scale)))
        box_min = ABS_ZONE_MIN if self.cursor_mode == "absolute" else ACTIVE_ZONE_MIN
        box_max = ABS_ZONE_MAX if self.cursor_mode == "absolute" else ACTIVE_ZONE_MAX
        cv2.rectangle(
            frame,
            (int(w * box_min), int(h * box_min)),
            (int(w * box_max), int(h * box_max)),
            (56, 189, 248),
            max(1, int(round(2 * scale))),
        )
        for lm in hands_landmarks:
            pts = [(int(p.x * w), int(p.y * h)) for p in lm]
            for a, b in HAND_EDGES:
                cv2.line(frame, pts[a], pts[b], (56, 189, 248), max(1, int(round(2 * scale))), cv2.LINE_AA)
            for idx, pt in enumerate(pts):
                col = (34, 197, 94) if idx in (4, 8, 12) else (226, 232, 240)
                rad = max(3, int(round((5 if idx in (4, 8, 12) else 3) * scale)))
                cv2.circle(frame, pt, rad, col, -1, cv2.LINE_AA)

        cv2.rectangle(frame, (0, 0), (w, bar_h), (7, 11, 18), -1)
        mode_tag = f"{mode_label.upper()} ({self.cad_profile})" if mode_label == "cad" else mode_label.upper()
        top_txt = f"{mode_tag} | {action_label} | {int(fps)} FPS"
        keys_hint = "M=Mode P=CAD-App Q=Quit" if self._enable_onshape else "M=Mode Q=Quit"
        bot_txt = f"Zone:[{finger_flags}] | Keys: {keys_hint}"
        cv2.putText(frame, top_txt, (12, int(round(24 * scale))), cv2.FONT_HERSHEY_SIMPLEX, 0.62 * scale, (56, 189, 248), 1, cv2.LINE_AA)
        cv2.putText(frame, bot_txt, (12, int(round(48 * scale))), cv2.FONT_HERSHEY_SIMPLEX, 0.50 * scale, (148, 163, 184), 1, cv2.LINE_AA)

    def _run_loop(self):
        import mediapipe as mp
        from mediapipe.tasks import python as mp_python
        from mediapipe.tasks.python import vision as mp_vision

        cap = None
        recognizer = None
        window_name = "JARVIS // Hand Control"
        preview_created = False

        try:
            model_bytes = _get_gesture_model_bytes()
            options = mp_vision.GestureRecognizerOptions(
                base_options=mp_python.BaseOptions(model_asset_buffer=model_bytes),
                running_mode=mp_vision.RunningMode.LIVE_STREAM,
                num_hands=1,
                min_hand_detection_confidence=MIN_HAND_CONFIDENCE,
                min_hand_presence_confidence=MIN_HAND_CONFIDENCE,
                min_tracking_confidence=MIN_HAND_CONFIDENCE,
                result_callback=self._on_gesture_result,
            )
            recognizer = mp_vision.GestureRecognizer.create_from_options(options)

            cam_info = resolve_gesture_camera(explicit_source=self.camera_source)
            cap, chosen_cam, open_err = open_gesture_camera_checked(
                explicit_source=self.camera_source,
                width=1280,
                height=720,
                fps=30,
            )
            if chosen_cam is not None:
                cam_info = chosen_cam
                self._active_camera_name = str(chosen_cam.get("name") or "")
                self._active_camera_index = chosen_cam.get("index")
            if cap is None:
                self._start_error = open_err or (
                    f"Could not open '{(cam_info or {}).get('name') or 'camera'}'. "
                    "Confirm the camera/app is streaming and not locked by another app."
                )
                self._running = False
                if hasattr(self.jarvis, "log_and_broadcast"):
                    self.jarvis.log_and_broadcast("Gestures", self._start_error)
                self._ready_event.set()
                return

            with self._result_lock:
                self._latest_result = None
                self._latest_result_ts_ms = -1
                self._latest_result_wall = 0.0
                self._last_processed_ts_ms = -1

            self._ready_event.set()
            sw, sh = _get_screen_size()
            last_ts_ms = 0
            fps_ema = 30.0
            prev_frame_t = time.monotonic()
            last_hand_seen_t = 0.0
            self._in_zone_prev = False
            action_label = "IDLE"
            finger_flags = "- - - -"
            draw_hands: list = []

            while not self._stop_event.is_set():
                ok, frame = cap.read()
                if not ok or frame is None:
                    time.sleep(0.01)
                    continue

                if self.mirror_feed:
                    frame = cv2.flip(frame, 1)

                now = time.monotonic()
                dt = max(1e-4, now - prev_frame_t)
                prev_frame_t = now
                fps_ema = 0.85 * fps_ema + 0.15 * (1.0 / dt)

                ts_ms = next_monotonic_timestamp_ms(last_ts_ms, now_s=now)
                last_ts_ms = ts_ms

                rgb = prepare_mediapipe_frame(frame, target_width=640)
                mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
                recognizer.recognize_async(mp_img, ts_ms)

                with self._result_lock:
                    res = self._latest_result
                    res_ts_ms = self._latest_result_ts_ms

                eff_mode = self._detect_effective_mode(now)
                has_new = res is not None and res_ts_ms != self._last_processed_ts_ms

                if has_new:
                    self._last_processed_ts_ms = res_ts_ms
                    hands2d = getattr(res, "hand_landmarks", None) or []
                    hands3d = getattr(res, "hand_world_landmarks", None) or []
                    gestures_cls = getattr(res, "gestures", None) or []
                    handedness = getattr(res, "handedness", None) or []

                    if not hands2d:
                        draw_hands = []
                        if last_hand_seen_t > 0.0 and (now - last_hand_seen_t) > HAND_LOSS_PAUSE_SEC:
                            self._release_all_inputs()
                            self._reset_filters()
                            action_label = "PAUSED (NO HAND)"
                            finger_flags = "- - - -"
                    else:
                        last_hand_seen_t = now
                        lm2d = hands2d[0]
                        draw_hands = [lm2d]
                        world_lm = hands3d[0] if hands3d else None
                        action_label, finger_flags = self.process_live_frame(
                            lm2d=lm2d,
                            world_lm=world_lm,
                            gestures_cls=gestures_cls,
                            handedness=handedness,
                            eff_mode=eff_mode,
                            sw=sw,
                            sh=sh,
                            now=now,
                        )
                elif last_hand_seen_t > 0.0 and (now - last_hand_seen_t) > HAND_LOSS_PAUSE_SEC:
                    draw_hands = []
                    self._release_all_inputs()
                    self._reset_filters()
                    action_label = "PAUSED (NO HAND)"

                self.current_action_label = action_label

                if self.show_preview:
                    fh, fw = frame.shape[:2]
                    disp_w = 960
                    disp_h = max(1, int(round(fh * (float(disp_w) / float(max(1, fw))))))
                    preview_img = cv2.resize(frame, (disp_w, disp_h), interpolation=cv2.INTER_AREA)
                    self._draw_overlay(preview_img, draw_hands, eff_mode, action_label, finger_flags, fps_ema)
                    if not preview_created:
                        preview_created = True
                        try:
                            cv2.namedWindow(window_name, cv2.WINDOW_NORMAL | cv2.WINDOW_KEEPRATIO)
                            cv2.resizeWindow(window_name, 960, 540)
                            cv2.setWindowProperty(window_name, cv2.WND_PROP_TOPMOST, 1)
                        except Exception:
                            pass
                    cv2.imshow(window_name, preview_img)
                    key = cv2.waitKey(1) & 0xFF
                    if key == 27 or key == ord("q"):
                        self._stop_event.set()
                        break
                    elif key in (ord("m"), ord("M")):
                        order = ("desktop", "media", "cad") if self._enable_onshape else ("desktop", "media")
                        cur_i = order.index(self.mode) if self.mode in order else 0
                        self.set_mode(order[(cur_i + 1) % len(order)])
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
            self._active_camera_name = ""
            self._active_camera_index = None
            self._release_all_inputs()
            if recognizer is not None:
                try:
                    recognizer.close()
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
        mode: str = "desktop",
        show_preview: bool = True,
        camera_source: str = "",
    ) -> Dict[str, Any]:
        """Turns 60 FPS local hand-gesture Desktop/Media/CAD control ON or OFF (0 API tokens)."""
        if enable:
            src = camera_source.strip() if camera_source else None
            return controller.start(mode=mode, show_preview=show_preview, camera_source=src)
        return controller.stop()

    def set_gesture_mode(mode: str = "desktop", cad_profile: str = "") -> Dict[str, Any]:
        """Switches active hand-gesture mode ('desktop', 'media', or 'cad') and CAD mouse profile."""
        m = mode.strip().lower()
        if m in ("desktop", "media", "cad"):
            controller.set_mode(m)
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