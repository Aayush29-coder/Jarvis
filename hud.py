"""
hud.py — Native resizable Windows 11 PyWebView desktop shell for Jarvis.
Loads the UI from http://127.0.0.1:8000/hud (same origin as the backend)
and persists window geometry in DATA_DIR / "window_state.json".
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, Dict, List, Optional
import urllib.request

import webview

from paths import APP_DIR, DATA_DIR, LOG_DIR

if sys.stdout is None or sys.stderr is None:
    _hud_log = open(LOG_DIR / "hud_boot.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _hud_log
    if sys.stderr is None:
        sys.stderr = _hud_log

SERVER_HUD_URL = "http://127.0.0.1:8000/hud"
CREATE_NO_WINDOW = 0x08000000

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 800
MIN_WIDTH = 920
MIN_HEIGHT = 620
COMPACT_WIDTH = 460
COMPACT_HEIGHT = 640
COMPACT_MIN_WIDTH = 380
COMPACT_MIN_HEIGHT = 500

_STATE_LOCK = threading.Lock()

# Minimal offline splash shown while auto-launching the backend
_OFFLINE_HTML = """<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"/>
<style>
  body{margin:0;height:100vh;background:#131417;color:#8B929E;
  font-family:"Segoe UI Variable Text","Segoe UI",Inter,system-ui,sans-serif;
  display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;}
  .dot{width:8px;height:8px;border-radius:50%;background:#5E6AD2;
  animation:blink 1.2s ease infinite alternate;}
  @keyframes blink{from{opacity:.35}to{opacity:1}}
  .title{font-size:14px;font-weight:600;color:#ECEEF2;letter-spacing:-0.01em;}
  .sub{font-size:12px;color:#8B929E;}
</style></head>
<body>
  <div class="dot"></div>
  <div class="title">Jarvis</div>
  <div class="sub" id="msg">Starting local service...</div>
  <script>
    var t=0;
    function poll(){
      fetch('/hud').then(function(r){if(r.ok)location.replace('/hud');else retry()}).catch(retry);
    }
    function retry(){t=Math.min(t+200,2000);setTimeout(poll,t);}
    poll();
  </script>
</body></html>"""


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


def clamp_window_geometry(raw: Optional[Dict[str, Any]], screens: Optional[List[Any]] = None) -> Dict[str, Any]:
    """Normalize and clamp saved window bounds so the window stays on-screen."""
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

    # Pick the screen containing the saved center, or fall back to primary screen
    target = rects[0]
    if x is not None and y is not None:
        cx = x + width // 2
        cy = y + height // 2
        best_area = 0
        for r in rects:
            if r["x"] <= cx < r["x"] + r["width"] and r["y"] <= cy < r["y"] + r["height"]:
                target = r
                best_area = -1
                break
            ix = max(0, min(x + width, r["x"] + r["width"]) - max(x, r["x"]))
            iy = max(0, min(y + height, r["y"] + r["height"]) - max(y, r["y"]))
            area = ix * iy
            if area > best_area:
                best_area = area
                target = r

    # Cap dimensions to screen bounds if the display is smaller than saved size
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
    """Load and clamp persisted window bounds from DATA_DIR / 'window_state.json'."""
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
    path = get_window_state_path()
    clean = {
        "width": max(MIN_WIDTH, int(state.get("width") or DEFAULT_WIDTH)),
        "height": max(MIN_HEIGHT, int(state.get("height") or DEFAULT_HEIGHT)),
        "x": int(state["x"]) if state.get("x") is not None else None,
        "y": int(state["y"]) if state.get("y") is not None else None,
        "maximized": bool(state.get("maximized", False)),
    }
    with _STATE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(clean, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    return clean


def apply_dark_titlebar(window: Any) -> bool:
    """Enable native Windows 11/10 dark titlebar via DwmSetWindowAttribute."""
    try:
        hwnd_val: Optional[int] = None
        native = getattr(window, "native", None)
        if native is not None and hasattr(native, "Handle"):
            handle = native.Handle
            hwnd_val = int(handle.ToInt32()) if hasattr(handle, "ToInt32") else int(handle)
        if not hwnd_val:
            user32 = getattr(ctypes, "windll", None)
            if user32 is not None:
                hwnd_val = int(user32.user32.FindWindowW(None, str(getattr(window, "title", "Jarvis"))))
        if not hwnd_val:
            return False

        dwmapi = ctypes.windll.dwmapi
        val = ctypes.c_int(1)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win11 / Win10 20H1+), fallback 19
        for attr in (20, 19):
            hr = dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd_val),
                ctypes.c_uint(attr),
                ctypes.byref(val),
                ctypes.sizeof(val),
            )
            if hr == 0:
                return True
    except Exception:
        return False
    return False


def _set_native_min_size(window: Any, min_w: int, min_h: int) -> None:
    """Safely update WinForms MinimumSize on UI thread so compact mode can shrink below 920x620."""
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


class HudApi:
    """Lightweight pywebview JS-bridge for desktop window controls."""

    def __init__(self, initial_state: Optional[Dict[str, Any]] = None, session_token: str = "") -> None:
        self._on_top = False
        self._compact = False
        self._fullscreen = False
        self._session_token = str(session_token or "").strip()
        self._normal_state: Dict[str, Any] = dict(
            initial_state or {"width": DEFAULT_WIDTH, "height": DEFAULT_HEIGHT, "x": None, "y": None, "maximized": False}
        )
        self._is_minimized = False
        self._save_timer: Optional[threading.Timer] = None
        self._lock = threading.Lock()

    def get_session_token(self) -> str:
        """Return the ephemeral per-launch HUD session token (never persisted to disk)."""
        return self._session_token

    def attach_window(self, win: Any) -> None:
        self._win = win

    def _window(self) -> Any:
        win = getattr(self, "_win", None)
        if win is not None:
            return win
        return webview.windows[0] if webview.windows else None

    def get_window_mode(self) -> Dict[str, bool]:
        return {
            "compact": self._compact,
            "fullscreen": self._fullscreen,
            "on_top": self._on_top,
        }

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

    def toggle_compact_mode(self) -> Dict[str, Any]:
        """Switch smoothly between full workspace and compact 460x640 always-on-top side panel."""
        win = self._window()
        if win is None:
            return {"compact": self._compact}

        if not self._compact:
            # Capture normal workspace geometry before shrinking
            try:
                was_max = bool(self._normal_state.get("maximized", False))
                if not was_max and not self._is_minimized:
                    cur_w, cur_h = int(win.width), int(win.height)
                    cur_x, cur_y = int(win.x), int(win.y)
                    if cur_w >= MIN_WIDTH and cur_h >= MIN_HEIGHT:
                        self._normal_state.update({"width": cur_w, "height": cur_h, "x": cur_x, "y": cur_y})
                save_window_state(self._normal_state)
            except Exception:
                pass

            if self._fullscreen:
                self.toggle_fullscreen()
            if self._normal_state.get("maximized"):
                try:
                    win.restore()
                except Exception:
                    pass

            self._compact = True
            _set_native_min_size(win, COMPACT_MIN_WIDTH, COMPACT_MIN_HEIGHT)
            win.on_top = True
            try:
                screens = list(webview.screens) if webview.screens else []
                scr = _screen_rect(screens[0]) if screens else {"x": 0, "y": 0, "width": 1280, "height": 800}
                target_x = scr["x"] + max(0, scr["width"] - COMPACT_WIDTH - 20)
                target_y = scr["y"] + max(0, min(48, scr["height"] - COMPACT_HEIGHT))
                win.resize(COMPACT_WIDTH, COMPACT_HEIGHT)
                win.move(target_x, target_y)
            except Exception:
                pass
            return {"compact": True}

        # Exiting compact mode -> restore workspace bounds
        self._compact = False
        win.on_top = self._on_top
        _set_native_min_size(win, MIN_WIDTH, MIN_HEIGHT)
        try:
            screens = list(webview.screens) if webview.screens else []
            restored = clamp_window_geometry(self._normal_state, screens=screens)
            win.resize(restored["width"], restored["height"])
            if restored.get("x") is not None and restored.get("y") is not None:
                win.move(restored["x"], restored["y"])
            if restored.get("maximized"):
                win.maximize()
        except Exception:
            pass
        return {"compact": False}

    def minimize(self) -> None:
        win = self._window()
        if win is not None:
            win.minimize()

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
        if self._compact or self._fullscreen or self._is_minimized or self._normal_state.get("maximized"):
            return
        if width >= MIN_WIDTH and height >= MIN_HEIGHT:
            self._normal_state["width"] = int(width)
            self._normal_state["height"] = int(height)
            self._schedule_save()

    def on_moved(self, x: int, y: int) -> None:
        if self._compact or self._fullscreen or self._is_minimized or self._normal_state.get("maximized"):
            return
        if x > -10000 and y > -10000:
            self._normal_state["x"] = int(x)
            self._normal_state["y"] = int(y)
            self._schedule_save()

    def on_maximized(self) -> None:
        self._is_minimized = False
        if not self._compact:
            self._normal_state["maximized"] = True
            self._schedule_save()

    def on_minimized(self) -> None:
        self._is_minimized = True

    def on_restored(self) -> None:
        self._is_minimized = False
        if not self._compact:
            self._normal_state["maximized"] = False
            self._schedule_save()

    def flush_state(self) -> None:
        with self._lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
        if not self._compact:
            try:
                win = self._window()
                if win is not None and not self._is_minimized and not self._normal_state.get("maximized"):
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


def _probe_hud(timeout: float = 0.6) -> bool:
    try:
        with urllib.request.urlopen(SERVER_HUD_URL, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _get_python_exe() -> str:
    exe = Path(sys.executable)
    py = exe.with_name("python.exe")
    return str(py) if py.exists() else str(exe)


def main() -> None:
    core_proc = None
    # Pop immediately so child/grandchild processes never inherit the HUD session token
    session_token = (
        os.environ.pop("JARVIS_SESSION_TOKEN", "").strip()
        or os.environ.pop("JARVIS_HUD_TOKEN", "").strip()
    )
    try:
        if not _probe_hud():
            if not session_token:
                session_token = secrets.token_urlsafe(32)
            if getattr(sys, "frozen", False):
                backend_cmd = [sys.executable]
                backend_cwd = str(Path(sys.executable).resolve().parent)
            else:
                backend_cmd = [_get_python_exe(), "-u", str(APP_DIR / "main.py")]
                backend_cwd = str(APP_DIR)
            backend_env = dict(os.environ)
            backend_env["JARVIS_SESSION_TOKEN"] = session_token
            core_proc = subprocess.Popen(
                backend_cmd,
                cwd=backend_cwd,
                env=backend_env,
                creationflags=CREATE_NO_WINDOW,
            )
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if _probe_hud():
                    break
                time.sleep(0.25)

        screens = list(webview.screens) if webview.screens else []
        geom = load_window_state(screens=screens)
        api = HudApi(initial_state=geom, session_token=session_token)

        common_kwargs: Dict[str, Any] = {
            "title": "Jarvis",
            "width": geom["width"],
            "height": geom["height"],
            "x": geom["x"],
            "y": geom["y"],
            "min_size": (MIN_WIDTH, MIN_HEIGHT),
            "resizable": True,
            "frameless": False,
            "maximized": bool(geom.get("maximized", False)),
            "on_top": False,
            "background_color": "#131417",
            "text_select": True,
            "js_api": api,
        }

        if _probe_hud():
            win = webview.create_window(url=SERVER_HUD_URL, **common_kwargs)
        else:
            win = webview.create_window(html=_OFFLINE_HTML, **common_kwargs)

        if win is not None:
            api.attach_window(win)
            win.events.shown += lambda: apply_dark_titlebar(win)
            win.events.resized += api.on_resized
            win.events.moved += api.on_moved
            win.events.maximized += api.on_maximized
            win.events.minimized += api.on_minimized
            win.events.restored += api.on_restored
            win.events.closing += api.flush_state

        webview.start()
    except Exception:
        from secrets_manager import redact_secrets

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tb = redact_secrets(traceback.format_exc())
        for fname in ("hud_error.log", "crash.log"):
            with open(DATA_DIR / fname, "a", encoding="utf-8") as f:
                f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] HUD crash:\n{tb}")
    finally:
        if core_proc and core_proc.poll() is None:
            core_proc.terminate()


if __name__ == "__main__":
    main()
