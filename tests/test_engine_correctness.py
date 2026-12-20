"""Regression tests for Pass 2 engine correctness, concurrency, and resilience fixes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest

from jarvis.platform.windows.notifier import (
    WindowsNotifier,
    _decode_toast_action_arg,
    _encode_toast_action_arg,
    register_hud_hwnd,
)
from jarvis.engine import browser_mcp
from jarvis.engine.checkpoint_store import CheckpointStore
from jarvis.engine.hud_broker import HudPermissionBroker
from jarvis.engine.interactions_client import (
    InteractionResult,
    InteractionsClient,
    PAID_EXECUTOR_CHAIN,
    ToolCallEvent,
    extract_http_status,
    is_auth_error,
    is_model_access_error,
)
from jarvis.engine.task_manager import TaskManager, parse_task_command
from jarvis.engine.task_runner import (
    PlanOutput,
    PlanStep,
    TaskRunner,
    VerificationOutput,
    _can_direct_exec_step,
    _should_skip_verify_llm,
    clear_model_cooldowns,
)
from jarvis.engine.vision_tools import VisionToolsManager


def _make_interaction(
    inter_id: str,
    *,
    output_text: str = "",
    steps: List[Dict[str, Any]] | None = None,
    usage: Dict[str, Any] | None = None,
) -> Any:
    return SimpleNamespace(
        id=inter_id,
        output_text=output_text,
        steps=[SimpleNamespace(**s) for s in (steps or [])],
        usage=usage,
    )


def _make_fake_client(handler):
    calls: List[Dict[str, Any]] = []

    def _create(**kwargs: Any) -> Any:
        idx = len(calls)
        calls.append(dict(kwargs))
        return handler(kwargs, idx)

    return SimpleNamespace(interactions=SimpleNamespace(create=_create)), calls


# ---------------------------------------------------------------------------
# 1. Free-tier context continuity (same model with prev_id=None)
# ---------------------------------------------------------------------------
def test_free_tier_injects_checkpoint_ctx_between_steps_on_same_model(
    isolated_data_dir: Path,
) -> None:
    clear_model_cooldowns()
    store = CheckpointStore(isolated_data_dir / "free_ctx.db")
    seen_inputs: List[str] = []

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        inp = str(kwargs.get("input") or "")
        seen_inputs.append(inp)
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[
                    PlanStep(description="Step 0 gather", phase="act", expected_postcondition="got token"),
                    PlanStep(description="Step 1 use it", phase="act", expected_postcondition="used token"),
                ]
            )
            return _make_interaction(f"plan_{idx}", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            return _make_interaction(
                f"ver_{idx}",
                output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json(),
            )
        if "Step 0 gather" in inp:
            return _make_interaction(f"act_{idx}", output_text="RESULT_FROM_STEP_0=ALPHA_42")
        return _make_interaction(f"act_{idx}", output_text="Used ALPHA_42")

    client, calls = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=client),
        store=store,
        api_tier="free",
        planner_chain=("gemini-3.6-flash",),
        executor_chain=("gemini-3.6-flash",),
        enable_local_fallback=False,
    )
    out = runner.start_task("Gather then use token")
    assert out["status"] == "completed"
    # Every call reset previous_interaction_id on free tier
    assert all(c.get("previous_interaction_id") is None for c in calls)
    # Step 1 ACT received Step 0's result via prepended checkpoint_ctx even on the exact same model
    step1_inputs = [i for i in seen_inputs if "Step 1 use it" in i and "CURRENT STEP (1)" in i]
    assert step1_inputs
    assert "TASK ID:" in step1_inputs[0]
    assert "ALPHA_42" in step1_inputs[0]


# ---------------------------------------------------------------------------
# 2. Local Ollama fallback tool output / error / denied mapping
# ---------------------------------------------------------------------------
def test_local_fallback_maps_output_and_error_or_denied_status(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CheckpointStore(isolated_data_dir / "local_fb.db")
    task = store.create_task("Run local fallback", active_model="gemini-3.6-flash")

    import jarvis.core.local_llm as local_llm_mod

    monkeypatch.setattr(local_llm_mod, "_load_ollama_settings", lambda *_a, **_k: {"model": "qwen3.5:4b", "host": "http://127.0.0.1:11434"})
    monkeypatch.setattr(
        local_llm_mod,
        "run_local_agent",
        lambda **_k: {
            "reply": "Local summary done",
            "tools_used": [
                {"name": "read_file", "args": {"path": "a.txt"}, "status": "ok", "duration_ms": 12, "output": {"ok": True, "content": "hello"}},
                {"name": "run_shell_command", "args": {"cmd": "bad"}, "status": "error", "duration_ms": 5, "output": {"error": "boom"}},
                {"name": "write_file", "args": {"path": "x.txt"}, "status": "denied", "duration_ms": 0, "output": {"ok": False, "reason": "user_denied"}},
            ],
        },
    )

    runner = TaskRunner(
        store=store,
        tool_map={"read_file": lambda path: {"ok": True}},
        local_available_fn=lambda: True,
        enable_local_fallback=True,
    )
    res = runner._invoke_local_fallback(
        task_id=task["task_id"],
        phase="act",
        prompt="do it",
        system_instruction="sys",
        with_tools=True,
    )
    assert len(res.tool_events) == 3
    ok_ev, err_ev, den_ev = res.tool_events
    assert ok_ev.result == {"ok": True, "content": "hello"}
    assert ok_ev.is_error is False
    assert ok_ev.denied is False
    assert ok_ev.latency_ms == 12

    assert err_ev.result == {"error": "boom"}
    assert err_ev.is_error is True
    assert err_ev.denied is False

    assert den_ev.result == {"ok": False, "reason": "user_denied"}
    assert den_ev.is_error is True
    assert den_ev.denied is True


# ---------------------------------------------------------------------------
# 3. Fail-closed final verification (goal_satisfied=None must NOT pass)
# ---------------------------------------------------------------------------
def test_final_verification_fails_closed_when_goal_satisfied_is_none(
    isolated_data_dir: Path,
) -> None:
    clear_model_cooldowns()
    store = CheckpointStore(isolated_data_dir / "fail_closed.db")

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[PlanStep(description="Single step", phase="act", expected_postcondition="done")]
            )
            return _make_interaction(f"plan_{idx}", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            # Explicitly omit goal_satisfied (defaults to None) -> MUST fail closed!
            return _make_interaction(
                f"ver_{idx}",
                output_text=VerificationOutput(verified=True, reason="narrow ok", goal_satisfied=None).model_dump_json(),
            )
        return _make_interaction(f"act_{idx}", output_text="did step")

    client, _calls = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=client),
        store=store,
        max_replans=0,
        max_step_attempts=1,
        enable_local_fallback=False,
    )
    out = runner.start_task("Finish entire goal")
    assert out["status"] == "failed"
    assert "goal_satisfied" in out["error_summary"]


# ---------------------------------------------------------------------------
# 4. --no-vision blocks auto_enable_vision in TaskManager._build_runner
# ---------------------------------------------------------------------------
def test_no_vision_blocks_auto_enable_in_task_manager(isolated_data_dir: Path) -> None:
    parsed = parse_task_command("/task --no-vision Inspect app window")
    assert parsed is not None
    assert parsed["enable_vision"] is False

    store = CheckpointStore(isolated_data_dir / "novision.db")
    captured: Dict[str, Any] = {}

    class _FakeRunner:
        permission_broker = None
        _on_event = None

        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    mgr = TaskManager(store=store, runner_factory=_FakeRunner)
    mgr._build_runner("t_nv", {"enable_vision": False, "enable_uia": True}, reuse_default=False)
    assert captured.get("auto_enable_vision") is False


# ---------------------------------------------------------------------------
# 5. Tightened _should_skip_verify_llm & _can_direct_exec_step
# ---------------------------------------------------------------------------
def test_auto_verify_and_direct_exec_tightened() -> None:
    # screen_analyze with found=False or missing found must NOT auto-verify
    for bad_res in (
        {"ok": True, "found": False, "description": "Not found"},
        {"ok": True, "description": "Missing found flag"},
    ):
        res = InteractionResult(
            interaction=None,
            interaction_id="i",
            model="m",
            thinking_level="low",
            text="",
            tool_events=[ToolCallEvent("c1", "screen_analyze", {"question": "q"}, bad_res)],
        )
        assert _should_skip_verify_llm({"phase": "act"}, res) is False

    # browser_navigate on HTTP 4xx/5xx or error page must NOT auto-verify
    for err_nav in (
        {"ok": True, "status_code": 404, "output": "Page"},
        {"ok": True, "output": "404 Not Found - resource missing"},
        {"ok": True, "output": "503 Service Unavailable"},
        {"ok": True, "output": "This site can't be reached ERR_NAME_NOT_RESOLVED"},
    ):
        res = InteractionResult(
            interaction=None,
            interaction_id="i",
            model="m",
            thinking_level="low",
            text="",
            tool_events=[ToolCallEvent("c2", "browser_navigate", {"url": "https://example.com"}, err_nav)],
        )
        assert _should_skip_verify_llm({"phase": "act"}, res) is False

    # Clean 200 browser_navigate still auto-verifies
    ok_nav = InteractionResult(
        interaction=None,
        interaction_id="i",
        model="m",
        thinking_level="low",
        text="",
        tool_events=[ToolCallEvent("c3", "browser_navigate", {"url": "https://example.com"}, {"ok": True, "output": "Example Domain loaded"})],
    )
    assert _should_skip_verify_llm({"phase": "act"}, ok_nav) is True

    # uia_inspect_window dead title/handle checks removed — requires title_re
    tmap = {"uia_inspect_window": lambda title_re="": {"ok": True}}
    assert _can_direct_exec_step({"tool_name": "uia_inspect_window", "tool_args": {"title": "Notepad"}}, tmap) is None
    assert _can_direct_exec_step({"tool_name": "uia_inspect_window", "tool_args": {"handle": 1234}}, tmap) is None
    assert _can_direct_exec_step({"tool_name": "uia_inspect_window", "tool_args": {"title_re": "Notepad"}}, tmap) is not None


# ---------------------------------------------------------------------------
# 6. Structured error classification, auth abort, TTL cooldown, flex & JSON args
# ---------------------------------------------------------------------------
def test_structured_status_auth_ttl_flex_thinking_and_malformed_json(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_model_cooldowns()

    # Free-text integers MUST NOT be matched as HTTP status codes
    assert extract_http_status(RuntimeError("failed connecting on port 4040")) is None
    assert extract_http_status(RuntimeError("error code 429 bytes written")) is None
    assert extract_http_status(RuntimeError("failed at line 500")) is None

    e_404 = RuntimeError("not found")
    e_404.status_code = 404  # type: ignore[attr-defined]
    assert extract_http_status(e_404) == 404
    assert is_model_access_error(e_404) is True

    e_401 = RuntimeError("invalid api key")
    e_401.code = 401  # type: ignore[attr-defined]
    assert is_auth_error(e_401) is True
    assert is_model_access_error(e_401) is False

    # 401 auth error aborts immediately without banning any models
    store_auth = CheckpointStore(isolated_data_dir / "auth.db")
    auth_client, auth_calls = _make_fake_client(lambda _kw, _i: (_ for _ in ()).throw(e_401))
    auth_runner = TaskRunner(
        interactions_client=InteractionsClient(client=auth_client, api_key="key_alpha"),
        store=store_auth,
        planner_chain=("gemini-4-hydrogen", "gemini-3.8-flash"),
        enable_local_fallback=False,
    )
    out_auth = auth_runner.start_task("Auth fail test")
    assert out_auth["status"] == "failed"
    assert len(auth_calls) == 1
    assert not auth_runner._is_model_on_cooldown("gemini-4-hydrogen")

    # 404 puts model on bounded TTL cooldown scoped to API key hash; changing key clears it
    r1 = TaskRunner(
        interactions_client=InteractionsClient(client=auth_client, api_key="key_one"),
        store=store_auth,
        enable_local_fallback=False,
    )
    r1._mark_model_unavailable("gemini-4-carbon", duration_s=60.0)
    assert r1._is_model_on_cooldown("gemini-4-carbon") is True

    r2 = TaskRunner(
        interactions_client=InteractionsClient(client=auth_client, api_key="key_two"),
        store=store_auth,
        enable_local_fallback=False,
    )
    assert r2._is_model_on_cooldown("gemini-4-carbon") is False

    # service_tier="flex" rejection must NOT silently downgrade to "standard"
    def _flex_reject(kwargs: Dict[str, Any], _idx: int) -> Any:
        err = RuntimeError("400 service_tier flex unsupported")
        err.status_code = 400  # type: ignore[attr-defined]
        raise err

    flex_client, flex_calls = _make_fake_client(_flex_reject)
    with pytest.raises(RuntimeError, match="refusing silent downgrade"):
        InteractionsClient(client=flex_client).create_turn(
            input_payload="hello",
            model="gemini-4-hydrogen",
            phase="act",
            service_tier="flex",
        )
    assert len(flex_calls) == 1  # NO silent retry on standard

    # build_generation_config sanitizes minimal for ALL _NO_MINIMAL_PREFIXES models
    ic = InteractionsClient(client=flex_client)
    for model_id in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash"):
        cfg = ic.build_generation_config(model=model_id, phase="act", thinking_level="minimal")
        assert cfg["thinking_level"] != "minimal"

    # Malformed JSON tool-call args return structured error instead of invoking tool with {}
    invoked = {"count": 0}

    def _malformed_handler(kwargs: Dict[str, Any], idx: int) -> Any:
        if idx == 0:
            return _make_interaction(
                "mj_1",
                steps=[{"type": "function_call", "id": "c1", "name": "ping", "arguments": "{broken json"}],
            )
        return _make_interaction("mj_2", output_text="recovered")

    mj_client, mj_calls = _make_fake_client(_malformed_handler)
    mj_res = InteractionsClient(client=mj_client).run_with_tools(
        input_payload="call ping",
        model="gemini-3.6-flash",
        tool_map={"ping": lambda: invoked.__setitem__("count", invoked["count"] + 1) or {"ok": True}},
    )
    assert invoked["count"] == 0
    assert mj_res.tool_events[0].is_error is True
    assert "Malformed tool call arguments" in mj_res.tool_events[0].result["error"]
    assert mj_calls[1]["input"][0]["is_error"] is True


# ---------------------------------------------------------------------------
# 7. VisionToolsManager routes via active api_tier and records token/cost usage
# ---------------------------------------------------------------------------
def test_vision_tools_uses_api_tier_and_records_usage(isolated_data_dir: Path) -> None:
    store = CheckpointStore(isolated_data_dir / "vis_usage.db")
    task = store.create_task("Vision cost test", active_model=PAID_EXECUTOR_CHAIN[0])

    fake_img = SimpleNamespace(size=(64, 64), bgra=b"\xff\x00\x00\xff" * (64 * 64))

    class _FakeSct:
        monitors = [{"left": 0, "top": 0, "width": 64, "height": 64}]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def grab(self, region):
            return fake_img

    usage = {
        "total_input_tokens": 500,
        "total_cached_tokens": 100,
        "total_output_tokens": 120,
        "total_thought_tokens": 0,
    }
    vis_client, vis_calls = _make_fake_client(
        lambda kw, i: _make_interaction(
            "vis_1",
            output_text=json.dumps({"description": "Save button visible", "found": True}),
            usage=usage,
        )
    )
    vmgr = VisionToolsManager(
        interactions_client=InteractionsClient(client=vis_client),
        api_tier="paid",
        store=store,
        task_id=task["task_id"],
        tmp_dir=isolated_data_dir / "vtmp",
        sct_factory=_FakeSct,
    )
    try:
        assert vmgr.model_chain == PAID_EXECUTOR_CHAIN
        res = vmgr.screen_analyze("Find Save button")
        assert res["ok"] is True
        assert vis_calls[0]["model"] == PAID_EXECUTOR_CHAIN[0]
        assert res["input_tokens"] == 500
        assert res["estimated_cost_usd"] > 0

        updated = store.get_task(task["task_id"], include_steps=False)
        assert updated is not None
        assert updated["input_tokens"] == 500
        assert updated["output_tokens"] == 120
        assert updated["estimated_cost_usd"] > 0
    finally:
        vmgr.close()


# ---------------------------------------------------------------------------
# 8. Windows-safe CLI parsing, notifier HWND/PID & JSON payload, SQLite tx
# ---------------------------------------------------------------------------
def test_windows_path_parsing_and_notifier_json_and_sqlite_tx(isolated_data_dir: Path) -> None:
    # Backslashes preserved verbatim in parse_task_command
    p1 = parse_task_command(r'/task Read "C:\Users\Alice\My Notes\todo.txt" and summarize')
    assert p1 is not None
    assert r"C:\Users\Alice\My Notes\todo.txt" in p1["goal"]

    p2 = parse_task_command(r'/task --model="gemini-4-hydrogen" Edit C:\proj\src\main.py')
    assert p2 is not None
    assert p2["model"] == "gemini-4-hydrogen"
    assert r"C:\proj\src\main.py" in p2["goal"]

    # Toast payload JSON round-trip handles colons safely
    encoded = _encode_toast_action_arg("approve", "task:with:colons", "appr:1:2")
    assert _decode_toast_action_arg(encoded) == ("approve", "task:with:colons", "appr:1:2")
    assert _decode_toast_action_arg("approve:legacy:bad") is None

    # TaskManager suppresses duplicate approval toasts from broker
    toasts: List[Any] = []
    fake_notifier = SimpleNamespace(
        notify_approval_required=lambda appr, on_decision=None: toasts.append(appr) or True,
        notify_task_finished=lambda *a, **kw: True,
    )
    broker = HudPermissionBroker(notifier=fake_notifier)
    store = CheckpointStore(isolated_data_dir / "single_toast.db")
    tm = TaskManager(store=store, broker=broker, notifier=fake_notifier)
    try:
        def _ask():
            broker.request_approval_sync("write_file", {"path": "x.txt", "content": "hi"}, task_id="t_single", timeout=0.5)

        th = threading.Thread(target=_ask, daemon=True)
        th.start()
        deadline = time.monotonic() + 1.0
        while not toasts and time.monotonic() < deadline:
            time.sleep(0.02)
        broker.cancel_all_pending(reason="test_done")
        th.join(timeout=1.0)
        assert len(toasts) == 1
    finally:
        tm.shutdown()

    # CheckpointStore sets busy_timeout=10000 and persists replans_used + options_json
    conn = store._get_conn()
    assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 10000
    t = store.create_task("Persist opts", options={"enable_vision": False, "api_tier": "paid"}, replans_used=1)
    reloaded = store.get_task(t["task_id"], include_steps=False)
    assert reloaded is not None
    assert reloaded["replans_used"] == 1
    assert reloaded["options"] == {"enable_vision": False, "api_tier": "paid"}

    # Rollback on error inside _write_tx leaves DB clean
    with pytest.raises(sqlite3.IntegrityError):
        store.create_task("Dup", task_id=t["task_id"])
    assert store.get_task(t["task_id"], include_steps=False)["goal"] == "Persist opts"

    # Register/clear HUD HWND helper works without crashing
    register_hud_hwnd(0)


# ---------------------------------------------------------------------------
# 9. Concurrent resume_task single-worker guard & browser MCP connect lock
# ---------------------------------------------------------------------------
def test_concurrent_resume_task_spawns_only_one_worker(isolated_data_dir: Path) -> None:
    store = CheckpointStore(isolated_data_dir / "race.db")
    t = store.create_task("Race test", status="paused")
    started = threading.Event()
    release = threading.Event()
    spawn_count = {"n": 0}
    cnt_lock = threading.Lock()

    class _SlowRunner:
        permission_broker = None
        _on_event = None
        _external_stop_fn = None

        def resume_task(self, task_id: str) -> Dict[str, Any]:
            with cnt_lock:
                spawn_count["n"] += 1
            started.set()
            release.wait(timeout=2.0)
            return store.update_task(task_id, status="completed", final_output="done")

        def pause_task(self, task_id: str) -> Dict[str, Any]:
            return store.update_task(task_id, status="paused")

        def cancel_task(self, task_id: str, reason: str = "") -> Dict[str, Any]:
            release.set()
            return store.update_task(task_id, status="failed", error_summary=reason)

        def close(self) -> None:
            pass

    tm = TaskManager(store=store, runner_factory=lambda **_kw: _SlowRunner())
    results: List[Dict[str, Any]] = []
    res_lock = threading.Lock()
    barrier = threading.Barrier(6)

    def _caller() -> None:
        barrier.wait()
        out = tm.resume_task(t["task_id"])
        with res_lock:
            results.append(out)

    threads = [threading.Thread(target=_caller) for _ in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=3.0)

    assert started.wait(timeout=2.0)
    release.set()
    tm.wait_for_task(t["task_id"], timeout=3.0)
    tm.shutdown()

    assert spawn_count["n"] == 1
    assert sum(1 for r in results if not r.get("already_running")) == 1
    assert sum(1 for r in results if r.get("already_running")) == 5


def test_browser_mcp_async_ensure_connected_guarded_by_lock() -> None:
    connect_calls = {"n": 0}

    class _SlowFakeClient:
        async def __aenter__(self):
            connect_calls["n"] += 1
            await asyncio.sleep(0.05)
            return self

        async def __aexit__(self, *args):
            return None

        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name="browser_navigate", input_schema={})])

    mgr = browser_mcp.PlaywrightMCPManager(
        profile_mode="isolated",
        npx_resolver=lambda: "npx.cmd",
        client_factory=lambda _params, _err: _SlowFakeClient(),
    )

    async def _run_concurrent():
        return await asyncio.gather(
            mgr._async_ensure_connected(),
            mgr._async_ensure_connected(),
            mgr._async_ensure_connected(),
        )

    try:
        clients = mgr._run_coro(_run_concurrent(), timeout=5.0)
        assert connect_calls["n"] == 1
        assert clients[0] is clients[1] is clients[2]
    finally:
        mgr.close()
