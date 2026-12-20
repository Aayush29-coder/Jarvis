import ctypes
import json
from pathlib import Path
import sys
import threading
import time
import tkinter as tk
import urllib.request

BASE_DIR = Path(__file__).resolve().parents[3]
SERVER_URL = "http://127.0.0.1:8000"

if sys.stdout is None or sys.stderr is None:
    _log = open(BASE_DIR / "dot_boot.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log
    if sys.stderr is None:
        sys.stderr = _log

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

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000


def _post_async(path: str):
    def _run():
        try:
            req = urllib.request.Request(f"{SERVER_URL}{path}", method="POST")
            urllib.request.urlopen(req, timeout=1.2).close()
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


def main():
    root = tk.Tk()
    size = 20
    transparent_key = "#010101"

    root.overrideredirect(True)
    root.configure(bg=transparent_key)
    root.attributes("-topmost", True)
    root.attributes("-transparentcolor", transparent_key)

    # Top-right corner, tucked just below maximized window Close (X) button
    sw = root.winfo_screenwidth()
    x_pos = max(0, sw - size - 12)
    y_pos = 44
    root.geometry(f"{size}x{size}+{x_pos}+{y_pos}")

    canvas = tk.Canvas(
        root,
        width=size,
        height=size,
        bg=transparent_key,
        highlightthickness=0,
        bd=0,
    )
    canvas.pack()

    outer = canvas.create_oval(2, 2, size - 2, size - 2, fill=STATE_COLORS["STARTING"], outline="#070b12", width=2)
    inner = canvas.create_oval(7, 7, size - 7, size - 7, fill="", outline="")

    root.update_idletasks()
    try:
        hwnd = root.winfo_id()
        ex_style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
    except Exception:
        pass

    shared = {"state": "STARTING", "muted": False, "running": True}

    def on_left_click(_event):
        _post_async("/toggle_mute")

    def on_right_click(_event):
        if shared["state"] == "ASLEEP":
            _post_async("/wake")
        else:
            _post_async("/sleep")

    canvas.bind("<Button-1>", on_left_click)
    canvas.bind("<Button-3>", on_right_click)

    def _poll_loop():
        while shared["running"]:
            try:
                with urllib.request.urlopen(f"{SERVER_URL}/status", timeout=0.6) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        shared["state"] = str(data.get("state", "ASLEEP")).upper()
                        shared["muted"] = bool(data.get("muted", False))
                    else:
                        shared["state"] = "OFFLINE"
                        shared["muted"] = False
            except Exception:
                shared["state"] = "OFFLINE"
                shared["muted"] = False
            time.sleep(0.4)

    threading.Thread(target=_poll_loop, daemon=True).start()

    last_drawn = ("", False)
    tick_counter = 0

    def _refresh_ui():
        nonlocal last_drawn, tick_counter
        st = shared["state"]
        muted = shared["muted"]
        key = (st, muted)

        if key != last_drawn:
            last_drawn = key
            if muted:
                canvas.itemconfig(outer, fill=STATE_COLORS["MUTED"], outline="#070b12")
                canvas.itemconfig(inner, fill="#070b12", outline="")
            else:
                color = STATE_COLORS.get(st, STATE_COLORS["ASLEEP"])
                canvas.itemconfig(outer, fill=color, outline="#070b12")
                canvas.itemconfig(inner, fill="", outline="")

        tick_counter += 1
        if tick_counter % 8 == 0:
            try:
                root.attributes("-topmost", True)
            except Exception:
                pass

        root.after(250, _refresh_ui)

    root.after(150, _refresh_ui)
    try:
        root.mainloop()
    finally:
        shared["running"] = False


if __name__ == "__main__":
    main()