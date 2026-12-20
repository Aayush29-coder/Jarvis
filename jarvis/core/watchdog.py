from __future__ import annotations

import asyncio
from pathlib import Path
import queue
import sys
import threading
import time
from typing import Any, Dict, Tuple

import psutil

from jarvis.core.types import Priority
from jarvis.memory.memory import check_due_reminders
from jarvis.tools.comms import fetch_wpn_notifications

DEDUP_TTL_SEC = 600.0


def _current_windows_filetime() -> int:
    return int((time.time() + 11644473600) * 10_000_000)


class OfflineVoiceAnnouncer:
    """Thread-safe offline SAPI5 TTS worker so reminders and alerts speak immediately at 0 API tokens."""

    def __init__(self):
        self._q: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()

    def _worker(self):
        engine = None
        try:
            import pyttsx3

            engine = pyttsx3.init()
            engine.setProperty("rate", 185)
        except Exception:
            engine = None

        while True:
            text = self._q.get()
            if not text:
                continue
            try:
                if engine is None:
                    import pyttsx3

                    engine = pyttsx3.init()
                engine.say(text)
                engine.runAndWait()
            except Exception:
                pass

    def speak(self, text: str):
        self._q.put(text)


async def start_watchdog(jarvis: Any):
    """Background daemon watching reminders, daily plan blocks, incoming calls, notifications, and battery."""
    wd_cfg = jarvis.config.get("watchdog", {})
    poll_sec = float(wd_cfg.get("poll_interval_sec", 2.0))
    batt_thresh = int(wd_cfg.get("battery_alert_threshold", 20))
    wpn_enabled = sys.platform == "win32"
    wpn_path = (
        wd_cfg.get(
            "wpn_db_path",
            r"%LOCALAPPDATA%\Microsoft\Windows\Notifications\wpndatabase.db",
        )
        if wpn_enabled
        else ""
    )
    from jarvis.core.paths import MEMORY_JSON as _default_mem
    mem_path = Path(jarvis.config.get("paths", {}).get("memory_file") or str(_default_mem))

    announcer = OfflineVoiceAnnouncer()

    startup_filetime = _current_windows_filetime() if wpn_enabled else 0
    last_seen_id = 0
    if wpn_enabled:
        for _ in range(5):
            try:
                initial_items = await asyncio.to_thread(fetch_wpn_notifications, wpn_path, 0, 1, 0)
                if initial_items:
                    last_seen_id = initial_items[0]["id"]
                break
            except Exception:
                await asyncio.sleep(0.3)

    announced_cache: Dict[Tuple[str, str, str], float] = {}
    last_battery_alert_time = 0.0

    jarvis.log_and_broadcast(
        "Watchdog",
        f"Daemon active (poll={poll_sec}s, reminders=ON, battery<{batt_thresh}%, baseline_id={last_seen_id}).",
    )

    while True:
        await asyncio.sleep(poll_sec)
        now = time.time()

        if announced_cache:
            announced_cache = {
                sig: ts for sig, ts in announced_cache.items() if (now - ts) < DEDUP_TTL_SEC
            }

        # 0. Scheduled Reminders & Daily Plan Monitor
        try:
            due_alerts = await asyncio.to_thread(check_due_reminders, mem_path)
            for alert_msg in due_alerts:
                jarvis.log_and_broadcast("Reminder", alert_msg)
                if not jarvis.live_active:
                    announcer.speak(alert_msg)
                await jarvis.emit(
                    Priority.PROACTIVE_ALERT,
                    "PROACTIVE_NOTIFICATION",
                    {"summary": alert_msg},
                )
        except Exception:
            pass

        # 1. Battery Monitor
        try:
            batt = psutil.sensors_battery()
            if batt and not batt.power_plugged and batt.percent <= batt_thresh:
                if (now - last_battery_alert_time) >= 600:
                    last_battery_alert_time = now
                    msg = f"Battery low at {int(batt.percent)} percent. Connect charger."
                    if not jarvis.live_active:
                        announcer.speak(msg)
                    await jarvis.emit(
                        Priority.PROACTIVE_ALERT,
                        "PROACTIVE_NOTIFICATION",
                        {"summary": msg},
                    )
        except Exception:
            pass

        # 2. Windows Notification / Phone Link Call & Message Monitor
        if not wpn_enabled:
            continue
        try:
            new_items = await asyncio.to_thread(
                fetch_wpn_notifications, wpn_path, last_seen_id, 10, startup_filetime
            )
            if new_items:
                for item in reversed(new_items):
                    last_seen_id = max(last_seen_id, item["id"])

                    sig = (
                        item["source"].lower(),
                        item["sender"].lower().strip(),
                        item["message"].lower().strip(),
                    )
                    if sig in announced_cache:
                        continue
                    announced_cache[sig] = now

                    combined = f"{item['sender']} {item['message']}".lower()
                    is_call = (
                        item["source"] == "Phone Link"
                        and ("incoming call" in combined or "calling" in combined)
                    )

                    if is_call:
                        caller = item["sender"] or "Unknown Caller"
                        announcer.speak(f"Incoming call from {caller}.")
                        await jarvis.emit(
                            Priority.CRITICAL_INTERRUPT,
                            "INCOMING_CALL",
                            {"caller": caller, "raw": item},
                        )
                    else:
                        summary = f"{item['source']} from {item['sender']}: {item['message']}".strip(": ")
                        if not jarvis.live_active:
                            announcer.speak(f"New {item['source']} message from {item['sender']}.")
                        await jarvis.emit(
                            Priority.PROACTIVE_ALERT,
                            "PROACTIVE_NOTIFICATION",
                            {"summary": summary, "raw": item},
                        )
        except Exception:
            pass
