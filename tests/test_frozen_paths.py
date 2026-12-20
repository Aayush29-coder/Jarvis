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
        "fake_hud = types.ModuleType('apps.windows.shell.hud')\n"
        "def _fake_hud_main():\n"
        "    captured['token'] = os.environ.get('JARVIS_SESSION_TOKEN', '')\n"
        "    captured['uvicorn_loaded'] = 'uvicorn' in sys.modules\n"
        "fake_hud.main = _fake_hud_main\n"
        "import apps, apps.windows, apps.windows.shell\n"
        "apps.windows.shell.hud = fake_hud\n"
        "sys.modules['apps.windows.shell.hud'] = fake_hud\n"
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


def test_paths_resolve_data_dir_cross_platform(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"

    # 1) Explicit JARVIS_DATA_DIR always wins on every platform
    override = tmp_path / "custom_data"
    assert paths.resolve_data_dir(
        platform="darwin", env={"JARVIS_DATA_DIR": str(override)}, home=fake_home
    ) == override

    # 2) Windows uses LOCALAPPDATA (or AppData\Local fallback, never literal %LOCALAPPDATA%)
    win_local = tmp_path / "LocalAppData"
    assert paths.resolve_data_dir(
        platform="win32", env={"LOCALAPPDATA": str(win_local)}, home=fake_home
    ) == win_local / "Jarvis"
    win_fallback = paths.resolve_data_dir(platform="win32", env={}, home=fake_home)
    assert win_fallback == fake_home / "AppData" / "Local" / "Jarvis"
    assert "%LOCALAPPDATA%" not in str(win_fallback)

    # 3) macOS uses ~/Library/Application Support/Jarvis
    mac_dir = paths.resolve_data_dir(
        platform="darwin", env={"LOCALAPPDATA": str(win_local)}, home=fake_home
    )
    assert mac_dir == fake_home / "Library" / "Application Support" / "Jarvis"
    assert "%LOCALAPPDATA%" not in str(mac_dir)

    # 4) Linux uses $XDG_DATA_HOME/jarvis (fallback ~/.local/share/jarvis)
    xdg_dir = tmp_path / "xdg_data"
    assert paths.resolve_data_dir(
        platform="linux", env={"XDG_DATA_HOME": str(xdg_dir)}, home=fake_home
    ) == xdg_dir / "jarvis"
    linux_fallback = paths.resolve_data_dir(platform="linux", env={}, home=fake_home)
    assert linux_fallback == fake_home / ".local" / "share" / "jarvis"
    assert "%LOCALAPPDATA%" not in str(linux_fallback)


def test_port_collision_probe_and_fallback_for_non_jarvis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.server
    import json as _json
    import socket
    import threading
    from jarvis.core.server import create_app
    from fastapi.testclient import TestClient

    # 1) /api/health identifies Jarvis
    j = main.JarvisCore(config_path=paths.DATA_DIR / "nonexistent_cfg.json")
    try:
        client = TestClient(create_app(j))
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["ok"] is True
        assert health.json()["app"] == "jarvis"
    finally:
        j.speaker._stop.set()
        j.speaker._thread.join(timeout=1.5)

    # 2) Spin up a non-Jarvis HTTP server on an ephemeral port
    class _OtherAppHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = _json.dumps({"status": "other-app"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    other_srv = http.server.HTTPServer(("127.0.0.1", 0), _OtherAppHandler)
    busy_port = other_srv.server_address[1]
    srv_thread = threading.Thread(target=other_srv.serve_forever, daemon=True)
    srv_thread.start()
    try:
        assert main._probe_is_jarvis_running("127.0.0.1", busy_port, timeout=0.5) is False

        logs: list[str] = []
        sock, bound_port, fell_back = main._bind_server_socket_with_fallback(
            "127.0.0.1",
            busy_port,
            log_fn=logs.append,
            max_attempts=10,
        )
        try:
            assert sock is not None
            assert fell_back is True
            assert bound_port != busy_port
            assert any("not Jarvis" in line for line in logs)
        finally:
            if sock is not None:
                sock.close()
    finally:
        other_srv.shutdown()
        other_srv.server_close()
        srv_thread.join(timeout=2.0)

    # 3) If probe confirms Jarvis IS running, returns (None, preferred_port, False)
    def _always_in_use(_host: str, _port: int) -> socket.socket:
        raise OSError(98, "Address already in use")

    sock2, port2, fell_back2 = main._bind_server_socket_with_fallback(
        "127.0.0.1",
        8000,
        bind_fn=_always_in_use,
        probe_fn=lambda _h, _p: True,
    )
    assert sock2 is None
    assert port2 == 8000
    assert fell_back2 is False


def test_probe_is_jarvis_running_recognizes_health_and_legacy_ping() -> None:
    import http.server
    import json as _json
    import threading

    def _serve(handler_cls):
        srv = http.server.HTTPServer(("127.0.0.1", 0), handler_cls)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, t

    class _JarvisHealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/health":
                body = _json.dumps({"ok": True, "app": "jarvis", "version": "1.1.0"}).encode("utf-8")
                self.send_response(200)
            else:
                body = b"{}"
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    class _LegacyPingHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/memory/ping":
                body = _json.dumps({"ok": False, "error": "Invalid or missing bridge token."}).encode("utf-8")
                self.send_response(401)
            else:
                body = b"{}"
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    s1, t1 = _serve(_JarvisHealthHandler)
    s2, t2 = _serve(_LegacyPingHandler)
    try:
        assert main._probe_is_jarvis_running("127.0.0.1", s1.server_address[1], timeout=0.5) is True
        assert main._probe_is_jarvis_running("127.0.0.1", s2.server_address[1], timeout=0.5) is True
    finally:
        for s, t in ((s1, t1), (s2, t2)):
            s.shutdown()
            s.server_close()
            t.join(timeout=2.0)


def test_hud_resolve_server_port_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.windows.shell import hud

    monkeypatch.delenv("JARVIS_SERVER_PORT", raising=False)
    assert hud._resolve_server_port() == 8000

    monkeypatch.setenv("JARVIS_SERVER_PORT", "8123")
    assert hud._resolve_server_port() == 8123

    monkeypatch.setenv("JARVIS_SERVER_PORT", "invalid")
    assert hud._resolve_server_port() == 8000
