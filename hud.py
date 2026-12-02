"""
hud.py — Frameless pywebview Live Telemetry HUD launcher for Jarvis.
Loads the HUD from http://127.0.0.1:8000/hud (same origin as the backend)
to eliminate all CORS / fetch-failed errors.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import time
import traceback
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
SERVER_STATUS_URL = "http://127.0.0.1:8000/status"
CREATE_NO_WINDOW = 0x08000000

# Minimal offline splash shown while auto-launching the backend
_OFFLINE_HTML = """<!DOCTYPE html>
<html>
<head><meta charset="UTF-8"/>
<style>
  body{margin:0;height:100vh;background:#0B0B0D;color:#8A8F98;
  font-family:"Segoe UI Variable","Segoe UI",system-ui,sans-serif;
  display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;}
  .dot{width:8px;height:8px;border-radius:50%;background:#F59E0B;
  animation:blink 1.2s ease infinite alternate;}
  @keyframes blink{from{opacity:.3}to{opacity:1}}
  .title{font-size:13px;font-weight:600;color:#EDEDEF;letter-spacing:.3px;}
  .sub{font-size:11px;}
</style></head>
<body>
  <div class="dot"></div>
  <div class="title">Jarvis</div>
  <div class="sub" id="msg">Starting backend — please wait...</div>
  <script>
    var t=0;
    function poll(){
      fetch('/hud').then(function(r){if(r.ok)location.replace('/hud');else retry()}).catch(retry);
    }
    function retry(){t=Math.min(t+200,2000);setTimeout(poll,t);}
    poll();
  </script>
</body></html>"""


class HudApi:
    """Minimal pywebview JS-bridge for frameless window controls."""

    def __init__(self) -> None:
        self._on_top = False

    def toggle_on_top(self) -> bool:
        self._on_top = not self._on_top
        if webview.windows:
            webview.windows[0].on_top = self._on_top
        return self._on_top

    def minimize(self) -> None:
        if webview.windows:
            webview.windows[0].minimize()

    def close(self) -> None:
        if webview.windows:
            webview.windows[0].destroy()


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
    try:
        if not _probe_hud():
            if getattr(sys, "frozen", False):
                backend_cmd = [sys.executable]
                backend_cwd = str(Path(sys.executable).resolve().parent)
            else:
                backend_cmd = [_get_python_exe(), "-u", str(APP_DIR / "main.py")]
                backend_cwd = str(APP_DIR)
            core_proc = subprocess.Popen(
                backend_cmd,
                cwd=backend_cwd,
                creationflags=CREATE_NO_WINDOW,
            )
            # Poll http://127.0.0.1:8000/hud up to 10s (0.25s interval)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if _probe_hud():
                    break
                time.sleep(0.25)

        api = HudApi()

        if _probe_hud():
            webview.create_window(
                title="Jarvis",
                url=SERVER_HUD_URL,
                width=440,
                height=700,
                resizable=True,
                frameless=True,
                easy_drag=True,
                on_top=False,
                background_color="#0B0B0D",
                js_api=api,
            )
        else:
            webview.create_window(
                title="Jarvis",
                html=_OFFLINE_HTML,
                width=440,
                height=700,
                resizable=True,
                frameless=True,
                easy_drag=True,
                on_top=False,
                background_color="#0B0B0D",
                js_api=api,
            )

        webview.start()
    except Exception:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tb = traceback.format_exc()
        for fname in ("hud_error.log", "crash.log"):
            with open(DATA_DIR / fname, "a", encoding="utf-8") as f:
                f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] HUD crash:\n{tb}")
    finally:
        if core_proc and core_proc.poll() is None:
            core_proc.terminate()


if __name__ == "__main__":
    main()
