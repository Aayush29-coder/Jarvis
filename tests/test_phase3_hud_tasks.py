"""Phase 3 tests: HudPermissionBroker, TaskManager, /api/tasks* SSE & auth, chat routing, and HUD UI."""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi.testclient import TestClient
import pytest

from jarvis.core.server import create_app
from jarvis.engine.checkpoint_store import CheckpointStore
from jarvis.engine.hud_broker import (
    DEFAULT_HUD_APPROVAL_TIMEOUT_S,
    HighRiskConfirmationError,
    HudPermissionBroker,
)
from jarvis.engine.interactions_client import InteractionsClient
from jarvis.engine.task_manager import TaskManager, parse_task_command
from jarvis.engine.task_runner import PlanOutput, PlanStep, TaskRunner, VerificationOutput
from jarvis.security.permission_broker import CONFIRM, HIGH_RISK
from main import JarvisCore

_ROOT = Path(__file__).resolve().parent.parent


def _make_interaction(
    interaction_id: str,
    *,
    output_text: str = "",
    function_calls: Optional[List[Tuple[str, str, Dict[str, Any]]]] = None,
) -> SimpleNamespace:
    steps = []
    if function_calls:
        for cid, name, args in function_calls:
            steps.append(SimpleNamespace(type="function_call", id=cid, name=name, arguments=args))
    elif output_text:
        steps.append(
            SimpleNamespace(
                type="model_output",
                content=[SimpleNamespace(type="text", text=output_text)],
            )
        )
    return SimpleNamespace(id=interaction_id, output_text=output_text, steps=steps)


def _make_fake_client(handler: Callable[[Dict[str, Any], int], Any]) -> Tuple[Any, List[Dict[str, Any]]]:
    calls: List[Dict[str, Any]] = []

    class _FakeInteractionsAPI:
        def create(self, **kwargs: Any) -> Any:
            calls.append(dict(kwargs))
            return handler(kwargs, len(calls))

    fake = SimpleNamespace(interactions=_FakeInteractionsAPI())
    return fake, calls


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _parse_sse_events(raw_text: str) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    cur_event = "message"
    cur_data: List[str] = []
    cur_id: Optional[str] = None
    for line in raw_text.splitlines():
        if not line:
            if cur_data:
                data_str = "\n".join(cur_data)
                try:
                    payload = json.loads(data_str)
                except Exception:
                    payload = {"raw": data_str}
                events.append({"event": cur_event, "id": cur_id, "data": payload})
            cur_event = "message"
            cur_data = []
            cur_id = None
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("id:"):
            cur_id = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            cur_data.append(line.split(":", 1)[1].strip())
    if cur_data:
        try:
            payload = json.loads("\n".join(cur_data))
        except Exception:
            payload = {"raw": "\n".join(cur_data)}
        events.append({"event": cur_event, "id": cur_id, "data": payload})
    return events


def _make_jarvis_with_manager(
    isolated_data_dir: Path,
    *,
    runner_factory: Optional[Callable[..., TaskRunner]] = None,
    approval_timeout_s: float = 5.0,
) -> Tuple[JarvisCore, CheckpointStore, TaskManager, TestClient, TestClient]:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.load_modules()
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    mgr = TaskManager(
        store=store,
        approval_timeout_s=approval_timeout_s,
        runner_factory=runner_factory,
    )
    j.task_manager = mgr
    app = create_app(j)
    unauth = TestClient(app)
    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    return j, store, mgr, unauth, auth


# ---------------------------------------------------------------------------
# (a) Session-token auth enforcement across every /api/tasks* endpoint
# ---------------------------------------------------------------------------
def test_all_task_routes_require_session_token(isolated_data_dir: Path) -> None:
    j, _store, mgr, unauth, auth = _make_jarvis_with_manager(isolated_data_dir)
    app = unauth.app
    bad = TestClient(app, headers={"X-Jarvis-Session-Token": "wrong-session-token"})

    routes = [
        ("POST", "/api/tasks", {"goal": "test goal"}),
        ("GET", "/api/tasks", None),
        ("GET", "/api/tasks/task_123", None),
        ("POST", "/api/tasks/task_123/pause", None),
        ("POST", "/api/tasks/task_123/resume", None),
        ("POST", "/api/tasks/task_123/cancel", None),
        ("POST", "/api/tasks/task_123/approvals/apr_1", {"decision": "approve", "confirm_high_risk": True}),
        ("GET", "/api/tasks/task_123/events", None),
    ]
    for method, path, body in routes:
        r_no_tok = unauth.request(method, path, json=body)
        assert r_no_tok.status_code == 401, f"{method} {path} missing token returned {r_no_tok.status_code}"
        r_bad_tok = bad.request(method, path, json=body)
        assert r_bad_tok.status_code == 401, f"{method} {path} bad token returned {r_bad_tok.status_code}"

    # Authenticated 404 check on missing task
    assert auth.get("/api/tasks/does-not-exist").status_code == 404
    assert auth.post("/api/tasks/does-not-exist/pause").status_code == 404
    assert auth.post("/api/tasks/does-not-exist/resume").status_code == 404
    assert auth.post("/api/tasks/does-not-exist/cancel").status_code == 404
    assert auth.get("/api/tasks/does-not-exist/events").status_code == 404
    assert auth.get("/api/tasks").status_code == 200
    mgr.shutdown()


# ---------------------------------------------------------------------------
# (b) CONFIRM tool pauses, streams SSE events, resumes on approve, denies cleanly
# ---------------------------------------------------------------------------
def test_confirm_tool_approve_and_deny_with_sse_stream(isolated_data_dir: Path, tmp_path: Path) -> None:
    target_approve = tmp_path / "approved.txt"
    target_deny = tmp_path / "denied.txt"
    browser_clicks: List[Dict[str, Any]] = []

    def _make_scripted_factory(tool_call_name: str, tool_args: Dict[str, Any], target_file: Optional[Path] = None):
        def _factory(**kwargs: Any) -> TaskRunner:
            state = {"called_tool": False}

            def handler(req: Dict[str, Any], idx: int) -> Any:
                sys_inst = str(req.get("system_instruction") or "")
                if req.get("response_format") and "planner" in sys_inst.lower():
                    return _make_interaction(
                        f"plan_{idx}",
                        output_text=PlanOutput(
                            steps=[
                                PlanStep(
                                    description=f"Run {tool_call_name}",
                                    phase="act",
                                    tool_name=tool_call_name,
                                    tool_args=tool_args,
                                    expected_postcondition=f"{tool_call_name} outcome handled",
                                )
                            ]
                        ).model_dump_json(),
                    )
                if req.get("response_format") and "verifier" in sys_inst.lower():
                    return _make_interaction(
                        f"ver_{idx}",
                        output_text=VerificationOutput(verified=True, reason="observed cleanly", goal_satisfied=True).model_dump_json(),
                    )
                if not state["called_tool"]:
                    state["called_tool"] = True
                    return _make_interaction(
                        f"act_{idx}",
                        function_calls=[(f"call_{idx}", tool_call_name, tool_args)],
                    )
                return _make_interaction(f"act_done_{idx}", output_text="step finished")

            fake_client, _calls = _make_fake_client(handler)

            def _write_file(path: str, content: str) -> Dict[str, Any]:
                p = Path(path)
                p.write_text(content, encoding="utf-8")
                return {"ok": True, "path": str(p), "bytes_written": len(content)}

            def _browser_click(element: str, ref: str = "") -> Dict[str, Any]:
                browser_clicks.append({"element": element, "ref": ref})
                return {"ok": True, "clicked": element, "ref": ref}

            return TaskRunner(
                interactions_client=InteractionsClient(client=fake_client, permission_broker=kwargs["permission_broker"]),
                store=kwargs["store"],
                tool_map={"write_file": _write_file, "browser_click": _browser_click},
                permission_broker=kwargs["permission_broker"],
                enable_local_fallback=False,
                on_event=kwargs["on_event"],
            )

        return _factory

    # 1) Approve write_file (CONFIRM) -> writes file and completes
    _j, _store, mgr, _unauth, auth = _make_jarvis_with_manager(
        isolated_data_dir,
        runner_factory=_make_scripted_factory(
            "write_file",
            {"path": str(target_approve), "content": "phase3-ok"},
            target_file=target_approve,
        ),
    )
    try:
        r_start = auth.post("/api/tasks", json={"goal": "Write approved note"})
        assert r_start.status_code == 200
        body = r_start.json()
        assert body["ok"] is True
        tid = body["task_id"]

        assert _wait_until(lambda: mgr.broker.get_pending_approval(tid) is not None)
        detail = auth.get(f"/api/tasks/{tid}").json()
        assert detail["task"]["display_status"] == "waiting_approval"
        appr = detail["approval"]
        assert appr is not None
        assert appr["tool"] == "write_file"
        assert appr["tier"] == CONFIRM
        assert str(target_approve) in appr["target"]
        assert not target_approve.exists()

        # Approve it!
        r_appr = auth.post(
            f"/api/tasks/{tid}/approvals/{appr['approval_id']}",
            json={"decision": "approve", "confirm_high_risk": False},
        )
        assert r_appr.status_code == 200
        assert r_appr.json()["ok"] is True
        assert r_appr.json()["approval"]["approved"] is True

        assert mgr.wait_for_task(tid, timeout=5.0)
        assert target_approve.read_text(encoding="utf-8") == "phase3-ok"

        final_detail = auth.get(f"/api/tasks/{tid}").json()
        assert final_detail["task"]["status"] == "completed"
        assert final_detail["approval"] is None
        assert final_detail["task"]["final_output"] == "step finished"
        assert "[write_file -> OK]" not in final_detail["task"]["final_output"]

        listed = auth.get("/api/tasks").json()["tasks"]
        matching = [t for t in listed if t["task_id"] == tid]
        assert len(matching) == 1
        assert matching[0]["final_output"] == "step finished"

        # SSE replay includes expected lifecycle events and done carries final_output
        r_sse = auth.get(f"/api/tasks/{tid}/events")
        assert r_sse.status_code == 200
        assert "text/event-stream" in r_sse.headers["content-type"]
        parsed_sse = _parse_sse_events(r_sse.text)
        ev_names = [e["event"] for e in parsed_sse]
        for expected in ("snapshot", "planning", "plan", "act", "approval_required", "approval_resolved", "tool", "verify", "done"):
            assert expected in ev_names, f"Missing SSE event '{expected}' in {ev_names}"
        done_ev = next(e["data"] for e in parsed_sse if e["event"] == "done")
        assert done_ev["final_output"] == "step finished"
        assert "[write_file -> OK]" not in done_ev["final_output"]
    finally:
        mgr.shutdown()

    # 2) Deny browser_click (CONFIRM) -> never clicks, records denial cleanly
    _j2, _store2, mgr2, _unauth2, auth2 = _make_jarvis_with_manager(
        isolated_data_dir,
        runner_factory=_make_scripted_factory(
            "browser_click",
            {"element": "Submit Order", "ref": "e42"},
        ),
    )
    try:
        tid2 = auth2.post("/api/tasks", json={"goal": "Click submit button", "enable_browser": True}).json()["task_id"]
        assert _wait_until(lambda: mgr2.broker.get_pending_approval(tid2) is not None)
        appr2 = auth2.get(f"/api/tasks/{tid2}").json()["approval"]
        assert appr2["tool"] == "browser_click"
        assert appr2["tier"] == CONFIRM

        r_deny = auth2.post(
            f"/api/tasks/{tid2}/approvals/{appr2['approval_id']}",
            json={"decision": "deny", "confirm_high_risk": False},
        )
        assert r_deny.status_code == 200
        assert r_deny.json()["approval"]["approved"] is False
        assert mgr2.wait_for_task(tid2, timeout=5.0)
        assert browser_clicks == []
        step_res = auth2.get(f"/api/tasks/{tid2}").json()["task"]["steps"][0]["actual_result"]
        assert "DENIED" in step_res
        assert "user_denied" in step_res
    finally:
        mgr2.shutdown()


# ---------------------------------------------------------------------------
# (c) HIGH_RISK requires confirm_high_risk=True
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "tool_name,tool_args",
    [
        ("run_shell_command", {"command": "Write-Output 'hi'"}),
        ("uia_send_keys", {"title_re": "Notepad", "keys": "^a"}),
    ],
)
def test_high_risk_requires_explicit_second_confirmation(
    isolated_data_dir: Path,
    tool_name: str,
    tool_args: Dict[str, Any],
) -> None:
    executed: List[str] = []

    def _factory(**kwargs: Any) -> TaskRunner:
        state = {"called_tool": False}

        def handler(req: Dict[str, Any], idx: int) -> Any:
            sys_inst = str(req.get("system_instruction") or "")
            if req.get("response_format") and "planner" in sys_inst.lower():
                return _make_interaction(
                    f"hp_{idx}",
                    output_text=PlanOutput(
                        steps=[
                            PlanStep(
                                description=f"Invoke {tool_name}",
                                phase="act",
                                tool_name=tool_name,
                                tool_args=tool_args,
                                expected_postcondition="high-risk action ran after confirm",
                            )
                        ]
                    ).model_dump_json(),
                )
            if req.get("response_format") and "verifier" in sys_inst.lower():
                return _make_interaction(
                    f"hv_{idx}",
                    output_text=VerificationOutput(verified=True, reason="confirmed", goal_satisfied=True).model_dump_json(),
                )
            if not state["called_tool"]:
                state["called_tool"] = True
                return _make_interaction(
                    f"ha_{idx}",
                    function_calls=[(f"hc_{idx}", tool_name, tool_args)],
                )
            return _make_interaction(f"hd_{idx}", output_text="done")

        fake_client, _ = _make_fake_client(handler)

        def _fake_tool(**_kw: Any) -> Dict[str, Any]:
            executed.append(tool_name)
            return {"ok": True, "tool": tool_name}

        return TaskRunner(
            interactions_client=InteractionsClient(client=fake_client, permission_broker=kwargs["permission_broker"]),
            store=kwargs["store"],
            tool_map={tool_name: _fake_tool},
            permission_broker=kwargs["permission_broker"],
            enable_local_fallback=False,
            on_event=kwargs["on_event"],
        )

    _j, _store, mgr, _unauth, auth = _make_jarvis_with_manager(isolated_data_dir, runner_factory=_factory)
    try:
        tid = auth.post("/api/tasks", json={"goal": f"Run {tool_name}"}).json()["task_id"]
        assert _wait_until(lambda: mgr.broker.get_pending_approval(tid) is not None)
        appr = auth.get(f"/api/tasks/{tid}").json()["approval"]
        assert appr["tier"] == HIGH_RISK
        aid = appr["approval_id"]

        # Generic WS resolution must NOT approve HIGH_RISK without explicit confirm_high_risk
        assert mgr.broker.resolve_approval(aid, approved=True, source="hud") is False

        # API approval without confirm_high_risk=True must reject with 400 and keep approval pending
        r_reject = auth.post(
            f"/api/tasks/{tid}/approvals/{aid}",
            json={"decision": "approve", "confirm_high_risk": False},
        )
        assert r_reject.status_code == 400
        assert "confirm_high_risk" in r_reject.json()["error"]
        assert mgr.broker.get_pending_approval(tid) is not None
        assert executed == []

        # Direct broker call also raises HighRiskConfirmationError
        with pytest.raises(HighRiskConfirmationError):
            mgr.broker.resolve_task_approval(tid, aid, "approve", confirm_high_risk=False)

        # Invalid decision rejected with 400
        assert auth.post(f"/api/tasks/{tid}/approvals/{aid}", json={"decision": "maybe"}).status_code == 400

        # Explicit confirm_high_risk=True succeeds and runs tool
        r_ok = auth.post(
            f"/api/tasks/{tid}/approvals/{aid}",
            json={"decision": "approve", "confirm_high_risk": True},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["approval"]["approved"] is True
        assert mgr.wait_for_task(tid, timeout=5.0)
        assert executed == [tool_name]
    finally:
        mgr.shutdown()


# ---------------------------------------------------------------------------
# (d) Pause, resume, cancel (browser teardown), timeout, and shutdown cleanup
# ---------------------------------------------------------------------------
def test_pause_resume_cancel_and_timeout_cleanup(isolated_data_dir: Path) -> None:
    close_calls: List[str] = []

    class _FakeBrowserManager:
        def close(self) -> bool:
            close_calls.append("closed")
            return True

    def _blocking_factory(**kwargs: Any) -> TaskRunner:
        state = {"called_tool": False}

        def handler(req: Dict[str, Any], idx: int) -> Any:
            sys_inst = str(req.get("system_instruction") or "")
            if req.get("response_format") and "planner" in sys_inst.lower():
                return _make_interaction(
                    f"cp_{idx}",
                    output_text=PlanOutput(
                        steps=[
                            PlanStep(
                                description="Click risky button",
                                phase="act",
                                tool_name="browser_click",
                                tool_args={"element": "Continue", "ref": "e1"},
                                expected_postcondition="clicked",
                            )
                        ]
                    ).model_dump_json(),
                )
            if req.get("response_format") and "verifier" in sys_inst.lower():
                return _make_interaction(
                    f"cv_{idx}",
                    output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json(),
                )
            if not state["called_tool"]:
                state["called_tool"] = True
                return _make_interaction(
                    f"ca_{idx}",
                    function_calls=[(f"cc_{idx}", "browser_click", {"element": "Continue", "ref": "e1"})],
                )
            return _make_interaction(f"cd_{idx}", output_text="clicked")

        fake_client, _ = _make_fake_client(handler)
        return TaskRunner(
            interactions_client=InteractionsClient(client=fake_client, permission_broker=kwargs["permission_broker"]),
            store=kwargs["store"],
            tool_map={"browser_click": lambda element, ref="": {"ok": True, "element": element}},
            permission_broker=kwargs["permission_broker"],
            browser_manager=_FakeBrowserManager(),
            enable_local_fallback=False,
            on_event=kwargs["on_event"],
        )

    _j, _store, mgr, _unauth, auth = _make_jarvis_with_manager(
        isolated_data_dir,
        runner_factory=_blocking_factory,
        approval_timeout_s=5.0,
    )
    try:
        # 1) Pause wakes pending approval immediately (strict mode so non-sensitive 'Continue' prompts)
        tid = auth.post(
            "/api/tasks",
            json={"goal": "Pause test", "enable_browser": True, "autonomy_mode": "strict"},
        ).json()["task_id"]
        assert _wait_until(lambda: mgr.broker.get_pending_approval(tid) is not None)
        t0 = time.monotonic()
        r_pause = auth.post(f"/api/tasks/{tid}/pause")
        assert r_pause.status_code == 200
        assert r_pause.json()["task"]["status"] == "paused"
        assert mgr.wait_for_task(tid, timeout=2.0)
        assert (time.monotonic() - t0) < 2.0
        assert mgr.broker.get_pending_approval(tid) is None

        # 2) Resume re-runs from paused state, then cancel wakes approval and closes browser
        r_res = auth.post(f"/api/tasks/{tid}/resume")
        assert r_res.status_code == 200
        assert _wait_until(lambda: mgr.broker.get_pending_approval(tid) is not None)

        close_calls.clear()
        r_cancel = auth.post(f"/api/tasks/{tid}/cancel")
        assert r_cancel.status_code == 200
        assert r_cancel.json()["task"]["status"] == "failed"
        assert r_cancel.json()["task"]["cancelled"] is True
        assert mgr.wait_for_task(tid, timeout=2.0)
        assert mgr.broker.get_pending_approval(tid) is None
        assert len(close_calls) >= 1
    finally:
        mgr.shutdown()

    # 3) Approval timeout defaults to 300s and auto-denies cleanly with reason="hud_timeout"
    assert DEFAULT_HUD_APPROVAL_TIMEOUT_S == 300.0
    events: List[Dict[str, Any]] = []
    broker = HudPermissionBroker(default_timeout=0.15, event_cb=events.append)
    decision = broker.request_approval_sync("write_file", {"path": "out.txt", "content": "x"}, task_id="t_timeout")
    assert decision.approved is False
    assert decision.reason == "hud_timeout"
    assert decision.source == "timeout"
    assert [e["type"] for e in events] == ["approval_required", "approval_resolved"]

    # 4) FastAPI lifespan shutdown tears down active worker & closes browser
    shutdown_closes: List[bool] = []

    class _ShutdownBrowser:
        def close(self) -> bool:
            shutdown_closes.append(True)
            return True

    def _shut_factory(**kwargs: Any) -> TaskRunner:
        def handler(req: Dict[str, Any], idx: int) -> Any:
            sys_inst = str(req.get("system_instruction") or "")
            if req.get("response_format"):
                return _make_interaction(
                    f"sp_{idx}",
                    output_text=PlanOutput(
                        steps=[PlanStep(description="S", phase="act", tool_name="write_file", tool_args={"path": "a.txt", "content": "b"}, expected_postcondition="ok")]
                    ).model_dump_json(),
                )
            return _make_interaction(
                f"sa_{idx}",
                function_calls=[(f"sc_{idx}", "write_file", {"path": "a.txt", "content": "b"})],
            )

        fake_client, _ = _make_fake_client(handler)
        return TaskRunner(
            interactions_client=InteractionsClient(client=fake_client, permission_broker=kwargs["permission_broker"]),
            store=kwargs["store"],
            tool_map={"write_file": lambda path, content: {"ok": True}},
            permission_broker=kwargs["permission_broker"],
            browser_manager=_ShutdownBrowser(),
            enable_local_fallback=False,
            on_event=kwargs["on_event"],
        )

    j_s = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j_s.load_modules()
    j_s.task_manager = TaskManager(store=CheckpointStore(isolated_data_dir / "jarvis_memory.db"), runner_factory=_shut_factory)
    app_s = create_app(j_s)
    with TestClient(app_s, headers={"X-Jarvis-Session-Token": j_s.hud_session_token}) as c:
        tid_s = c.post("/api/tasks", json={"goal": "Shutdown test", "enable_browser": True}).json()["task_id"]
        assert _wait_until(lambda: j_s.task_manager.broker.get_pending_approval(tid_s) is not None)
    assert j_s.task_manager.wait_for_task(tid_s, timeout=2.0)
    assert len(shutdown_closes) >= 1


# ---------------------------------------------------------------------------
# (e) Intent routing: simple chat stays fast; /task dispatches to TaskManager
# ---------------------------------------------------------------------------
def test_chat_routing_keeps_simple_chat_fast_and_dispatches_tasks(isolated_data_dir: Path) -> None:
    # Unit checks for parse_task_command
    assert parse_task_command("hi") is None
    assert parse_task_command("What is the capital of France?") is None
    assert parse_task_command("explain Python decorators") is None
    assert parse_task_command("open notepad") is None

    parsed_browser = parse_task_command("/task --browser --model gemini-3.8-flash navigate to https://example.com and verify heading")
    assert parsed_browser is not None
    assert parsed_browser["enable_browser"] is True
    assert parsed_browser["enable_uia"] is False
    assert parsed_browser["model"] == "gemini-3.8-flash"
    assert "example.com" in parsed_browser["goal"]

    parsed_uia = parse_task_command("/task --uia --no-local-fallback type hello in Notepad")
    assert parsed_uia is not None
    assert parsed_uia["enable_uia"] is True
    assert parsed_uia["no_local_fallback"] is True

    parsed_natural = parse_task_command(
        "Open the browser, navigate to https://example.com, click Sign In, and then verify the login form appeared"
    )
    assert parsed_natural is not None
    assert parsed_natural["enable_browser"] is True
    assert parsed_natural["explicit"] is False

    # End-to-end /api/hud/command + /command routing
    started_calls: List[Dict[str, Any]] = []

    def _recording_factory(**kwargs: Any) -> TaskRunner:
        started_calls.append(
            {
                "enable_browser": kwargs.get("enable_browser"),
                "enable_uia": kwargs.get("enable_uia"),
                "planner_chain": kwargs.get("planner_chain"),
                "enable_local_fallback": kwargs.get("enable_local_fallback"),
            }
        )

        def handler(req: Dict[str, Any], idx: int) -> Any:
            if req.get("response_format") and "planner" in str(req.get("system_instruction") or "").lower():
                return _make_interaction(
                    f"rp_{idx}",
                    output_text=PlanOutput(
                        steps=[PlanStep(description="Done", phase="act", expected_postcondition="ok")]
                    ).model_dump_json(),
                )
            if req.get("response_format"):
                return _make_interaction(
                    f"rv_{idx}",
                    output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json(),
                )
            return _make_interaction(f"ra_{idx}", output_text="finished")

        fake_client, _ = _make_fake_client(handler)
        return TaskRunner(
            interactions_client=InteractionsClient(client=fake_client, permission_broker=kwargs["permission_broker"]),
            store=kwargs["store"],
            tool_map={},
            permission_broker=kwargs["permission_broker"],
            enable_local_fallback=False,
            on_event=kwargs["on_event"],
        )

    j, _store, mgr, _unauth, auth = _make_jarvis_with_manager(isolated_data_dir, runner_factory=_recording_factory)
    j.api_key_ready = True
    j.client = object()
    try:
        # Normal chat stays on existing fast path (never calls TaskManager)
        r_chat = auth.post("/api/hud/command", json={"text": "what is two plus two?"})
        assert r_chat.status_code == 200
        assert r_chat.json()["ok"] is True
        assert r_chat.json().get("source") != "task_engine"
        assert started_calls == []

        # Bare /task returns helpful usage error without spawning
        r_empty = auth.post("/api/hud/command", json={"text": "/task"})
        assert r_empty.status_code == 200
        assert r_empty.json()["ok"] is False
        assert started_calls == []

        # /task ... dispatches directly to TaskManager with browser detection
        r_task = auth.post("/api/hud/command", json={"text": "/task --browser check https://example.com"})
        assert r_task.status_code == 200
        t_body = r_task.json()
        assert t_body["ok"] is True
        assert t_body["source"] == "task_engine"
        assert t_body["enable_browser"] is True
        assert t_body["task_id"]
        assert mgr.wait_for_task(t_body["task_id"], timeout=5.0)
        assert len(started_calls) == 1
        assert started_calls[0]["enable_browser"] is True

        # /command also routes /task ... cleanly
        r_cmd = auth.post("/command", json={"text": "/task --uia inspect Notepad window"})
        assert r_cmd.status_code == 200
        c_body = r_cmd.json()
        assert c_body["status"] == "task_started"
        assert c_body["enable_uia"] is True
        assert mgr.wait_for_task(c_body["task_id"], timeout=5.0)
        assert len(started_calls) == 2
        assert started_calls[1]["enable_uia"] is True
    finally:
        mgr.shutdown()


def test_hud_task_panel_and_approval_controls_present() -> None:
    hud_html = (_ROOT / "apps" / "windows" / "ui" / "hud.html").read_text(encoding="utf-8")
    app_js = (_ROOT / "apps" / "windows" / "ui" / "app.js").read_text(encoding="utf-8")
    app_css = (_ROOT / "apps" / "windows" / "ui" / "app.css").read_text(encoding="utf-8")

    for html_id in (
        "viewTasks",
        "taskLaunchForm",
        "activeTaskStatusBadge",
        "activeTaskSteps",
        "taskApprovalCard",
        "taskHighRiskConfirmCheck",
        "taskApprovalApproveBtn",
        "taskApprovalDenyBtn",
        "taskPauseBtn",
        "taskResumeBtn",
        "taskCancelBtn",
        "taskHistoryList",
        "chatActiveTaskBar",
        "navTasksBadge",
    ):
        assert f'id="{html_id}"' in hud_html, f"Missing element id={html_id} in apps/windows/ui/hud.html"

    # Zero inline onclick handlers (strict CSP)
    assert "onclick=" not in hud_html.lower()
    assert "/api/tasks" in app_js
    assert "confirm_high_risk" in app_js
    assert "waiting_approval" in app_css
    assert ".task-high-risk-confirm" in app_css
    assert 'id="activeTaskResultBox"' in hud_html
    assert 'id="taskCopyResultBtn"' in hud_html
    assert 'id="activeTaskResultText"' in hud_html
    assert "final_output" in app_js
    assert "task-step-output" in app_js
    assert "task-step-output" in app_css


def test_completed_task_final_output_in_rest_sse_ws_and_chat(isolated_data_dir: Path, tmp_path: Path) -> None:
    from jarvis.memory.memory import get_chat_session_messages

    out_file = tmp_path / "summary.txt"

    def _tool_only_factory(**kwargs: Any) -> TaskRunner:
        state = {"wrote": False}

        def handler(req: Dict[str, Any], idx: int) -> Any:
            sys_inst = str(req.get("system_instruction") or "")
            if req.get("response_format") and "planner" in sys_inst.lower():
                return _make_interaction(
                    f"fo_p_{idx}",
                    output_text=PlanOutput(
                        steps=[
                            PlanStep(
                                description="Write summary file",
                                phase="act",
                                tool_name="write_file",
                                tool_args={"path": str(out_file), "content": "hello output"},
                                expected_postcondition="summary.txt exists",
                            )
                        ]
                    ).model_dump_json(),
                )
            if req.get("response_format") and "verifier" in sys_inst.lower():
                return _make_interaction(
                    f"fo_v_{idx}",
                    output_text=VerificationOutput(
                        verified=True,
                        goal_satisfied=True,
                        reason="Confirmed file written.",
                        observed_outcome="summary.txt written with 12 bytes",
                    ).model_dump_json(),
                )
            if not state["wrote"]:
                state["wrote"] = True
                return _make_interaction(
                    f"fo_a_{idx}",
                    function_calls=[(f"fo_c_{idx}", "write_file", {"path": str(out_file), "content": "hello output"})],
                )
            # Tool-only step with no trailing prose -> triggers clean fallback synthesis
            return _make_interaction(f"fo_end_{idx}", output_text="")

        fake_client, _ = _make_fake_client(handler)

        def _write(path: str, content: str) -> Dict[str, Any]:
            p = Path(path)
            p.write_text(content, encoding="utf-8")
            return {"ok": True, "path": str(p), "bytes_written": len(content)}

        return TaskRunner(
            interactions_client=InteractionsClient(client=fake_client, permission_broker=kwargs["permission_broker"]),
            store=kwargs["store"],
            tool_map={"write_file": _write},
            permission_broker=kwargs["permission_broker"],
            enable_local_fallback=False,
            on_event=kwargs["on_event"],
        )

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.load_modules()
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    j.task_manager = TaskManager(store=store, runner_factory=_tool_only_factory, approval_timeout_s=5.0)
    app = create_app(j)
    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    try:
        with auth.websocket_connect("/ws/telemetry") as ws:
            ws.send_text(json.dumps({"type": "auth", "token": j.hud_session_token}))
            _ = json.loads(ws.receive_text())  # logs_init

            r_cmd = auth.post("/api/hud/command", json={"text": "/task write summary.txt"})
            assert r_cmd.status_code == 200
            cmd_body = r_cmd.json()
            assert cmd_body["source"] == "task_engine"
            tid = cmd_body["task_id"]
            sid = cmd_body["session_id"]

            assert _wait_until(lambda: j.task_manager.broker.get_pending_approval(tid) is not None)
            appr = auth.get(f"/api/tasks/{tid}").json()["approval"]
            assert auth.post(
                f"/api/tasks/{tid}/approvals/{appr['approval_id']}",
                json={"decision": "approve", "confirm_high_risk": False},
            ).status_code == 200

            assert j.task_manager.wait_for_task(tid, timeout=5.0)

            ws_msgs: List[Dict[str, Any]] = []
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                msg = json.loads(ws.receive_text())
                ws_msgs.append(msg)
                if msg.get("type") == "cloud_reply" and msg.get("source") == "task_engine":
                    break

            detail = auth.get(f"/api/tasks/{tid}").json()["task"]
            assert detail["status"] == "completed"
            final_out = detail["final_output"]
            assert final_out
            assert "[write_file -> OK]" not in final_out
            assert str(out_file) in final_out or "summary.txt" in final_out

            # Verify done SSE event includes final_output
            sse_evs = _parse_sse_events(auth.get(f"/api/tasks/{tid}/events").text)
            done_ev = next(e["data"] for e in sse_evs if e["event"] == "done")
            assert done_ev["final_output"] == final_out

            # Verify WS broadcast delivered both task_event(done) and chat cloud_reply
            cloud_replies = [m for m in ws_msgs if m.get("type") == "cloud_reply" and m.get("source") == "task_engine"]
            assert len(cloud_replies) == 1
            assert cloud_replies[0]["text"] == final_out
            assert cloud_replies[0]["task_id"] == tid
            assert cloud_replies[0]["session_id"] == sid

            # Verify chat transcript persisted final_output in SQLite
            chat = get_chat_session_messages(sid)
            assert chat is not None
            assistant_texts = [m["content"] for m in chat["messages"] if m["role"] == "assistant"]
            assert final_out in assistant_texts
    finally:
        j.task_manager.shutdown()

