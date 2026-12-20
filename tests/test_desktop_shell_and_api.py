"""Tests for desktop shell window persistence, static UI serving, and procedures/memory APIs."""

from pathlib import Path
from fastapi.testclient import TestClient
import pytest

from apps.windows.shell import hud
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
    assert "#1C1B19" in r_css.text
    assert "#F7F6F2" in r_css.text
    assert "fonts.googleapis.com" not in r_hud.text
    assert "cdn.tailwindcss.com" not in r_hud.text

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

    # Fresh install defaults centered at 1100x740
    initial = hud.load_window_state(screens=screens)
    assert initial["width"] == 1100
    assert initial["height"] == 740
    assert initial["x"] == 410
    assert initial["y"] == 170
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


@pytest.mark.windows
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


@pytest.mark.windows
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


@pytest.mark.windows
def test_tray_shares_session_token_and_command_succeeds(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import main as main_mod
    from apps.windows.shell import tray as tray_mod
    from jarvis.security import secrets_manager as sm

    monkeypatch.delenv("JARVIS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("JARVIS_HUD_TOKEN", raising=False)

    # Stub pystray icon/menu so no real tray window is created
    monkeypatch.setattr(tray_mod.pystray, "Icon", lambda *a, **kw: object())
    monkeypatch.setattr(tray_mod, "_fetch_server_status", lambda: ("OFFLINE", False, False))

    spawned: list[tuple[list[str], dict]] = []

    class _FakeProc:
        def poll(self):
            return None

    def _fake_popen(cmd, **kwargs):
        spawned.append((list(cmd), dict(kwargs)))
        return _FakeProc()

    monkeypatch.setattr(tray_mod.subprocess, "Popen", _fake_popen)

    app_tray = tray_mod.JarvisTrayApp()
    assert app_tray.session_token

    app_tray.start_core_if_needed()
    app_tray.on_open_hud()

    assert len(spawned) == 2
    backend_cmd, backend_kw = spawned[0]
    hud_cmd, hud_kw = spawned[1]
    assert any("main.py" in part for part in backend_cmd)
    assert any("hud.py" in part for part in hud_cmd)

    backend_tok = backend_kw["env"]["JARVIS_SESSION_TOKEN"]
    hud_tok = hud_kw["env"]["JARVIS_SESSION_TOKEN"]
    assert backend_tok == hud_tok == app_tray.session_token

    # Verify session.token write/read/guarded-remove round-trip
    tok_path = sm.write_session_token_file(backend_tok)
    assert tok_path == isolated_data_dir / "session.token"
    assert sm.read_session_token_file() == backend_tok
    sm.remove_session_token_file(expected_token="wrong-token")
    assert tok_path.exists()
    sm.remove_session_token_file(expected_token=backend_tok)
    assert not tok_path.exists()

    # Verify POST /api/hud/command succeeds with the shared token
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.hud_session_token = backend_tok
    j.api_key_ready = True
    j.client = object()
    emitted: list[tuple[str, dict]] = []

    async def _fake_emit(_prio, ev_type, payload):
        emitted.append((ev_type, payload))

    monkeypatch.setattr(j, "emit", _fake_emit)
    app = create_app(j)
    unauth = TestClient(app)
    assert unauth.post("/api/hud/command", json={"text": "hello"}).status_code == 401

    authed = TestClient(app, headers={"X-Jarvis-Session-Token": hud_tok})
    r_ok = authed.post("/api/hud/command", json={"text": "hello"})
    assert r_ok.status_code == 200
    ok_body = r_ok.json()
    assert ok_body["ok"] is True
    assert ok_body["text"] == "hello"
    assert ok_body["session_id"]
    assert ok_body["title"] == "hello"
    assert emitted == [("TEXT_COMMAND", {"prompt": "hello", "session_id": ok_body["session_id"]})]

    # Verify hud.main() loads DATA_DIR/session.token when attaching to an already-running backend
    sm.write_session_token_file(backend_tok)
    captured_api: dict = {}
    orig_hud_api = hud.HudApi

    def _capture_api(*args, **kwargs):
        inst = orig_hud_api(*args, **kwargs)
        captured_api["token"] = inst.get_session_token()
        return inst

    monkeypatch.setattr(hud, "_acquire_hud_single_instance_mutex", lambda: (True, None))
    monkeypatch.setattr(hud, "_probe_tcp_port", lambda **kw: True)
    monkeypatch.setattr(hud, "HudApi", _capture_api)
    monkeypatch.setattr(hud.webview, "screens", [])
    monkeypatch.setattr(hud.webview, "create_window", lambda **kw: None)
    monkeypatch.setattr(hud.webview, "start", lambda *a, **kw: None)
    hud.main()
    assert captured_api["token"] == backend_tok
    sm.remove_session_token_file(expected_token=backend_tok)

    # Verify missing Gemini key returns clear actionable error without silent Ollama fallback
    j_nokey = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j_nokey.setup_required = False
    j_nokey.offline_mode = False
    j_nokey.api_key_ready = False
    j_nokey.client = None
    fallback_called = False

    async def _fail_if_fallback(*_a, **_kw):
        nonlocal fallback_called
        fallback_called = True
        return "unexpected"

    monkeypatch.setattr(j_nokey, "_run_local_fallback", _fail_if_fallback)

    client_nokey = TestClient(
        create_app(j_nokey),
        headers={"X-Jarvis-Session-Token": j_nokey.hud_session_token},
    )
    r_nokey = client_nokey.post("/api/hud/command", json={"text": "hello"})
    assert r_nokey.status_code == 200
    body_nokey = r_nokey.json()
    assert body_nokey["ok"] is False
    assert body_nokey["error"] == main_mod.MISSING_GEMINI_KEY_ERROR
    assert "Settings" in body_nokey["error"]
    assert "Gemini API key" in body_nokey["error"]

    import asyncio
    live_res = asyncio.run(j_nokey._run_live_session(initial_prompt="hello"))
    assert live_res == main_mod.MISSING_GEMINI_KEY_ERROR
    assert fallback_called is False


def test_ui_app_js_surfaces_detail_and_http_status() -> None:
    app_js = (Path(__file__).resolve().parent.parent / "apps" / "windows" / "ui" / "app.js").read_text(encoding="utf-8")
    assert "function formatApiError(" in app_js
    assert "data.error" in app_js
    assert "data.detail" in app_js
    assert "'HTTP ' + status" in app_js
    assert "formatApiError(res, resp.status" in app_js


def test_chat_sessions_crud_migration_and_command_context(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    from jarvis.core import local_llm, settings_store as ss

    # 1) Legacy turns table WITHOUT session_id column migrates cleanly to "Previous Chats"
    db_path = isolated_data_dir / "jarvis_memory.db"
    if memory._tls.__dict__.get("conn") is not None:
        memory._tls.conn.close()
        memory._tls.conn = None
    if db_path.exists():
        db_path.unlink()

    raw_conn = sqlite3.connect(str(db_path))
    raw_conn.executescript(
        """
        CREATE TABLE turns (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT    NOT NULL,
            user_text   TEXT    NOT NULL DEFAULT '',
            jarvis_text TEXT    NOT NULL DEFAULT ''
        );
        INSERT INTO turns(timestamp, user_text, jarvis_text)
        VALUES ('2026-12-01 09:00:00', 'Old question', 'Old answer');
        """
    )
    raw_conn.commit()
    raw_conn.close()

    monkeypatch.setattr(memory, "_DB_READY", False)
    memory._init_sqlite()
    conn = memory._get_conn()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(turns)").fetchall()}
    assert "session_id" in cols
    idxs = {r["name"] for r in conn.execute("PRAGMA index_list(turns)").fetchall()}
    assert "idx_turns_session_id" in idxs

    j, client = _make_client(isolated_data_dir)
    unauth = TestClient(create_app(j))
    assert unauth.get("/api/chats").status_code == 401
    assert unauth.post("/api/chats").status_code == 401

    r_list0 = client.get("/api/chats")
    assert r_list0.status_code == 200
    sessions0 = r_list0.json()["sessions"]
    assert any(s["id"] == "previous_chats" and s["title"] == "Previous Chats" and s["message_count"] == 2 for s in sessions0)

    r_leg = client.get("/api/chats/previous_chats")
    assert r_leg.status_code == 200
    assert [m["content"] for m in r_leg.json()["messages"]] == ["Old question", "Old answer"]
    assert [m["role"] for m in r_leg.json()["messages"]] == ["user", "assistant"]

    # 2) Create, auto-title, rename, resume with isolated session history, and delete
    r_new = client.post("/api/chats", json={"mode": "local"})
    assert r_new.status_code == 200
    sid_a = r_new.json()["id"]

    j.offline_mode = True
    monkeypatch.setattr(j, "speak_offline", lambda _t: None)
    seen_histories: list[list[dict[str, str]]] = []
    seen_max_tokens: list[int | None] = []

    def _fake_agent(prompt: str, **kwargs):
        seen_histories.append(list(kwargs.get("history") or []))
        seen_max_tokens.append(kwargs.get("max_tokens"))
        return {"reply": f"Detailed reply to: {prompt}", "tools_used": []}

    monkeypatch.setattr(local_llm, "run_local_agent", _fake_agent)

    long_prompt = "Explain how Windows DPAPI encryption protects local secrets safely in Python"
    r_cmd1 = client.post("/api/hud/command", json={"text": long_prompt, "session_id": sid_a})
    assert r_cmd1.status_code == 200
    body1 = r_cmd1.json()
    assert body1["ok"] is True
    assert body1["session_id"] == sid_a
    assert len(body1["title"]) <= 46
    assert body1["title"] != "New Chat"
    assert seen_max_tokens[-1] == 2048
    assert seen_histories[-1] == []

    # Second session must NOT leak into sid_a history
    r_cmd_b = client.post("/api/hud/command", json={"text": "Unrelated topic B"})
    assert r_cmd_b.status_code == 200
    sid_b = r_cmd_b.json()["session_id"]
    assert sid_b != sid_a

    # Resuming sid_a passes ONLY sid_a's prior turn as history
    r_cmd2 = client.post("/api/hud/command", json={"text": "How does entropy fit in?", "session_id": sid_a})
    assert r_cmd2.status_code == 200
    assert seen_histories[-1] == [
        {"role": "user", "content": long_prompt},
        {"role": "assistant", "content": f"Detailed reply to: {long_prompt}"},
    ]

    r_get_a = client.get(f"/api/chats/{sid_a}")
    assert r_get_a.status_code == 200
    assert r_get_a.json()["message_count"] == 4

    # Rename session (PATCH) & reject blank title
    assert client.patch(f"/api/chats/{sid_a}", json={"title": "   "}).status_code == 400
    r_ren = client.patch(f"/api/chats/{sid_a}", json={"title": "DPAPI Deep Dive"})
    assert r_ren.status_code == 200
    assert r_ren.json()["title"] == "DPAPI Deep Dive"

    # Delete session and verify its turns are gone
    r_del = client.delete(f"/api/chats/{sid_a}")
    assert r_del.status_code == 200
    assert r_del.json()["ok"] is True
    assert r_del.json()["deleted_turns"] == 2
    assert client.get(f"/api/chats/{sid_a}").status_code == 404
    assert client.delete(f"/api/chats/{sid_a}").status_code == 404

    # Remaining list still has sid_b and previous_chats
    remaining_ids = [s["id"] for s in client.get("/api/chats").json()["sessions"]]
    assert sid_b in remaining_ids
    assert "previous_chats" in remaining_ids
    assert sid_a not in remaining_ids

    # 3) response_style setting defaults to detailed and persists concise
    assert ss.load_settings()["response_style"] == "detailed"
    r_set = client.post("/api/settings", json={"response_style": "concise"})
    assert r_set.status_code == 200
    assert r_set.json()["settings"]["response_style"] == "concise"
    assert ss.load_settings()["response_style"] == "concise"

    detailed_txt = local_llm.get_response_style_instruction("detailed", voice_mode=False)
    concise_txt = local_llm.get_response_style_instruction("concise", voice_mode=False)
    voice_txt = local_llm.get_response_style_instruction("detailed", voice_mode=True)
    assert "follow-up" in detailed_txt.lower()
    assert "OS execution" in detailed_txt
    assert "direct" in concise_txt.lower()
    assert "2 to 4" in voice_txt


def test_local_agent_uses_2048_num_predict_and_history_for_text(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import types
    from jarvis.core import local_llm

    monkeypatch.setattr(local_llm, "is_ollama_available", lambda **kwargs: True)
    captured: list[dict] = []

    class _FakeOllama:
        def __init__(self, **kwargs):
            pass

        def chat(self, **kwargs):
            captured.append(kwargs)
            return types.SimpleNamespace(
                message=types.SimpleNamespace(role="assistant", content="Full detailed response.", tool_calls=[])
            )

    monkeypatch.setattr(local_llm.ollama, "Client", _FakeOllama)
    res = local_llm.run_local_agent(
        "Follow up question",
        system_prompt="You are Jarvis.",
        history=[{"role": "user", "content": "First Q"}, {"role": "assistant", "content": "First A"}],
        voice_mode=False,
    )
    assert res["reply"] == "Full detailed response."
    assert captured[0]["options"]["num_predict"] == 2048
    roles_contents = [(m["role"], m["content"]) for m in captured[0]["messages"] if isinstance(m, dict)]
    assert ("user", "First Q") in roles_contents
    assert ("assistant", "First A") in roles_contents
    assert roles_contents[-1] == ("user", "Follow up question")


def test_hud_appearance_settings_persistence_and_auth(isolated_data_dir: Path) -> None:
    from jarvis.core import settings_store as ss

    defaults = ss.load_settings()
    assert defaults["theme_mode"] == "auto"
    assert defaults["accent_color"] == "mono"
    assert defaults["pill_position"] == "top-center"

    # Normalize valid values and top/bottom aliases; reject invalid values back to defaults
    saved = ss.save_settings({
        "theme_mode": "dark",
        "accent_color": "terracotta",
        "pill_position": "bottom",
    })
    assert saved["theme_mode"] == "dark"
    assert saved["accent_color"] == "terracotta"
    assert saved["pill_position"] == "bottom-center"
    assert ss.load_settings()["accent_color"] == "terracotta"

    bad = ss.save_settings({
        "theme_mode": "neon",
        "accent_color": "cyberpunk",
        "pill_position": "left-edge",
    })
    assert bad["theme_mode"] == "auto"
    assert bad["accent_color"] == "mono"
    assert bad["pill_position"] == "top-center"

    j, client = _make_client(isolated_data_dir)
    unauth = TestClient(create_app(j))
    assert unauth.post("/api/settings", json={"theme_mode": "light"}).status_code == 401

    r_ok = client.post(
        "/api/settings",
        json={
            "theme_mode": "light",
            "accent_color": "sage",
            "pill_position": "bottom-center",
        },
    )
    assert r_ok.status_code == 200
    s_out = r_ok.json()["settings"]
    assert s_out["theme_mode"] == "light"
    assert s_out["accent_color"] == "sage"
    assert s_out["pill_position"] == "bottom-center"

    r_get = client.get("/api/settings")
    assert r_get.status_code == 200
    assert r_get.json()["settings"]["theme_mode"] == "light"
    assert r_get.json()["settings"]["accent_color"] == "sage"
    assert r_get.json()["settings"]["pill_position"] == "bottom-center"


def test_hud_js_api_modes_dimensions_and_window_controls(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis.core import settings_store as ss

    class _FakeWin:
        def __init__(self) -> None:
            self.width = 1100
            self.height = 740
            self.x = 410
            self.y = 170
            self.on_top = False
            self.hidden = False
            self.minimized = False
            self.maximized = False
            self.destroyed = False
            self.calls: list[tuple] = []

        def resize(self, w: int, h: int) -> None:
            self.width, self.height = int(w), int(h)
            self.calls.append(("resize", int(w), int(h)))

        def move(self, x: int, y: int) -> None:
            self.x, self.y = int(x), int(y)
            self.calls.append(("move", int(x), int(y)))

        def minimize(self) -> None:
            self.minimized = True
            self.calls.append(("minimize",))

        def maximize(self) -> None:
            self.maximized = True
            self.calls.append(("maximize",))

        def restore(self) -> None:
            self.maximized = False
            self.minimized = False
            self.calls.append(("restore",))

        def hide(self) -> None:
            self.hidden = True
            self.calls.append(("hide",))

        def show(self) -> None:
            self.hidden = False
            self.calls.append(("show",))

        def destroy(self) -> None:
            self.destroyed = True
            self.calls.append(("destroy",))

    screens = [{"x": 0, "y": 0, "width": 1920, "height": 1080}]
    monkeypatch.setattr(hud.webview, "screens", screens)
    monkeypatch.setattr(hud, "apply_window_chrome", lambda *_a, **_kw: True)
    monkeypatch.setattr(hud, "_set_native_min_size", lambda *_a, **_kw: None)
    monkeypatch.setattr(hud, "_apply_native_maximized_bounds", lambda *_a, **_kw: None)
    monkeypatch.setattr(hud, "_get_native_work_area", lambda *_a, **_kw: None)

    ss.save_settings({"pill_position": "top-center"})
    win = _FakeWin()
    api = hud.HudApi(
        initial_state={"width": 1100, "height": 740, "x": 410, "y": 170, "maximized": False},
        session_token="tok_test",
    )
    api.attach_window(win)

    assert api.get_session_token() == "tok_test"
    assert api.get_system_theme() in ("light", "dark")

    # Invalid mode fails safely without changing current mode
    bad = api.set_hud_mode("orbital")
    assert bad["ok"] is False
    assert bad["mode"] == "workspace"
    assert win.width == 1100 and win.height == 740

    # Switch to Ambient Pill (380x56, always-on-top, top-center)
    res_pill = api.set_hud_mode("pill")
    assert res_pill["ok"] is True
    assert res_pill["mode"] == "pill"
    assert (win.width, win.height) == (380, 56)
    assert win.on_top is True
    assert win.x == (1920 - 380) // 2
    assert win.y == hud.PILL_MARGIN

    # Drag pill and verify recenter_pill snaps back to docked position
    api.on_moved(120, 260)
    win.move(120, 260)
    res_rc = api.recenter_pill()
    assert res_rc["ok"] is True
    assert win.x == (1920 - 380) // 2
    assert win.y == hud.PILL_MARGIN

    # Bottom-center dock setting
    ss.save_settings({"pill_position": "bottom-center"})
    res_rc_b = api.recenter_pill()
    assert res_rc_b["pill_position"] == "bottom-center"
    assert win.y == 1080 - 56 - hud.PILL_MARGIN

    # Quick Drawer (560x480, always-on-top, anchored to pill and clamped on-screen)
    res_drawer = api.set_hud_mode("drawer")
    assert res_drawer["ok"] is True
    assert res_drawer["mode"] == "drawer"
    assert (win.width, win.height) == (560, 480)
    assert win.on_top is True
    assert 0 <= win.x <= 1920 - 560
    assert 0 <= win.y <= 1080 - 480

    # Maximize is a no-op outside workspace mode
    assert api.toggle_maximize()["maximized"] is False
    assert win.maximized is False

    # Restore Workspace (1100x740, normal z-order)
    res_ws = api.set_hud_mode("workspace")
    assert res_ws["ok"] is True
    assert res_ws["mode"] == "workspace"
    assert (win.width, win.height) == (1100, 740)
    assert win.on_top is False

    # Workspace minimize, maximize toggle, and close_to_tray (hides, never destroys)
    assert api.toggle_maximize()["maximized"] is True
    assert win.maximized is True
    assert api.toggle_maximize()["maximized"] is False
    assert win.maximized is False
    assert api.minimize_window()["ok"] is True
    assert win.minimized is True
    assert api.close_to_tray() == {"ok": True, "hidden": True}
    assert win.hidden is True
    assert win.destroyed is False
    assert api.show_window() == {"ok": True, "hidden": False}
    assert win.hidden is False

    # Confirm frameless config and zero pure #FFFFFF surfaces in CSS
    root = Path(__file__).resolve().parent.parent
    hud_src = (root / "apps" / "windows" / "shell" / "hud.py").read_text(encoding="utf-8")
    css_src = (root / "apps" / "windows" / "ui" / "app.css").read_text(encoding="utf-8")
    assert '"frameless": True' in hud_src
    assert '"easy_drag": False' in hud_src
    assert "DWMWA_WINDOW_CORNER_PREFERENCE" in hud_src
    assert "#FFFFFF" not in css_src.upper()
    assert "#FFF;" not in css_src.upper()
    assert "https://" not in css_src.lower()


@pytest.mark.windows
def test_no_eager_com_uia_toast_imports_before_webview_start() -> None:
    import subprocess
    import sys

    script = (
        "import sys\n"
        "import apps.windows.shell.hud\n"
        "import jarvis.tools.actions\n"
        "import jarvis.platform.windows.notifier\n"
        "forbidden = ['pywinauto', 'comtypes', 'uiautomation', 'jarvis.platform.windows.uia', 'windows_toasts']\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "loaded += [m for m in sys.modules if m == 'winrt' or m.startswith('winrt.')]\n"
        "assert not loaded, f'Eager COM/UIA/toast imports found: {loaded}'\n"
        "assert getattr(sys, 'coinit_flags', None) is None, f'coinit_flags mutated: {sys.coinit_flags}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        creationflags=hud.CREATE_NO_WINDOW,
        timeout=20,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_hud_webview2_storage_http_wait_and_boot_log(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.server
    import os
    import threading

    captured_start: dict = {}

    class _FakeLoadedEvent(list):
        def __iadd__(self, fn):
            self.append(fn)
            return self

        def wait(self, _timeout: float = 0.0) -> bool:
            return True

    class _FakeEvents:
        def __init__(self) -> None:
            self.loaded = _FakeLoadedEvent()
            self.before_show = []
            self.shown = []
            self.resized = []
            self.moved = []
            self.maximized = []
            self.minimized = []
            self.restored = []
            self.closing = []
            self.closed = []

    class _FakeEvtList(list):
        def __iadd__(self, fn):
            self.append(fn)
            return self

    class _FakeWin:
        def __init__(self) -> None:
            self.loaded_urls: list[str] = []
            self.js_calls: list[str] = []
            self.events = _FakeEvents()
            for attr in (
                "before_show", "shown", "resized", "moved",
                "maximized", "minimized", "restored", "closing", "closed",
            ):
                setattr(self.events, attr, _FakeEvtList())

        def load_url(self, url: str) -> None:
            self.loaded_urls.append(url)

        def evaluate_js(self, script: str) -> None:
            self.js_calls.append(script)

    # 1) hud.main() isolates storage to DATA_DIR/webview2_cache, sets WEBVIEW2_USER_DATA_FOLDER, and writes hud_boot.log
    orig_probe_tcp = hud._probe_tcp_port
    orig_probe_http = hud._probe_http_ready
    fake_win = _FakeWin()
    monkeypatch.setattr(hud, "_acquire_hud_single_instance_mutex", lambda: (True, None))
    monkeypatch.setattr(hud, "_probe_tcp_port", lambda **kw: True)
    monkeypatch.setattr(hud, "_probe_http_ready", lambda *a, **kw: True)
    monkeypatch.setattr(hud.webview, "screens", [])
    monkeypatch.setattr(hud.webview, "create_window", lambda **kw: fake_win)

    def _capture_start(*args, **kwargs):
        captured_start.update(kwargs)

    monkeypatch.setattr(hud.webview, "start", _capture_start)
    monkeypatch.delenv("WEBVIEW2_USER_DATA_FOLDER", raising=False)

    hud.main()

    expected_storage = isolated_data_dir / "webview2_cache"
    assert expected_storage.is_dir()
    assert os.environ.get("WEBVIEW2_USER_DATA_FOLDER") == str(expected_storage)
    assert captured_start["storage_path"] == str(expected_storage)
    assert captured_start["private_mode"] is False
    boot_log = isolated_data_dir / "logs" / "hud_boot.log"
    assert boot_log.exists()
    log_text = boot_log.read_text(encoding="utf-8")
    assert "webview2_cache" in log_text
    assert "coinit_flags=" in log_text

    # 2) require_http=True waits until server returns HTTP 200 (ignores non-200 / closed port)
    monkeypatch.setattr(hud, "_probe_tcp_port", orig_probe_tcp)
    monkeypatch.setattr(hud, "_probe_http_ready", orig_probe_http)
    class _Handler(http.server.BaseHTTPRequestHandler):
        calls = 0

        def do_GET(self):
            type(self).calls += 1
            code = 503 if type(self).calls < 2 else 200
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        win_http = _FakeWin()
        assert hud._run_startup_worker(
            win_http,
            "tok",
            backend_managed=True,
            host="127.0.0.1",
            port=port,
            timeout_sec=5.0,
            poll_interval=0.05,
            require_http=True,
        ) is True
        assert _Handler.calls >= 2
        assert win_http.loaded_urls == [f"http://127.0.0.1:{port}/"]
    finally:
        srv.shutdown()
        srv.server_close()

    # 3) Duplicate HUD mutex exits cleanly and signals existing window without calling webview.start
    signaled: list[bool] = []
    monkeypatch.setattr(hud, "_acquire_hud_single_instance_mutex", lambda: (False, None))
    monkeypatch.setattr(hud, "_signal_existing_hud_window", lambda: signaled.append(True) or True)
    start_called = []
    monkeypatch.setattr(hud.webview, "start", lambda *a, **kw: start_called.append(True))
    hud.main()
    assert signaled == [True]
    assert start_called == []


@pytest.mark.windows
def test_main_single_instance_mutex_and_hud_notifier_thread_isolation(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    import threading
    import main as main_mod
    from jarvis.platform.windows import notifier as notifier_mod

    # 1) Second acquire on same named mutex returns (False, None) cleanly
    mname = rf"Local\JarvisTestMutex_{isolated_data_dir.name}"
    ok1, h1 = main_mod._acquire_single_instance_mutex(mname)
    assert ok1 is True and h1 is not None
    try:
        ok2, h2 = main_mod._acquire_single_instance_mutex(mname)
        assert ok2 is False and h2 is None
    finally:
        main_mod._release_single_instance_mutex(h1)

    # 2) WindowsNotifier real init executes on a dedicated background worker thread
    init_threads: list[str] = []

    class _FakeWT:
        class InteractableWindowsToaster:
            def __init__(self, _name: str) -> None:
                init_threads.append(threading.current_thread().name)

    monkeypatch.setattr(notifier_mod, "_load_windows_toasts_module", lambda: _FakeWT)
    n = notifier_mod.WindowsNotifier(async_dispatch=False)
    toaster, interactive, _mod = n._init_real_toaster()
    assert toaster is not None
    assert interactive is True
    assert init_threads == ["jarvis-toast-init"]
    assert ctypes.sizeof(ctypes.c_void_p) in (4, 8)






