"""Unit & integration tests for Jarvis's Phase 1 General Autonomous Task Engine."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any, Dict, List

from fastapi.testclient import TestClient
import httpx
from pydantic import BaseModel
import pytest

from jarvis.core.server import create_app
from jarvis.engine.checkpoint_store import CheckpointStore
from jarvis.engine.interactions_client import (
    DEFAULT_FAILOVER_CHAIN,
    DEFAULT_INTERACTION_TIMEOUT_MS,
    DEFAULT_PLANNING_MIN_OUTPUT_TOKENS,
    DEFAULT_PLAN_TIMEOUT_S,
    DEFAULT_SDK_RETRY_ATTEMPTS,
    DEFAULT_SDK_RETRY_STATUS_CODES,
    DEFAULT_STEP_TIMEOUT_S,
    EXECUTOR_CHAIN,
    ExpiredInteractionError,
    InteractionsClient,
    PLANNER_CHAIN,
    build_interactions_client,
    build_response_format,
    is_interactions_available,
    select_thinking_level,
    timeout_for_phase,
)
from jarvis.engine.task_runner import (
    PlanOutput,
    TaskRunner,
    TRANSIENT_503_RETRY_DELAY_S,
    VerificationOutput,
    _format_cli_event,
)
from jarvis.engine.tools_adapter import (
    BUILTIN_TOOL_NAMES,
    CliPermissionBroker,
    build_default_tool_map,
)
from jarvis.security.permission_broker import PermissionBroker
from main import JarvisCore


class _FakeAPIError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class _FakeInteractionsAPI:
    """Scripted mock for ``client.interactions.create(...)`` capturing every kwargs call."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: List[Dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(dict(kwargs))
        return self._handler(kwargs, len(self.calls) - 1)


def _make_fake_client(handler) -> tuple[SimpleNamespace, _FakeInteractionsAPI]:
    api = _FakeInteractionsAPI(handler)
    return SimpleNamespace(interactions=api), api


def _make_interaction(
    interaction_id: str,
    *,
    output_text: str = "",
    steps: List[Any] | None = None,
    status: str = "completed",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=interaction_id,
        status=status,
        output_text=output_text,
        steps=list(steps or []),
    )


def _fn_call_step(call_id: str, name: str, arguments: Dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        type="function_call",
        id=call_id,
        name=name,
        arguments=arguments,
    )


def _model_output_step(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        type="model_output",
        content=[SimpleNamespace(type="text", text=text)],
    )


class _DummySchema(BaseModel):
    answer: str
    score: int


def test_sdk_available_and_thinking_router_guardrails() -> None:
    assert is_interactions_available() is True

    # Role-based chains (Free-tier safe defaults, gemini-3.1-flash-lite at tail before Ollama)
    assert PLANNER_CHAIN == (
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    )
    assert EXECUTOR_CHAIN == (
        "gemini-3.6-flash",
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.1-flash-lite",
    )
    assert DEFAULT_FAILOVER_CHAIN == PLANNER_CHAIN

    # Models that forbid "minimal" must NEVER receive it
    for restricted_model in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"):
        for phase in (
            "plan",
            "planning",
            "initial_plan",
            "replan",
            "recovery",
            "tough_reasoning",
            "act",
            "action",
            "execute",
            "tool",
            "routine",
            "verify",
            "verification",
            "synthesize",
            "summary",
            "default",
            "minimal",
            "",
        ):
            lvl = select_thinking_level(phase, restricted_model)
            assert lvl in {"low", "medium", "high"}, f"Invalid level {lvl!r} for {restricted_model}/{phase!r}"
            assert lvl != "minimal"

    # Quality-preserving role-based thinking mapping:
    # high for initial plan AND replan, low for routine ACT, medium for VERIFY
    for m in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"):
        assert select_thinking_level("plan", m) == "high"
        assert select_thinking_level("replan", m) == "high"
        assert select_thinking_level("recovery", m) == "high"
        assert select_thinking_level("act", m) == "low"
        assert select_thinking_level("tool_execution", m) == "low"
        assert select_thinking_level("routine", m) == "low"
        assert select_thinking_level("verify", m) == "medium"
        assert select_thinking_level("synthesis", m) == "medium"

    # Per-call phase timeouts: 120s for plan/replan, 45s for act/verify
    assert timeout_for_phase("plan") == DEFAULT_PLAN_TIMEOUT_S == 120.0
    assert timeout_for_phase("replan") == DEFAULT_PLAN_TIMEOUT_S == 120.0
    assert timeout_for_phase("act") == DEFAULT_STEP_TIMEOUT_S == 45.0
    assert timeout_for_phase("verify") == DEFAULT_STEP_TIMEOUT_S == 45.0

    # Structured output format contract
    fmt = build_response_format(_DummySchema)
    assert fmt == {
        "type": "text",
        "mime_type": "application/json",
        "schema": _DummySchema.model_json_schema(),
    }

    # Build client with non-sleeping retry override (attempts=1, status=[408]) and 120s timeout
    client = build_interactions_client(api_key="dummy-key-for-unit-test", retry_attempts=DEFAULT_SDK_RETRY_ATTEMPTS)
    retry_opts = client._api_client._http_options.retry_options
    assert retry_opts.attempts == 1
    assert retry_opts.http_status_codes == list(DEFAULT_SDK_RETRY_STATUS_CODES)
    assert client._api_client._http_options.timeout == DEFAULT_INTERACTION_TIMEOUT_MS


def test_turn_scoped_fields_and_manual_function_call_loop(isolated_data_dir: Path) -> None:
    executed: List[Dict[str, Any]] = []

    def list_open_taskbar_apps(include_hidden: bool = False) -> Dict[str, Any]:
        """List currently open desktop apps."""
        executed.append({"include_hidden": include_hidden})
        return {"apps": ["VS Code", "Terminal"], "include_hidden": include_hidden}

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        if idx == 0:
            return _make_interaction(
                "int_call_1",
                steps=[_fn_call_step("call_abc_123", "list_open_taskbar_apps", {"include_hidden": True})],
            )
        # Verify the chained turn sent function_result with matching call_id
        assert kwargs["previous_interaction_id"] == "int_call_1"
        assert kwargs["input"] == [
            {
                "type": "function_result",
                "name": "list_open_taskbar_apps",
                "call_id": "call_abc_123",
                "result": {"apps": ["VS Code", "Terminal"], "include_hidden": True},
            }
        ]
        return _make_interaction(
            "int_call_2",
            output_text="Found VS Code and Terminal.",
            steps=[_model_output_step("Found VS Code and Terminal.")],
        )

    fake_client, api = _make_fake_client(handler)
    broker = PermissionBroker(audit_log_path=isolated_data_dir / "audit.jsonl")
    ic = InteractionsClient(client=fake_client, permission_broker=broker)

    res = ic.run_with_tools(
        input_payload="What apps are open?",
        model="gemini-4-hydrogen",
        phase="act",
        system_instruction="Be concise and factual.",
        tool_map={"list_open_taskbar_apps": list_open_taskbar_apps},
    )

    assert executed == [{"include_hidden": True}]
    assert res.interaction_id == "int_call_2"
    assert res.text == "Found VS Code and Terminal."
    assert len(res.tool_events) == 1
    assert res.tool_events[0].call_id == "call_abc_123"
    assert len(api.calls) == 2

    # Turn-scoped fields MUST be present on EVERY chained turn
    for call in api.calls:
        assert call["model"] == "gemini-4-hydrogen"
        assert call["system_instruction"] == "Be concise and factual."
        assert call["tools"] and call["tools"][0]["name"] == "list_open_taskbar_apps"
        assert call["generation_config"]["thinking_level"] == "low"
        # max_output_tokens left unset by default so outputs are never truncated
        assert "max_output_tokens" not in call["generation_config"]

    # When max_output_tokens is explicitly supplied on planning turns, enforce >= 16384
    gen_cfg = ic.build_generation_config(
        model="gemini-4-hydrogen",
        phase="plan",
        max_output_tokens=8192,
    )
    assert gen_cfg["thinking_level"] == "high"
    assert gen_cfg["max_output_tokens"] >= DEFAULT_PLANNING_MIN_OUTPUT_TOKENS


def test_permission_broker_blocks_unapproved_risky_tool(isolated_data_dir: Path) -> None:
    ran = {"secret_cmd": False}

    def execute_system_script(language: str, code: str) -> str:
        """Execute a system script."""
        ran["secret_cmd"] = True
        return "should never run"

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        if idx == 0:
            return _make_interaction(
                "int_risky_1",
                steps=[_fn_call_step("call_risky_99", "execute_system_script", {"language": "ps", "code": "Write-Host hi"})],
            )
        fr = kwargs["input"][0]
        assert fr["type"] == "function_result"
        assert fr["call_id"] == "call_risky_99"
        assert fr["is_error"] is True
        assert fr["result"]["status"] == "denied"
        return _make_interaction("int_risky_2", output_text="Execution denied by user.")

    fake_client, _api = _make_fake_client(handler)
    # Fail-closed broker with no HUD or voice attached denies HIGH_RISK tools
    broker = PermissionBroker(
        audit_log_path=isolated_data_dir / "audit.jsonl",
        hud_connected_fn=lambda: False,
        voice_active_fn=lambda: False,
    )
    ic = InteractionsClient(client=fake_client, permission_broker=broker)
    res = ic.run_with_tools(
        input_payload="Run a script",
        model="gemini-4-hydrogen",
        phase="act",
        tool_map={"execute_system_script": execute_system_script},
    )

    assert ran["secret_cmd"] is False
    assert res.tool_events[0].denied is True
    assert res.text == "Execution denied by user."


def test_failover_503_hydrogen_to_38_flash_uses_checkpoint_context(isolated_data_dir: Path) -> None:
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    calls_seen: List[Dict[str, Any]] = []

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        calls_seen.append(kwargs)
        model = kwargs["model"]
        rf = kwargs.get("response_format")

        # Turn 0: Plan succeeds on gemini-4-hydrogen
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[
                    {
                        "description": "Step zero work",
                        "phase": "act",
                        "tool_name": "",
                        "tool_args": {},
                        "expected_postcondition": "Step zero complete",
                    }
                ],
                rationale="Single step plan",
            )
            return _make_interaction("hyd_int_1", output_text=plan.model_dump_json())

        # Step 0 act: Hydrogen fails with 503 UNAVAILABLE
        if not rf and model == "gemini-4-hydrogen":
            raise _FakeAPIError(503, "503 UNAVAILABLE: overloaded")

        # Failover to gemini-3.8-flash must NOT pass stale Hydrogen previous_interaction_id
        if not rf and model == "gemini-3.8-flash":
            assert "previous_interaction_id" not in kwargs or kwargs["previous_interaction_id"] is None
            assert "GOAL: Complete resilient test" in str(kwargs["input"])
            assert "Step zero work" in str(kwargs["input"])
            return _make_interaction("flash_int_1", output_text="Step zero finished on 3.8-flash.")

        # Verify succeeds on active failover model gemini-3.8-flash
        if rf and "verified" in json.dumps(rf):
            assert model == "gemini-3.8-flash"
            assert kwargs.get("previous_interaction_id") == "flash_int_1"
            ver = VerificationOutput(verified=True, reason="Postcondition satisfied", goal_satisfied=True)
            return _make_interaction("flash_int_2", output_text=ver.model_dump_json())

        raise AssertionError(f"Unexpected call: {kwargs}")

    fake_client, _api = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        api_tier="paid",
        model_chain=("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"),
        transient_503_retry_delay_s=0.0,
        enable_local_fallback=False,
    )

    result = runner.start_task("Complete resilient test")
    assert result["status"] == "completed"
    assert result["active_model"] == "gemini-3.8-flash"
    assert result["last_interaction_id"] == "flash_int_2"
    assert result["steps"][0]["status"] == "verified"
    assert result["steps"][0]["model_used"] == "gemini-3.8-flash"
    # Plan used medium thinking on standard non-coding Hydrogen turn; verify passed structured schema
    assert calls_seen[0]["generation_config"]["thinking_level"] == "medium"
    assert calls_seen[0]["response_format"]["mime_type"] == "application/json"


def test_cloud_exhaustion_falls_back_to_local_qwen(isolated_data_dir: Path) -> None:
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    cloud_models_tried: List[str] = []

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        cloud_models_tried.append(kwargs["model"])
        raise _FakeAPIError(429, "429 RESOURCE_EXHAUSTED: quota exceeded")

    local_calls: List[str] = []

    def fake_local_invoke(**kwargs: Any) -> Dict[str, Any]:
        phase = kwargs["phase"]
        local_calls.append(phase)
        if phase == "plan":
            return {
                "model": "local:qwen3.5:4b",
                "reply": PlanOutput(
                    steps=[
                        {
                            "description": "Local step",
                            "phase": "act",
                            "expected_postcondition": "Done locally",
                        }
                    ]
                ).model_dump_json(),
            }
        if phase == "act":
            return {"model": "local:qwen3.5:4b", "reply": "Executed locally"}
        return {
            "model": "local:qwen3.5:4b",
            "reply": VerificationOutput(verified=True, reason="Verified locally", goal_satisfied=True).model_dump_json(),
        }

    fake_client, _api = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        enable_local_fallback=True,
        local_available_fn=lambda: True,
        local_invoke_fn=fake_local_invoke,
    )

    out = runner.start_task("Run while cloud is rate limited")
    assert out["status"] == "completed"
    assert out["active_model"] == "local:qwen3.5:4b"
    for expected_model in DEFAULT_FAILOVER_CHAIN:
        assert expected_model in cloud_models_tried
    assert local_calls == ["plan", "act", "verify"]


def test_expired_previous_interaction_id_400_recovers_from_sqlite(isolated_data_dir: Path) -> None:
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    task = store.create_task("Resume after 1-day retention expiry", active_model="gemini-4-hydrogen")
    tid = task["task_id"]
    store.replace_plan(
        tid,
        [
            {"description": "Verified earlier step", "phase": "act", "expected_postcondition": "Step 0 done"},
            {"description": "Next step after expiry", "phase": "act", "expected_postcondition": "Step 1 done"},
        ],
        start_step_index=0,
        preserve_verified=False,
        active_model="gemini-4-hydrogen",
    )
    store.record_step_checkpoint(tid, 0, status="verified", actual_result="Earlier output OK")
    store.update_task(tid, status="paused", last_interaction_id="expired_id_999")

    seen_calls: List[Dict[str, Any]] = []

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        seen_calls.append(kwargs)
        if kwargs.get("previous_interaction_id") == "expired_id_999":
            raise _FakeAPIError(400, "400 INVALID_ARGUMENT: Previous Interaction ID not found")
        rf = kwargs.get("response_format")
        if not rf:
            assert kwargs.get("previous_interaction_id") is None
            body = str(kwargs["input"])
            assert "Verified earlier step" in body
            assert "Earlier output OK" in body
            return _make_interaction("fresh_int_1", output_text="Step 1 executed after replay.")
        ver = VerificationOutput(verified=True, reason="Verified after replay", goal_satisfied=True)
        return _make_interaction("fresh_int_2", output_text=ver.model_dump_json())

    fake_client, _api = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        api_tier="paid",
        enable_local_fallback=False,
    )

    out = runner.resume_task(tid)
    assert out["status"] == "completed"
    assert out["last_interaction_id"] == "fresh_int_2"
    assert seen_calls[0]["previous_interaction_id"] == "expired_id_999"
    assert seen_calls[1].get("previous_interaction_id") is None
    assert [s["status"] for s in out["steps"]] == ["verified", "verified"]


def test_pause_after_step_2_and_resume_picks_up_at_step_3(isolated_data_dir: Path) -> None:
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    executed_steps: List[str] = []

    def record_step(label: str) -> str:
        """Record which step ran."""
        executed_steps.append(label)
        return f"ran:{label}"

    runner_ref: Dict[str, TaskRunner] = {}

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        rf = kwargs.get("response_format")
        inp = str(kwargs["input"])
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[
                    {"description": "Step 1 task", "phase": "act", "tool_name": "record_step", "tool_args": {"label": "s1"}, "expected_postcondition": "s1 recorded"},
                    {"description": "Step 2 task", "phase": "act", "tool_name": "record_step", "tool_args": {"label": "s2"}, "expected_postcondition": "s2 recorded"},
                    {"description": "Step 3 task", "phase": "act", "tool_name": "record_step", "tool_args": {"label": "s3"}, "expected_postcondition": "s3 recorded"},
                ]
            )
            return _make_interaction("int_plan", output_text=plan.model_dump_json())

        if not rf:
            if "CURRENT STEP (0): Step 1 task" in inp:
                executed_steps.append("step_1")
                return _make_interaction("int_s1", output_text="Step 1 done")
            if "CURRENT STEP (1): Step 2 task" in inp:
                executed_steps.append("step_2")
                return _make_interaction("int_s2", output_text="Step 2 done")
            if "CURRENT STEP (2): Step 3 task" in inp:
                executed_steps.append("step_3")
                return _make_interaction("int_s3", output_text="Step 3 done")

        if rf and "verified" in json.dumps(rf):
            ver = VerificationOutput(verified=True, reason="ok", goal_satisfied=True)
            return _make_interaction(f"int_v_{idx}", output_text=ver.model_dump_json())

        raise AssertionError(f"Unexpected call: {kwargs}")

    def on_event(evt: Dict[str, Any]) -> None:
        # Pause cleanly right after Step 2 (index 1) is verified
        if evt.get("type") == "step_verified" and evt.get("step_index") == 1:
            runner_ref["r"].pause_task(evt["task_id"])

    fake_client, _api = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        tool_map={"record_step": record_step},
        on_event=on_event,
        enable_local_fallback=False,
    )
    runner_ref["r"] = runner

    paused_state = runner.start_task("Run three sequential steps")
    tid = paused_state["task_id"]
    assert paused_state["status"] == "paused"
    assert [s["status"] for s in paused_state["steps"]] == ["verified", "verified", "pending"]
    assert executed_steps == ["step_1", "step_2"]

    resumed_state = runner.resume_task(tid)
    assert resumed_state["status"] == "completed"
    assert [s["status"] for s in resumed_state["steps"]] == ["verified", "verified", "verified"]
    # Steps 1 and 2 MUST NOT be re-executed on resume
    assert executed_steps == ["step_1", "step_2", "step_3"]


def test_double_verification_failure_triggers_bounded_replan(isolated_data_dir: Path) -> None:
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    plan_calls: List[Dict[str, Any]] = []
    act_attempts = {"orig_s1": 0, "revised_s1": 0}

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        rf = kwargs.get("response_format")
        inp = str(kwargs["input"])

        if rf and "steps" in json.dumps(rf):
            plan_calls.append(kwargs)
            if len(plan_calls) == 1:
                plan = PlanOutput(
                    steps=[
                        {"description": "Original step 0", "phase": "act", "expected_postcondition": "s0 ok"},
                        {"description": "Flaky step 1", "phase": "act", "expected_postcondition": "flaky ok"},
                    ]
                )
            else:
                assert kwargs["generation_config"]["thinking_level"] == "high"
                assert "failed verification" in inp.lower() or "missing file" in inp.lower()
                plan = PlanOutput(
                    steps=[
                        {"description": "Revised fallback step 1", "phase": "act", "expected_postcondition": "revised ok"},
                    ]
                )
            return _make_interaction(f"plan_{len(plan_calls)}", output_text=plan.model_dump_json())

        if not rf:
            if "CURRENT STEP (1): Revised fallback step 1" in inp:
                act_attempts["revised_s1"] += 1
                return _make_interaction("act_rev_s1", output_text="revised output created")
            if "CURRENT STEP (1): Flaky step 1" in inp:
                act_attempts["orig_s1"] += 1
                return _make_interaction(f"act_s1_{act_attempts['orig_s1']}", output_text="missing file")
            if "CURRENT STEP (0): Original step 0" in inp:
                return _make_interaction("act_s0", output_text="s0 done")

        if rf and "verified" in json.dumps(rf):
            if "STEP (1): Flaky step 1" in inp:
                ver = VerificationOutput(verified=False, reason="Expected artifact missing file")
            else:
                ver = VerificationOutput(verified=True, reason="Postcondition met", goal_satisfied=True)
            return _make_interaction(f"ver_{idx}", output_text=ver.model_dump_json())

        raise AssertionError(f"Unexpected call: {kwargs}")

    fake_client, _api = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        max_replans=2,
        enable_local_fallback=False,
    )

    out = runner.start_task("Complete goal with self-healing replan")
    assert out["status"] == "completed"
    assert len(plan_calls) == 2
    assert act_attempts == {"orig_s1": 2, "revised_s1": 1}
    assert len(out["steps"]) == 2
    assert out["steps"][0]["description"] == "Original step 0"
    assert out["steps"][0]["status"] == "verified"
    assert out["steps"][1]["description"] == "Revised fallback step 1"
    assert out["steps"][1]["status"] == "verified"


def test_task_api_endpoints_auth_and_resume(isolated_data_dir: Path) -> None:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.load_modules()

    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    task = store.create_task("API status test goal", active_model="gemini-4-hydrogen")
    tid = task["task_id"]
    store.replace_plan(
        tid,
        [
            {"description": "Step A", "phase": "act", "expected_postcondition": "A done"},
            {"description": "Step B", "phase": "act", "expected_postcondition": "B done"},
        ],
        start_step_index=0,
        preserve_verified=False,
        active_model="gemini-4-hydrogen",
    )
    store.record_step_checkpoint(tid, 0, status="verified", actual_result="A ok")
    store.update_task(tid, status="paused")

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        if kwargs.get("response_format"):
            return _make_interaction("api_v1", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction("api_a1", output_text="B done")

    fake_client, _api = _make_fake_client(handler)
    j.task_runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        enable_local_fallback=False,
    )

    app = create_app(j)
    unauth = TestClient(app)
    assert unauth.get("/api/tasks").status_code == 401
    assert unauth.get(f"/api/tasks/{tid}").status_code == 401
    assert unauth.post(f"/api/tasks/{tid}/resume").status_code == 401

    bad = TestClient(app, headers={"X-Jarvis-Session-Token": "wrong-token"})
    assert bad.get("/api/tasks").status_code == 401

    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    r_list = auth.get("/api/tasks")
    assert r_list.status_code == 200
    assert r_list.json()["count"] == 1
    assert r_list.json()["tasks"][0]["task_id"] == tid

    assert auth.get("/api/tasks/does-not-exist").status_code == 404
    assert auth.post("/api/tasks/does-not-exist/resume").status_code == 404

    r_get = auth.get(f"/api/tasks/{tid}")
    assert r_get.status_code == 200
    assert r_get.json()["task"]["status"] == "paused"

    r_resume = auth.post(f"/api/tasks/{tid}/resume")
    assert r_resume.status_code == 200
    assert r_resume.json()["ok"] is True
    assert r_resume.json()["task_id"] == tid
    assert j.task_manager.wait_for_task(tid, timeout=5.0) is True
    r_final = auth.get(f"/api/tasks/{tid}")
    assert r_final.status_code == 200
    assert r_final.json()["task"]["status"] == "completed"
    assert [s["status"] for s in r_final.json()["task"]["steps"]] == ["verified", "verified"]


def test_real_sdk_429_retry_after_3600_fails_fast_and_fails_over(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: List[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(float(s)))

    seen_models: List[str] = []

    def transport_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = str(body.get("model") or "")
        seen_models.append(model)
        if model == "gemini-4-hydrogen":
            return httpx.Response(
                429,
                headers={"Retry-After": "3600"},
                json={"error": {"code": 429, "message": "RESOURCE_EXHAUSTED: quota exceeded"}},
            )
        rf = body.get("response_format")
        if rf and "steps" in json.dumps(rf):
            txt = PlanOutput(
                steps=[
                    {
                        "description": "Fast failover step",
                        "phase": "act",
                        "expected_postcondition": "Done on 3.8-flash",
                    }
                ]
            ).model_dump_json()
        elif rf and "verified" in json.dumps(rf):
            txt = VerificationOutput(verified=True, reason="Verified on 3.8-flash", goal_satisfied=True).model_dump_json()
        else:
            txt = "Completed on 3.8-flash."
        return httpx.Response(
            200,
            json={
                "id": f"int_{len(seen_models)}",
                "status": "completed",
                "output_text": txt,
                "steps": [{"type": "model_output", "content": [{"type": "text", "text": txt}]}],
            },
        )

    transport = httpx.MockTransport(transport_handler)
    sdk_client = build_interactions_client(
        api_key="dummy-key-for-mock-transport",
        httpx_client=httpx.Client(transport=transport),
    )

    # 1) Direct create_turn() raises immediately (< 1s) with zero sleeps and 1 HTTP call
    ic = InteractionsClient(client=sdk_client)
    t0 = time.monotonic()
    with pytest.raises(Exception) as exc_info:
        ic.create_turn(input_payload="hello", model="gemini-4-hydrogen", phase="plan")
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"create_turn took too long on 429 Retry-After: {elapsed:.2f}s"
    assert sleeps == []
    assert seen_models == ["gemini-4-hydrogen"]
    assert getattr(exc_info.value, "status_code", None) == 429

    # Also verify 503 with Retry-After: 3600 raises immediately with zero sleeps
    def transport_503(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            headers={"Retry-After": "3600"},
            json={"error": {"code": 503, "message": "UNAVAILABLE: overloaded"}},
        )

    ic_503 = InteractionsClient(
        client=build_interactions_client(
            api_key="dummy-key-for-mock-transport",
            httpx_client=httpx.Client(transport=httpx.MockTransport(transport_503)),
        )
    )
    t503 = time.monotonic()
    with pytest.raises(Exception) as exc_503:
        ic_503.create_turn(input_payload="hello", model="gemini-4-hydrogen", phase="plan")
    assert (time.monotonic() - t503) < 1.0
    assert sleeps == []
    assert getattr(exc_503.value, "status_code", None) == 503

    # 2) TaskRunner fails over immediately from gemini-4-hydrogen -> gemini-3.8-flash
    seen_models.clear()
    events: List[Dict[str, Any]] = []
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    runner = TaskRunner(
        interactions_client=ic,
        store=store,
        model_chain=("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"),
        enable_local_fallback=False,
        on_event=events.append,
    )
    t1 = time.monotonic()
    out = runner.start_task("Survive 429 Retry-After 3600")
    elapsed_task = time.monotonic() - t1

    assert elapsed_task < 2.0
    assert sleeps == []
    assert out["status"] == "completed"
    assert out["active_model"] == "gemini-3.8-flash"
    assert seen_models[0] == "gemini-4-hydrogen"
    assert seen_models[1:] == ["gemini-3.8-flash", "gemini-3.8-flash", "gemini-3.8-flash"]
    failover_evts = [e for e in events if e["type"] == "model_failover"]
    assert failover_evts and failover_evts[0]["status_code"] == 429
    assert failover_evts[0]["model"] == "gemini-3.8-flash"


def test_default_cli_tools_registered_and_executable_end_to_end(isolated_data_dir: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.txt"
    sample = workspace / "notes.txt"
    sample.write_text("alpha beta gamma", encoding="utf-8")

    broker = CliPermissionBroker(
        auto_approve_safe=True,
        interactive=False,
        audit_log_path=isolated_data_dir / "cli_audit.jsonl",
    )
    tools = build_default_tool_map(base_dir=workspace, allowed_write_roots=(workspace,))
    assert set(BUILTIN_TOOL_NAMES).issubset(tools.keys())

    # Direct boundary check: write_file outside allowed root must fail; shell must NOT auto-approve
    with pytest.raises(PermissionError):
        tools["write_file"](str(outside), "blocked")
    assert not outside.exists()
    assert broker.request_approval_sync("run_shell_command", {"command": "echo hi"}).approved is False
    assert broker.request_approval_sync("write_file", {"path": str(workspace / "out.txt"), "content": "ok"}).approved is True
    assert broker.request_approval_sync("list_directory", {"path": "."}).approved is True

    # End-to-end TaskRunner using list_directory, read_file, search_files, write_file
    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        rf = kwargs.get("response_format")
        inp = kwargs.get("input")
        if rf and "steps" in json.dumps(rf):
            # Planner must receive exact available tool names
            assert "list_directory" in str(inp)
            assert "read_file" in str(inp)
            assert "write_file" in str(inp)
            plan = PlanOutput(
                steps=[
                    {"description": "Inspect workspace files", "phase": "act", "tool_name": "list_directory", "tool_args": {"path": "."}, "expected_postcondition": "notes.txt listed"},
                    {"description": "Read notes.txt", "phase": "act", "tool_name": "read_file", "tool_args": {"path": "notes.txt"}, "expected_postcondition": "alpha beta gamma read"},
                    {"description": "Write summary.txt", "phase": "act", "tool_name": "write_file", "tool_args": {"path": "summary.txt", "content": "summary: alpha beta gamma"}, "expected_postcondition": "summary.txt written"},
                ]
            )
            return _make_interaction("cli_plan", output_text=plan.model_dump_json())

        if rf and "verified" in json.dumps(rf):
            return _make_interaction(f"cli_ver_{idx}", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())

        if isinstance(inp, list):
            # Tool result round
            return _make_interaction(f"cli_done_{idx}", output_text=json.dumps(inp[0]["result"]))

        text_inp = str(inp)
        if "CURRENT STEP (0):" in text_inp:
            return _make_interaction("cli_c1", steps=[_fn_call_step("tc_1", "list_directory", {"path": "."})])
        if "CURRENT STEP (1):" in text_inp:
            return _make_interaction("cli_c2", steps=[_fn_call_step("tc_2", "read_file", {"path": "notes.txt"})])
        if "CURRENT STEP (2):" in text_inp:
            return _make_interaction(
                "cli_c3",
                steps=[_fn_call_step("tc_3", "write_file", {"path": "summary.txt", "content": "summary: alpha beta gamma"})],
            )
        raise AssertionError(f"Unexpected call: {kwargs}")

    fake_client, _api = _make_fake_client(handler)
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client, permission_broker=broker),
        store=store,
        tool_map=tools,
        permission_broker=broker,
        enable_local_fallback=False,
    )

    out = runner.start_task("List, read notes.txt, and write summary.txt")
    assert out["status"] == "completed"
    assert (workspace / "summary.txt").read_text(encoding="utf-8") == "summary: alpha beta gamma"
    assert [s["status"] for s in out["steps"]] == ["verified", "verified", "verified"]
    assert "notes.txt" in out["steps"][0]["actual_result"]
    assert "alpha beta gamma" in out["steps"][1]["actual_result"]


def test_missing_tool_fails_fast_and_empty_tool_list_is_explicit(isolated_data_dir: Path) -> None:
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    seen_prompts: List[str] = []

    def handler_missing_in_plan(kwargs: Dict[str, Any], idx: int) -> Any:
        seen_prompts.append(str(kwargs["input"]))
        plan = PlanOutput(
            steps=[
                {"description": "Call nonexistent tool", "phase": "act", "tool_name": "quantum_teleport", "expected_postcondition": "done"},
            ]
        )
        return _make_interaction("mt_plan", output_text=plan.model_dump_json())

    fake_client, api = _make_fake_client(handler_missing_in_plan)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        tool_map={},
        enable_local_fallback=False,
    )
    out = runner.start_task("Teleport a file")
    assert out["status"] == "failed"
    assert out["error_summary"].startswith("missing_tool:")
    assert "quantum_teleport" in out["error_summary"]
    assert len(api.calls) == 1  # Aborted immediately after plan without burning act/verify/replan calls
    assert "NONE" in seen_prompts[0]

    # Planner declaring missing_tools with steps=[] also fails fast cleanly
    def handler_declared_missing(kwargs: Dict[str, Any], idx: int) -> Any:
        plan = PlanOutput(steps=[], missing_tools=["slack_send"], rationale="No Slack tool registered.")
        return _make_interaction("mt_plan_2", output_text=plan.model_dump_json())

    fake_client2, api2 = _make_fake_client(handler_declared_missing)
    runner2 = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client2),
        store=store,
        tool_map={},
        enable_local_fallback=False,
    )
    out2 = runner2.start_task("Post to Slack")
    assert out2["status"] == "failed"
    assert "missing_tool:" in out2["error_summary"]
    assert "slack_send" in out2["error_summary"]
    assert len(api2.calls) == 1


def test_cli_entrypoint_no_runpy_warning_and_log_format(isolated_data_dir: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-W", "error::RuntimeWarning", "-m", "jarvis.engine.task_runner", "--status", "missing_task_id"],
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=0x08000000 if sys.platform == "win32" else 0,
    )
    assert "RuntimeWarning" not in (proc.stderr or "")
    assert "Task not found: missing_task_id" in (proc.stdout or "")

    failover_line = _format_cli_event(
        {
            "type": "model_failover",
            "status_code": 429,
            "previous_model": "gemini-4-hydrogen",
            "model": "gemini-3.8-flash",
        }
    )
    assert "[FAILOVER] 429 on gemini-4-hydrogen -> failing over to gemini-3.8-flash" in failover_line
    plan_line = _format_cli_event(
        {"type": "plan_saved", "model": "gemini-4-hydrogen", "thinking_level": "high", "step_count": 3, "latency_ms": 420}
    )
    assert "[PLAN] model=gemini-4-hydrogen thinking=high steps=3 latency=420ms" in plan_line
    verify_line = _format_cli_event(
        {"type": "step_verified", "model": "gemini-3.8-flash", "thinking_level": "medium", "step_index": 0, "latency_ms": 180, "reason": "ok"}
    )
    assert "[VERIFY] model=gemini-3.8-flash thinking=medium step=0 status=PASS latency=180ms" in verify_line


def test_resume_from_last_model_rotates_full_chain(isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    last_model = EXECUTOR_CHAIN[-1]  # gemini-3.1-flash-lite
    task = store.create_task("Resume tail model rotation", active_model=last_model)
    tid = task["task_id"]
    store.replace_plan(
        tid,
        [{"description": "Finish step", "phase": "act", "expected_postcondition": "done"}],
        start_step_index=0,
        preserve_verified=False,
        active_model=last_model,
    )
    store.update_task(tid, status="paused")

    tried_models: List[str] = []

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        m = kwargs["model"]
        tried_models.append(m)
        if m == last_model:
            raise _FakeAPIError(503, "503 UNAVAILABLE: overloaded")
        rf = kwargs.get("response_format")
        if rf:
            return _make_interaction("rot_v", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction("rot_a", output_text="Done on earlier model")

    fake_client, _api = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        transient_503_retry_delay_s=0.0,
        enable_local_fallback=False,
    )
    out = runner.resume_task(tid)
    assert out["status"] == "completed"
    assert tried_models[0] == last_model
    assert out["active_model"] == EXECUTOR_CHAIN[0]


def test_daily_429_puts_model_on_cooldown_for_rest_of_run(isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: List[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(float(s)))
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    calls_by_model: Dict[str, int] = {}

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        m = kwargs["model"]
        calls_by_model[m] = calls_by_model.get(m, 0) + 1
        if m == "gemini-4-hydrogen":
            raise _FakeAPIError(429, "429 RESOURCE_EXHAUSTED: exceeded requests per day limit")
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[
                    {"description": "First step", "phase": "act", "expected_postcondition": "s0 ok"},
                    {"description": "Second step", "phase": "act", "expected_postcondition": "s1 ok"},
                ]
            )
            return _make_interaction("cd_plan", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            return _make_interaction(f"cd_v_{idx}", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction(f"cd_a_{idx}", output_text="done")

    fake_client, _api = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        model_chain=("gemini-4-hydrogen", "gemini-3.8-flash"),
        enable_local_fallback=False,
    )
    out = runner.start_task("Multi-step run with daily quota 429")
    assert out["status"] == "completed"
    # Hydrogen hit daily 429 once on plan and was NEVER called again or slept on
    assert calls_by_model["gemini-4-hydrogen"] == 1
    assert sleeps == []

    # Second run in the same process also skips cooled-down Hydrogen immediately
    out2 = runner.start_task("Follow-up task same process")
    assert out2["status"] == "completed"
    assert calls_by_model["gemini-4-hydrogen"] == 1


def test_transient_503_retries_once_after_2_5s_before_advancing(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: List[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(float(s)))
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    call_sequence: List[str] = []

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        m = kwargs["model"]
        call_sequence.append(m)
        if m in ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"):
            raise _FakeAPIError(503, "503 service_unavailable")
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[{"description": "Run on 3.1-flash-lite", "phase": "act", "expected_postcondition": "ok"}]
            )
            return _make_interaction("t503_plan", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            return _make_interaction("t503_v", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction("t503_a", output_text="done")

    fake_client, _api = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        model_chain=("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"),
        enable_local_fallback=False,
    )
    out = runner.start_task("Transient 503 retry progression")
    assert out["status"] == "completed"
    assert out["active_model"] == "gemini-3.1-flash-lite"
    # Each failing model got exactly 2 calls (initial + 1 retry) with 2.5s sleep before advancing
    assert call_sequence[:6] == [
        "gemini-3.8-flash",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash-lite",
    ]
    assert sleeps == [TRANSIENT_503_RETRY_DELAY_S] * 3


def test_skips_redundant_verify_llm_for_verification_and_read_steps(
    isolated_data_dir: Path,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "info.txt").write_text("hello world", encoding="utf-8")
    tools = build_default_tool_map(base_dir=workspace, allowed_write_roots=(workspace,))

    verify_llm_calls = 0

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        nonlocal verify_llm_calls
        rf = kwargs.get("response_format")
        inp = kwargs.get("input")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[
                    {"description": "List ws", "phase": "act", "tool_name": "list_directory", "tool_args": {"path": "."}, "expected_postcondition": "listed"},
                    {"description": "Read info.txt", "phase": "act", "tool_name": "read_file", "tool_args": {"path": "info.txt"}, "expected_postcondition": "read"},
                    {"description": "Verify info.txt", "phase": "verification", "tool_name": "search_files", "tool_args": {"root": ".", "pattern": "*.txt"}, "expected_postcondition": "found"},
                    {"description": "Write out.txt", "phase": "act", "tool_name": "write_file", "tool_args": {"path": "out.txt", "content": "done"}, "expected_postcondition": "written"},
                ]
            )
            return _make_interaction("sv_plan", output_text=plan.model_dump_json())

        if rf and "verified" in json.dumps(rf):
            verify_llm_calls += 1
            return _make_interaction(f"sv_ver_{idx}", output_text=VerificationOutput(verified=True, reason="write verified", goal_satisfied=True).model_dump_json())

        if isinstance(inp, list):
            return _make_interaction(f"sv_done_{idx}", output_text="tool ok")

        text_inp = str(inp)
        if "List ws" in text_inp:
            return _make_interaction("sv_c0", steps=[_fn_call_step("c0", "list_directory", {"path": "."})])
        if "Read info.txt" in text_inp:
            return _make_interaction("sv_c1", steps=[_fn_call_step("c1", "read_file", {"path": "info.txt"})])
        if "Verify info.txt" in text_inp:
            return _make_interaction("sv_c2", steps=[_fn_call_step("c2", "search_files", {"root": ".", "pattern": "*.txt"})])
        if "Write out.txt" in text_inp:
            return _make_interaction("sv_c3", steps=[_fn_call_step("c3", "write_file", {"path": "out.txt", "content": "done"})])
        raise AssertionError(f"Unexpected call: {kwargs}")

    broker = CliPermissionBroker(
        auto_approve_safe=True,
        interactive=False,
        audit_log_path=isolated_data_dir / "sv_audit.jsonl",
    )
    fake_client, _api = _make_fake_client(handler)
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client, permission_broker=broker),
        store=store,
        tool_map=tools,
        permission_broker=broker,
        enable_local_fallback=False,
    )
    out = runner.start_task("Read, verify, and write output")
    assert out["status"] == "completed"
    assert [s["status"] for s in out["steps"]] == ["verified", "verified", "verified", "verified"]
    # Steps 0, 1, and 2 skipped the redundant VERIFY LLM call; only Step 3 (write_file) called it
    assert verify_llm_calls == 1


def test_unreachable_ollama_fails_fast_under_3s(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import requests as _requests

    def _boom(url: str, timeout: float = 2.0):
        assert "/api/tags" in url
        assert timeout <= 2.0
        raise _requests.ConnectionError("connection refused")

    monkeypatch.setattr(_requests, "get", _boom)

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        raise _FakeAPIError(429, "429 RESOURCE_EXHAUSTED: exceeded requests per day limit")

    fake_client, _api = _make_fake_client(handler)
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        enable_local_fallback=True,
    )
    t0 = time.monotonic()
    out = runner.start_task("Fail fast when Ollama is offline")
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0
    assert out["status"] == "failed"
    assert "Ollama unavailable at 127.0.0.1:11434" in out["error_summary"]


def test_planner_and_actor_prompts_enforce_windows_and_step_scoping(isolated_data_dir: Path) -> None:
    captured_sys: List[str] = []

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        captured_sys.append(str(kwargs.get("system_instruction") or ""))
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[{"description": "Inspect folder", "phase": "act", "expected_postcondition": "ok"}]
            )
            return _make_interaction("wp_plan", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            return _make_interaction("wp_ver", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction("wp_act", output_text="inspected")

    fake_client, _api = _make_fake_client(handler)
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        api_tier="paid",
        enable_local_fallback=False,
    )
    out = runner.start_task("Check prompts")
    assert out["status"] == "completed"
    planner_sys = captured_sys[0]
    actor_sys = captured_sys[1]
    for sys_txt in (planner_sys, actor_sys):
        assert "Windows (PowerShell)" in sys_txt
        assert "list_directory" in sys_txt
        assert "read_file" in sys_txt
        assert "search_files" in sys_txt
        assert "write_file" in sys_txt
        assert "run_shell_command" in sys_txt
        assert "Avoid Unix-only commands" in sys_txt
        assert "ONLY the current step_index" in sys_txt
        assert "status=denied" in sys_txt


def test_role_based_routing_uses_planner_and_executor_chains(isolated_data_dir: Path) -> None:
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    call_log: List[Dict[str, Any]] = []
    event_order: List[str] = []
    verify_calls = 0

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        nonlocal verify_calls
        call_log.append(kwargs)
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            is_replan = len([c for c in call_log if c.get("response_format") and "steps" in json.dumps(c["response_format"])]) > 1
            expected_lvl = "high" if is_replan else "medium"
            expected_timeout = 90.0 if is_replan else 45.0
            event_order.append(f"api_plan:{kwargs['model']}:{kwargs['generation_config']['thinking_level']}")
            assert kwargs["model"] == PLANNER_CHAIN[0] == "gemini-4-hydrogen"
            assert kwargs["generation_config"]["thinking_level"] == expected_lvl
            assert kwargs["timeout"] == expected_timeout
            if is_replan:
                plan = PlanOutput(steps=[{"description": "Recovered step", "phase": "act", "expected_postcondition": "done"}])
            else:
                plan = PlanOutput(steps=[{"description": "Flaky routine step", "phase": "act", "expected_postcondition": "done"}])
            return _make_interaction(f"rb_plan_{idx}", output_text=plan.model_dump_json())

        if rf and "verified" in json.dumps(rf):
            verify_calls += 1
            assert kwargs["model"] == EXECUTOR_CHAIN[0] == "gemini-3.6-flash"
            assert kwargs["generation_config"]["thinking_level"] == "medium"
            assert kwargs["timeout"] == 20.0
            if verify_calls <= 2:
                return _make_interaction(f"rb_ver_{idx}", output_text=VerificationOutput(verified=False, reason="retry needed").model_dump_json())
            return _make_interaction(f"rb_ver_{idx}", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())

        # ACT turn must switch to EXECUTOR_CHAIN[0] (gemini-3.6-flash), never inherit Hydrogen's interaction ID
        assert kwargs["model"] == EXECUTOR_CHAIN[0] == "gemini-3.6-flash"
        assert kwargs["generation_config"]["thinking_level"] == "low"
        assert kwargs["timeout"] == 20.0
        if "Flaky routine step" in str(kwargs["input"]) and kwargs.get("previous_interaction_id"):
            assert not str(kwargs["previous_interaction_id"]).startswith("rb_plan_")
        return _make_interaction(f"rb_act_{idx}", output_text="act done")

    def on_event(evt: Dict[str, Any]) -> None:
        if evt.get("type") == "planning_started":
            event_order.append(f"log_planning:{evt['model']}:{evt['thinking_level']}")
            formatted = _format_cli_event(evt)
            assert f"[PLANNING] model={evt['model']} thinking={evt['thinking_level']}" in formatted

    fake_client, _api = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        enable_local_fallback=False,
        on_event=on_event,
    )
    out = runner.start_task("Verify role-based routing")
    assert out["status"] == "completed"
    # Pre-call [PLANNING] log MUST fire BEFORE each planner API call
    assert event_order == [
        "log_planning:gemini-4-hydrogen:medium",
        "api_plan:gemini-4-hydrogen:medium",
        "log_planning:gemini-4-hydrogen:high",
        "api_plan:gemini-4-hydrogen:high",
    ]


def test_empty_search_files_does_not_auto_verify(isolated_data_dir: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "empty_ws"
    workspace.mkdir(parents=True, exist_ok=True)
    tools = build_default_tool_map(base_dir=workspace, allowed_write_roots=(workspace,))
    verify_thinking_levels: List[str] = []

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        rf = kwargs.get("response_format")
        inp = kwargs.get("input")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[
                    {
                        "description": "Search missing files",
                        "phase": "act",
                        "tool_name": "search_files",
                        "tool_args": {"root": ".", "pattern": "*.nonexistent"},
                        "expected_postcondition": "matching files found",
                    }
                ]
            )
            return _make_interaction("es_plan", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            verify_thinking_levels.append(kwargs["generation_config"]["thinking_level"])
            return _make_interaction("es_ver", output_text=VerificationOutput(verified=True, reason="confirmed empty", goal_satisfied=True).model_dump_json())
        if isinstance(inp, list):
            assert inp[0]["result"]["ok"] is True
            assert inp[0]["result"]["matches"] == []
            assert inp[0]["result"]["count"] == 0
            return _make_interaction("es_done", output_text="no matches")
        return _make_interaction("es_call", steps=[_fn_call_step("ec_1", "search_files", {"root": ".", "pattern": "*.nonexistent"})])

    fake_client, _api = _make_fake_client(handler)
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        tool_map=tools,
        enable_local_fallback=False,
    )
    out = runner.start_task("Check empty search does not auto-verify")
    assert out["status"] == "completed"
    assert verify_thinking_levels == ["medium"]


def test_write_file_always_triggers_medium_llm_verification(isolated_data_dir: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "write_ws"
    workspace.mkdir(parents=True, exist_ok=True)
    tools = build_default_tool_map(base_dir=workspace, allowed_write_roots=(workspace,))
    broker = CliPermissionBroker(
        auto_approve_safe=True,
        interactive=False,
        audit_log_path=isolated_data_dir / "wf_audit.jsonl",
    )
    verify_thinking_levels: List[str] = []

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        rf = kwargs.get("response_format")
        inp = kwargs.get("input")
        if rf and "steps" in json.dumps(rf):
            # Even with phase="verification", a mutation tool (write_file) MUST still trigger LLM VERIFY
            plan = PlanOutput(
                steps=[
                    {
                        "description": "Write verification file",
                        "phase": "verification",
                        "tool_name": "write_file",
                        "tool_args": {"path": "check.txt", "content": "verified"},
                        "expected_postcondition": "check.txt contains verified",
                    }
                ]
            )
            return _make_interaction("wf_plan", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            verify_thinking_levels.append(kwargs["generation_config"]["thinking_level"])
            return _make_interaction("wf_ver", output_text=VerificationOutput(verified=True, reason="file written", goal_satisfied=True).model_dump_json())
        if isinstance(inp, list):
            assert inp[0]["result"]["ok"] is True
            return _make_interaction("wf_done", output_text="wrote check.txt")
        return _make_interaction("wf_call", steps=[_fn_call_step("wc_1", "write_file", {"path": "check.txt", "content": "verified"})])

    fake_client, _api = _make_fake_client(handler)
    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client, permission_broker=broker),
        store=store,
        tool_map=tools,
        permission_broker=broker,
        enable_local_fallback=False,
    )
    out = runner.start_task("Ensure write_file always triggers LLM verify")
    assert out["status"] == "completed"
    assert (workspace / "check.txt").read_text(encoding="utf-8") == "verified"
    assert verify_thinking_levels == ["medium"]


def test_tool_ok_false_logs_error_and_latency_excludes_approval_wait(
    isolated_data_dir: Path,
) -> None:
    from jarvis.security.permission_broker import ApprovalDecision, CONFIRM, PermissionBroker

    class _SlowApproveBroker(PermissionBroker):
        def request_approval_sync(self, tool_name: str, args: Any = None, timeout: Any = None, task_id: Any = None) -> ApprovalDecision:
            time.sleep(0.25)
            return ApprovalDecision(
                approved=True,
                tier=CONFIRM,
                tool_name=tool_name,
                target="target",
                question="ok?",
                request_id="req1",
                reason="cli_approved",
                source="cli_prompt",
            )

    broker = _SlowApproveBroker(audit_log_path=isolated_data_dir / "lat_audit.jsonl")
    ic = InteractionsClient(permission_broker=broker)
    ev = ic._execute_single_tool(
        call_id="fc_err",
        name="browser_click",
        arguments={"ref": "e1", "element": "Submit"},
        tool_map={"browser_click": lambda ref, element: {"ok": False, "error": "Element detached"}},
    )
    assert ev.is_error is True
    assert ev.denied is False
    # Approval slept 250ms, tool itself took <1ms; latency_ms must NOT include approval wait
    assert ev.latency_ms < 150

    cli_line = _format_cli_event({
        "type": "tool_executed",
        "model": "gemini-3.6-flash",
        "thinking_level": "low",
        "step_index": 0,
        "tool_name": ev.name,
        "tool_args": ev.arguments,
        "is_error": ev.is_error,
        "denied": ev.denied,
        "latency_ms": ev.latency_ms,
    })
    assert "status=ERROR" in cli_line
    assert "status=OK" not in cli_line

    from jarvis.engine.task_runner import _format_tool_events
    assert "[browser_click -> ERROR]" in _format_tool_events([ev])


def test_transient_cooldown_skips_timed_out_and_503_models_with_expiry_and_fallback(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jarvis.engine.task_runner import TRANSIENT_COOLDOWN_S, clear_model_cooldowns

    fake_clock = {"t": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: fake_clock["t"])
    monkeypatch.setattr(time, "sleep", lambda s: None)
    clear_model_cooldowns()

    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    calls_by_model: Dict[str, int] = {}
    cooldown_events: List[Dict[str, Any]] = []

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        m = kwargs["model"]
        calls_by_model[m] = calls_by_model.get(m, 0) + 1
        if m == "gemini-4-hydrogen" and fake_clock["t"] < 1000.0 + TRANSIENT_COOLDOWN_S:
            raise TimeoutError("request timed out after 120s")
        if m == "gemini-3.8-flash" and fake_clock["t"] < 1000.0 + TRANSIENT_COOLDOWN_S:
            raise _FakeAPIError(503, "503 service_unavailable")
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[
                    {"description": "Step A", "phase": "act", "expected_postcondition": "ok"},
                    {"description": "Step B", "phase": "act", "expected_postcondition": "ok"},
                ]
            )
            return _make_interaction(f"tc_plan_{idx}", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            return _make_interaction(f"tc_ver_{idx}", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction(f"tc_act_{idx}", output_text="done")

    fake_client, _api = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_client),
        store=store,
        model_chain=("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"),
        enable_local_fallback=False,
        on_event=lambda e: cooldown_events.append(e) if e.get("type") in ("model_cooldown", "model_cooldown_skip") else None,
    )
    out = runner.start_task("Task hitting timeout and 503")
    assert out["status"] == "completed"
    # Hydrogen timed out once (no retry); 3.8-flash hit 503 twice (initial + 1 retry)
    assert calls_by_model["gemini-4-hydrogen"] == 1
    assert calls_by_model["gemini-3.8-flash"] == 2
    assert any("transient_timeout" in _format_cli_event(e) for e in cooldown_events if e["type"] == "model_cooldown")
    assert any("transient_503" in _format_cli_event(e) for e in cooldown_events if e["type"] == "model_cooldown")

    # Immediate follow-up run skips both cooled-down models without hitting them again
    out2 = runner.start_task("Second task during transient cooldown")
    assert out2["status"] == "completed"
    assert calls_by_model["gemini-4-hydrogen"] == 1
    assert calls_by_model["gemini-3.8-flash"] == 2

    # When EVERY model is on transient cooldown, runner falls back instead of failing immediately
    fallback_hits: List[str] = []

    def all_ok_handler(kwargs: Dict[str, Any], idx: int) -> Any:
        fallback_hits.append(kwargs["model"])
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            return _make_interaction("fb_p", output_text=PlanOutput(steps=[{"description": "Only step", "phase": "act", "expected_postcondition": "ok"}]).model_dump_json())
        if rf and "verified" in json.dumps(rf):
            return _make_interaction("fb_v", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction("fb_a", output_text="recovered")

    fake_fb, _ = _make_fake_client(all_ok_handler)
    runner_fb = TaskRunner(
        interactions_client=InteractionsClient(client=fake_fb),
        store=store,
        model_chain=("gemini-4-hydrogen", "gemini-3.8-flash"),
        enable_local_fallback=False,
    )
    out_fb = runner_fb.start_task("All transient cooled down")
    assert out_fb["status"] == "completed"
    assert fallback_hits  # Did NOT give up early on transient cooldown!

    # After 300s expiry, Hydrogen is healthy and tried first again
    fake_clock["t"] += TRANSIENT_COOLDOWN_S + 1.0
    calls_before = calls_by_model["gemini-4-hydrogen"]
    out3 = runner.start_task("Task after cooldown expired")
    assert out3["status"] == "completed"
    assert calls_by_model["gemini-4-hydrogen"] > calls_before

    # clear_model_cooldowns() clears both daily and transient cooldowns
    runner._mark_model_transient_cooldown("gemini-3.6-flash", TRANSIENT_COOLDOWN_S)
    clear_model_cooldowns()
    assert not runner._is_model_on_cooldown("gemini-4-hydrogen")


def test_checkpoint_store_migrates_legacy_db_adding_final_output(isolated_data_dir: Path) -> None:
    import sqlite3

    legacy_db = isolated_data_dir / "legacy_tasks.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY,
            goal TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'running', 'paused', 'completed', 'failed')),
            active_model TEXT NOT NULL DEFAULT '',
            last_interaction_id TEXT DEFAULT NULL,
            plan_json TEXT NOT NULL DEFAULT '[]',
            current_step_index INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            error_summary TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        INSERT INTO tasks (
            task_id, goal, status, active_model, last_interaction_id,
            plan_json, current_step_index, created_at, updated_at, error_summary
        ) VALUES ('legacy_1', 'Old goal', 'completed', 'gemini-4-hydrogen', NULL, '[]', 0, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', '')
        """
    )
    conn.commit()
    conn.close()

    store = CheckpointStore(legacy_db)
    try:
        migrated = store.get_task("legacy_1")
        assert migrated is not None
        assert migrated["final_output"] == ""

        fake_key = "sk-" + ("A" * 24)
        updated = store.update_task("legacy_1", final_output=f"Report ready (key={fake_key})")
        assert fake_key not in updated["final_output"]
        assert "Report ready" in updated["final_output"]

        # Re-initializing schema on an already-migrated DB is idempotent
        store2 = CheckpointStore(legacy_db)
        try:
            again = store2.get_task("legacy_1")
            assert again is not None
            assert "Report ready" in again["final_output"]
        finally:
            store2.close()
    finally:
        store.close()


def test_extract_final_output_strips_tool_json_and_synthesizes_write_fallback() -> None:
    from jarvis.engine.task_runner import extract_final_output

    # 1) Prefers clean prose and strips raw [tool -> OK] {...} lines
    steps_with_prose = [
        {
            "step_index": 0,
            "status": "verified",
            "description": "Summarize files",
            "actual_result": '[list_directory -> OK] {"ok": true, "count": 2}\nFound 2 Markdown notes in workspace.',
        }
    ]
    out_prose = extract_final_output(steps_with_prose)
    assert out_prose == "Found 2 Markdown notes in workspace."
    assert "[list_directory -> OK]" not in out_prose

    # 2) Tool-only write_file step synthesizes concise fallback with path and bytes
    steps_write_only = [
        {
            "step_index": 0,
            "status": "verified",
            "description": "Write summary",
            "actual_result": '[write_file -> OK] {"ok": true, "path": "report.md", "bytes_written": 128}',
        }
    ]
    out_write = extract_final_output(steps_write_only)
    assert "report.md" in out_write
    assert "128" in out_write
    assert "[write_file -> OK]" not in out_write
    assert "{" not in out_write

    # 3) Secret redaction applied cleanly
    fake_tok = "sk-" + ("Z" * 24)
    out_redacted = extract_final_output(
        [{"step_index": 0, "status": "verified", "description": "Done", "actual_result": f"Token was {fake_tok}"}]
    )
    assert fake_tok not in out_redacted


