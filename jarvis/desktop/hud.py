"""
hud.py — Native resizable Windows 11 PyWebView desktop shell for Jarvis.
Loads the UI from http://127.0.0.1:8000/hud (same origin as the backend)
and persists window geometry in DATA_DIR / "window_state.json".
"""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, Dict, List, Optional

import webview

if not getattr(sys, "frozen", False):
    _PROJECT_ROOT = Path(__file__).resolve().parents[2]
    if str(_PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(_PROJECT_ROOT))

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

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 800
MIN_WIDTH = 920
MIN_HEIGHT = 620
COMPACT_WIDTH = 460
COMPACT_HEIGHT = 640
COMPACT_MIN_WIDTH = 380
COMPACT_MIN_HEIGHT = 500

_STATE_LOCK = threading.Lock()

# Minimal offline splash shown while the backend boots (Python drives window.load_url once TCP opens)
_OFFLINE_HTML = """<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"/>
<style>
  body{margin:0;height:100vh;padding:24px;box-sizing:border-box;background:#131417;color:#8B929E;
  font-family:"Segoe UI Variable Text","Segoe UI",Inter,system-ui,sans-serif;
  display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;text-align:center;}
  .dot{width:8px;height:8px;border-radius:50%;background:#5E6AD2;
  animation:blink 1.2s ease infinite alternate;}
  .dot.error{background:#F87171;animation:none;}
  @keyframes blink{from{opacity:.35}to{opacity:1}}
  .title{font-size:14px;font-weight:600;color:#ECEEF2;letter-spacing:-0.01em;}
  .sub{font-size:12px;color:#8B929E;}
  .err{display:none;max-width:560px;margin-top:6px;padding:10px 12px;border-radius:8px;
  border:1px solid rgba(248,113,113,.35);background:rgba(248,113,113,.08);color:#FCA5A5;
  font-size:12px;line-height:1.45;word-break:break-word;}
</style></head>
<body>
  <div class="dot" id="dot"></div>
  <div class="title">Jarvis</div>
  <div class="sub" id="msg">Starting Jarvis...</div>
  <div class="err" id="err"></div>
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
        """Return the ephemeral per-launch HUD session token."""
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


def _resolve_data_dir() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    if override:
        return Path(override)
    from jarvis.core import paths
    return Path(paths.DATA_DIR)


def _log_hud_error(tb_text: str, label: str = "HUD error") -> None:
    """Append redacted traceback to DATA_DIR / 'hud_error.log' (and 'crash.log')."""
    try:
        from jarvis.security.secrets_manager import redact_secrets

        redacted = redact_secrets(tb_text)
    except Exception:
        redacted = tb_text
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
) -> bool:
    """Spawn backend if needed, wait on local TCP port, and transition splash via win.load_url."""
    proc: Optional[subprocess.Popen] = None
    try:
        if not _probe_tcp_port(host=host, port=port, timeout=0.2):
            if not backend_managed:
                backend_cmd, backend_cwd = _build_backend_launch_spec()
                backend_env = dict(os.environ)
                if session_token:
                    backend_env["JARVIS_SESSION_TOKEN"] = session_token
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

        if win is not None:
            win.load_url(f"http://{host}:{int(port)}/")
        return True
    except Exception as exc:
        _log_hud_error(traceback.format_exc(), label="HUD startup worker crash")
        _show_splash_error(win, f"Startup failed: {exc}")
        return False


def main() -> None:
    core_proc: Optional[subprocess.Popen] = None
    job_handle: Optional[int] = None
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
        nonlocal cleaned_up, core_proc, job_handle
        with cleanup_lock:
            if cleaned_up:
                return
            cleaned_up = True
            proc = core_proc
            jh = job_handle
            core_proc = None
            job_handle = None
        _terminate_proc_and_job(proc, jh)

    atexit.register(_cleanup_backend)

    # Pop immediately so child/grandchild processes never inherit HUD startup env vars
    session_token = (
        os.environ.pop("JARVIS_SESSION_TOKEN", "").strip()
        or os.environ.pop("JARVIS_HUD_TOKEN", "").strip()
    )
    backend_managed = os.environ.pop("JARVIS_BACKEND_MANAGED", "").strip() == "1"
    try:
        already_ready = _probe_tcp_port(timeout=0.2)
        if not session_token:
            if already_ready:
                from jarvis.security.secrets_manager import read_session_token_file
                session_token = read_session_token_file()
            else:
                session_token = secrets.token_urlsafe(32)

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

        if already_ready:
            win = webview.create_window(url=SERVER_ROOT_URL, **common_kwargs)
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
            win.events.closed += _cleanup_backend

        if already_ready or win is None:
            webview.start()
        else:
            webview.start(
                func=lambda: _run_startup_worker(
                    win,
                    session_token,
                    backend_managed=backend_managed,
                    set_proc_cb=_register_backend,
                )
            )
    except Exception:
        _log_hud_error(traceback.format_exc(), label="HUD crash")
    finally:
        _cleanup_backend()


if __name__ == "__main__":
    main()
