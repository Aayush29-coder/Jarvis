"""Strict fallback screen-vision tools for Jarvis's TaskEngine (Phase 4).

Used ONLY as a fallback when Playwright-MCP / Windows UIA cannot inspect an app
(or when the user explicitly asks to look at/click screen visuals):

Risk tiers (registered in ``jarvis.security.permission_broker.TOOL_RISK_TIERS``):
  - AUTO_ALLOW: ``screen_capture``, ``screen_analyze``
  - CONFIRM:    ``screen_click_point``

Safety & TPM invariants:
  - Captures are downscaled to ``<= 1280px`` wide JPEG (default quality ``75``)
    and saved under ``paths.DATA_DIR / "vision_tmp"``.
  - Raw base64 image blobs are NEVER returned from any tool or persisted in
    SQLite ``task_steps.actual_result``.
  - Temporary capture files are tracked per manager and deleted on task
    completion/teardown via ``VisionToolsManager.close()``, with a bounded
    rolling retention limit as a safety net.
  - ``screen_click_point`` reuses existing ``pywinauto.mouse`` (or DPI-aware
    Win32 ``ctypes``) and verifies that ``window_title_re`` is still visible
    and focused before clicking so focus shifts never misclick.
"""

from __future__ import annotations

import base64
import ctypes
import io
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from jarvis.core import paths
from jarvis.engine.checkpoint_store import CheckpointStore, strip_base64_blobs
from jarvis.engine.interactions_client import (
    DEFAULT_API_TIER,
    DEFAULT_STEP_TIMEOUT_S,
    EXECUTOR_CHAIN,
    InteractionsClient,
    build_multimodal_input,
    estimate_interaction_cost_usd,
    extract_interaction_text,
    extract_usage_metrics,
    get_chains_for_tier,
    is_auth_error,
    is_daily_quota_error,
    is_failover_error,
    is_model_access_error,
    normalize_service_tier,
    parse_structured_output,
    resolve_api_tier,
)
from jarvis.security.secrets_manager import redact_secrets

logger = logging.getLogger(__name__)

VISION_SAFE_READ_TOOLS: Tuple[str, ...] = (
    "screen_capture",
    "screen_analyze",
)
VISION_MUTATION_TOOLS: Tuple[str, ...] = (
    "screen_click_point",
)
VISION_TOOL_NAMES: Tuple[str, ...] = VISION_SAFE_READ_TOOLS + VISION_MUTATION_TOOLS

DEFAULT_MAX_WIDTH = 1280
MAX_ALLOWED_WIDTH = 1280
MIN_ALLOWED_WIDTH = 64
DEFAULT_JPEG_QUALITY = 75
MIN_JPEG_QUALITY = 20
MAX_JPEG_QUALITY = 95
DEFAULT_VISION_TMP_RETENTION = 10
_VALID_MOUSE_BUTTONS = frozenset({"left", "right", "middle"})

# Shared regex guarding SQLite & logs against accidental base64 image dumps.
_DPI_INITIALIZED = False


class ScreenAnalysisOutput(BaseModel):
    """Structured multimodal UI analysis result returned by ``screen_analyze``."""

    description: str = Field(..., min_length=1)
    found: bool = Field(default=True)
    image_x: Optional[int] = Field(default=None)
    image_y: Optional[int] = Field(default=None)
    element_label: str = Field(default="")
    confidence: str = Field(default="")


def get_vision_tmp_dir() -> Path:
    """Resolve temporary capture folder under ``JARVIS_DATA_DIR`` / ``paths.DATA_DIR / 'vision_tmp'``."""
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    base = Path(override) if override else paths.DATA_DIR
    return base / "vision_tmp"


def _ensure_dpi_awareness() -> None:
    """Ensure Per-Monitor DPI awareness on Windows so capture and click pixels match 1:1."""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def cleanup_vision_tmp(
    *,
    tracked_paths: Optional[Sequence[Path]] = None,
    max_files: Optional[int] = None,
    tmp_dir: Optional[Path] = None,
) -> int:
    """Delete tracked temp captures and/or enforce rolling retention in ``vision_tmp``."""
    removed = 0
    if tracked_paths:
        for p in list(tracked_paths):
            try:
                path_obj = Path(p)
                if path_obj.is_file():
                    path_obj.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                pass

    if max_files is not None:
        folder = Path(tmp_dir) if tmp_dir is not None else get_vision_tmp_dir()
        if folder.is_dir():
            cap = max(0, int(max_files))
            try:
                files = sorted(
                    (f for f in folder.iterdir() if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png")),
                    key=lambda f: f.stat().st_mtime_ns,
                )
            except Exception:
                files = []
            excess = len(files) - cap
            for old in files[: max(0, excess)]:
                try:
                    old.unlink(missing_ok=True)
                    removed += 1
                except Exception:
                    pass
    return removed


def _compile_window_regex(window_title_re: str) -> Tuple[Optional[re.Pattern[str]], str]:
    raw = str(window_title_re or "").strip()
    if not raw:
        return None, "Parameter 'window_title_re' must not be empty."
    try:
        return re.compile(raw, re.IGNORECASE), ""
    except re.error as exc:
        return None, f"Invalid regex '{raw}': {exc}"


def _default_window_finder(window_title_re: str) -> Optional[Dict[str, Any]]:
    """Find the first visible, non-minimized top-level window matching ``window_title_re``."""
    if sys.platform != "win32":
        return None
    pattern, _err = _compile_window_regex(window_title_re)
    if pattern is None:
        return None
    _ensure_dpi_awareness()
    try:
        import win32gui  # type: ignore[import-untyped]
    except Exception:
        return None

    matched: List[Dict[str, Any]] = []
    fg_hwnd = 0
    try:
        fg_hwnd = int(win32gui.GetForegroundWindow() or 0)
    except Exception:
        fg_hwnd = 0

    def _enum_cb(hwnd: int, _extra: Any) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
                return True
            title = str(win32gui.GetWindowText(hwnd) or "").strip()
            if not title or not pattern.search(title):
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if right - left <= 1 or bottom - top <= 1:
                return True
            matched.append({
                "hwnd": int(hwnd),
                "title": title,
                "left": int(left),
                "top": int(top),
                "right": int(right),
                "bottom": int(bottom),
                "is_foreground": int(hwnd) == fg_hwnd,
            })
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_enum_cb, None)
    except Exception:
        return None

    if not matched:
        return None
    # Prefer the foreground match if multiple windows match the same title regex.
    for item in matched:
        if item.get("is_foreground"):
            return item
    return matched[0]


def _default_foreground_checker(window_info: Mapping[str, Any]) -> bool:
    """Return True if the specified window handle is still the active foreground window."""
    if sys.platform != "win32":
        return False
    hwnd = int(window_info.get("hwnd") or 0)
    if hwnd <= 0:
        return False
    try:
        import win32gui  # type: ignore[import-untyped]

        return int(win32gui.GetForegroundWindow() or 0) == hwnd
    except Exception:
        return False


def _default_sct_factory() -> Any:
    """Lazy-import ``mss.mss`` and return a screen capture context manager."""
    _ensure_dpi_awareness()
    import mss

    return mss.mss()


def _default_click_fn(x: int, y: int, button: str = "left", double: bool = False) -> None:
    """Click absolute screen coordinates reusing existing ``pywinauto.mouse``."""
    _ensure_dpi_awareness()
    from pywinauto import mouse  # type: ignore[import-untyped]

    if double:
        mouse.double_click(button=button, coords=(int(x), int(y)))
    else:
        mouse.click(button=button, coords=(int(x), int(y)))


def _sct_image_to_pil(sct_img: Any) -> Any:
    """Convert an ``mss`` ScreenShot (or compatible mock) to a Pillow RGB ``Image``."""
    from PIL import Image

    if hasattr(sct_img, "mode") and hasattr(sct_img, "size") and hasattr(sct_img, "resize"):
        return sct_img.convert("RGB")

    size = tuple(sct_img.size)
    if hasattr(sct_img, "bgra") and sct_img.bgra is not None:
        return Image.frombytes("RGB", size, bytes(sct_img.bgra), "raw", "BGRX")
    if hasattr(sct_img, "rgb") and sct_img.rgb is not None:
        return Image.frombytes("RGB", size, bytes(sct_img.rgb))
    raw = getattr(sct_img, "raw", None)
    if raw is not None:
        return Image.frombytes("RGB", size, bytes(raw), "raw", "BGRX")
    raise ValueError("Unsupported screen capture frame format (missing bgra/rgb bytes).")


def _clamp_region_to_bounds(region: Mapping[str, int], bounds: Optional[Mapping[str, Any]]) -> Dict[str, int]:
    left = int(region["left"])
    top = int(region["top"])
    width = max(1, int(region["width"]))
    height = max(1, int(region["height"]))
    if not bounds:
        return {"left": left, "top": top, "width": width, "height": height}

    b_left = int(bounds.get("left", 0))
    b_top = int(bounds.get("top", 0))
    b_right = b_left + int(bounds.get("width", width))
    b_bottom = b_top + int(bounds.get("height", height))

    c_left = max(b_left, min(left, b_right - 1))
    c_top = max(b_top, min(top, b_bottom - 1))
    c_right = max(c_left + 1, min(left + width, b_right))
    c_bottom = max(c_top + 1, min(top + height, b_bottom))
    return {
        "left": c_left,
        "top": c_top,
        "width": c_right - c_left,
        "height": c_bottom - c_top,
    }


def _downscale_to_jpeg(
    pil_img: Any,
    *,
    max_width: int = DEFAULT_MAX_WIDTH,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> Tuple[bytes, int, int, int, int, float, float]:
    """Downscale RGB image to ``<= max_width`` preserving aspect ratio and encode JPEG."""
    from PIL import Image

    eff_max_w = max(MIN_ALLOWED_WIDTH, min(int(max_width or DEFAULT_MAX_WIDTH), MAX_ALLOWED_WIDTH))
    eff_quality = max(MIN_JPEG_QUALITY, min(int(jpeg_quality or DEFAULT_JPEG_QUALITY), MAX_JPEG_QUALITY))

    rgb = pil_img.convert("RGB")
    orig_w, orig_h = rgb.size
    if orig_w <= 0 or orig_h <= 0:
        raise ValueError("Captured screen image has zero dimension.")

    if orig_w > eff_max_w:
        ratio = eff_max_w / float(orig_w)
        new_w = eff_max_w
        new_h = max(1, int(round(orig_h * ratio)))
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
        rgb = rgb.resize((new_w, new_h), resample=resample)
    else:
        new_w, new_h = orig_w, orig_h

    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=eff_quality, optimize=True)
    jpeg_bytes = buf.getvalue()
    scale_x = float(orig_w) / float(new_w)
    scale_y = float(orig_h) / float(new_h)
    return jpeg_bytes, orig_w, orig_h, new_w, new_h, scale_x, scale_y


def _map_image_point_to_screen(
    image_x: int,
    image_y: int,
    capture_meta: Mapping[str, Any],
) -> Tuple[int, int]:
    """Map coordinates inside the downscaled capture image back to real DPI-aware screen pixels."""
    img_w = max(1, int(capture_meta.get("width") or 1))
    img_h = max(1, int(capture_meta.get("height") or 1))
    clamped_x = max(0, min(int(image_x), img_w - 1))
    clamped_y = max(0, min(int(image_y), img_h - 1))
    offset_x = int(capture_meta.get("offset_x") or 0)
    offset_y = int(capture_meta.get("offset_y") or 0)
    scale_x = float(capture_meta.get("scale_x") or 1.0)
    scale_y = float(capture_meta.get("scale_y") or 1.0)
    return int(round(offset_x + clamped_x * scale_x)), int(round(offset_y + clamped_y * scale_y))


class VisionToolsManager:
    """Tracks temporary captures for a task and cleans them up on close()."""

    def __init__(
        self,
        *,
        interactions_client: Optional[InteractionsClient] = None,
        model_chain: Optional[Sequence[str]] = None,
        api_tier: Optional[str] = None,
        service_tier: Optional[str] = None,
        store: Optional[CheckpointStore] = None,
        task_id: Optional[str] = None,
        max_retention: int = DEFAULT_VISION_TMP_RETENTION,
        tmp_dir: Optional[Path] = None,
        sct_factory: Optional[Callable[[], Any]] = None,
        window_finder: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
        foreground_checker: Optional[Callable[[Mapping[str, Any]], bool]] = None,
        click_fn: Optional[Callable[[int, int, str, bool], None]] = None,
    ) -> None:
        self._interactions = interactions_client
        self.api_tier: str = resolve_api_tier(api_tier) if api_tier is not None else DEFAULT_API_TIER
        if service_tier is not None and str(service_tier).strip():
            self.service_tier: Optional[str] = normalize_service_tier(service_tier)
        elif self.api_tier == "paid_priority":
            self.service_tier = "priority"
        else:
            self.service_tier = None
        if model_chain is not None:
            resolved_chain = tuple(dict.fromkeys(str(m).strip() for m in model_chain if str(m).strip()))
        else:
            _p_chain, e_chain = get_chains_for_tier(self.api_tier)
            resolved_chain = e_chain
        self.model_chain: Tuple[str, ...] = resolved_chain or EXECUTOR_CHAIN
        self._store: Optional[CheckpointStore] = store
        self._task_id: Optional[str] = str(task_id).strip() if task_id else None
        self.max_retention = max(0, int(max_retention))
        self._explicit_tmp_dir = Path(tmp_dir) if tmp_dir is not None else None
        self._sct_factory = sct_factory or _default_sct_factory
        self._window_finder = window_finder or _default_window_finder
        self._foreground_checker = foreground_checker or _default_foreground_checker
        self._click_fn = click_fn or _default_click_fn

        self._lock = threading.Lock()
        self._tracked_files: List[Path] = []

    def set_task_context(
        self,
        *,
        task_id: Optional[str] = None,
        store: Optional[CheckpointStore] = None,
    ) -> None:
        """Bind the active task ID / CheckpointStore for token and cost usage recording."""
        with self._lock:
            if task_id is not None:
                self._task_id = str(task_id).strip() or None
            if store is not None:
                self._store = store

    @property
    def tmp_dir(self) -> Path:
        return self._explicit_tmp_dir if self._explicit_tmp_dir is not None else get_vision_tmp_dir()

    def _get_interactions(self) -> InteractionsClient:
        if self._interactions is None:
            self._interactions = InteractionsClient()
        return self._interactions

    def _record_file(self, path: Path) -> None:
        with self._lock:
            self._tracked_files.append(path)
        cleanup_vision_tmp(max_files=self.max_retention, tmp_dir=self.tmp_dir)

    def close(self) -> int:
        """Delete all temporary screenshots created during this manager's lifetime."""
        with self._lock:
            to_remove = list(self._tracked_files)
            self._tracked_files.clear()
        return cleanup_vision_tmp(tracked_paths=to_remove, tmp_dir=self.tmp_dir)

    def screen_capture(
        self,
        window_title_re: Optional[str] = None,
        max_width: int = DEFAULT_MAX_WIDTH,
        jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    ) -> Dict[str, Any]:
        """Capture a window or primary monitor, downscale to <=1280px JPEG, and return metadata only."""
        win_info: Optional[Dict[str, Any]] = None
        if window_title_re is not None and str(window_title_re).strip():
            pattern, err = _compile_window_regex(window_title_re)
            if pattern is None:
                return {"ok": False, "error": err}
            win_info = self._window_finder(str(window_title_re).strip())
            if win_info is None:
                return {
                    "ok": False,
                    "error": f"No visible window matching regex '{window_title_re}'.",
                }

        try:
            with self._sct_factory() as sct:
                monitors = list(getattr(sct, "monitors", []) or [])
                virtual_bounds = monitors[0] if monitors else None
                if win_info is not None:
                    raw_region = {
                        "left": int(win_info["left"]),
                        "top": int(win_info["top"]),
                        "width": max(1, int(win_info["right"]) - int(win_info["left"])),
                        "height": max(1, int(win_info["bottom"]) - int(win_info["top"])),
                    }
                    region = _clamp_region_to_bounds(raw_region, virtual_bounds)
                else:
                    if len(monitors) > 1:
                        mon = monitors[1]
                    elif monitors:
                        mon = monitors[0]
                    else:
                        return {"ok": False, "error": "No monitors reported by screen capture."}
                    region = {
                        "left": int(mon.get("left", 0)),
                        "top": int(mon.get("top", 0)),
                        "width": max(1, int(mon["width"])),
                        "height": max(1, int(mon["height"])),
                    }
                sct_img = sct.grab(region)
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(f"Screen capture failed: {exc}")}

        try:
            pil_img = _sct_image_to_pil(sct_img)
            jpeg_bytes, orig_w, orig_h, new_w, new_h, scale_x, scale_y = _downscale_to_jpeg(
                pil_img,
                max_width=max_width,
                jpeg_quality=jpeg_quality,
            )
            out_dir = self.tmp_dir
            out_dir.mkdir(parents=True, exist_ok=True)
            fname = f"cap_{int(time.time() * 1000)}_{secrets.token_hex(3)}.jpg"
            out_path = out_dir / fname
            out_path.write_bytes(jpeg_bytes)
            self._record_file(out_path)
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(f"Screen capture encoding failed: {exc}")}

        eff_quality = max(MIN_JPEG_QUALITY, min(int(jpeg_quality or DEFAULT_JPEG_QUALITY), MAX_JPEG_QUALITY))
        return {
            "ok": True,
            "path": str(out_path),
            "width": new_w,
            "height": new_h,
            "original_width": orig_w,
            "original_height": orig_h,
            "offset_x": int(region["left"]),
            "offset_y": int(region["top"]),
            "scale_x": round(scale_x, 6),
            "scale_y": round(scale_y, 6),
            "jpeg_quality": eff_quality,
            "size_bytes": len(jpeg_bytes),
            "window_title": str((win_info or {}).get("title") or ""),
            "mime_type": "image/jpeg",
        }

    def screen_analyze(
        self,
        question: str,
        window_title_re: Optional[str] = None,
        max_width: int = DEFAULT_MAX_WIDTH,
        jpeg_quality: int = DEFAULT_JPEG_QUALITY,
    ) -> Dict[str, Any]:
        """Capture the screen/window and analyze it via ``InteractionsClient`` (``EXECUTOR_CHAIN``)."""
        q = str(question or "").strip()
        if not q:
            return {"ok": False, "error": "Parameter 'question' must not be empty."}

        cap = self.screen_capture(
            window_title_re=window_title_re,
            max_width=max_width,
            jpeg_quality=jpeg_quality,
        )
        if not cap.get("ok"):
            return cap

        img_path = Path(str(cap["path"]))
        try:
            jpeg_bytes = img_path.read_bytes()
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(f"Failed reading captured image: {exc}")}

        b64_img = base64.b64encode(jpeg_bytes).decode("ascii")
        prompt_text = (
            f"Image dimensions: {cap['width']}x{cap['height']} pixels (JPEG).\n"
            f"Window: {cap['window_title'] or 'primary monitor'}.\n"
            f"Question / target: {q}\n\n"
            "Describe the visible UI state concisely. If the user asks to locate a UI element "
            "to click, set image_x and image_y to its center pixel coordinates inside the "
            f"[0..{cap['width'] - 1}, 0..{cap['height'] - 1}] image and found=true. "
            "Otherwise leave image_x and image_y null. Return valid JSON matching the schema."
        )
        multimodal_input = build_multimodal_input(
            prompt_text,
            [{"data": b64_img, "mime_type": "image/jpeg"}],
        )
        sys_inst = (
            "You are Jarvis's visual screen fallback inspector. Analyze the screenshot accurately "
            "and never invent elements that are not clearly visible."
        )

        client = self._get_interactions()
        last_err: Optional[Exception] = None
        interaction = None
        used_model = ""
        used_thinking = ""
        used_service_tier: Optional[str] = self.service_tier
        latency_ms = 0

        for model_name in self.model_chain:
            try:
                if hasattr(client, "_create_turn_with_service_tier"):
                    interaction, used_thinking, latency_ms, used_service_tier = client._create_turn_with_service_tier(
                        input_payload=multimodal_input,
                        model=model_name,
                        phase="verify",
                        system_instruction=sys_inst,
                        response_schema=ScreenAnalysisOutput,
                        service_tier=self.service_tier,
                        timeout=DEFAULT_STEP_TIMEOUT_S,
                    )
                else:
                    interaction, used_thinking, latency_ms = client.create_turn(
                        input_payload=multimodal_input,
                        model=model_name,
                        phase="verify",
                        system_instruction=sys_inst,
                        response_schema=ScreenAnalysisOutput,
                        timeout=DEFAULT_STEP_TIMEOUT_S,
                    )
                    used_service_tier = self.service_tier
                used_model = model_name
                break
            except Exception as exc:
                last_err = exc
                if is_auth_error(exc):
                    return {
                        "ok": False,
                        "error": redact_secrets(f"screen_analyze authentication error on {model_name}: {exc}"),
                        "capture": cap,
                    }
                if is_model_access_error(exc) or is_daily_quota_error(exc) or is_failover_error(exc):
                    logger.warning(
                        "screen_analyze failover from '%s': %s",
                        model_name,
                        redact_secrets(str(exc)),
                    )
                    continue
                return {
                    "ok": False,
                    "error": redact_secrets(f"screen_analyze failed on {model_name}: {exc}"),
                    "capture": cap,
                }

        if interaction is None:
            return {
                "ok": False,
                "error": redact_secrets(f"screen_analyze exhausted model chain ({', '.join(self.model_chain)}): {last_err}"),
                "capture": cap,
            }

        usage = extract_usage_metrics(interaction)
        est_cost = estimate_interaction_cost_usd(
            used_model,
            input_tokens=usage["input_tokens"],
            cached_input_tokens=usage["cached_input_tokens"],
            output_tokens=usage["output_tokens"],
            thought_tokens=usage["thought_tokens"],
            service_tier=used_service_tier,
        )
        with self._lock:
            eff_store = self._store
            eff_task_id = self._task_id
        if eff_store is not None and eff_task_id and (
            usage["input_tokens"]
            or usage["cached_input_tokens"]
            or usage["output_tokens"]
            or usage["thought_tokens"]
            or est_cost
        ):
            try:
                eff_store.add_task_usage(
                    eff_task_id,
                    input_tokens=usage["input_tokens"],
                    cached_input_tokens=usage["cached_input_tokens"],
                    output_tokens=usage["output_tokens"] + usage["thought_tokens"],
                    estimated_cost_usd=est_cost,
                )
            except Exception as exc:
                logger.debug("screen_analyze usage accounting failed: %s", redact_secrets(str(exc)))

        raw_text = extract_interaction_text(interaction)
        parsed: Optional[ScreenAnalysisOutput] = None
        try:
            parsed = parse_structured_output(interaction, ScreenAnalysisOutput)
        except Exception:
            try:
                data = json.loads(raw_text) if raw_text.strip().startswith("{") else None
                if isinstance(data, Mapping) and data.get("description"):
                    parsed = ScreenAnalysisOutput.model_validate(data)
            except Exception:
                parsed = None

        if parsed is not None:
            description = redact_secrets(strip_base64_blobs(parsed.description))
            found = bool(parsed.found)
            img_x = parsed.image_x
            img_y = parsed.image_y
            element_label = redact_secrets(str(parsed.element_label or ""))
            confidence = str(parsed.confidence or "")
        else:
            description = redact_secrets(strip_base64_blobs(raw_text))
            if not description:
                return {"ok": False, "error": "screen_analyze returned an empty response.", "capture": cap}
            found = True
            img_x = None
            img_y = None
            element_label = ""
            confidence = ""

        result: Dict[str, Any] = {
            "ok": True,
            "description": description,
            "found": found,
            "element_label": element_label,
            "confidence": confidence,
            "model": used_model,
            "thinking_level": used_thinking,
            "latency_ms": latency_ms,
            "input_tokens": usage["input_tokens"],
            "cached_input_tokens": usage["cached_input_tokens"],
            "output_tokens": usage["output_tokens"],
            "thought_tokens": usage["thought_tokens"],
            "estimated_cost_usd": est_cost,
            "width": cap["width"],
            "height": cap["height"],
            "offset_x": cap["offset_x"],
            "offset_y": cap["offset_y"],
            "scale_x": cap["scale_x"],
            "scale_y": cap["scale_y"],
            "path": cap["path"],
            "window_title": cap["window_title"],
        }
        if img_x is not None and img_y is not None:
            sx, sy = _map_image_point_to_screen(img_x, img_y, cap)
            result["image_x"] = int(img_x)
            result["image_y"] = int(img_y)
            result["x"] = sx
            result["y"] = sy
        return result

    def screen_click_point(
        self,
        x: int,
        y: int,
        description: str,
        window_title_re: Optional[str] = None,
        button: str = "left",
        double: bool = False,
    ) -> Dict[str, Any]:
        """Click an absolute screen coordinate after verifying target window focus when specified."""
        clean_desc = str(description or "").strip()
        if not clean_desc:
            return {"ok": False, "error": "Parameter 'description' must not be empty."}
        btn = str(button or "left").strip().lower()
        if btn not in _VALID_MOUSE_BUTTONS:
            return {"ok": False, "error": f"Invalid button '{button}'. Expected left, right, or middle."}
        try:
            ix = int(round(float(x)))
            iy = int(round(float(y)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "Parameters 'x' and 'y' must be numeric screen coordinates."}

        matched_title = ""
        if window_title_re is not None and str(window_title_re).strip():
            pattern, err = _compile_window_regex(window_title_re)
            if pattern is None:
                return {"ok": False, "error": err}
            win_info = self._window_finder(str(window_title_re).strip())
            if win_info is None:
                return {
                    "ok": False,
                    "error": f"Target window matching '{window_title_re}' is no longer visible; click aborted.",
                }
            if not self._foreground_checker(win_info):
                return {
                    "ok": False,
                    "error": (
                        f"Focus shifted away from window '{win_info.get('title') or window_title_re}'; "
                        "click aborted to prevent misclicking."
                    ),
                }
            left = int(win_info["left"])
            top = int(win_info["top"])
            right = int(win_info["right"])
            bottom = int(win_info["bottom"])
            if not (left <= ix < right and top <= iy < bottom):
                return {
                    "ok": False,
                    "error": (
                        f"Point ({ix}, {iy}) is outside window '{win_info.get('title') or window_title_re}' "
                        f"bounds [{left},{top},{right},{bottom}]; click aborted."
                    ),
                }
            matched_title = str(win_info.get("title") or "")

        try:
            self._click_fn(ix, iy, btn, bool(double))
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(f"screen_click_point failed: {exc}")}

        return {
            "ok": True,
            "x": ix,
            "y": iy,
            "button": btn,
            "double": bool(double),
            "description": redact_secrets(clean_desc),
            "window_title": matched_title,
        }


def build_vision_tool_map(
    manager: Optional[VisionToolsManager] = None,
    *,
    interactions_client: Optional[InteractionsClient] = None,
    model_chain: Optional[Sequence[str]] = None,
    api_tier: Optional[str] = None,
    service_tier: Optional[str] = None,
    store: Optional[CheckpointStore] = None,
    task_id: Optional[str] = None,
    max_retention: int = DEFAULT_VISION_TMP_RETENTION,
    tmp_dir: Optional[Path] = None,
    sct_factory: Optional[Callable[[], Any]] = None,
    window_finder: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
    foreground_checker: Optional[Callable[[Mapping[str, Any]], bool]] = None,
    click_fn: Optional[Callable[[int, int, str, bool], None]] = None,
) -> Dict[str, Callable[..., Dict[str, Any]]]:
    """Build the fallback ``screen_*`` tool map backed by a ``VisionToolsManager``."""
    mgr = manager or VisionToolsManager(
        interactions_client=interactions_client,
        model_chain=model_chain,
        api_tier=api_tier,
        service_tier=service_tier,
        store=store,
        task_id=task_id,
        max_retention=max_retention,
        tmp_dir=tmp_dir,
        sct_factory=sct_factory,
        window_finder=window_finder,
        foreground_checker=foreground_checker,
        click_fn=click_fn,
    )
    return {
        "screen_capture": mgr.screen_capture,
        "screen_analyze": mgr.screen_analyze,
        "screen_click_point": mgr.screen_click_point,
    }


__all__ = [
    "DEFAULT_MAX_WIDTH",
    "DEFAULT_JPEG_QUALITY",
    "DEFAULT_VISION_TMP_RETENTION",
    "VISION_SAFE_READ_TOOLS",
    "VISION_MUTATION_TOOLS",
    "VISION_TOOL_NAMES",
    "ScreenAnalysisOutput",
    "VisionToolsManager",
    "build_vision_tool_map",
    "cleanup_vision_tmp",
    "get_vision_tmp_dir",
    "strip_base64_blobs",
]
