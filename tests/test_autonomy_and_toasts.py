"""Offline unit tests for Configurable Autonomy Modes, Sensitive-Action Escalator, and WindowsNotifier."""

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
from jarvis.core.settings_store import load_settings
from jarvis.platform.windows.notifier import WindowsNotifier
from jarvis.engine.checkpoint_store import CheckpointStore
from jarvis.engine.hud_broker import HighRiskConfirmationError, HudPermissionBroker
from jarvis.engine.interactions_client import InteractionsClient
from jarvis.engine.task_manager import TaskManager, parse_task_command
from jarvis.engine.task_runner import PlanOutput, PlanStep, TaskRunner, VerificationOutput, _cli_main
from jarvis.security import permission_broker as pb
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


def _make_fake_client(handler: Callable[[Dict[str, Any], int], Any]) -> Any:
    calls: List[Dict[str, Any]] = []

    class _FakeInteractionsAPI:
        def create(self, **kwargs: Any) -> Any:
            calls.append(dict(kwargs))
            return handler(kwargs, len(calls))

    return SimpleNamespace(interactions=_FakeInteractionsAPI())


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


# ---------------------------------------------------------------------------
# (a) strict vs balanced vs autonomous evaluation
# ---------------------------------------------------------------------------
def test_autonomy_modes_strict_balanced_autonomous() -> None:
    routine_click = {"element": "Next Page", "ref": "e5"}
    write_args = {"path": "notes/summary.md", "content": "hello world"}
    shell_args = {"command": "Get-Process"}

    # strict: all CONFIRM prompt, HIGH_RISK stays HIGH_RISK
    assert pb.evaluate_effective_tier("browser_click", routine_click, autonomy_mode="strict")[0] == pb.CONFIRM
    assert pb.evaluate_effective_tier("write_file", write_args, autonomy_mode="strict")[0] == pb.CONFIRM
    assert pb.evaluate_effective_tier("run_shell_command", shell_args, autonomy_mode="strict")[0] == pb.HIGH_RISK

    # balanced: routine UI/browser/screen clicks auto-allow; write_file stays CONFIRM; HIGH_RISK floor holds
    assert pb.evaluate_effective_tier("browser_click", routine_click, autonomy_mode="balanced")[0] == pb.AUTO_ALLOW
    assert pb.evaluate_effective_tier("uia_click_control", {"title_re": "Calc", "name": "7"}, autonomy_mode="balanced")[0] == pb.AUTO_ALLOW
    assert pb.evaluate_effective_tier("screen_click_point", {"x": 100, "y": 200, "description": "Menu icon"}, autonomy_mode="balanced")[0] == pb.AUTO_ALLOW
    assert pb.evaluate_effective_tier("write_file", write_args, autonomy_mode="balanced")[0] == pb.CONFIRM
    assert pb.evaluate_effective_tier("run_shell_command", shell_args, autonomy_mode="balanced")[0] == pb.HIGH_RISK

    # autonomous: non-sensitive CONFIRM including write_file auto-allow; HIGH_RISK floor holds
    assert pb.evaluate_effective_tier("browser_click", routine_click, autonomy_mode="autonomous")[0] == pb.AUTO_ALLOW
    assert pb.evaluate_effective_tier("write_file", write_args, autonomy_mode="autonomous")[0] == pb.AUTO_ALLOW
    assert pb.evaluate_effective_tier("run_shell_command", shell_args, autonomy_mode="autonomous")[0] == pb.HIGH_RISK
    assert pb.evaluate_effective_tier("uia_send_keys", {"title_re": "Notepad", "keys": "^a"}, autonomy_mode="autonomous")[0] == pb.HIGH_RISK


# ---------------------------------------------------------------------------
# (b) Sensitive-Action Escalator forces CONFIRM even in autonomous mode
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "tool_name,args,expected_kw",
    [
        ("browser_click", {"element": "Delete repository", "ref": "e9"}, "delete"),
        ("browser_click", {"element": "Buy Now", "ref": "e10"}, "buy"),
        ("browser_type", {"element": "Input", "text": "my password"}, "password"),
        ("browser_click", {"element": "Checkout", "url": "https://shop.example/checkout"}, "checkout"),
        ("screen_click_point", {"x": 300, "y": 400, "description": "Place Order button"}, "place order"),
        ("browser_click", {"element": "Sign Out"}, "sign out"),
        ("browser_type", {"element": "Security", "text": "123456 otp"}, "otp"),
        ("browser_type", {"element": "Input", "text": "cvv 999"}, "cvv"),
        ("browser_type", {"element": "Billing", "text": "123"}, "billing"),
        ("browser_type", {"element": "Card number", "text": "4111"}, "card number"),
        ("uia_click_control", {"title_re": "Settings", "name": "Uninstall"}, "uninstall"),
        ("write_file", {"path": "delete_everything.txt", "content": "x"}, "delete"),
    ],
)
def test_sensitive_action_escalator_forces_confirm_in_autonomous(
    tool_name: str,
    args: Dict[str, Any],
    expected_kw: str,
) -> None:
    for mode in ("balanced", "autonomous"):
        tier, reason = pb.evaluate_effective_tier(
            tool_name,
            args,
            autonomy_mode=mode,
            allowed_similar_tools={tool_name},
        )
        assert tier == pb.CONFIRM, f"{tool_name} ({args}) in {mode} returned {tier}"
        assert reason == f"sensitive_escalated:{expected_kw}"

    # Non-sensitive words containing substrings (e.g. 'display' != 'pay') must NOT escalate
    assert pb.find_sensitive_action_match("browser_click", {"element": "Display settings"}) is None
    assert pb.find_sensitive_action_match("browser_click", {"element": "Next chapter"}) is None


# ---------------------------------------------------------------------------
# (c) HIGH_RISK hard floor across all modes and allow_similar_for_task
# ---------------------------------------------------------------------------
def test_high_risk_floor_cannot_be_bypassed_by_mode_or_allow_similar() -> None:
    broker = HudPermissionBroker(default_autonomy_mode="autonomous", default_timeout=0.5)
    events: List[Dict[str, Any]] = []
    broker.set_event_callback(events.append)

    for mode in ("strict", "balanced", "autonomous"):
        broker.set_task_autonomy_mode("t_hr", mode)
        tier, reason = pb.evaluate_effective_tier(
            "run_shell_command",
            {"command": "echo hi"},
            autonomy_mode=mode,
            allowed_similar_tools={"run_shell_command", "uia_send_keys"},
        )
        assert tier == pb.HIGH_RISK
        assert reason == "high_risk_floor"

    # Attempting allow_similar_for_task=True on HIGH_RISK approval must NOT grant future auto-allows
    def _wait_and_approve() -> None:
        assert _wait_until(lambda: broker.get_pending_approval("t_hr") is not None)
        appr = broker.get_pending_approval("t_hr")
        assert appr is not None
        assert appr["allow_similar_available"] is False
        with pytest.raises(HighRiskConfirmationError):
            broker.resolve_task_approval(
                "t_hr",
                appr["approval_id"],
                "approve",
                confirm_high_risk=False,
                allow_similar_for_task=True,
            )
        resolved = broker.resolve_task_approval(
            "t_hr",
            appr["approval_id"],
            "approve",
            confirm_high_risk=True,
            allow_similar_for_task=True,
        )
        assert resolved is not None
        assert resolved["allow_similar_for_task"] is False

    th = threading.Thread(target=_wait_and_approve, daemon=True)
    th.start()
    dec = broker.request_approval_sync("run_shell_command", {"command": "echo 1"}, task_id="t_hr")
    th.join(timeout=2.0)
    assert dec.approved is True
    assert broker.get_allowed_similar_tools("t_hr") == ()

    # Subsequent call MUST still prompt and time out
    dec2 = broker.request_approval_sync("run_shell_command", {"command": "echo 2"}, timeout=0.12, task_id="t_hr")
    assert dec2.approved is False
    assert dec2.reason == "hud_timeout"


# ---------------------------------------------------------------------------
# (d) allow_similar_for_task skips future non-sensitive CONFIRM calls in same task only
# ---------------------------------------------------------------------------
def test_allow_similar_for_task_scoped_and_escalates_sensitive(isolated_data_dir: Path) -> None:
    broker = HudPermissionBroker(default_autonomy_mode="strict", default_timeout=0.3)

    # First non-sensitive write_file in task_A prompts -> approve with allow_similar_for_task=True
    def _approve_similar() -> None:
        assert _wait_until(lambda: broker.get_pending_approval("task_A") is not None)
        appr = broker.get_pending_approval("task_A")
        assert appr is not None
        assert appr["allow_similar_available"] is True
        res = broker.resolve_task_approval(
            "task_A",
            appr["approval_id"],
            "approve",
            allow_similar_for_task=True,
        )
        assert res is not None
        assert res["allow_similar_for_task"] is True

    th = threading.Thread(target=_approve_similar, daemon=True)
    th.start()
    d1 = broker.request_approval_sync("write_file", {"path": "a.txt", "content": "1"}, task_id="task_A")
    th.join(timeout=2.0)
    assert d1.approved is True

    # Second non-sensitive write_file in task_A auto-allows immediately
    d2 = broker.request_approval_sync("write_file", {"path": "b.txt", "content": "2"}, timeout=0.1, task_id="task_A")
    assert d2.approved is True
    assert d2.reason == "allow_similar_task_grant"

    # Sensitive write_file in task_A MUST still escalate to CONFIRM (times out with no approval)
    d3 = broker.request_approval_sync("write_file", {"path": "delete_all.txt", "content": "x"}, timeout=0.12, task_id="task_A")
    assert d3.approved is False
    assert d3.reason == "hud_timeout"

    # Different task_B MUST still prompt (grant is strictly scoped to task_A)
    d4 = broker.request_approval_sync("write_file", {"path": "c.txt", "content": "3"}, timeout=0.12, task_id="task_B")
    assert d4.approved is False
    assert d4.reason == "hud_timeout"

    # Same grant clears on clear_task_state
    broker.clear_task_state("task_A")
    d5 = broker.request_approval_sync("write_file", {"path": "d.txt", "content": "4"}, timeout=0.12, task_id="task_A")
    assert d5.approved is False
    assert d5.reason == "hud_timeout"


# ---------------------------------------------------------------------------
# (e) WindowsNotifier inline Approve/Deny only for CONFIRM, never HIGH_RISK, and safe failure
# ---------------------------------------------------------------------------
def test_windows_notifier_callbacks_high_risk_guard_and_error_safety() -> None:
    shown: List[Any] = []
    decisions: List[Tuple[str, str, str]] = []
    focused: List[bool] = []
    state = {"enabled": True, "hud_focused": False, "raise_err": False}

    class _FakeToaster:
        def show_toast(self, toast: Any) -> None:
            if state["raise_err"]:
                raise RuntimeError("WinRT toast service offline")
            shown.append(toast)

    notifier = WindowsNotifier(
        is_enabled_fn=lambda: state["enabled"],
        is_hud_focused_fn=lambda: state["hud_focused"],
        focus_hud_fn=lambda: focused.append(True) or True,
        toaster_factory=lambda _app: (_FakeToaster(), True),
        async_dispatch=False,
    )

    # 1) CONFIRM approval toast includes Approve & Deny inline buttons
    ok_c = notifier.notify_approval_required(
        {
            "task_id": "t1",
            "approval_id": "a1",
            "tier": "CONFIRM",
            "tool": "write_file",
            "target": "report.md",
        },
        on_decision=lambda tid, aid, act: decisions.append((tid, aid, act)),
    )
    assert ok_c is True
    assert len(shown) == 1
    toast_c = shown[0]
    btn_labels = [getattr(b, "content", None) or b.get("label") for b in (getattr(toast_c, "actions", None) or toast_c.get("buttons", []))]
    assert "Approve" in btn_labels and "Deny" in btn_labels
    title_c = toast_c.text_fields[0] if hasattr(toast_c, "text_fields") else toast_c["title"]
    assert title_c == "Jarvis Needs Approval"

    # Clicking inline Approve resolves via callback (using serialized JSON button payload)
    cb_c = toast_c.on_activated if hasattr(toast_c, "on_activated") else toast_c["on_activated"]
    actions_c = list(getattr(toast_c, "actions", None) or toast_c.get("buttons", []))
    approve_arg = getattr(actions_c[0], "arguments", None) or actions_c[0]["arguments"]
    cb_c(SimpleNamespace(arguments=approve_arg))
    assert decisions == [("t1", "a1", "approve")]

    # Clicking toast body focuses HUD
    cb_c(SimpleNamespace(arguments=""))
    assert focused == [True]

    # 2) HIGH_RISK approval toast MUST NOT include inline Approve button
    ok_h = notifier.notify_approval_required(
        {
            "task_id": "t2",
            "approval_id": "a2",
            "tier": "HIGH_RISK",
            "tool": "run_shell_command",
            "target": "Remove-Item foo",
        },
        on_decision=lambda tid, aid, act: decisions.append((tid, aid, act)),
    )
    assert ok_h is True
    toast_h = shown[1]
    hr_actions = list(getattr(toast_h, "actions", None) or (toast_h.get("buttons", []) if isinstance(toast_h, dict) else []))
    assert hr_actions == []
    title_h = toast_h.text_fields[0] if hasattr(toast_h, "text_fields") else toast_h["title"]
    assert title_h == "Jarvis High-Risk Approval"

    # Attempting forged approve argument on HIGH_RISK toast callback MUST focus HUD, NEVER approve
    decisions.clear()
    cb_h = toast_h.on_activated if hasattr(toast_h, "on_activated") else toast_h["on_activated"]
    cb_h(SimpleNamespace(arguments="approve:t2:a2"))
    assert decisions == []
    assert len(focused) == 2

    # 3) Done toast fires only when unfocused and enabled
    assert notifier.notify_task_finished("t1", "completed", summary="All done") is True
    assert len(shown) == 3
    state["hud_focused"] = True
    assert notifier.notify_task_finished("t1", "completed", summary="Ignored") is False
    state["hud_focused"] = False
    state["enabled"] = False
    assert notifier.notify_task_finished("t1", "completed", summary="Disabled") is False
    assert notifier.notify_approval_required({"task_id": "t3", "approval_id": "a3", "tier": "CONFIRM", "tool": "write_file"}) is False

    # 4) Backend exception degrades gracefully without crashing
    state["enabled"] = True
    state["raise_err"] = True
    assert notifier.notify_task_finished("t1", "failed", summary="Boom") is False


# ---------------------------------------------------------------------------
# (f) FastAPI autonomy endpoints, per-task override, CLI --mode, packaging & HUD
# ---------------------------------------------------------------------------
def test_autonomy_api_cli_hud_and_packaging_spec(isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # parse_task_command supports --mode=<mode> and --mode <mode>
    p1 = parse_task_command("/task --mode=autonomous write report.md")
    assert p1 is not None and p1["autonomy_mode"] == "autonomous"
    p2 = parse_task_command("/task --mode strict --browser open example.com")
    assert p2 is not None and p2["autonomy_mode"] == "strict"

    # CLI --mode passes autonomy_mode into TaskRunner
    cli_seen: Dict[str, Any] = {}

    class _DummyRunner:
        def __init__(self, **kwargs: Any) -> None:
            cli_seen.update(kwargs)

        def start_task(self, goal: str) -> Dict[str, Any]:
            return {"task_id": "t_cli", "status": "completed", "goal": goal, "steps": []}

        def close(self) -> None:
            return None

    import jarvis.engine.task_runner as tr_mod

    monkeypatch.setattr(tr_mod, "TaskRunner", _DummyRunner)
    assert _cli_main(["--goal", "Click next", "--mode", "balanced", "--non-interactive"]) == 0
    assert cli_seen.get("autonomy_mode") == "balanced"

    # FastAPI endpoints: auth, persistence, validation, per-task override, and allow_similar_for_task
    toasts_seen: List[Tuple[str, Dict[str, Any]]] = []

    class _RecordingNotifier:
        def notify_approval_required(self, approval: Dict[str, Any], **_kw: Any) -> bool:
            toasts_seen.append(("approval_required", dict(approval)))
            return True

        def notify_task_finished(self, task_id: str, status: str, summary: str = "", **_kw: Any) -> bool:
            toasts_seen.append(("done", {"task_id": task_id, "status": status, "summary": summary}))
            return True

    def _two_writes_factory(**kwargs: Any) -> TaskRunner:
        state = {"count": 0}

        def handler(req: Dict[str, Any], idx: int) -> Any:
            sys_inst = str(req.get("system_instruction") or "")
            if req.get("response_format") and "planner" in sys_inst.lower():
                return _make_interaction(
                    f"ap_{idx}",
                    output_text=PlanOutput(
                        steps=[
                            PlanStep(description="Write 1", phase="act", tool_name="write_file", tool_args={"path": "1.txt", "content": "a"}, expected_postcondition="ok"),
                            PlanStep(description="Write 2", phase="act", tool_name="write_file", tool_args={"path": "2.txt", "content": "b"}, expected_postcondition="ok"),
                        ]
                    ).model_dump_json(),
                )
            if req.get("response_format") and "verifier" in sys_inst.lower():
                return _make_interaction(f"av_{idx}", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
            if state["count"] < 2:
                state["count"] += 1
                n = state["count"]
                return _make_interaction(
                    f"aa_{idx}",
                    function_calls=[(f"ac_{n}", "write_file", {"path": f"{n}.txt", "content": "x"})],
                )
            return _make_interaction(f"ad_{idx}", output_text="written")

        return TaskRunner(
            interactions_client=InteractionsClient(client=_make_fake_client(handler), permission_broker=kwargs["permission_broker"]),
            store=kwargs["store"],
            tool_map={"write_file": lambda path, content: {"ok": True, "path": path}},
            permission_broker=kwargs["permission_broker"],
            autonomy_mode=kwargs.get("autonomy_mode"),
            enable_local_fallback=False,
            on_event=kwargs["on_event"],
        )

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    mgr = TaskManager(
        store=CheckpointStore(isolated_data_dir / "jarvis_memory.db"),
        notifier=_RecordingNotifier(),
        runner_factory=_two_writes_factory,
        approval_timeout_s=5.0,
    )
    j.task_manager = mgr
    app = create_app(j)
    unauth = TestClient(app)
    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    try:
        assert unauth.get("/api/settings/autonomy").status_code == 401
        assert unauth.put("/api/settings/autonomy", json={"autonomy_mode": "strict"}).status_code == 401

        r_get = auth.get("/api/settings/autonomy")
        assert r_get.status_code == 200
        assert r_get.json()["autonomy_mode"] == "balanced"
        assert r_get.json()["notifications_enabled"] is True

        assert auth.put("/api/settings/autonomy", json={"autonomy_mode": "invalid_mode"}).status_code == 400
        r_put = auth.put("/api/settings/autonomy", json={"autonomy_mode": "strict", "notifications_enabled": False})
        assert r_put.status_code == 200
        assert r_put.json()["autonomy_mode"] == "strict"
        assert r_put.json()["notifications_enabled"] is False
        assert load_settings()["autonomy_mode"] == "strict"
        assert load_settings()["notifications_enabled"] is False

        # Start task with explicit per-task override 'strict', approve first write_file with allow_similar_for_task=True
        r_start = auth.post("/api/tasks", json={"goal": "Two writes", "autonomy_mode": "strict"})
        assert r_start.status_code == 200
        tid = r_start.json()["task_id"]
        assert r_start.json()["task"]["autonomy_mode"] == "strict"
        assert _wait_until(lambda: mgr.broker.get_pending_approval(tid) is not None)
        appr = auth.get(f"/api/tasks/{tid}").json()["approval"]
        assert appr["allow_similar_available"] is True

        r_ok = auth.post(
            f"/api/tasks/{tid}/approvals/{appr['approval_id']}",
            json={"decision": "approve", "allow_similar_for_task": True},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["approval"]["allow_similar_for_task"] is True
        # Second write_file must auto-approve without waiting for another prompt!
        assert mgr.wait_for_task(tid, timeout=5.0)
        assert auth.get(f"/api/tasks/{tid}").json()["task"]["status"] == "completed"
        assert any(kind == "approval_required" for kind, _ in toasts_seen)
        assert any(kind == "done" for kind, _ in toasts_seen)
    finally:
        mgr.shutdown()

    # PyInstaller spec & requirements include windows-toasts / winrt
    spec_text = (_ROOT / "apps" / "windows" / "packaging" / "jarvis.spec").read_text(encoding="utf-8")
    req_text = (_ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "windows_toasts" in spec_text
    assert "winrt" in spec_text
    assert "windows-toasts" in req_text

    # HUD controls present with strict CSP (no inline onclick)
    hud_html = (_ROOT / "apps" / "windows" / "ui" / "hud.html").read_text(encoding="utf-8")
    app_js = (_ROOT / "apps" / "windows" / "ui" / "app.js").read_text(encoding="utf-8")
    assert "onclick=" not in hud_html.lower()
    for el_id in (
        "globalAutonomySelect",
        "globalNotificationsToggle",
        "taskAutonomyMode",
        "taskApprovalAllowSimilarBtn",
        "taskApprovalEscalatedBadge",
    ):
        assert f'id="{el_id}"' in hud_html, el_id
    assert "/api/settings/autonomy" in app_js
    assert "allow_similar_for_task" in app_js
    assert "Approve &amp; Allow Similar (This Task)" in hud_html
