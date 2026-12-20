"""Offline unit tests for Tier-Aware Routing, Token/Cost Metering,
Zero-Waste Direct Execution, Persistent Browser Profiles, and Warm MCP Pool.
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import time
import types
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient
import pytest

from jarvis.core import model_router, paths, settings_store
from jarvis.core.server import create_app
from jarvis.engine import browser_mcp
from jarvis.engine.checkpoint_store import CheckpointStore
from jarvis.engine.interactions_client import (
    ExpiredInteractionError,
    FREE_EXECUTOR_CHAIN,
    FREE_PLANNER_CHAIN,
    InteractionsClient,
    PAID_EXECUTOR_CHAIN,
    PAID_PLANNER_CHAIN,
    PAID_PLANNER_DEEP_CHAIN,
    estimate_interaction_cost_usd,
    extract_usage_metrics,
    get_chains_for_tier,
    resolve_api_tier,
    select_thinking_level,
    timeout_for_phase_and_model,
)
from jarvis.engine.task_manager import TaskManager
from jarvis.engine.task_runner import (
    PlanOutput,
    TaskRunner,
    VerificationOutput,
    _PLANNER_SYSTEM_PROMPT,
    _can_direct_exec_step,
    _should_skip_verify_llm,
)
from jarvis.engine.tools_adapter import build_default_tool_map
from jarvis.security import permission_broker as pb
from main import JarvisCore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _make_interaction(
    inter_id: str,
    *,
    output_text: str = "",
    steps: Optional[List[Any]] = None,
    usage: Optional[Dict[str, Any]] = None,
    service_tier: Optional[str] = None,
) -> Any:
    return types.SimpleNamespace(
        id=inter_id,
        output_text=output_text,
        steps=steps or [],
        usage=usage,
        service_tier=service_tier,
    )


def _make_fake_client(handler):
    calls: List[Dict[str, Any]] = []

    def _create(**kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        return handler(kwargs, len(calls) - 1)

    return types.SimpleNamespace(interactions=types.SimpleNamespace(create=_create)), calls


class _FakeTool:
    def __init__(self, name: str, input_schema: Optional[Dict[str, Any]] = None) -> None:
        self.name = name
        self.input_schema = input_schema or {}


class _FakeMCPClient:
    def __init__(self, tool_names: List[str], lifecycle: Optional[List[str]] = None) -> None:
        self.tool_names = tool_names
        self.lifecycle = lifecycle if lifecycle is not None else []

    async def __aenter__(self):
        self.lifecycle.append("enter")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.lifecycle.append("exit")

    async def list_tools(self):
        return types.SimpleNamespace(tools=[_FakeTool(n) for n in self.tool_names])

    async def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None):
        return types.SimpleNamespace(
            content=[types.SimpleNamespace(text=f"ok:{name}")],
            is_error=False,
            structured_content=None,
        )


# ---------------------------------------------------------------------------
# (a) Tier-aware routing, timeouts, service_tier, and previous_interaction_id
# ---------------------------------------------------------------------------
def test_tier_chains_timeouts_env_override_and_gemini4_guardrails(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JARVIS_API_TIER", raising=False)
    assert resolve_api_tier() == "free"

    monkeypatch.setenv("JARVIS_API_TIER", "paid_priority")
    assert resolve_api_tier() == "paid_priority"
    assert resolve_api_tier("paid") == "paid"
    monkeypatch.delenv("JARVIS_API_TIER", raising=False)

    assert get_chains_for_tier("free") == (FREE_PLANNER_CHAIN, FREE_EXECUTOR_CHAIN)
    assert FREE_PLANNER_CHAIN == (
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    )
    assert FREE_EXECUTOR_CHAIN == (
        "gemini-3.6-flash",
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.1-flash-lite",
    )
    assert "gemini-3.1-flash-lite" not in PAID_PLANNER_CHAIN
    assert "gemini-3.1-flash-lite" not in PAID_PLANNER_DEEP_CHAIN
    assert "gemini-3.1-flash-lite" not in PAID_EXECUTOR_CHAIN

    assert get_chains_for_tier("paid") == (PAID_PLANNER_CHAIN, PAID_EXECUTOR_CHAIN)
    assert get_chains_for_tier("paid", deep=True) == (PAID_PLANNER_DEEP_CHAIN, PAID_EXECUTOR_CHAIN)
    assert get_chains_for_tier("paid_priority", is_coding=True) == (PAID_PLANNER_DEEP_CHAIN, PAID_EXECUTOR_CHAIN)
    assert PAID_PLANNER_CHAIN == ("gemini-4-neon", "gemini-4-hydrogen", "gemini-3.8-flash")
    assert PAID_PLANNER_DEEP_CHAIN[0] == "gemini-4-carbon"
    assert PAID_EXECUTOR_CHAIN == ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite")

    # Timeouts
    assert timeout_for_phase_and_model("plan", "gemini-4-hydrogen", api_tier="free") == 45.0
    assert timeout_for_phase_and_model("plan", "gemini-4-hydrogen", api_tier="free", deep=True) == 90.0
    assert timeout_for_phase_and_model("replan", "gemini-4-hydrogen", api_tier="free") == 90.0
    assert timeout_for_phase_and_model("act", "gemini-3.6-flash", api_tier="free") == 20.0
    assert timeout_for_phase_and_model("act", "gemini-4-hydrogen", api_tier="paid") == 60.0
    assert timeout_for_phase_and_model("act", "gemini-3.8-flash", api_tier="paid") == 45.0

    # Gemini 4 guardrails: never minimal thinking, never explicit temperature override
    assert model_router.is_gemini_4_text_model("gemini-4-neon") is True
    ic = InteractionsClient(client=_make_fake_client(lambda kw, i: _make_interaction("x"))[0])
    for m in ("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"):
        assert select_thinking_level("plan", m, api_tier="free") == "medium"
        assert select_thinking_level("plan", m, api_tier="free", is_coding=True) == "high"
        assert select_thinking_level("plan", m, api_tier="paid", deep=True) == "high"
        assert select_thinking_level("act", m, api_tier="paid") == "low"
        cfg = ic.build_generation_config(
            model=m,
            phase="act",
            thinking_level="minimal",
            temperature=0.7,
            extra={"temperature": 0.2},
        )
        assert cfg["thinking_level"] != "minimal"
        assert "temperature" not in cfg


def test_free_vs_paid_vs_paid_priority_chaining_fallback_and_service_tier(
    isolated_data_dir: Path,
) -> None:
    # 1) FREE tier resets previous_interaction_id at step boundaries
    free_store = CheckpointStore(isolated_data_dir / "free.db")

    def free_handler(kwargs: Dict[str, Any], idx: int) -> Any:
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[
                    {"description": "Step A", "phase": "act", "expected_postcondition": "done A"},
                    {"description": "Step B", "phase": "act", "expected_postcondition": "done B"},
                ]
            )
            return _make_interaction("fp_plan", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            return _make_interaction(f"fp_ver_{idx}", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction(f"fp_act_{idx}", output_text="step ok")

    free_client, free_calls = _make_fake_client(free_handler)
    free_runner = TaskRunner(
        interactions_client=InteractionsClient(client=free_client),
        store=free_store,
        api_tier="free",
        enable_local_fallback=False,
    )
    assert free_runner.start_task("Run two simple notes")["status"] == "completed"
    # None of the separate TaskRunner turns on free tier carry previous_interaction_id across boundaries
    assert all(c.get("previous_interaction_id") is None for c in free_calls)
    assert all("service_tier" not in c for c in free_calls)
    assert free_calls[0]["model"] == "gemini-4-hydrogen"
    assert free_calls[0]["timeout"] == 45.0
    assert free_calls[1]["model"] == "gemini-3.6-flash"
    assert free_calls[1]["timeout"] == 20.0

    # 2) PAID_PRIORITY chains previous_interaction_id on same model, sends service_tier="priority",
    #    escalates deep coding to Carbon, falls back cleanly on 403, and retries without service_tier if rejected.
    paid_store = CheckpointStore(isolated_data_dir / "paid.db")
    rejected_once = {"done": False}

    def paid_handler(kwargs: Dict[str, Any], idx: int) -> Any:
        rf = kwargs.get("response_format")
        if kwargs["model"] == "gemini-4-carbon":
            err = RuntimeError("403 PERMISSION_DENIED: model not enabled")
            err.status_code = 403  # type: ignore[attr-defined]
            raise err
        if kwargs.get("service_tier") == "priority" and not rejected_once["done"]:
            rejected_once["done"] = True
            err = RuntimeError("400 INVALID_ARGUMENT: service_tier priority unsupported")
            err.status_code = 400  # type: ignore[attr-defined]
            raise err
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[
                    {"description": "Exec one", "phase": "act", "expected_postcondition": "ok 1"},
                    {"description": "Exec two", "phase": "act", "expected_postcondition": "ok 2"},
                ]
            )
            return _make_interaction("pp_plan", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            return _make_interaction(f"pp_ver_{idx}", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction(f"pp_act_{idx}", output_text="done")

    paid_client, paid_calls = _make_fake_client(paid_handler)
    paid_runner = TaskRunner(
        interactions_client=InteractionsClient(client=paid_client),
        store=paid_store,
        api_tier="paid_priority",
        deep=True,
        max_chain_chars=80_000,
        enable_local_fallback=False,
    )
    assert paid_runner.start_task("Implement Python refactor")["status"] == "completed"
    assert paid_calls[0]["model"] == "gemini-4-carbon"
    assert paid_calls[0]["service_tier"] == "priority"
    assert paid_calls[1]["model"] == "gemini-4-neon"
    assert paid_calls[1]["service_tier"] == "priority"
    assert "service_tier" not in paid_calls[2]  # graceful retry without service_tier
    # Executor turns stay on gemini-4-hydrogen and chain previous_interaction_id
    hyd_calls = [c for c in paid_calls if c["model"] == "gemini-4-hydrogen"]
    assert len(hyd_calls) >= 4
    assert hyd_calls[0]["timeout"] == 60.0
    assert hyd_calls[1].get("previous_interaction_id") == hyd_calls[0].get("previous_interaction_id") or hyd_calls[1].get("previous_interaction_id") is not None
    assert any(c.get("previous_interaction_id") is not None for c in hyd_calls[1:])

    # 3) PAID tier compacts/resets previous_interaction_id when step output exceeds max_chain_chars
    comp_store = CheckpointStore(isolated_data_dir / "compact.db")
    t_comp = comp_store.create_task("Compact test", active_model="gemini-4-hydrogen")
    comp_store.replace_plan(
        t_comp["task_id"],
        [
            {"description": "Huge step", "phase": "act", "expected_postcondition": "ok"},
            {"description": "Next step", "phase": "act", "expected_postcondition": "ok"},
        ],
    )
    comp_store.record_step_checkpoint(t_comp["task_id"], 0, status="verified", actual_result="x" * 200)
    comp_store.update_task(t_comp["task_id"], status="paused", last_interaction_id="stale_big_id")

    comp_client, comp_calls = _make_fake_client(
        lambda kw, i: _make_interaction(
            f"cmp_{i}",
            output_text=(
                VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json()
                if kw.get("response_format")
                else "done"
            ),
        )
    )
    comp_events: List[Dict[str, Any]] = []
    comp_runner = TaskRunner(
        interactions_client=InteractionsClient(client=comp_client),
        store=comp_store,
        api_tier="paid",
        service_tier="flex",
        max_chain_chars=100,
        enable_local_fallback=False,
        on_event=comp_events.append,
    )
    assert comp_runner.resume_task(t_comp["task_id"])["status"] == "completed"
    assert comp_calls[0].get("previous_interaction_id") is None
    assert comp_calls[0]["service_tier"] == "flex"
    assert any(e["type"] == "context_compacted" for e in comp_events)


# ---------------------------------------------------------------------------
# (b) Token & cost metering SQLite migration and accumulation
# ---------------------------------------------------------------------------
def test_sqlite_usage_columns_migrate_and_accumulate_across_steps(
    isolated_data_dir: Path,
) -> None:
    db_path = isolated_data_dir / "legacy_usage.db"
    # Create a legacy tasks table WITHOUT usage columns
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY,
            goal TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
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
        "INSERT INTO tasks VALUES ('old_1', 'Legacy goal', 'completed', 'gemini-4-hydrogen', NULL, '[]', 0, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', '')"
    )
    conn.commit()
    conn.close()

    store = CheckpointStore(db_path)
    legacy = store.get_task("old_1")
    assert legacy is not None
    assert legacy["input_tokens"] == 0
    assert legacy["cached_input_tokens"] == 0
    assert legacy["output_tokens"] == 0
    assert legacy["estimated_cost_usd"] == 0.0

    # Run a task returning usage metadata on every turn and confirm SQLite accumulation
    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        rf = kwargs.get("response_format")
        usage = {
            "total_input_tokens": 1000,
            "total_cached_tokens": 400,
            "total_output_tokens": 200,
            "total_thought_tokens": 50,
        }
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[{"description": "Metered step", "phase": "act", "expected_postcondition": "done"}]
            )
            return _make_interaction("m_plan", output_text=plan.model_dump_json(), usage=usage)
        if rf and "verified" in json.dumps(rf):
            return _make_interaction("m_ver", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json(), usage=usage)
        return _make_interaction("m_act", output_text="ok", usage=usage)

    client, _calls = _make_fake_client(handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=client),
        store=store,
        api_tier="paid",
        enable_local_fallback=False,
    )
    out = runner.start_task("Check metering")
    assert out["status"] == "completed"
    # 3 turns: plan + act + verify
    assert out["input_tokens"] == 3000
    assert out["cached_input_tokens"] == 1200
    assert out["output_tokens"] == 750  # (200 + 50) * 3
    assert out["estimated_cost_usd"] > 0.0

    expected_cost = estimate_interaction_cost_usd(
        "gemini-4-neon",
        input_tokens=1000,
        cached_input_tokens=400,
        output_tokens=200,
        thought_tokens=50,
    ) + 2 * estimate_interaction_cost_usd(
        "gemini-4-hydrogen",
        input_tokens=1000,
        cached_input_tokens=400,
        output_tokens=200,
        thought_tokens=50,
    )
    assert out["estimated_cost_usd"] == pytest.approx(expected_cost, abs=1e-6)


# ---------------------------------------------------------------------------
# (c) Direct AUTO_ALLOW execution + fallback + batching prompt
# ---------------------------------------------------------------------------
def test_direct_exec_auto_allow_bypasses_act_llm_and_falls_back_on_error(
    isolated_data_dir: Path,
    tmp_path: Path,
) -> None:
    ws = tmp_path / "direct_ws"
    ws.mkdir()
    (ws / "notes.txt").write_text("direct hello", encoding="utf-8")
    tools = build_default_tool_map(base_dir=ws, allowed_write_roots=(ws,))

    assert _can_direct_exec_step({"tool_name": "read_file", "tool_args": {"path": "notes.txt"}}, tools) is not None
    assert _can_direct_exec_step({"tool_name": "read_file", "tool_args": {}}, tools) is None
    assert _can_direct_exec_step({"tool_name": "write_file", "tool_args": {"path": "a.txt", "content": "x"}}, tools) is None
    assert "ONE logical step" in _PLANNER_SYSTEM_PROMPT
    assert "parameterized query or canonical target URLs" in _PLANNER_SYSTEM_PROMPT
    assert "youtube.com" not in _PLANNER_SYSTEM_PROMPT.lower()
    assert "calculator" not in _PLANNER_SYSTEM_PROMPT.lower()

    events: List[Dict[str, Any]] = []
    act_calls = 0
    verify_calls = 0

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        nonlocal act_calls, verify_calls
        rf = kwargs.get("response_format")
        inp = str(kwargs.get("input") or "")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(
                steps=[
                    {"description": "Read existing file", "phase": "act", "tool_name": "read_file", "tool_args": {"path": "notes.txt"}, "expected_postcondition": "read ok"},
                    {"description": "Read missing file", "phase": "act", "tool_name": "read_file", "tool_args": {"path": "missing.txt"}, "expected_postcondition": "fallback handled"},
                ]
            )
            return _make_interaction("d_plan", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            verify_calls += 1
            return _make_interaction(f"d_ver_{idx}", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        act_calls += 1
        assert "missing.txt" in inp
        return _make_interaction(f"d_act_{idx}", output_text="Handled missing file via LLM fallback")

    client, _calls = _make_fake_client(handler)
    store = CheckpointStore(isolated_data_dir / "direct.db")
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=client),
        store=store,
        tool_map=tools,
        enable_local_fallback=False,
        on_event=events.append,
    )
    out = runner.start_task("Read notes then handle missing")
    assert out["status"] == "completed"
    # Step 0 bypassed BOTH ACT and VERIFY LLMs; Step 1 fell back to ACT + final VERIFY
    assert act_calls == 1
    assert verify_calls == 1
    assert any(e["type"] == "step_verified" and e.get("skipped_act_llm") is True and e.get("skipped_verify_llm") is True for e in events)
    assert any(e["type"] == "direct_exec_fallback" and e.get("tool_name") == "read_file" for e in events)


# ---------------------------------------------------------------------------
# (d) Browser profile modes, browser_find, warm MCP teardown, API & HUD
# ---------------------------------------------------------------------------
def test_browser_profile_modes_mutually_exclusive_extension_token_and_browser_find(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p_args = browser_mcp.build_playwright_mcp_args(
        profile_mode="persistent",
        user_data_dir=isolated_data_dir / "bp",
        extra_args=["--isolated", "--extension"],
    )
    assert any(a.startswith("--user-data-dir=") for a in p_args)
    assert "--no-webmcp" in p_args
    assert "--isolated" not in p_args
    assert "--extension" not in p_args

    i_args = browser_mcp.build_playwright_mcp_args(
        profile_mode="isolated",
        extra_args=["--user-data-dir=/tmp/x", "--extension"],
    )
    assert "--isolated" in i_args
    assert "--no-webmcp" in i_args
    assert not any(a.startswith("--user-data-dir") for a in i_args)
    assert "--extension" not in i_args

    e_args = browser_mcp.build_playwright_mcp_args(
        profile_mode="extension",
        extra_args=["--isolated", "--user-data-dir=/tmp/x"],
    )
    assert "--extension" in e_args
    assert "--no-webmcp" in e_args
    assert "--isolated" not in e_args
    assert not any(a.startswith("--user-data-dir") for a in e_args)

    # Extension token loaded from env + browser_find exposed strictly when advertised
    monkeypatch.setenv("PLAYWRIGHT_MCP_EXTENSION_TOKEN", "ext-test-token-123")
    seen_params: List[Any] = []
    mgr = browser_mcp.PlaywrightMCPManager(
        profile_mode="extension",
        npx_resolver=lambda: "npx.cmd",
        client_factory=lambda params, err: (seen_params.append(params) or _FakeMCPClient(["browser_navigate", "browser_find", "browser_close"])),
    )
    try:
        assert mgr.list_allowed_tools()["ok"] is True
        assert seen_params[0].env["PLAYWRIGHT_MCP_EXTENSION_TOKEN"] == "ext-test-token-123"
        assert pb.classify_tool("browser_find", {"query": "login"}) == pb.AUTO_ALLOW
        tmap = browser_mcp.build_browser_tool_map(mgr)
        assert "browser_find" in tmap
        assert tmap["browser_find"]("login")["ok"] is True
    finally:
        assert mgr.close() is True


def test_warm_mcp_pool_idle_teardown_and_api_hud_contracts(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: List[Any] = []
    closed_calls: List[str] = []

    class _FakeWarmMgr:
        def __init__(self, profile_mode: str) -> None:
            self.profile_mode = profile_mode
            self.is_connected = True
            created.append(self)

        def close(self) -> bool:
            self.is_connected = False
            closed_calls.append(self.profile_mode)
            return True

    store = CheckpointStore(isolated_data_dir / "warm.db")
    mgr = TaskManager(
        store=store,
        warm_browser_idle_timeout_s=0.12,
        browser_manager_factory=lambda profile_mode: _FakeWarmMgr(profile_mode),
    )
    try:
        m1 = mgr._acquire_warm_browser_manager("persistent")
        m2 = mgr._acquire_warm_browser_manager("persistent")
        assert m1 is m2
        assert len(created) == 1

        # Idle teardown closes automatically after timeout
        mgr._release_warm_browser_manager("task_a")
        time.sleep(0.25)
        assert closed_calls == ["persistent"]

        # Switching profile closes previous warm manager immediately
        m3 = mgr._acquire_warm_browser_manager("persistent")
        m4 = mgr._acquire_warm_browser_manager("isolated")
        assert m3 is not m4
        assert closed_calls == ["persistent", "persistent"]

        # Shutdown closes remaining warm manager
        mgr.shutdown()
        assert closed_calls == ["persistent", "persistent", "isolated"]
    finally:
        mgr.shutdown()

    # FastAPI endpoints & HUD wiring
    j = JarvisCore(config_path=isolated_data_dir / "no_cfg.json")
    j.task_manager = TaskManager(
        store=store,
        browser_manager_factory=lambda profile_mode: _FakeWarmMgr(profile_mode),
    )
    app = create_app(j)
    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    try:
        monkeypatch.delenv("JARVIS_API_TIER", raising=False)
        assert auth.get("/api/settings/api-tier").json()["api_tier"] == "free"
        assert auth.put("/api/settings/api-tier", json={"api_tier": "paid_priority"}).json()["api_tier"] == "paid_priority"
        assert settings_store.load_settings()["api_tier"] == "paid_priority"
        assert auth.put("/api/settings/api-tier", json={"api_tier": "invalid"}).status_code == 400

        bp_get = auth.get("/api/settings/browser-profile").json()
        assert bp_get["browser_profile_mode"] == "persistent"
        assert bp_get["modes"] == ["persistent", "isolated", "extension"]
        assert auth.put("/api/settings/browser-profile", json={"browser_profile_mode": "isolated"}).json()["browser_profile_mode"] == "isolated"
        assert auth.put("/api/settings/browser-profile", json={"browser_profile_mode": "nope"}).status_code == 400

        monkeypatch.setattr(
            browser_mcp,
            "launch_signin_browser",
            lambda url="": {"ok": True, "status": "launched", "exe": "chrome.exe", "profile_dir": str(paths.BROWSER_PROFILE_DIR)},
        )
        signin_res = auth.post("/api/browser/open-signin", json={})
        assert signin_res.status_code == 200
        assert signin_res.json()["ok"] is True

        # Task detail exposes usage columns cleanly
        t_row = store.create_task("Usage API check")
        store.add_task_usage(t_row["task_id"], input_tokens=500, cached_input_tokens=100, output_tokens=80, estimated_cost_usd=0.0025)
        detail = auth.get(f"/api/tasks/{t_row['task_id']}").json()
        assert detail["task"]["input_tokens"] == 500
        assert detail["task"]["cached_input_tokens"] == 100
        assert detail["task"]["output_tokens"] == 80
        assert detail["task"]["estimated_cost_usd"] == pytest.approx(0.0025)
        assert detail["task"]["usage"]["input_tokens"] == 500

        hud_html = (paths.resolve_ui_dir(paths.APP_DIR) / "hud.html").read_text(encoding="utf-8")
        hud_js = (paths.resolve_ui_dir(paths.APP_DIR) / "app.js").read_text(encoding="utf-8")
        for elem_id in ("setApiTier", "setBrowserProfileMode", "openJarvisBrowserBtn", "activeTaskUsageBadge"):
            assert f'id="{elem_id}"' in hud_html
        assert "Open Jarvis Browser (Sign In)" in hud_html
        assert "onclick=" not in hud_html.lower()
        assert "/api/settings/api-tier" in hud_js
        assert "/api/settings/browser-profile" in hud_js
        assert "/api/browser/open-signin" in hud_js
    finally:
        j.task_manager.shutdown()


# ---------------------------------------------------------------------------
# (e) Edge-case regressions: sign-in lock, service_tier fallback & retry, thought_tokens
# ---------------------------------------------------------------------------
def test_signin_browser_tracking_and_profile_lock_warning(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_dir = isolated_data_dir / "signin_profile"
    poll_state = {"code": None}

    class _FakeProc:
        def poll(self):
            return poll_state["code"]

    import jarvis.tools.actions as actions_mod

    monkeypatch.setattr(actions_mod, "_find_chromium_exe", lambda: "chrome.exe")
    monkeypatch.setattr(browser_mcp.subprocess, "Popen", lambda *a, **kw: _FakeProc())

    launched = browser_mcp.launch_signin_browser("https://example.com", user_data_dir=profile_dir)
    assert launched["ok"] is True
    assert browser_mcp.is_signin_browser_running(profile_dir) is True

    mgr = browser_mcp.PlaywrightMCPManager(
        profile_mode="persistent",
        user_data_dir=profile_dir,
        npx_resolver=lambda: "npx.cmd",
        client_factory=lambda params, err: _FakeMCPClient(["browser_navigate", "browser_close"]),
    )
    try:
        listed = mgr.list_allowed_tools()
        assert listed["ok"] is False
        assert listed["error"] == browser_mcp.SIGNIN_BROWSER_LOCK_MESSAGE
        assert listed.get("profile_locked") is True
        called = mgr.call_tool("browser_navigate", {"url": "https://example.com"})
        assert called["ok"] is False
        assert called["error"] == browser_mcp.SIGNIN_BROWSER_LOCK_MESSAGE
        assert called.get("profile_locked") is True
    finally:
        mgr.close()

    # Once sign-in browser exits, profile-lock errors from Playwright still yield clean warning
    poll_state["code"] = 0
    assert browser_mcp.is_signin_browser_running(profile_dir) is False

    class _LockErrorMCPClient(_FakeMCPClient):
        async def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None):
            return types.SimpleNamespace(
                content=[types.SimpleNamespace(text="browserType.launchPersistentContext: Failed to create a ProcessSingleton for your profile directory.")],
                is_error=True,
                structured_content=None,
            )

    mgr_lock = browser_mcp.PlaywrightMCPManager(
        profile_mode="persistent",
        user_data_dir=profile_dir,
        npx_resolver=lambda: "npx.cmd",
        client_factory=lambda params, err: _LockErrorMCPClient(["browser_navigate", "browser_close"]),
    )
    try:
        res_lock = mgr_lock.call_tool("browser_navigate", {"url": "https://example.com"})
        assert res_lock["ok"] is False
        assert res_lock["error"] == browser_mcp.SIGNIN_BROWSER_LOCK_MESSAGE
        assert res_lock["output"] == browser_mcp.SIGNIN_BROWSER_LOCK_MESSAGE
        assert res_lock.get("profile_locked") is True
    finally:
        mgr_lock.close()


def test_service_tier_fallback_cost_and_expired_retry_recovery(
    isolated_data_dir: Path,
) -> None:
    usage = {
        "total_input_tokens": 1000,
        "total_cached_tokens": 0,
        "total_output_tokens": 200,
        "total_thought_tokens": 0,
    }

    # 1) service_tier="priority" rejected -> retries without service_tier, reports "standard" & 1.0x cost
    def fallback_handler(kwargs: Dict[str, Any], idx: int) -> Any:
        if idx == 0:
            assert kwargs.get("service_tier") == "priority"
            err = RuntimeError("400 INVALID_ARGUMENT: service_tier priority unsupported")
            err.status_code = 400  # type: ignore[attr-defined]
            raise err
        assert "service_tier" not in kwargs
        if idx == 1:
            return _make_interaction(
                "st_r1",
                steps=[{"type": "function_call", "id": "c1", "name": "ping", "arguments": {}}],
                usage=usage,
                service_tier=None,
            )
        return _make_interaction("st_r2", output_text="done", usage=usage, service_tier=None)

    fb_client, fb_calls = _make_fake_client(fallback_handler)
    ic = InteractionsClient(client=fb_client)
    res = ic.run_with_tools(
        input_payload="hello",
        model="gemini-4-hydrogen",
        phase="act",
        tool_map={"ping": lambda: {"ok": True}},
        service_tier="priority",
    )
    assert len(fb_calls) == 3  # rejected priority, retry standard (tool call), round 2 standard (no re-rejected priority)
    assert res.service_tier == "standard"
    expected_std_cost = 2 * estimate_interaction_cost_usd(
        "gemini-4-hydrogen",
        input_tokens=1000,
        output_tokens=200,
        service_tier="standard",
    )
    expected_pri_cost = 2 * estimate_interaction_cost_usd(
        "gemini-4-hydrogen",
        input_tokens=1000,
        output_tokens=200,
        service_tier="priority",
    )
    assert res.estimated_cost_usd == pytest.approx(expected_std_cost, abs=1e-8)
    assert res.estimated_cost_usd < expected_pri_cost

    # 2) Post-service_tier-pop retry raises ExpiredInteractionError and TaskRunner replays from SQLite
    def exp_handler(kwargs: Dict[str, Any], idx: int) -> Any:
        if "service_tier" in kwargs:
            err = RuntimeError("400 INVALID_ARGUMENT: service_tier priority unsupported")
            err.status_code = 400  # type: ignore[attr-defined]
            raise err
        if kwargs.get("previous_interaction_id") == "stale_prev_id":
            err = RuntimeError("400 INVALID_ARGUMENT: previous interaction id not found")
            err.status_code = 400  # type: ignore[attr-defined]
            raise err
        rf = kwargs.get("response_format")
        if rf and "verified" in json.dumps(rf):
            return _make_interaction(f"exp_ver_{idx}", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction(f"exp_ok_{idx}", output_text="recovered via replay")

    exp_client, exp_calls = _make_fake_client(exp_handler)
    with pytest.raises(ExpiredInteractionError):
        InteractionsClient(client=exp_client).create_turn(
            input_payload="hi",
            model="gemini-4-hydrogen",
            phase="act",
            previous_interaction_id="stale_prev_id",
            service_tier="priority",
        )

    store = CheckpointStore(isolated_data_dir / "exp_retry.db")
    t_row = store.create_task("Replay after service_tier pop", active_model="gemini-4-hydrogen")
    store.replace_plan(
        t_row["task_id"],
        [{"description": "Step after expiry", "phase": "act", "expected_postcondition": "ok"}],
    )
    store.update_task(t_row["task_id"], status="paused", last_interaction_id="stale_prev_id")
    exp_calls.clear()
    exp_client2, exp_calls2 = _make_fake_client(exp_handler)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=exp_client2),
        store=store,
        api_tier="paid_priority",
        enable_local_fallback=False,
    )
    out = runner.resume_task(t_row["task_id"])
    assert out["status"] == "completed"
    assert any(c.get("previous_interaction_id") is None for c in exp_calls2)


def test_thought_tokens_not_double_counted_when_included_in_output_tokens() -> None:
    # Case 1: total_output_tokens=250 ALREADY includes total_thought_tokens=50 (total_tokens=1250)
    inter_inclusive = _make_interaction(
        "tok_inc",
        usage={
            "total_input_tokens": 1000,
            "total_cached_tokens": 400,
            "total_output_tokens": 250,
            "total_thought_tokens": 50,
            "total_tokens": 1250,
        },
    )
    metrics_inc = extract_usage_metrics(inter_inclusive)
    assert metrics_inc == {
        "input_tokens": 1000,
        "cached_input_tokens": 400,
        "output_tokens": 200,
        "thought_tokens": 50,
    }
    assert metrics_inc["output_tokens"] + metrics_inc["thought_tokens"] == 250

    expected_cost = estimate_interaction_cost_usd(
        "gemini-4-hydrogen",
        input_tokens=1000,
        cached_input_tokens=400,
        output_tokens=200,
        thought_tokens=50,
    )
    direct_inclusive_cost = estimate_interaction_cost_usd(
        "gemini-4-hydrogen",
        input_tokens=1000,
        cached_input_tokens=400,
        output_tokens=250,
        thought_tokens=50,
        total_tokens=1250,
    )
    assert direct_inclusive_cost == pytest.approx(expected_cost, abs=1e-8)

    # Via run_with_tools: reported totals and cost match 250 billable output tokens (not 300)
    client, _calls = _make_fake_client(lambda kw, i: inter_inclusive)
    res = InteractionsClient(client=client).run_with_tools(
        input_payload="think",
        model="gemini-4-hydrogen",
        phase="act",
    )
    assert res.output_tokens == 200
    assert res.thought_tokens == 50
    assert res.estimated_cost_usd == pytest.approx(expected_cost, abs=1e-8)

    # Case 2: output_tokens_by_modality confirms total_output_tokens already includes thoughts
    inter_mod = _make_interaction(
        "tok_mod",
        usage={
            "total_input_tokens": 1000,
            "total_output_tokens": 250,
            "total_thought_tokens": 50,
            "output_tokens_by_modality": [{"modality": "text", "tokens": 200}],
        },
    )
    assert extract_usage_metrics(inter_mod) == {
        "input_tokens": 1000,
        "cached_input_tokens": 0,
        "output_tokens": 200,
        "thought_tokens": 50,
    }

    # Case 3: total_output_tokens=200 excludes total_thought_tokens=50 (total_tokens=1250)
    inter_separate = _make_interaction(
        "tok_sep",
        usage={
            "total_input_tokens": 1000,
            "total_cached_tokens": 400,
            "total_output_tokens": 200,
            "total_thought_tokens": 50,
            "total_tokens": 1250,
        },
    )
    assert extract_usage_metrics(inter_separate) == {
        "input_tokens": 1000,
        "cached_input_tokens": 400,
        "output_tokens": 200,
        "thought_tokens": 50,
    }


# ---------------------------------------------------------------------------
# (f) Reliability fixes: goal-level final verify, single DONE, 3.1-flash-lite tail
# ---------------------------------------------------------------------------
def test_final_step_goal_level_verification_triggers_replan_not_false_completion(
    isolated_data_dir: Path,
) -> None:
    goal = "Search YouTube for LoFi beats and open the 3rd video"
    seen_verify_prompts: List[str] = []
    seen_verify_sys: List[str] = []
    events: List[Dict[str, Any]] = []
    plan_count = 0
    nav_calls: List[str] = []

    def browser_navigate(url: str) -> Dict[str, Any]:
        nav_calls.append(url)
        return {"ok": True, "url": url, "output": f"Navigated to {url}"}

    def handler(kwargs: Dict[str, Any], idx: int) -> Any:
        nonlocal plan_count
        rf = kwargs.get("response_format")
        inp = str(kwargs.get("input") or "")
        if rf and "steps" in json.dumps(rf):
            plan_count += 1
            if plan_count == 1:
                # Stub 1-step plan emitted by a small fallback model
                plan = PlanOutput(
                    steps=[
                        {
                            "description": "Open YouTube homepage",
                            "phase": "act",
                            "tool_name": "browser_navigate",
                            "tool_args": {"url": "https://www.youtube.com"},
                            "expected_postcondition": "YouTube homepage is open",
                        }
                    ]
                )
            else:
                plan = PlanOutput(
                    steps=[
                        {
                            "description": "Search YouTube for LoFi beats",
                            "phase": "act",
                            "tool_name": "browser_navigate",
                            "tool_args": {"url": "https://www.youtube.com/results?search_query=LoFi+beats"},
                            "expected_postcondition": "Search results loaded",
                        },
                        {
                            "description": "Open the 3rd video result",
                            "phase": "act",
                            "expected_postcondition": "3rd video is playing",
                        },
                    ]
                )
            return _make_interaction(f"gl_plan_{plan_count}", output_text=plan.model_dump_json())

        if rf and "verified" in json.dumps(rf):
            seen_verify_prompts.append(inp)
            seen_verify_sys.append(str(kwargs.get("system_instruction") or ""))
            if "Open YouTube homepage" in inp:
                # Even if verifier marks verified=True narrowly while goal_satisfied=False, must replan!
                ver = VerificationOutput(
                    verified=True,
                    goal_satisfied=False,
                    reason="Only opened youtube.com homepage; never searched or opened the 3rd video.",
                )
                return _make_interaction(f"gl_ver_{idx}", output_text=ver.model_dump_json())
            return _make_interaction(
                f"gl_ver_{idx}",
                output_text=VerificationOutput(
                    verified=True,
                    goal_satisfied=True,
                    reason="Searched LoFi beats and opened the 3rd video.",
                ).model_dump_json(),
            )

        return _make_interaction(f"gl_act_{idx}", output_text="Opened the 3rd video result.")

    client, _calls = _make_fake_client(handler)
    store = CheckpointStore(isolated_data_dir / "goal_verify.db")
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=client),
        store=store,
        tool_map={"browser_navigate": browser_navigate},
        use_default_tools=False,
        max_replans=2,
        enable_local_fallback=False,
        on_event=events.append,
    )
    out = runner.start_task(goal)
    assert out["status"] == "completed"
    assert plan_count == 2
    assert any(e["type"] == "replan_started" for e in events)
    assert nav_calls == [
        "https://www.youtube.com",
        "https://www.youtube.com/results?search_query=LoFi+beats",
    ]
    assert "ENTIRE overall GOAL" in seen_verify_prompts[0]
    assert "FINAL STEP" in seen_verify_prompts[0]
    assert "final goal verification" in seen_verify_sys[0].lower()
    assert "COMPLETED PLAN PROGRESS" in seen_verify_prompts[-1]
    assert "Search YouTube for LoFi beats" in seen_verify_prompts[-1]

    # When max_replans=0 and final verification returns verified=False, task MUST fail (not complete)
    fail_plan_calls = 0

    def fail_handler(kwargs: Dict[str, Any], idx: int) -> Any:
        nonlocal fail_plan_calls
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            fail_plan_calls += 1
            plan = PlanOutput(
                steps=[
                    {
                        "description": "Open YouTube homepage",
                        "phase": "act",
                        "tool_name": "browser_navigate",
                        "tool_args": {"url": "https://www.youtube.com"},
                        "expected_postcondition": "YouTube homepage is open",
                    }
                ]
            )
            return _make_interaction("gf_plan", output_text=plan.model_dump_json())
        return _make_interaction(
            "gf_ver",
            output_text=VerificationOutput(
                verified=False,
                goal_satisfied=False,
                reason="Missing search and 3rd video click.",
            ).model_dump_json(),
        )

    f_client, _fc = _make_fake_client(fail_handler)
    f_store = CheckpointStore(isolated_data_dir / "goal_verify_fail.db")
    f_runner = TaskRunner(
        interactions_client=InteractionsClient(client=f_client),
        store=f_store,
        tool_map={"browser_navigate": lambda url: {"ok": True, "url": url, "output": "ok"}},
        use_default_tools=False,
        max_replans=0,
        enable_local_fallback=False,
    )
    f_out = f_runner.start_task(goal)
    assert f_out["status"] == "failed"
    assert fail_plan_calls == 1
    assert "replan limit (0)" in f_out["error_summary"]


def test_done_event_emitted_exactly_once_across_runner_manager_and_sse_reconnect(
    isolated_data_dir: Path,
) -> None:
    # 1) Direct TaskRunner deduplicates repeated terminal emissions (e.g., pause/cancel vs _finalize_stopped)
    runner_events: List[Dict[str, Any]] = []
    store = CheckpointStore(isolated_data_dir / "done_once.db")
    runner = TaskRunner(
        interactions_client=InteractionsClient(
            client=_make_fake_client(lambda kw, i: _make_interaction("d", output_text="ok"))[0]
        ),
        store=store,
        enable_local_fallback=False,
        on_event=runner_events.append,
    )
    t_direct = store.create_task("Dedup direct")
    runner._emit("task_completed", t_direct["task_id"], status="completed")
    runner._emit("task_completed", t_direct["task_id"], status="completed")
    runner._emit("task_cancelled", t_direct["task_id"], reason="late")
    assert [e["type"] for e in runner_events] == ["task_completed"]

    # 2) TaskManager + SSE endpoint emit exactly one `done` even with duplicate callback & after_seq reconnect
    def ok_handler(kwargs: Dict[str, Any], idx: int) -> Any:
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(steps=[{"description": "Single step", "phase": "act", "expected_postcondition": "done"}])
            return _make_interaction("do_plan", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            return _make_interaction("do_ver", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction("do_act", output_text="finished")

    j = JarvisCore(config_path=isolated_data_dir / "no_cfg_done.json")
    mgr = TaskManager(
        store=store,
        runner_factory=lambda **kw: TaskRunner(
            interactions_client=InteractionsClient(client=_make_fake_client(ok_handler)[0]),
            store=store,
            enable_local_fallback=False,
            on_event=kw.get("on_event"),
        ),
    )
    j.task_manager = mgr
    app = create_app(j)
    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    try:
        resp = auth.post("/api/tasks", json={"goal": "Verify single DONE"})
        assert resp.status_code == 200
        tid = resp.json()["task_id"]
        assert mgr.wait_for_task(tid, timeout=5.0) is True
        # Simulate an extra stray done/task_completed emit
        mgr.record_event(tid, {"type": "task_completed", "status": "completed"})
        mgr.record_event(tid, {"type": "done", "status": "completed"})

        hist = mgr.get_events_since(tid, 0)
        done_hist = [e for e in hist if e["type"] == "done"]
        assert len(done_hist) == 1
        last_seq = int(hist[-1]["seq"])

        # Fresh SSE read replays exactly 1 done event
        sse_full = auth.get(f"/api/tasks/{tid}/events").text
        assert sse_full.count("event: done") == 1

        # Reconnect at after_seq == last_seq must NOT synthesize a duplicate done event
        sse_reconnect = auth.get(f"/api/tasks/{tid}/events?after_seq={last_seq}").text
        assert sse_reconnect.count("event: done") == 0
    finally:
        mgr.shutdown()


def test_free_chains_exhaust_31_flash_lite_before_ollama_fallback(
    isolated_data_dir: Path,
) -> None:
    assert FREE_PLANNER_CHAIN[-1] == "gemini-3.1-flash-lite"
    assert FREE_EXECUTOR_CHAIN[-1] == "gemini-3.1-flash-lite"
    assert "gemini-3.1-flash-lite" not in PAID_PLANNER_CHAIN
    assert "gemini-3.1-flash-lite" not in PAID_PLANNER_DEEP_CHAIN
    assert "gemini-3.1-flash-lite" not in PAID_EXECUTOR_CHAIN

    tried_models: List[str] = []
    local_called = {"count": 0}

    def fail_all_except_31(kwargs: Dict[str, Any], idx: int) -> Any:
        m = kwargs["model"]
        tried_models.append(m)
        if m != "gemini-3.1-flash-lite":
            err = RuntimeError("429 RESOURCE_EXHAUSTED: requests per day exceeded")
            err.status_code = 429  # type: ignore[attr-defined]
            raise err
        rf = kwargs.get("response_format")
        if rf and "steps" in json.dumps(rf):
            plan = PlanOutput(steps=[{"description": "Run on 3.1", "phase": "act", "expected_postcondition": "done"}])
            return _make_interaction("f31_plan", output_text=plan.model_dump_json())
        if rf and "verified" in json.dumps(rf):
            return _make_interaction("f31_ver", output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json())
        return _make_interaction("f31_act", output_text="ok on 3.1")

    def fake_local(**_kw: Any) -> Dict[str, Any]:
        local_called["count"] += 1
        return {"ok": True, "reply": "local"}

    client, _calls = _make_fake_client(fail_all_except_31)
    store = CheckpointStore(isolated_data_dir / "free_31.db")
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=client),
        store=store,
        api_tier="free",
        enable_local_fallback=True,
        local_available_fn=lambda: True,
        local_invoke_fn=fake_local,
    )
    out = runner.start_task("Survive free daily limits using 3.1-flash-lite")
    assert out["status"] == "completed"
    assert "gemini-3.1-flash-lite" in tried_models
    assert local_called["count"] == 0
    assert out["active_model"] == "gemini-3.1-flash-lite"
