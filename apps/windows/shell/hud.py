"""
hud.py — Frameless Dual-Mode Hybrid PyWebView desktop shell for Jarvis.

Supports three window modes over the same WebView2 instance:
  - "pill"      : Ambient floating bar (380x56, always-on-top, top/bottom center)
  - "drawer"    : Quick command palette (560x480, always-on-top, anchored to pill)
  - "workspace" : Full editorial workspace (1100x740 resizable, normal z-order)

Loads the UI from http://127.0.0.1:8000/ (same origin as the backend) and
persists normal workspace geometry in DATA_DIR / "window_state.json".
"""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, Dict, List, Optional, Tuple
import urllib.request

import webview

if not getattr(sys, "frozen", False):
    _PROJECT_ROOT = Path(__file__).resolve().parents[3]
    if str(_PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(_PROJECT_ROOT))

# Run deferred Factory Reset wipe before opening any log file handler, DB, Vault, or WebView2
# (skip when launched as a --hud child managed by the backend process).
if __name__ == "__main__":
    if "--hud" not in sys.argv and os.environ.get("JARVIS_BACKEND_MANAGED", "").strip() != "1":
        try:
            from jarvis.core.reset import apply_pending_factory_reset as _apply_pending_reset
            _apply_pending_reset()
        except Exception as _exc:
            sys.stderr.write(f"[HUD] Pending factory reset failed: {_exc}\n")

from jarvis import __version__ as APP_VERSION
from jarvis.core.paths import APP_DIR, DATA_DIR, LOG_DIR

if sys.stdout is None or sys.stderr is None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _hud_log = open(LOG_DIR / "hud_boot.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _hud_log
    if sys.stderr is None:
        sys.stderr = _hud_log

SERVER_HOST = "127.0.0.1"
SERVER_PORT = 8000
SERVER_ROOT_URL = f"http://{SERVER_HOST}:{SERVER_PORT}/"
SERVER_HUD_URL = "http://127.0.0.1:8000/hud"
CREATE_NO_WINDOW = 0x08000000
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9
HUD_SHOW_EVENT_NAME = r"Local\JarvisHudShowEvent"
HUD_SINGLE_INSTANCE_MUTEX_NAME = r"Local\JarvisHudSingleInstanceMutex"
_ERROR_ALREADY_EXISTS = 183
_WEBVIEW_LOG_HANDLER_TAG = "_jarvis_hud_boot_handler"
_COM_AUDIT_MODULES: Tuple[str, ...] = (
    "pywinauto",
    "comtypes",
    "jarvis.platform.windows.uia",
    "windows_toasts",
    "winrt",
)

# Window geometry specs for the Dual-Mode Hybrid HUD
HUD_MODES: Tuple[str, ...] = ("pill", "drawer", "workspace")

PILL_WIDTH = 380
PILL_HEIGHT = 56
PILL_MARGIN = 18

DRAWER_WIDTH = 560
DRAWER_HEIGHT = 480
DRAWER_GAP = 10

WORKSPACE_WIDTH = 1100
WORKSPACE_HEIGHT = 740
DEFAULT_WIDTH = WORKSPACE_WIDTH
DEFAULT_HEIGHT = WORKSPACE_HEIGHT
MIN_WIDTH = 920
MIN_HEIGHT = 620

COMPACT_WIDTH = DRAWER_WIDTH
COMPACT_HEIGHT = DRAWER_HEIGHT
COMPACT_MIN_WIDTH = DRAWER_WIDTH
COMPACT_MIN_HEIGHT = DRAWER_HEIGHT

MODE_DIMENSIONS: Dict[str, Tuple[int, int]] = {
    "pill": (PILL_WIDTH, PILL_HEIGHT),
    "drawer": (DRAWER_WIDTH, DRAWER_HEIGHT),
    "workspace": (WORKSPACE_WIDTH, WORKSPACE_HEIGHT),
}

# Surface backgrounds synced with apps/windows/ui/app.css (no pure white)
BG_DARK = "#1C1B19"
BG_LIGHT = "#F7F6F2"

# Windows DWM attribute constants
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_USE_IMMERSIVE_DARK_MODE_LEGACY = 19
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2

_STATE_LOCK = threading.Lock()

# Minimal offline splash styled in Warm Off-White / Warm Obsidian with zero external assets
_OFFLINE_HTML = """<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"/>
<style>
  :root{--bg:#F7F6F2;--fg:#1C1B19;--muted:#5F5C55;--dot:#1C1B19;--err:#B4433C;}
  @media (prefers-color-scheme: dark){
    :root{--bg:#1C1B19;--fg:#ECEAE4;--muted:#9E9B93;--dot:#E6E3DC;--err:#DF716A;}
  }
  body{margin:0;height:100vh;padding:24px;box-sizing:border-box;background:var(--bg);color:var(--muted);
  font-family:"Segoe UI Variable","Segoe UI",system-ui,sans-serif;
  display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;text-align:center;}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--dot);
  animation:blink 1.2s ease infinite alternate;}
  .dot.error{background:var(--err);animation:none;}
  @keyframes blink{from{opacity:.3}to{opacity:1}}
  .title{font-size:14px;font-weight:600;color:var(--fg);letter-spacing:-0.01em;}
  .sub{font-size:12px;color:var(--muted);}
  .err{display:none;max-width:560px;margin-top:6px;padding:10px 12px;border-radius:8px;
  border:1px solid rgba(180,67,60,.35);background:rgba(180,67,60,.08);color:var(--err);
  font-size:12px;line-height:1.45;word-break:break-word;}
</style></head>
<body>
  <div class="dot" id="dot"></div>
  <div class="title">Jarvis v1.1.0</div>
  <div class="sub" id="msg">Starting Jarvis...</div>
  <div class="err" id="err"></div>
</body></html>"""


def get_system_theme() -> str:
    """Return 'light' or 'dark' from Windows Registry AppsUseLightTheme."""
    if sys.platform != "win32":
        return "dark"
    try:
        import winreg

        reg_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if int(val) == 1 else "dark"
    except Exception:
        return "dark"


def get_pill_position_setting() -> str:
    """Load persisted pill dock position ('top-center' or 'bottom-center')."""
    try:
        from jarvis.core.settings_store import load_settings

        pos = str(load_settings().get("pill_position") or "top-center").strip().lower()
        return "bottom-center" if pos in ("bottom", "bottom-center", "bottom_center") else "top-center"
    except Exception:
        return "top-center"


def get_window_state_path() -> Path:
    """Resolve DATA_DIR / 'window_state.json' dynamically."""
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    base = Path(override) if override else DATA_DIR
    return base / "window_state.json"


def _screen_rect(scr: Any) -> Dict[str, int]:
    if isinstance(scr, dict):
        return {
            "x": int(scr.get("x", 0)),
            "y": int(scr.get("y", 0)),
            "width": int(scr.get("width", DEFAULT_WIDTH)),
            "height": int(scr.get("height", DEFAULT_HEIGHT)),
        }
    return {
        "x": int(getattr(scr, "x", 0)),
        "y": int(getattr(scr, "y", 0)),
        "width": int(getattr(scr, "width", DEFAULT_WIDTH)),
        "height": int(getattr(scr, "height", DEFAULT_HEIGHT)),
    }


def _get_native_work_area(window: Any) -> Optional[Dict[str, int]]:
    """Query WinForms Screen.WorkingArea in logical pixels when available."""
    try:
        native = getattr(window, "native", None)
        if native is None:
            return None
        from System.Windows.Forms import Screen  # type: ignore

        scr = Screen.FromHandle(native.Handle)
        wa = scr.WorkingArea
        scale = float(getattr(native, "_scale", 1.0) or 1.0)
        return {
            "x": int(round(wa.X / scale)),
            "y": int(round(wa.Y / scale)),
            "width": int(round(wa.Width / scale)),
            "height": int(round(wa.Height / scale)),
        }
    except Exception:
        return None


def _pick_screen_for_point(
    screens: Optional[List[Any]],
    x: Optional[int] = None,
    y: Optional[int] = None,
    width: int = 0,
    height: int = 0,
) -> Dict[str, int]:
    rects = [_screen_rect(s) for s in (screens or [])]
    if not rects:
        return {"x": 0, "y": 0, "width": 1280, "height": 800}
    if x is None or y is None:
        return rects[0]
    cx = x + width // 2
    cy = y + height // 2
    target = rects[0]
    best_area = 0
    for r in rects:
        if r["x"] <= cx < r["x"] + r["width"] and r["y"] <= cy < r["y"] + r["height"]:
            return r
        ix = max(0, min(x + width, r["x"] + r["width"]) - max(x, r["x"]))
        iy = max(0, min(y + height, r["y"] + r["height"]) - max(y, r["y"]))
        area = ix * iy
        if area > best_area:
            best_area = area
            target = r
    return target


def compute_pill_geometry(
    screens: Optional[List[Any]] = None,
    position: str = "top-center",
    *,
    margin: int = PILL_MARGIN,
    work_area: Optional[Dict[str, int]] = None,
) -> Dict[str, int]:
    """Compute centered docked coordinates for the Ambient Pill."""
    pos = "bottom-center" if str(position or "").strip().lower() in ("bottom", "bottom-center", "bottom_center") else "top-center"
    rect = dict(work_area) if work_area else _pick_screen_for_point(screens)
    x = rect["x"] + max(0, (rect["width"] - PILL_WIDTH) // 2)
    if pos == "bottom-center":
        y = rect["y"] + max(0, rect["height"] - PILL_HEIGHT - margin)
    else:
        y = rect["y"] + max(0, margin)
    return {"x": int(x), "y": int(y), "width": PILL_WIDTH, "height": PILL_HEIGHT}


def compute_drawer_geometry(
    screens: Optional[List[Any]] = None,
    pill_x: Optional[int] = None,
    pill_y: Optional[int] = None,
    *,
    position: str = "top-center",
    gap: int = DRAWER_GAP,
    work_area: Optional[Dict[str, int]] = None,
) -> Dict[str, int]:
    """Compute drawer coordinates anchored horizontally to the pill and clamped on-screen."""
    pos = "bottom-center" if str(position or "").strip().lower() in ("bottom", "bottom-center", "bottom_center") else "top-center"
    if pill_x is None or pill_y is None:
        pill = compute_pill_geometry(screens=screens, position=pos, work_area=work_area)
        pill_x = pill["x"]
        pill_y = pill["y"]

    rect = dict(work_area) if work_area else _pick_screen_for_point(screens, pill_x, pill_y, PILL_WIDTH, PILL_HEIGHT)
    pill_cx = pill_x + PILL_WIDTH // 2
    x = pill_cx - DRAWER_WIDTH // 2
    if pos == "bottom-center":
        y = (pill_y + PILL_HEIGHT) - DRAWER_HEIGHT
        if y < rect["y"]:
            y = pill_y - DRAWER_HEIGHT - gap
    else:
        y = pill_y

    max_x = rect["x"] + max(0, rect["width"] - DRAWER_WIDTH)
    max_y = rect["y"] + max(0, rect["height"] - DRAWER_HEIGHT)
    x = max(rect["x"], min(int(x), max_x))
    y = max(rect["y"], min(int(y), max_y))
    return {"x": int(x), "y": int(y), "width": DRAWER_WIDTH, "height": DRAWER_HEIGHT}


def clamp_window_geometry(raw: Optional[Dict[str, Any]], screens: Optional[List[Any]] = None) -> Dict[str, Any]:
    """Normalize and clamp saved workspace window bounds so the window stays on-screen."""
    data = raw if isinstance(raw, dict) else {}
    try:
        width = max(MIN_WIDTH, int(data.get("width") or DEFAULT_WIDTH))
    except (TypeError, ValueError):
        width = DEFAULT_WIDTH
    try:
        height = max(MIN_HEIGHT, int(data.get("height") or DEFAULT_HEIGHT))
    except (TypeError, ValueError):
        height = DEFAULT_HEIGHT

    raw_x = data.get("x")
    raw_y = data.get("y")
    try:
        x = int(raw_x) if raw_x is not None else None
    except (TypeError, ValueError):
        x = None
    try:
        y = int(raw_y) if raw_y is not None else None
    except (TypeError, ValueError):
        y = None

    maximized = bool(data.get("maximized", False))

    rects = [_screen_rect(s) for s in (screens or [])]
    if not rects:
        return {"width": width, "height": height, "x": x, "y": y, "maximized": maximized}

    target = _pick_screen_for_point(screens, x, y, width, height)

    if target["width"] >= MIN_WIDTH:
        width = min(width, target["width"])
    if target["height"] >= MIN_HEIGHT:
        height = min(height, target["height"])

    if x is None or y is None:
        x = target["x"] + max(0, (target["width"] - width) // 2)
        y = target["y"] + max(0, (target["height"] - height) // 2)
    else:
        max_x = target["x"] + max(0, target["width"] - width)
        max_y = target["y"] + max(0, target["height"] - height)
        x = max(target["x"], min(x, max_x))
        y = max(target["y"], min(y, max_y))

    return {"width": width, "height": height, "x": x, "y": y, "maximized": maximized}


def load_window_state(screens: Optional[List[Any]] = None) -> Dict[str, Any]:
    """Load and clamp persisted workspace bounds from DATA_DIR / 'window_state.json'."""
    path = get_window_state_path()
    raw: Optional[Dict[str, Any]] = None
    with _STATE_LOCK:
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except Exception:
                raw = None
    return clamp_window_geometry(raw, screens=screens)


def save_window_state(state: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically persist normal workspace window bounds to DATA_DIR / 'window_state.json'."""
    from jarvis.core.reset import is_factory_resetting
    clean = {
        "width": max(MIN_WIDTH, int(state.get("width") or DEFAULT_WIDTH)),
        "height": max(MIN_HEIGHT, int(state.get("height") or DEFAULT_HEIGHT)),
        "x": int(state["x"]) if state.get("x") is not None else None,
        "y": int(state["y"]) if state.get("y") is not None else None,
        "maximized": bool(state.get("maximized", False)),
    }
    if is_factory_resetting():
        return clean
    path = get_window_state_path()
    with _STATE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(clean, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    return clean


def _get_window_hwnd(window: Any) -> Optional[int]:
    try:
        native = getattr(window, "native", None)
        if native is not None and hasattr(native, "Handle"):
            handle = native.Handle
            return int(handle.ToInt32()) if hasattr(handle, "ToInt32") else int(handle)
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            found = int(windll.user32.FindWindowW(None, str(getattr(window, "title", f"Jarvis v{APP_VERSION}"))))
            return found or None
    except Exception:
        return None
    return None


def apply_window_chrome(window: Any, *, is_dark: Optional[bool] = None) -> bool:
    """Apply native Windows 11 rounded corners and immersive dark/light DWM frame mode."""
    if sys.platform != "win32":
        return False
    try:
        hwnd_val = _get_window_hwnd(window)
        if not hwnd_val:
            return False

        dwmapi = ctypes.windll.dwmapi
        applied = False

        # Native Windows 11 rounded corners (avoids transparent WebView2 black-corner artifacts)
        corner_pref = ctypes.c_int(DWMWCP_ROUND)
        hr_corner = dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(hwnd_val),
            ctypes.c_uint(DWMWA_WINDOW_CORNER_PREFERENCE),
            ctypes.byref(corner_pref),
            ctypes.sizeof(corner_pref),
        )
        if hr_corner == 0:
            applied = True

        dark_flag = (get_system_theme() == "dark") if is_dark is None else bool(is_dark)
        val = ctypes.c_int(1 if dark_flag else 0)
        for attr in (DWMWA_USE_IMMERSIVE_DARK_MODE, DWMWA_USE_IMMERSIVE_DARK_MODE_LEGACY):
            hr = dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd_val),
                ctypes.c_uint(attr),
                ctypes.byref(val),
                ctypes.sizeof(val),
            )
            if hr == 0:
                applied = True
                break
        return applied
    except Exception:
        return False


def apply_dark_titlebar(window: Any) -> bool:
    """Backwards-compatible wrapper applying rounded corners and current system theme."""
    return apply_window_chrome(window, is_dark=(get_system_theme() == "dark"))


def _set_native_back_color(window: Any, hex_color: str) -> None:
    """Update WinForms host BackColor on the UI thread to prevent theme-switch flicker."""
    try:
        native = getattr(window, "native", None)
        if native is None:
            return
        from System import Func, Type  # type: ignore
        from System.Drawing import ColorTranslator  # type: ignore

        def _apply() -> None:
            native.BackColor = ColorTranslator.FromHtml(hex_color)

        if getattr(native, "InvokeRequired", False):
            native.Invoke(Func[Type](_apply))
        else:
            _apply()
    except Exception:
        pass


def _set_native_min_size(window: Any, min_w: int, min_h: int) -> None:
    """Safely update WinForms MinimumSize on the UI thread across pill/drawer/workspace modes."""
    try:
        native = getattr(window, "native", None)
        if native is None:
            return
        from System import Func, Type  # type: ignore
        from System.Drawing import Size  # type: ignore

        def _apply() -> None:
            scale = float(getattr(native, "_scale", 1.0) or 1.0)
            native.MinimumSize = Size(int(min_w * scale), int(min_h * scale))

        if getattr(native, "InvokeRequired", False):
            native.Invoke(Func[Type](_apply))
        else:
            _apply()
    except Exception:
        pass


def _apply_native_maximized_bounds(window: Any) -> None:
    """Constrain frameless maximize bounds to the active monitor WorkingArea (preserves taskbar)."""
    try:
        native = getattr(window, "native", None)
        if native is None:
            return
        from System import Func, Type  # type: ignore
        from System.Drawing import Rectangle  # type: ignore
        from System.Windows.Forms import Screen  # type: ignore

        def _apply() -> None:
            wa = Screen.FromHandle(native.Handle).WorkingArea
            native.MaximizedBounds = Rectangle(wa.X, wa.Y, wa.Width, wa.Height)

        if getattr(native, "InvokeRequired", False):
            native.Invoke(Func[Type](_apply))
        else:
            _apply()
    except Exception:
        pass


class HudApi:
    """JS-to-Python bridge exposed on window.pywebview.api."""

    def __init__(self, initial_state: Optional[Dict[str, Any]] = None, session_token: str = "") -> None:
        self._mode: str = "workspace"
        self._on_top: bool = False
        self._compact: bool = False
        self._fullscreen: bool = False
        self._hidden: bool = False
        self._session_token = str(session_token or "").strip()
        self._normal_state: Dict[str, Any] = dict(
            initial_state
            or {
                "width": WORKSPACE_WIDTH,
                "height": WORKSPACE_HEIGHT,
                "x": None,
                "y": None,
                "maximized": False,
            }
        )
        self._is_maximized: bool = bool(self._normal_state.get("maximized", False))
        self._is_minimized: bool = False
        self._pill_pos: Optional[Tuple[int, int]] = None
        self._save_timer: Optional[threading.Timer] = None
        self._lock = threading.Lock()
        self._win: Any = None

    def clear_webview_data(self) -> bool:
        """Clear WebView2 localStorage, sessionStorage, caches, IndexedDB, and cookies before reset."""
        win = self._window()
        if win is None:
            return False
        ok = True
        try:
            win.evaluate_js(
                "try { localStorage.clear(); } catch (e) {} "
                "try { sessionStorage.clear(); } catch (e) {} "
                "try { if (window.caches && caches.keys) { caches.keys().then(function(ks){ ks.forEach(function(k){ caches.delete(k); }); }); } } catch (e) {} "
                "try { if (window.indexedDB && indexedDB.databases) { indexedDB.databases().then(function(dbs){ dbs.forEach(function(d){ if (d && d.name) indexedDB.deleteDatabase(d.name); }); }); } } catch (e) {}"
            )
        except Exception:
            ok = False
        clear_cookies = getattr(win, "clear_cookies", None)
        if callable(clear_cookies):
            try:
                clear_cookies()
            except Exception:
                ok = False
        return ok

    def get_session_token(self) -> str:
        """Return the ephemeral per-launch HUD session token."""
        return self._session_token

    def attach_window(self, win: Any) -> None:
        self._win = win

    def _window(self) -> Any:
        win = getattr(self, "_win", None)
        if win is not None:
            return win
        return webview.windows[0] if webview.windows else None

    def _get_screens(self) -> List[Any]:
        try:
            return list(webview.screens) if webview.screens else []
        except Exception:
            return []

    def get_system_theme(self) -> str:
        """Return 'dark' or 'light' from Windows Registry."""
        return get_system_theme()

    def apply_theme_chrome(self, theme: str = "auto") -> bool:
        """Sync Windows DWM frame mode and host background color with active UI theme."""
        norm = str(theme or "auto").strip().lower()
        resolved = get_system_theme() if norm == "auto" else ("light" if norm == "light" else "dark")
        win = self._window()
        if win is None:
            return False
        _set_native_back_color(win, BG_LIGHT if resolved == "light" else BG_DARK)
        return apply_window_chrome(win, is_dark=(resolved == "dark"))

    def get_hud_mode(self) -> Dict[str, Any]:
        return {
            "mode": self._mode,
            "compact": self._mode != "workspace",
            "fullscreen": self._fullscreen,
            "maximized": self._is_maximized,
            "on_top": self._mode in ("pill", "drawer") or self._on_top,
            "hidden": self._hidden,
            "pill_position": get_pill_position_setting(),
        }

    def get_window_mode(self) -> Dict[str, Any]:
        return self.get_hud_mode()

    def _capture_workspace_state(self, win: Any) -> None:
        try:
            if not self._is_maximized and not self._is_minimized:
                cur_w, cur_h = int(win.width), int(win.height)
                cur_x, cur_y = int(win.x), int(win.y)
                if cur_w >= MIN_WIDTH and cur_h >= MIN_HEIGHT and cur_x > -10000 and cur_y > -10000:
                    self._normal_state.update({"width": cur_w, "height": cur_h, "x": cur_x, "y": cur_y})
            self._normal_state["maximized"] = self._is_maximized
            save_window_state(self._normal_state)
        except Exception:
            pass

    def _exit_maximized_or_fullscreen(self, win: Any) -> None:
        if self._fullscreen:
            self.toggle_fullscreen()
        if self._is_maximized:
            try:
                win.restore()
                self._is_maximized = False
            except Exception:
                pass

    def set_hud_mode(self, mode: str) -> Dict[str, Any]:
        """Switch HUD between 'pill' (380x56), 'drawer' (560x480), and 'workspace' (1100x740)."""
        target = str(mode or "").strip().lower()
        if target not in HUD_MODES:
            return {
                "ok": False,
                "error": f"Invalid HUD mode '{mode}'. Expected one of: {', '.join(HUD_MODES)}.",
                "mode": self._mode,
            }

        prev_mode = self._mode
        win = self._window()
        screens = self._get_screens()
        work_area = _get_native_work_area(win) if win is not None else None
        dock_pos = get_pill_position_setting()

        if prev_mode == "workspace" and target != "workspace" and win is not None:
            self._capture_workspace_state(win)

        if target == "pill":
            if win is not None:
                self._exit_maximized_or_fullscreen(win)
                if prev_mode == "pill":
                    try:
                        px, py = int(win.x), int(win.y)
                        if px > -10000 and py > -10000:
                            self._pill_pos = (px, py)
                    except Exception:
                        pass
            if self._pill_pos is not None:
                tx, ty = self._pill_pos
                pill_rect = _pick_screen_for_point(screens, tx, ty, PILL_WIDTH, PILL_HEIGHT)
                rect = work_area or pill_rect
                tx = max(rect["x"], min(tx, rect["x"] + max(0, rect["width"] - PILL_WIDTH)))
                ty = max(rect["y"], min(ty, rect["y"] + max(0, rect["height"] - PILL_HEIGHT)))
            else:
                geom = compute_pill_geometry(screens=screens, position=dock_pos, work_area=work_area)
                tx, ty = geom["x"], geom["y"]
                self._pill_pos = (tx, ty)

            self._mode = "pill"
            self._compact = True
            self._on_top = True
            if win is not None:
                _set_native_min_size(win, PILL_WIDTH, PILL_HEIGHT)
                win.on_top = True
                try:
                    win.resize(PILL_WIDTH, PILL_HEIGHT)
                    win.move(tx, ty)
                except Exception:
                    pass
                apply_window_chrome(win)
            return {
                "ok": True,
                "mode": "pill",
                "width": PILL_WIDTH,
                "height": PILL_HEIGHT,
                "x": tx,
                "y": ty,
                "on_top": True,
                "pill_position": dock_pos,
            }

        if target == "drawer":
            if prev_mode == "pill" and win is not None:
                try:
                    px, py = int(win.x), int(win.y)
                    if px > -10000 and py > -10000:
                        self._pill_pos = (px, py)
                except Exception:
                    pass

            if self._pill_pos is None:
                pill_geom = compute_pill_geometry(screens=screens, position=dock_pos, work_area=work_area)
                self._pill_pos = (pill_geom["x"], pill_geom["y"])

            if win is not None:
                self._exit_maximized_or_fullscreen(win)

            drawer_geom = compute_drawer_geometry(
                screens=screens,
                pill_x=self._pill_pos[0],
                pill_y=self._pill_pos[1],
                position=dock_pos,
                work_area=work_area,
            )
            tx, ty = drawer_geom["x"], drawer_geom["y"]

            self._mode = "drawer"
            self._compact = True
            self._on_top = True
            if win is not None:
                _set_native_min_size(win, DRAWER_WIDTH, DRAWER_HEIGHT)
                win.on_top = True
                try:
                    win.resize(DRAWER_WIDTH, DRAWER_HEIGHT)
                    win.move(tx, ty)
                except Exception:
                    pass
                apply_window_chrome(win)
            return {
                "ok": True,
                "mode": "drawer",
                "width": DRAWER_WIDTH,
                "height": DRAWER_HEIGHT,
                "x": tx,
                "y": ty,
                "on_top": True,
                "pill_position": dock_pos,
            }

        # target == "workspace"
        self._mode = "workspace"
        self._compact = False
        self._on_top = False
        restored = clamp_window_geometry(self._normal_state, screens=screens)
        self._is_maximized = bool(restored.get("maximized", False))
        if win is not None:
            win.on_top = False
            _set_native_min_size(win, MIN_WIDTH, MIN_HEIGHT)
            try:
                win.resize(restored["width"], restored["height"])
                if restored.get("x") is not None and restored.get("y") is not None:
                    win.move(restored["x"], restored["y"])
                if restored.get("maximized"):
                    _apply_native_maximized_bounds(win)
                    win.maximize()
            except Exception:
                pass
            apply_window_chrome(win)
        return {
            "ok": True,
            "mode": "workspace",
            "width": restored["width"],
            "height": restored["height"],
            "x": restored.get("x"),
            "y": restored.get("y"),
            "on_top": False,
            "maximized": self._is_maximized,
        }

    def recenter_pill(self) -> Dict[str, Any]:
        """Snap the pill (or anchored drawer) back to top-center / bottom-center."""
        win = self._window()
        screens = self._get_screens()
        work_area = _get_native_work_area(win) if win is not None else None
        dock_pos = get_pill_position_setting()
        pill_geom = compute_pill_geometry(screens=screens, position=dock_pos, work_area=work_area)
        self._pill_pos = (pill_geom["x"], pill_geom["y"])

        if self._mode == "pill":
            tx, ty = pill_geom["x"], pill_geom["y"]
            if win is not None:
                try:
                    win.move(tx, ty)
                except Exception:
                    pass
            return {"ok": True, "mode": "pill", "x": tx, "y": ty, "pill_position": dock_pos}

        if self._mode == "drawer":
            d_geom = compute_drawer_geometry(
                screens=screens,
                pill_x=pill_geom["x"],
                pill_y=pill_geom["y"],
                position=dock_pos,
                work_area=work_area,
            )
            if win is not None:
                try:
                    win.move(d_geom["x"], d_geom["y"])
                except Exception:
                    pass
            return {"ok": True, "mode": "drawer", "x": d_geom["x"], "y": d_geom["y"], "pill_position": dock_pos}

        return {"ok": True, "mode": self._mode, "x": pill_geom["x"], "y": pill_geom["y"], "pill_position": dock_pos}

    def toggle_compact_mode(self) -> Dict[str, Any]:
        """Backwards-compatible toggle between workspace and quick drawer."""
        target = "workspace" if self._mode != "workspace" else "drawer"
        return self.set_hud_mode(target)

    def toggle_on_top(self) -> bool:
        self._on_top = not self._on_top
        win = self._window()
        if win is not None:
            win.on_top = self._on_top
        return self._on_top

    def toggle_fullscreen(self) -> bool:
        win = self._window()
        if win is None:
            return self._fullscreen
        try:
            win.toggle_fullscreen()
            self._fullscreen = not self._fullscreen
        except Exception:
            pass
        return self._fullscreen

    def minimize_window(self) -> Dict[str, Any]:
        win = self._window()
        if win is not None:
            try:
                win.minimize()
                self._is_minimized = True
            except Exception:
                return {"ok": False}
        return {"ok": True}

    def minimize(self) -> None:
        self.minimize_window()

    def toggle_maximize(self) -> Dict[str, Any]:
        if self._mode != "workspace":
            return {"ok": True, "maximized": False, "mode": self._mode}
        win = self._window()
        if win is None:
            self._is_maximized = not self._is_maximized
            return {"ok": True, "maximized": self._is_maximized, "mode": self._mode}
        try:
            if self._is_maximized:
                win.restore()
                self._is_maximized = False
            else:
                self._capture_workspace_state(win)
                _apply_native_maximized_bounds(win)
                win.maximize()
                self._is_maximized = True
            self._normal_state["maximized"] = self._is_maximized
            self._schedule_save()
            return {"ok": True, "maximized": self._is_maximized, "mode": self._mode}
        except Exception:
            return {"ok": False, "maximized": self._is_maximized, "mode": self._mode}

    def resize_window(self, width: int, height: int) -> Dict[str, Any]:
        """Resize frameless workspace window safely within minimum bounds."""
        if self._mode != "workspace" or self._is_maximized:
            return {"ok": False, "mode": self._mode}
        win = self._window()
        if win is None:
            return {"ok": False, "mode": self._mode}
        try:
            w = max(MIN_WIDTH, int(width))
            h = max(MIN_HEIGHT, int(height))
            win.resize(w, h)
            self._normal_state["width"] = w
            self._normal_state["height"] = h
            self._schedule_save()
            return {"ok": True, "width": w, "height": h}
        except Exception:
            return {"ok": False, "mode": self._mode}

    def close_to_tray(self) -> Dict[str, Any]:
        """Hide HUD window to system tray without terminating the backend process."""
        win = self._window()
        if self._mode == "workspace" and win is not None:
            self._capture_workspace_state(win)
        else:
            try:
                save_window_state(self._normal_state)
            except Exception:
                pass
        if win is not None:
            try:
                win.hide()
            except Exception:
                return {"ok": False, "hidden": self._hidden}
        self._hidden = True
        return {"ok": True, "hidden": True}

    def show_window(self) -> Dict[str, Any]:
        """Restore a hidden HUD window from the system tray."""
        win = self._window()
        if win is not None:
            try:
                win.show()
                if self._is_minimized:
                    win.restore()
                    self._is_minimized = False
                apply_window_chrome(win)
            except Exception:
                return {"ok": False, "hidden": self._hidden}
        self._hidden = False
        return {"ok": True, "hidden": False}

    def close(self) -> None:
        win = self._window()
        if win is not None:
            win.destroy()

    # ── Geometry persistence callbacks ────────────────────────────
    def _schedule_save(self) -> None:
        with self._lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
            snapshot = dict(self._normal_state)
            self._save_timer = threading.Timer(0.45, lambda: save_window_state(snapshot))
            self._save_timer.daemon = True
            self._save_timer.start()

    def on_resized(self, width: int, height: int) -> None:
        if self._mode != "workspace" or self._fullscreen or self._is_minimized or self._is_maximized:
            return
        if width >= MIN_WIDTH and height >= MIN_HEIGHT:
            self._normal_state["width"] = int(width)
            self._normal_state["height"] = int(height)
            self._schedule_save()

    def on_moved(self, x: int, y: int) -> None:
        if x <= -10000 or y <= -10000:
            return
        if self._mode == "pill":
            self._pill_pos = (int(x), int(y))
            return
        if self._mode != "workspace" or self._fullscreen or self._is_minimized or self._is_maximized:
            return
        self._normal_state["x"] = int(x)
        self._normal_state["y"] = int(y)
        self._schedule_save()

    def on_maximized(self) -> None:
        self._is_minimized = False
        if self._mode == "workspace":
            self._is_maximized = True
            self._normal_state["maximized"] = True
            self._schedule_save()

    def on_minimized(self) -> None:
        self._is_minimized = True

    def on_restored(self) -> None:
        self._is_minimized = False
        if self._mode == "workspace":
            self._is_maximized = False
            self._normal_state["maximized"] = False
            self._schedule_save()

    def flush_state(self) -> None:
        with self._lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
        from jarvis.core.reset import is_factory_resetting
        if is_factory_resetting():
            return
        if self._mode == "workspace":
            try:
                win = self._window()
                if win is not None and not self._is_minimized and not self._is_maximized:
                    cur_w, cur_h = int(win.width), int(win.height)
                    cur_x, cur_y = int(win.x), int(win.y)
                    if cur_w >= MIN_WIDTH and cur_h >= MIN_HEIGHT and cur_x > -10000 and cur_y > -10000:
                        self._normal_state.update({"width": cur_w, "height": cur_h, "x": cur_x, "y": cur_y})
            except Exception:
                pass
        try:
            save_window_state(self._normal_state)
        except Exception:
            pass


def _start_show_event_watcher(api: HudApi, stop_evt: threading.Event) -> Optional[int]:
    """Listen on Local\\JarvisHudShowEvent so tray 'Open HUD' reveals a hidden window."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        h_event = kernel32.CreateEventW(None, False, False, HUD_SHOW_EVENT_NAME)
        if not h_event:
            return None

        def _watch() -> None:
            WAIT_OBJECT_0 = 0
            while not stop_evt.is_set():
                res = kernel32.WaitForSingleObject(wintypes.HANDLE(h_event), 400)
                if res == WAIT_OBJECT_0 and not stop_evt.is_set():
                    api.show_window()

        t = threading.Thread(target=_watch, daemon=True, name="hud-show-watcher")
        t.start()
        return int(h_event)
    except Exception:
        return None


def _resolve_data_dir() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    if override:
        return Path(override)
    from jarvis.core import paths

    return Path(paths.DATA_DIR)


def _resolve_hud_boot_log_path() -> Path:
    return _resolve_data_dir() / "logs" / "hud_boot.log"


def _resolve_webview2_storage_dir() -> Path:
    return _resolve_data_dir() / "webview2_cache"


def _redact_text(text: str) -> str:
    try:
        from jarvis.security.secrets_manager import redact_secrets

        return redact_secrets(text)
    except Exception:
        return text


def _log_hud_boot(message: str) -> None:
    """Append a timestamped, flushed diagnostic line to logs/hud_boot.log."""
    try:
        log_path = _resolve_hud_boot_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        clean = _redact_text(str(message)).rstrip("\r\n")
        line = f"[{stamp}] [pid={os.getpid()}] {clean}\n"
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
    except Exception:
        pass


def _log_hud_error(tb_text: str, label: str = "HUD error") -> None:
    """Append redacted traceback to DATA_DIR / 'hud_error.log', 'crash.log', and 'logs/hud_boot.log'."""
    redacted = _redact_text(tb_text)
    try:
        data_dir = _resolve_data_dir()
        data_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        entry = f"\n[{stamp}] {label}:\n{redacted}"
        if not entry.endswith("\n"):
            entry += "\n"
        for fname in ("hud_error.log", "crash.log"):
            with open(data_dir / fname, "a", encoding="utf-8") as f:
                f.write(entry)
                f.flush()
    except Exception:
        pass
    _log_hud_boot(f"{label}: {redacted}")


class _HudBootLogHandler(logging.Handler):
    """Route pywebview / WebView2 diagnostics into logs/hud_boot.log under --noconsole."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            if record.levelno >= logging.ERROR:
                _log_hud_error(msg + "\n", label=f"pywebview {record.levelname}")
            else:
                _log_hud_boot(f"[pywebview:{record.levelname}] {msg}")
        except Exception:
            pass


def _attach_pywebview_boot_logger() -> None:
    """Ensure pywebview logger always writes to logs/hud_boot.log without duplicates."""
    pw_logger = logging.getLogger("pywebview")
    if pw_logger.level == logging.NOTSET or pw_logger.level > logging.INFO:
        pw_logger.setLevel(logging.INFO)
    for h in pw_logger.handlers:
        if getattr(h, _WEBVIEW_LOG_HANDLER_TAG, False):
            return
    handler = _HudBootLogHandler()
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    setattr(handler, _WEBVIEW_LOG_HANDLER_TAG, True)
    pw_logger.addHandler(handler)


def _loaded_com_audit_modules() -> List[str]:
    loaded: List[str] = []
    for name in _COM_AUDIT_MODULES:
        if name in sys.modules:
            loaded.append(name)
        elif name == "winrt" and any(m.startswith("winrt.") for m in sys.modules):
            loaded.append("winrt.*")
    return loaded


def _acquire_hud_single_instance_mutex() -> Tuple[bool, Optional[int]]:
    """Acquire Local\\JarvisHudSingleInstanceMutex so two HUD shells never contend on WebView2."""
    if sys.platform != "win32":
        return True, None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.GetLastError.argtypes = []
        kernel32.GetLastError.restype = wintypes.DWORD
        kernel32.SetLastError.argtypes = [wintypes.DWORD]
        kernel32.SetLastError(0)
        handle = kernel32.CreateMutexW(None, False, HUD_SINGLE_INSTANCE_MUTEX_NAME)
        last_err = int(kernel32.GetLastError())
        if not handle:
            return True, None
        if last_err == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(wintypes.HANDLE(handle))
            return False, None
        return True, int(handle)
    except Exception as exc:
        _log_hud_boot(f"HUD mutex check warning: {exc}")
        return True, None


def _signal_existing_hud_window() -> bool:
    """Signal Local\\JarvisHudShowEvent so an already-running HUD window reveals itself."""
    if sys.platform != "win32":
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        EVENT_MODIFY_STATE = 0x0002
        h_ev = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, HUD_SHOW_EVENT_NAME)
        if not h_ev:
            return False
        try:
            return bool(kernel32.SetEvent(h_ev))
        finally:
            kernel32.CloseHandle(h_ev)
    except Exception:
        return False


def _log_webview_runtime_info(win: Any = None) -> None:
    """Log selected pywebview backend, renderer, and CoreWebView2 init status."""
    try:
        guilib_mod = getattr(webview, "guilib", None)
        guilib_name = getattr(guilib_mod, "__name__", None) or str(guilib_mod)
        renderer = getattr(webview, "renderer", None) or getattr(guilib_mod, "renderer", None)
        _log_hud_boot(
            f"pywebview runtime active: guilib={guilib_name}, renderer={renderer}, "
            f"coinit_flags={getattr(sys, 'coinit_flags', None)!r}, "
            f"com_modules={_loaded_com_audit_modules()}"
        )
    except Exception as exc:
        _log_hud_boot(f"pywebview runtime log warning: {exc}")
    if win is not None:
        _attach_webview2_init_logger(win)


def _attach_webview2_init_logger(win: Any) -> None:
    """Best-effort hook on WebView2 CoreWebView2InitializationCompleted for silent-freeze visibility."""
    try:
        native = getattr(win, "native", None)
        browser = getattr(native, "browser", None) if native is not None else None
        wv = getattr(browser, "webview", None) if browser is not None else None
        if wv is None or getattr(wv, "_jarvis_init_logged", False):
            return

        def _on_init_completed(_sender: Any, args: Any) -> None:
            try:
                ok = bool(getattr(args, "IsSuccess", False))
                if ok:
                    _log_hud_boot("WebView2 CoreWebView2InitializationCompleted: IsSuccess=True")
                else:
                    exc = getattr(args, "InitializationException", "unknown error")
                    _log_hud_error(f"WebView2 InitializationException: {exc}\n", label="WebView2 init failed")
            except Exception as hook_exc:
                _log_hud_boot(f"WebView2 init hook error: {hook_exc}")

        wv.CoreWebView2InitializationCompleted += _on_init_completed
        setattr(wv, "_jarvis_init_logged", True)
        core_wv2 = getattr(wv, "CoreWebView2", None)
        if core_wv2 is not None:
            _log_hud_boot("WebView2 CoreWebView2 already initialized.")
    except Exception:
        pass


def _show_splash_error(win: Any, message: str) -> None:
    """Display an explicit startup failure on the splash screen instead of hanging."""
    if win is None:
        return
    try:
        msg_json = json.dumps(str(message))
        js = (
            "(function(){"
            "var d=document.getElementById('dot');"
            "if(d){d.className='dot error';}"
            "var m=document.getElementById('msg');"
            "if(m){m.textContent='Startup failed';}"
            "var e=document.getElementById('err');"
            f"if(e){{e.textContent={msg_json};e.style.display='block';}}"
            "})();"
        )
        win.evaluate_js(js)
    except Exception:
        pass


def _probe_tcp_port(host: str = SERVER_HOST, port: int = SERVER_PORT, timeout: float = 0.2) -> bool:
    """Fast non-blocking TCP accept check against the local backend port."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_http_ready(url: str = SERVER_ROOT_URL, timeout: float = 0.5) -> bool:
    """Return True only when the local backend answers HTTP 200 on ``url``."""
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
            return status == 200
    except Exception:
        return False


def _wait_for_http_ready(
    proc: Optional[subprocess.Popen],
    url: str = SERVER_ROOT_URL,
    timeout_sec: float = 20.0,
    poll_interval: float = 0.15,
) -> bool:
    """Poll ``url`` until it returns HTTP 200 or ``timeout_sec`` expires / child exits."""
    deadline = time.monotonic() + float(timeout_sec)
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return _probe_http_ready(url, timeout=0.3)
        if _probe_http_ready(url, timeout=0.5):
            return True
        time.sleep(float(poll_interval))
    return _probe_http_ready(url, timeout=0.5)


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
        ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _create_kill_on_close_job() -> Optional[int]:
    """Create a Win32 Job Object that kills all assigned child processes when closed."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        h_job = kernel32.CreateJobObjectW(None, None)
        if not h_job:
            return None

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            h_job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            kernel32.CloseHandle(h_job)
            return None
        return int(h_job)
    except Exception as exc:
        _log_hud_error(f"Win32 Job Object creation failed: {exc}\n", label="Job Object warning")
        return None


def _assign_process_to_job(job_handle: Optional[int], proc: subprocess.Popen) -> bool:
    """Attach a spawned Popen process handle to the Win32 Kill-On-Close Job Object."""
    if sys.platform != "win32" or not job_handle or proc is None:
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        proc_handle = getattr(proc, "_handle", None)
        if not proc_handle:
            return False
        return bool(kernel32.AssignProcessToJobObject(wintypes.HANDLE(job_handle), wintypes.HANDLE(int(proc_handle))))
    except Exception as exc:
        _log_hud_error(f"Win32 Job Object assignment failed: {exc}\n", label="Job Object warning")
        return False


def _wait_for_backend_ready(
    proc: Optional[subprocess.Popen],
    host: str = SERVER_HOST,
    port: int = SERVER_PORT,
    timeout_sec: float = 15.0,
    poll_interval: float = 0.1,
) -> bool:
    """Poll 127.0.0.1:<port> via raw TCP socket up to timeout_sec, aborting early if child exits."""
    deadline = time.monotonic() + float(timeout_sec)
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return _probe_tcp_port(host=host, port=port, timeout=0.08)
        if _probe_tcp_port(host=host, port=port, timeout=0.2):
            return True
        time.sleep(float(poll_interval))
    return _probe_tcp_port(host=host, port=port, timeout=0.2)


def _terminate_proc_and_job(proc: Optional[subprocess.Popen], job_handle: Optional[int]) -> None:
    """Explicitly terminate/kill child backend process and close Win32 Job Object handle."""
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        except Exception:
            pass
    if sys.platform == "win32" and job_handle:
        try:
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(job_handle))
        except Exception:
            pass


def _get_python_exe() -> str:
    exe = Path(sys.executable)
    py = exe.with_name("python.exe")
    return str(py) if py.exists() else str(exe)


def _build_backend_launch_spec() -> tuple[List[str], str]:
    """Return command and working directory for launching the headless Jarvis backend."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--backend"], str(Path(sys.executable).resolve().parent)
    return [_get_python_exe(), "-u", str(APP_DIR / "main.py"), "--backend"], str(APP_DIR)


def _run_startup_worker(
    win: Any,
    session_token: str,
    *,
    backend_managed: bool = False,
    set_proc_cb: Optional[Any] = None,
    host: str = SERVER_HOST,
    port: int = SERVER_PORT,
    timeout_sec: float = 15.0,
    poll_interval: float = 0.1,
    require_http: bool = False,
) -> bool:
    """Spawn backend if needed, wait on port/HTTP 200, and transition splash via win.load_url."""
    proc: Optional[subprocess.Popen] = None
    target_url = f"http://{host}:{int(port)}/"
    t_start = time.monotonic()
    _log_webview_runtime_info(win)
    try:
        if not _probe_tcp_port(host=host, port=port, timeout=0.2):
            if not backend_managed:
                backend_cmd, backend_cwd = _build_backend_launch_spec()
                backend_env = dict(os.environ)
                if session_token:
                    backend_env["JARVIS_SESSION_TOKEN"] = session_token
                _log_hud_boot(f"Spawning backend: cmd={backend_cmd} cwd={backend_cwd}")
                job_handle = _create_kill_on_close_job()
                proc = subprocess.Popen(
                    backend_cmd,
                    cwd=backend_cwd,
                    env=backend_env,
                    creationflags=CREATE_NO_WINDOW,
                )
                _assign_process_to_job(job_handle, proc)
                if set_proc_cb is not None:
                    set_proc_cb(proc, job_handle)

            ready = _wait_for_backend_ready(
                proc,
                host=host,
                port=port,
                timeout_sec=timeout_sec,
                poll_interval=poll_interval,
            )
            if not ready:
                if proc is not None and proc.poll() is not None:
                    msg = f"Jarvis backend exited early (code {proc.returncode}). See hud_error.log."
                else:
                    msg = f"Timed out waiting for Jarvis backend on {host}:{port}. See hud_error.log."
                _log_hud_error(msg + "\n", label="HUD startup timeout")
                _show_splash_error(win, msg)
                return False

        if require_http:
            remaining = max(0.5, float(timeout_sec) - (time.monotonic() - t_start))
            _log_hud_boot(f"Waiting for HTTP 200 from {target_url} (timeout={remaining:.1f}s)...")
            http_ok = _wait_for_http_ready(
                proc,
                url=target_url,
                timeout_sec=remaining,
                poll_interval=max(0.05, float(poll_interval)),
            )
            if not http_ok:
                if proc is not None and proc.poll() is not None:
                    msg = f"Jarvis backend exited before HTTP 200 (code {proc.returncode}). See hud_boot.log."
                else:
                    msg = f"Timed out waiting for HTTP 200 from {target_url}. See hud_boot.log."
                _log_hud_error(msg + "\n", label="HUD HTTP readiness timeout")
                _show_splash_error(win, msg)
                return False
            _log_hud_boot(f"HTTP 200 confirmed from {target_url} in {time.monotonic() - t_start:.2f}s.")

        if win is not None:
            # Wait for initial splash load so EdgeChrome.on_webview_ready cannot overwrite load_url.
            loaded_evt = getattr(getattr(win, "events", None), "loaded", None)
            wait_fn = getattr(loaded_evt, "wait", None)
            if callable(wait_fn):
                if not wait_fn(10.0):
                    _log_hud_boot("Warning: initial splash loaded event timed out after 10.0s; attempting load_url anyway.")
            _log_hud_boot(f"Navigating WebView2 to {target_url}")
            win.load_url(target_url)
        return True
    except Exception as exc:
        _log_hud_error(traceback.format_exc(), label="HUD startup worker crash")
        _show_splash_error(win, f"Startup failed: {exc}")
        return False


def _resolve_server_port(default: int = SERVER_PORT) -> int:
    raw = str(os.environ.get("JARVIS_SERVER_PORT", "") or "").strip()
    if raw:
        try:
            val = int(raw)
            if 1 <= val <= 65535:
                return val
        except ValueError:
            pass
    return int(default)


def main() -> None:
    if "--hud" not in sys.argv and os.environ.get("JARVIS_BACKEND_MANAGED", "").strip() != "1":
        try:
            from jarvis.core.reset import apply_pending_factory_reset
            apply_pending_factory_reset()
        except Exception as _exc:
            _log_hud_error(f"Pending factory reset failed: {_exc}\n", label="HUD reset warning")

    _attach_pywebview_boot_logger()
    _log_hud_boot(
        f"HUD boot starting: version={APP_VERSION}, frozen={getattr(sys, 'frozen', False)}, "
        f"coinit_flags={getattr(sys, 'coinit_flags', None)!r}, "
        f"com_modules={_loaded_com_audit_modules()}"
    )

    acquired_hud_mutex, hud_mutex_handle = _acquire_hud_single_instance_mutex()
    if not acquired_hud_mutex:
        _signal_existing_hud_window()
        _log_hud_boot("Another Jarvis HUD instance is already running; signaled foreground and exiting cleanly.")
        return

    webview_storage_path = _resolve_webview2_storage_dir()
    webview_storage_path.mkdir(parents=True, exist_ok=True)
    webview_storage = str(webview_storage_path)
    os.environ["WEBVIEW2_USER_DATA_FOLDER"] = webview_storage
    _log_hud_boot(f"Configured isolated WebView2 storage: {webview_storage}")

    prev_excepthook = sys.excepthook
    prev_thread_excepthook = getattr(threading, "excepthook", None)

    def _hud_excepthook(exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
        tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        _log_hud_error(tb, label="HUD unhandled exception")
        prev_excepthook(exc_type, exc_value, exc_tb)

    def _hud_thread_excepthook(args: Any) -> None:
        tb = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        tname = getattr(getattr(args, "thread", None), "name", "unknown")
        _log_hud_error(tb, label=f"HUD thread exception ({tname})")
        if callable(prev_thread_excepthook):
            prev_thread_excepthook(args)

    sys.excepthook = _hud_excepthook
    if hasattr(threading, "excepthook"):
        threading.excepthook = _hud_thread_excepthook

    core_proc: Optional[subprocess.Popen] = None
    job_handle: Optional[int] = None
    show_event_handle: Optional[int] = None
    stop_watcher = threading.Event()
    cleaned_up = False
    cleanup_lock = threading.Lock()

    def _register_backend(proc: Optional[subprocess.Popen], jh: Optional[int]) -> None:
        nonlocal core_proc, job_handle, cleaned_up
        with cleanup_lock:
            if cleaned_up:
                _terminate_proc_and_job(proc, jh)
                return
            core_proc = proc
            job_handle = jh

    def _cleanup_backend() -> None:
        nonlocal cleaned_up, core_proc, job_handle, show_event_handle
        stop_watcher.set()
        with cleanup_lock:
            if cleaned_up:
                return
            cleaned_up = True
            proc = core_proc
            jh = job_handle
            ev_h = show_event_handle
            core_proc = None
            job_handle = None
            show_event_handle = None
        if sys.platform == "win32" and ev_h:
            try:
                ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(ev_h))
            except Exception:
                pass
        _terminate_proc_and_job(proc, jh)

    atexit.register(_cleanup_backend)

    # Pop immediately so child/grandchild processes never inherit HUD startup env vars
    session_token = (
        os.environ.pop("JARVIS_SESSION_TOKEN", "").strip()
        or os.environ.pop("JARVIS_HUD_TOKEN", "").strip()
    )
    backend_managed = os.environ.pop("JARVIS_BACKEND_MANAGED", "").strip() == "1"
    server_port = _resolve_server_port(SERVER_PORT)
    os.environ.pop("JARVIS_SERVER_PORT", None)
    target_root_url = f"http://{SERVER_HOST}:{server_port}/"
    try:
        already_ready = _probe_tcp_port(port=server_port, timeout=0.2)
        http_ready = _probe_http_ready(target_root_url, timeout=0.4) if already_ready else False
        _log_hud_boot(
            f"Backend probe: port={server_port}, tcp_ready={already_ready}, http_200={http_ready}, "
            f"backend_managed={backend_managed}"
        )
        if not session_token:
            if already_ready:
                from jarvis.security.secrets_manager import read_session_token_file

                session_token = read_session_token_file()
            else:
                session_token = secrets.token_urlsafe(32)

        screens = list(webview.screens) if webview.screens else []
        geom = load_window_state(screens=screens)
        api = HudApi(initial_state=geom, session_token=session_token)
        sys_theme = get_system_theme()
        bg_hex = BG_LIGHT if sys_theme == "light" else BG_DARK

        # Frameless native shell with Windows 11 DWM rounded corners (transparent=False avoids black-corner artifacts)
        common_kwargs: Dict[str, Any] = {
            "title": f"Jarvis v{APP_VERSION}",
            "width": geom["width"],
            "height": geom["height"],
            "x": geom["x"],
            "y": geom["y"],
            "min_size": (MIN_WIDTH, MIN_HEIGHT),
            "resizable": True,
            "frameless": True,
            "easy_drag": False,
            "shadow": True,
            "transparent": False,
            "maximized": bool(geom.get("maximized", False)),
            "on_top": False,
            "background_color": bg_hex,
            "text_select": True,
            "js_api": api,
        }

        if already_ready and http_ready:
            _log_hud_boot(f"Creating HUD window directly on {target_root_url}")
            win = webview.create_window(url=target_root_url, **common_kwargs)
        else:
            _log_hud_boot("Creating HUD splash window while waiting for HTTP 200 readiness.")
            win = webview.create_window(html=_OFFLINE_HTML, **common_kwargs)

        if win is not None:
            api.attach_window(win)
            show_event_handle = _start_show_event_watcher(api, stop_watcher)
            win.events.before_show += lambda: _attach_webview2_init_logger(win)
            win.events.shown += lambda: (
                _attach_webview2_init_logger(win),
                apply_window_chrome(win, is_dark=(get_system_theme() == "dark")),
            )
            win.events.loaded += lambda: _log_hud_boot(f"WebView2 loaded event fired (url={getattr(win, 'original_url', None)}).")
            win.events.resized += api.on_resized
            win.events.moved += api.on_moved
            win.events.maximized += api.on_maximized
            win.events.minimized += api.on_minimized
            win.events.restored += api.on_restored
            win.events.closing += api.flush_state
            win.events.closed += _cleanup_backend

        requested_gui = "edgechromium" if sys.platform == "win32" else None
        _log_hud_boot(
            f"Calling webview.start(gui={requested_gui!r}, storage_path={webview_storage!r}, "
            f"private_mode=False, coinit_flags={getattr(sys, 'coinit_flags', None)!r}, "
            f"com_modules={_loaded_com_audit_modules()})"
        )
        if win is None:
            webview.start(
                gui=requested_gui,
                storage_path=webview_storage,
                private_mode=False,
            )
        elif already_ready and http_ready:
            webview.start(
                func=lambda: _log_webview_runtime_info(win),
                gui=requested_gui,
                storage_path=webview_storage,
                private_mode=False,
            )
        else:
            webview.start(
                func=lambda: _run_startup_worker(
                    win,
                    session_token,
                    backend_managed=(backend_managed or already_ready),
                    set_proc_cb=_register_backend,
                    port=server_port,
                    timeout_sec=25.0,
                    require_http=True,
                ),
                gui=requested_gui,
                storage_path=webview_storage,
                private_mode=False,
            )
        _log_hud_boot("webview.start() exited normally.")
    except Exception:
        _log_hud_error(traceback.format_exc(), label="HUD crash")
    finally:
        sys.excepthook = prev_excepthook
        if hasattr(threading, "excepthook") and callable(prev_thread_excepthook):
            threading.excepthook = prev_thread_excepthook
        _cleanup_backend()
        if sys.platform == "win32" and hud_mutex_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(hud_mutex_handle))
            except Exception:
                pass
        _log_hud_boot("HUD boot lifecycle finished.")


if __name__ == "__main__":
    main()
