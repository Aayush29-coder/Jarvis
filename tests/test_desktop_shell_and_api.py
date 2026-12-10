"""Tests for desktop shell window persistence, static UI serving, and procedures/memory APIs."""

from pathlib import Path
from fastapi.testclient import TestClient
import pytest

from jarvis.desktop import hud
from jarvis.memory import memory, procedures
from main import JarvisCore
from jarvis.core.server import create_app


@pytest.fixture(autouse=True)
def _disable_chroma_in_api_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(procedures, "_get_proc_collection", lambda: None)
    monkeypatch.setattr(memory, "_get_chroma", lambda: None)


def _make_client(isolated_data_dir: Path) -> tuple[JarvisCore, TestClient]:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.load_modules()
    return j, TestClient(create_app(j), headers={"X-Jarvis-Session-Token": j.hud_session_token})


def test_ui_assets_and_hud_route_served(isolated_data_dir: Path) -> None:
    _, client = _make_client(isolated_data_dir)

    r_hud = client.get("/hud")
    assert r_hud.status_code == 200
    assert "/ui/app.css" in r_hud.text
    assert "/ui/app.js" in r_hud.text

    r_css = client.get("/ui/app.css")
    assert r_css.status_code == 200
    assert "#131417" in r_css.text

    r_js = client.get("/ui/app.js")
    assert r_js.status_code == 200
    assert "/api/procedures" in r_js.text
    assert "/api/memory/stats" in r_js.text


def test_procedures_list_and_delete_endpoints(isolated_data_dir: Path) -> None:
    _, client = _make_client(isolated_data_dir)

    pid = procedures.record_successful_trace(
        "search local notes for thermodynamics",
        [{"tool": "recall_notes", "args": {"query": "thermodynamics"}, "status": "ok"}],
    )
    assert pid is not None

    r_list = client.get("/api/procedures")
    assert r_list.status_code == 200
    data = r_list.json()
    assert data["ok"] is True
    assert data["count"] >= 1
    match = [p for p in data["procedures"] if p["id"] == pid]
    assert len(match) == 1
    assert "recall_notes" in match[0]["tools"]

    r_del = client.delete(f"/api/procedures/{pid}")
    assert r_del.status_code == 200
    assert r_del.json()["ok"] is True
    assert r_del.json()["deleted"] == 1

    r_missing = client.delete(f"/api/procedures/{pid}")
    assert r_missing.status_code == 404
    assert r_missing.json()["ok"] is False


def test_memory_stats_endpoint(isolated_data_dir: Path) -> None:
    _, client = _make_client(isolated_data_dir)
    memory._init_sqlite()

    memory.append_session_turn(isolated_data_dir / "memory.json", "sess_1", "hello", "hi there")
    procedures.record_successful_trace(
        "search local notes for kinematics",
        [{"tool": "recall_notes", "args": {"query": "kinematics"}, "status": "ok"}],
    )

    resp = client.get("/api/memory/stats")
    assert resp.status_code == 200
    stats = resp.json()
    assert stats["ok"] is True
    assert stats["turns"] >= 1
    assert stats["procedures"] >= 1
    assert stats["vectors"] == 0
    assert stats["db_size_bytes"] > 0


def test_stop_speaking_hud_action(isolated_data_dir: Path) -> None:
    j, client = _make_client(isolated_data_dir)
    j.set_state("SPEAKING")

    resp = client.post("/api/hud/action", json={"action": "stop_speaking"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["action"] == "stop_speaking"


def test_window_state_persistence_and_offscreen_clamping(isolated_data_dir: Path) -> None:
    screens = [{"x": 0, "y": 0, "width": 1920, "height": 1080}]

    # Fresh install defaults centered at 1280x800
    initial = hud.load_window_state(screens=screens)
    assert initial["width"] == 1280
    assert initial["height"] == 800
    assert initial["x"] == 320
    assert initial["y"] == 140
    assert initial["maximized"] is False

    # Saving undersized or off-screen coordinates clamps cleanly back onto active monitor
    hud.save_window_state({"width": 500, "height": 400, "x": 4200, "y": -900, "maximized": False})
    state_file = isolated_data_dir / "window_state.json"
    assert state_file.exists()

    restored = hud.load_window_state(screens=screens)
    assert restored["width"] == 920
    assert restored["height"] == 620
    assert 0 <= restored["x"] <= 1920 - 920
    assert 0 <= restored["y"] <= 1080 - 620


def test_hud_win32_job_object_cleanup_and_tcp_readiness() -> None:
    import ctypes
    from ctypes import wintypes
    import socket
    import subprocess
    import sys
    import time

    # 1) Win32 Job Object with KILL_ON_JOB_CLOSE terminates child automatically when job handle closes
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        creationflags=hud.CREATE_NO_WINDOW,
    )
    try:
        jh = hud._create_kill_on_close_job()
        assert jh is not None
        assert hud._assign_process_to_job(jh, proc) is True
        # Closing the Job Object handle alone kills the assigned process even without terminate()
        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(jh))
        proc.wait(timeout=3.0)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()

    # 2) _wait_for_backend_ready aborts early when process exits and succeeds when TCP socket opens
    class _ExitedProc:
        def poll(self):
            return 1

    t0 = time.monotonic()
    assert hud._wait_for_backend_ready(_ExitedProc(), port=59999, timeout_sec=5.0, poll_interval=0.1) is False
    assert (time.monotonic() - t0) < 0.5

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        free_port = srv.getsockname()[1]
        assert hud._wait_for_backend_ready(None, host="127.0.0.1", port=free_port, timeout_sec=2.0, poll_interval=0.05) is True
    finally:
        srv.close()


def test_hud_job_object_struct_size_and_exception_safety(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes

    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(hud._JOBOBJECT_EXTENDED_LIMIT_INFORMATION) == 144

    # Win32 API failure must never abort startup
    class _BrokenKernel32:
        def __getattr__(self, _name: str):
            raise OSError("simulated Win32 failure")

    monkeypatch.setattr(hud.ctypes, "windll", type("_W", (), {"kernel32": _BrokenKernel32()})())
    assert hud._create_kill_on_close_job() is None
    assert hud._assign_process_to_job(1234, None) is False  # type: ignore[arg-type]


def test_hud_splash_worker_loads_url_and_handles_errors(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    class _FakeWin:
        def __init__(self) -> None:
            self.loaded_urls: list[str] = []
            self.js_calls: list[str] = []

        def load_url(self, url: str) -> None:
            self.loaded_urls.append(url)

        def evaluate_js(self, script: str) -> None:
            self.js_calls.append(script)

    # 1) TCP open -> calls win.load_url("http://127.0.0.1:<port>/") without broken /hud fetch
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        free_port = srv.getsockname()[1]
        win_ok = _FakeWin()
        assert hud._run_startup_worker(win_ok, "tok", backend_managed=True, host="127.0.0.1", port=free_port) is True
        assert win_ok.loaded_urls == [f"http://127.0.0.1:{free_port}/"]
    finally:
        srv.close()

    assert "fetch('/hud')" not in hud._OFFLINE_HTML

    # 2) Unexpected exception -> redacted hud_error.log + visible splash DOM error
    def _boom(*_a, **_kw):
        raise RuntimeError("secret_token=AIzaSyTestSecretKey1234567890boom")

    monkeypatch.setattr(hud, "_probe_tcp_port", _boom)
    win_err = _FakeWin()
    assert hud._run_startup_worker(win_err, "tok", host="127.0.0.1", port=59998) is False
    assert win_err.js_calls and "Startup failed:" in win_err.js_calls[-1]
    err_log = isolated_data_dir / "hud_error.log"
    assert err_log.exists()
    content = err_log.read_text(encoding="utf-8")
    assert "RuntimeError" in content
    assert "AIzaSyTestSecretKey1234567890boom" not in content


def test_backend_dispatch_and_uvicorn_log_config(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import main as main_mod

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    cmd, _cwd = hud._build_backend_launch_spec()
    assert "--backend" in cmd

    assert main_mod.should_auto_open_hud({"auto_open_hud": True}, {}, {}, argv=["Jarvis.exe", "--backend"]) is False
    assert main_mod.should_auto_open_hud({"auto_open_hud": True}, {}, {}, argv=["Jarvis.exe"]) is True

    cfg = main_mod.build_uvicorn_config(object(), host="127.0.0.1", port=8000)
    assert cfg.log_config is None
    assert cfg.use_colors is False

