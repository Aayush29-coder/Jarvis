import ctypes
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
from typing import Optional
import urllib.request

from PIL import Image, ImageDraw
import psutil
import pystray

BASE_DIR = Path(__file__).resolve().parents[3]
if not getattr(sys, "frozen", False) and str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

MAIN_SCRIPT = BASE_DIR / "main.py"
HUD_SCRIPT = BASE_DIR / "apps" / "windows" / "shell" / "hud.py"
DOT_SCRIPT = BASE_DIR / "apps" / "windows" / "shell" / "status_dot.py"
BOOT_LOG = BASE_DIR / "jarvis_boot.log"
SERVER_URL = "http://127.0.0.1:8000"
CREATE_NO_WINDOW = 0x08000000

STATE_COLORS = {
    "ASLEEP": "#64748b",
    "CONNECTING": "#a855f7",
    "LISTENING": "#22c55e",
    "SPEAKING": "#38bdf8",
    "EXECUTING": "#f59e0b",
    "STARTING": "#38bdf8",
    "MUTED": "#ef4444",
    "OFFLINE": "#7f1d1d",
}


def _get_python_exe() -> str:
    exe = Path(sys.executable)
    py = exe.with_name("python.exe")
    return str(py) if py.exists() else str(exe)


def _acquire_single_instance_mutex() -> bool:
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW(None, False, r"Local\JarvisTraySingletonMutex")
    return kernel32.GetLastError() != 183


def _build_orb_icon(state: str, muted: bool = False) -> Image.Image:
    color = STATE_COLORS["MUTED"] if muted else STATE_COLORS.get(state.upper(), "#64748b")
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([4, 4, 60, 60], fill="#070b12", outline=color, width=5)
    draw.ellipse([18, 18, 46, 46], fill=color)
    if muted:
        draw.ellipse([26, 26, 38, 38], fill="#070b12")
    return img


def _fetch_server_status() -> tuple[str, bool, bool]:
    try:
        with urllib.request.urlopen(f"{SERVER_URL}/status", timeout=0.8) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                return (
                    str(data.get("state", "ASLEEP")).upper(),
                    bool(data.get("muted", False)),
                    bool(data.get("gestures_active", False)),
                )
    except Exception:
        pass
    return "OFFLINE", False, False


def _post_endpoint(path: str):
    def _worker():
        try:
            req = urllib.request.Request(f"{SERVER_URL}{path}", method="POST")
            urllib.request.urlopen(req, timeout=1.5).close()
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _kill_jarvis_scripts(targets: tuple[str, ...]):
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if "python" not in name:
                continue
            cmdline = " ".join(proc.info.get("cmdline") or []).lower()
            if "jarvis" in cmdline and any(t in cmdline for t in targets):
                proc.terminate()
        except Exception:
            continue


class JarvisTrayApp:
    def __init__(self):
        self.core_proc: Optional[subprocess.Popen] = None
        self.hud_proc: Optional[subprocess.Popen] = None
        self.dot_proc: Optional[subprocess.Popen] = None
        self.running = True
        self.current_state = "STARTING"
        self.current_muted = False
        self.current_gestures = False
        self.last_spawn_ts = 0.0
        self.session_token: str = (
            os.environ.get("JARVIS_SESSION_TOKEN", "").strip()
            or os.environ.get("JARVIS_HUD_TOKEN", "").strip()
            or secrets.token_urlsafe(32)
        )

        self.icon = pystray.Icon(
            name="JarvisAssistant",
            icon=_build_orb_icon("STARTING"),
            title="JARVIS // STARTING",
            menu=pystray.Menu(
                pystray.MenuItem("Open HUD", self.on_open_hud, default=True),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Wake Live", self.on_wake),
                pystray.MenuItem("Sleep (0 Tokens)", self.on_sleep),
                pystray.MenuItem(
                    "Mute Mic",
                    self.on_toggle_mute,
                    checked=lambda _item: self.current_muted,
                ),
                pystray.MenuItem(
                    "Hand Gesture Control",
                    self.on_toggle_gestures,
                    checked=lambda _item: self.current_gestures,
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    "Top-Right Status Dot",
                    self.on_toggle_dot,
                    checked=lambda _item: self.dot_proc is not None and self.dot_proc.poll() is None,
                ),
                pystray.MenuItem("View Boot Log", self.on_open_log),
                pystray.MenuItem("Restart Core", self.on_restart_core),
                pystray.MenuItem("Quit Jarvis", self.on_quit),
            ),
        )

    def _build_subprocess_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["JARVIS_SESSION_TOKEN"] = self.session_token
        return env

    def start_core_if_needed(self):
        st, _, _ = _fetch_server_status()
        if st != "OFFLINE":
            return
        if self.core_proc and self.core_proc.poll() is None:
            return
        self.last_spawn_ts = time.time()
        log_fh = open(BOOT_LOG, "a", encoding="utf-8", buffering=1)
        log_fh.write(f"\n--- [{time.strftime('%Y-%m-%d %H:%M:%S')}] Starting main.py ---\n")
        self.core_proc = subprocess.Popen(
            [_get_python_exe(), "-u", str(MAIN_SCRIPT)],
            cwd=str(BASE_DIR),
            env=self._build_subprocess_env(),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
        )

    def start_dot_if_needed(self):
        if self.dot_proc and self.dot_proc.poll() is None:
            return
        if DOT_SCRIPT.exists():
            self.dot_proc = subprocess.Popen(
                [_get_python_exe(), str(DOT_SCRIPT)],
                cwd=str(BASE_DIR),
                creationflags=CREATE_NO_WINDOW,
            )

    def on_toggle_dot(self, icon=None, item=None):
        if self.dot_proc and self.dot_proc.poll() is None:
            self.dot_proc.terminate()
            self.dot_proc = None
        else:
            self.start_dot_if_needed()

    def _signal_hud_show(self) -> bool:
        """Signal an already-running hidden HUD window to reveal itself via named Win32 event."""
        if sys.platform != "win32":
            return False
        try:
            kernel32 = ctypes.windll.kernel32
            EVENT_MODIFY_STATE = 0x0002
            handle = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, r"Local\JarvisHudShowEvent")
            if not handle:
                return False
            try:
                return bool(kernel32.SetEvent(handle))
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False

    def on_open_hud(self, icon=None, item=None):
        if self.hud_proc and self.hud_proc.poll() is None:
            self._signal_hud_show()
            return
        self.hud_proc = subprocess.Popen(
            [_get_python_exe(), str(HUD_SCRIPT)],
            cwd=str(BASE_DIR),
            env=self._build_subprocess_env(),
            creationflags=CREATE_NO_WINDOW,
        )

    def on_open_log(self, icon=None, item=None):
        if BOOT_LOG.exists():
            os.startfile(str(BOOT_LOG))

    def on_wake(self, icon=None, item=None):
        _post_endpoint("/wake")

    def on_sleep(self, icon=None, item=None):
        _post_endpoint("/sleep")

    def on_toggle_mute(self, icon=None, item=None):
        _post_endpoint("/toggle_mute")

    def on_toggle_gestures(self, icon=None, item=None):
        _post_endpoint("/toggle_gestures")

    def on_restart_core(self, icon=None, item=None):
        def _restart():
            if self.core_proc and self.core_proc.poll() is None:
                self.core_proc.terminate()
            _kill_jarvis_scripts(("main.py",))
            time.sleep(0.6)
            self.start_core_if_needed()

        threading.Thread(target=_restart, daemon=True).start()

    def on_quit(self, icon=None, item=None):
        self.running = False
        for proc in (self.hud_proc, self.dot_proc, self.core_proc):
            if proc and proc.poll() is None:
                proc.terminate()
        _kill_jarvis_scripts(("main.py", "hud.py", "status_dot.py"))
        self.icon.stop()

    def _status_poll_loop(self):
        while self.running:
            new_state, new_muted, new_gestures = _fetch_server_status()
            if new_state == "OFFLINE":
                if (time.time() - self.last_spawn_ts) < 30.0:
                    display_state = "STARTING"
                else:
                    display_state = "OFFLINE"
                    if self.core_proc is None or self.core_proc.poll() is not None:
                        self.start_core_if_needed()
            else:
                display_state = new_state

            if (
                display_state != self.current_state
                or new_muted != self.current_muted
                or new_gestures != self.current_gestures
            ):
                self.current_state = display_state
                self.current_muted = new_muted
                self.current_gestures = new_gestures
                try:
                    self.icon.icon = _build_orb_icon(display_state, muted=new_muted)
                    suffix = " // MUTED" if new_muted else ""
                    if new_gestures:
                        suffix += " // HANDS"
                    self.icon.title = f"JARVIS // {display_state}{suffix}"
                    self.icon.update_menu()
                except Exception:
                    pass
            time.sleep(1.0)

    def run(self):
        self.start_core_if_needed()
        self.start_dot_if_needed()
        threading.Thread(target=self._status_poll_loop, daemon=True).start()
        self.icon.run()


def main() -> None:
    """Entry point for running the JARVIS system tray controller."""
    try:
        from jarvis.core.reset import apply_pending_factory_reset
        apply_pending_factory_reset()
    except Exception:
        pass
    if not _acquire_single_instance_mutex():
        sys.exit(0)
    JarvisTrayApp().run()


if __name__ == "__main__":
    main()