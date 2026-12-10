"""Unit tests for PyInstaller frozen path resolution and --hud subprocess dispatch."""

import importlib
from pathlib import Path
import sys
import pytest

import main
from jarvis.core import paths


def test_paths_app_dir_resolves_meipass_when_frozen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_internal = tmp_path / "_internal"
    fake_internal.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(fake_internal), raising=False)

    reloaded = importlib.reload(paths)
    try:
        assert reloaded.APP_DIR == fake_internal
    finally:
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        importlib.reload(paths)


def test_get_hud_launch_cmd_switches_on_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert main.get_hud_launch_cmd() == [sys.executable, "--hud"]

    monkeypatch.delattr(sys, "frozen", raising=False)
    cmd = main.get_hud_launch_cmd()
    assert cmd[0] == sys.executable
    assert cmd[1].endswith("hud.py")


def test_main_hud_dispatch_preserves_session_token_before_pop() -> None:
    import os
    import subprocess

    script = (
        "import os, runpy, sys, types\n"
        "captured = {}\n"
        "fake_hud = types.ModuleType('jarvis.desktop.hud')\n"
        "def _fake_hud_main():\n"
        "    captured['token'] = os.environ.get('JARVIS_SESSION_TOKEN', '')\n"
        "    captured['uvicorn_loaded'] = 'uvicorn' in sys.modules\n"
        "fake_hud.main = _fake_hud_main\n"
        "import jarvis, jarvis.desktop\n"
        "jarvis.desktop.hud = fake_hud\n"
        "sys.modules['jarvis.desktop.hud'] = fake_hud\n"
        "sys.argv = ['Jarvis.exe', '--hud']\n"
        "exit_code = None\n"
        "try:\n"
        "    runpy.run_path('main.py', run_name='__main__')\n"
        "except SystemExit as exc:\n"
        "    exit_code = exc.code\n"
        "assert exit_code == 0, f'unexpected exit_code={exit_code}'\n"
        "assert captured.get('token') == 'expected-hud-token-xyz', captured\n"
        "assert captured.get('uvicorn_loaded') is False, captured\n"
    )
    env = dict(os.environ)
    env["JARVIS_SESSION_TOKEN"] = "expected-hud-token-xyz"
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(paths.APP_DIR),
        env=env,
        capture_output=True,
        text=True,
        creationflags=0x08000000,
        timeout=15,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_frozen_hud_watcher_triggers_graceful_shutdown_and_watchdog() -> None:
    import asyncio
    import threading

    class _FakeProc:
        def __init__(self) -> None:
            self.calls = 0

        def poll(self):
            self.calls += 1
            return 0 if self.calls >= 2 else None

    class _FakeServer:
        should_exit = False

    class _FakeGestureCtrl:
        stopped = False

        def stop(self) -> None:
            self.stopped = True

    class _FakeJarvis:
        def __init__(self) -> None:
            self.sleep_event = asyncio.Event()
            self.gesture_controller = _FakeGestureCtrl()
            self.spoke_stopped = False

        def log_and_broadcast(self, *_args) -> None:
            pass

        def stop_speaking(self) -> None:
            self.spoke_stopped = True

    # 1) Non-frozen mode (e.g. tray.py dev mode) does NOT attach exit shutdown
    triggered_dev = []
    dev_res = asyncio.run(
        main.watch_hud_process(_FakeProc(), lambda: triggered_dev.append(True), poll_interval=0.01, is_frozen=False)
    )
    assert dev_res is False
    assert triggered_dev == []

    # 2) Frozen mode: HUD exit triggers graceful shutdown + arms watchdog
    jarvis = _FakeJarvis()
    srv = _FakeServer()
    forced_codes: list[int] = []
    watchdog_fired = threading.Event()
    timers: list[threading.Timer] = []

    def _on_hud_exit() -> None:
        t = main.request_graceful_shutdown(
            jarvis,
            srv,
            exit_watchdog_sec=0.05,
            force_exit_fn=lambda code: (forced_codes.append(code), watchdog_fired.set()),
        )
        timers.append(t)

    frozen_res = asyncio.run(
        main.watch_hud_process(_FakeProc(), _on_hud_exit, poll_interval=0.01, is_frozen=True)
    )
    assert frozen_res is True
    assert srv.should_exit is True
    assert jarvis.sleep_event.is_set()
    assert jarvis.spoke_stopped is True
    assert jarvis.gesture_controller.stopped is True
    assert watchdog_fired.wait(timeout=1.0), "Shutdown watchdog did not fire"
    assert forced_codes == [0]
    for t in timers:
        t.cancel()
