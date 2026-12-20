"""Unit tests for Phase 2: Playwright-MCP browser control and pywinauto UIA tools.

All subprocess, MCP, and pywinauto calls are mocked so CI runs completely offline
with zero Chrome or GUI popups.
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import time
import types
from typing import Any, Dict, List, Optional

import pytest

from jarvis.engine import browser_mcp
from jarvis.platform.windows import uia as uia_tools
from jarvis.engine.checkpoint_store import CheckpointStore
from jarvis.engine.interactions_client import InteractionResult, InteractionsClient, ToolCallEvent
from jarvis.engine.task_runner import TaskRunner, _cli_main, _should_skip_verify_llm
from jarvis.engine.tools_adapter import (
    ALL_MUTATION_TOOLS,
    BROWSER_MUTATION_TOOLS,
    CliPermissionBroker,
    UIA_MUTATION_TOOLS,
    build_default_tool_map,
)
from jarvis.security import permission_broker as pb


# ----------------------------------------------------------------------
# Fake MCP v2.x Client & Tool Results
# ----------------------------------------------------------------------
class _FakeTool:
    def __init__(self, name: str, input_schema: Optional[Dict[str, Any]] = None) -> None:
        self.name = name
        self.input_schema = input_schema


class _FakeTextBlock:
    def __init__(self, text: str) -> None:
        self.text = text


class _FakeListToolsResult:
    def __init__(self, names: List[str], schemas: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        schema_map = schemas or {}
        self.tools = [_FakeTool(n, schema_map.get(n)) for n in names]


class _FakeCallToolResult:
    def __init__(self, text: str, *, is_error: bool = False, structured_content: Any = None) -> None:
        self.content = [_FakeTextBlock(text)]
        self.is_error = is_error
        self.structured_content = structured_content


class _FakeMCPClient:
    def __init__(
        self,
        tool_names: List[str],
        responses: Optional[Dict[str, _FakeCallToolResult]] = None,
        call_log: Optional[List[tuple[str, Dict[str, Any]]]] = None,
        lifecycle_log: Optional[List[str]] = None,
        schemas: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self._tool_names = tool_names
        self._responses = responses or {}
        self._call_log = call_log if call_log is not None else []
        self._lifecycle_log = lifecycle_log if lifecycle_log is not None else []
        self._schemas = schemas or {}

    async def __aenter__(self) -> "_FakeMCPClient":
        self._lifecycle_log.append("enter")
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self._lifecycle_log.append("exit")

    async def list_tools(self) -> _FakeListToolsResult:
        return _FakeListToolsResult(self._tool_names, self._schemas)

    async def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> _FakeCallToolResult:
        args = dict(arguments or {})
        self._call_log.append((name, args))
        if name in self._responses:
            return self._responses[name]
        return _FakeCallToolResult(f"ok:{name}")


# ----------------------------------------------------------------------
# Fake pywinauto Desktop / Window / Control hierarchy
# ----------------------------------------------------------------------
class _FakeElementInfo:
    def __init__(
        self,
        name: str,
        control_type: str = "Pane",
        automation_id: str = "",
        handle: int = 0,
        process_id: int = 0,
    ) -> None:
        self.name = name
        self.control_type = control_type
        self.automation_id = automation_id
        self.handle = handle
        self.process_id = process_id


class _FakeControl:
    def __init__(
        self,
        name: str,
        control_type: str = "Button",
        automation_id: str = "",
        *,
        children: Optional[List["_FakeControl"]] = None,
        visible: bool = True,
        handle: int = 0,
        pid: int = 0,
        supports_invoke: bool = True,
        supports_set_edit: bool = True,
        action_log: Optional[List[tuple[str, Any]]] = None,
        raise_on_action: Optional[Exception] = None,
    ) -> None:
        self.element_info = _FakeElementInfo(
            name=name,
            control_type=control_type,
            automation_id=automation_id,
            handle=handle,
            process_id=pid,
        )
        self._children = list(children or [])
        self._visible = visible
        self._supports_invoke = supports_invoke
        self._supports_set_edit = supports_set_edit
        self._action_log = action_log if action_log is not None else []
        self._raise_on_action = raise_on_action

    def is_visible(self) -> bool:
        return self._visible

    def children(self) -> List["_FakeControl"]:
        return list(self._children)

    def invoke(self) -> None:
        if self._raise_on_action is not None:
            raise self._raise_on_action
        if not self._supports_invoke:
            raise NotImplementedError("InvokePattern not supported")
        self._action_log.append(("invoke", self.element_info.name))

    def set_edit_text(self, value: str) -> None:
        if self._raise_on_action is not None:
            raise self._raise_on_action
        if not self._supports_set_edit:
            raise NotImplementedError("ValuePattern not supported")
        self._action_log.append(("set_edit_text", value))

    def set_focus(self) -> None:
        self._action_log.append(("set_focus", self.element_info.name))

    def type_keys(self, keys: str, with_spaces: bool = False, set_foreground: bool = False) -> None:
        if self._raise_on_action is not None:
            raise self._raise_on_action
        self._action_log.append(("type_keys", keys))


class _FakeDesktop:
    def __init__(self, windows: List[_FakeControl]) -> None:
        self._windows = list(windows)

    def windows(self) -> List[_FakeControl]:
        return list(self._windows)


# ----------------------------------------------------------------------
# (a) PermissionBroker classifications & target prompts
# ----------------------------------------------------------------------
def test_permission_broker_tiers_and_prompts_for_browser_and_uia() -> None:
    auto_allow_tools = (
        "browser_navigate",
        "browser_snapshot",
        "browser_navigate_back",
        "browser_wait_for",
        "browser_close",
        "uia_list_windows",
        "uia_inspect_window",
    )
    confirm_tools = (
        "browser_click",
        "browser_type",
        "browser_press_key",
        "uia_click_control",
        "uia_type_text",
    )
    for tname in auto_allow_tools:
        assert pb.classify_tool(tname) == pb.AUTO_ALLOW, tname
    for tname in confirm_tools:
        assert pb.classify_tool(tname) == pb.CONFIRM, tname
    assert pb.classify_tool("uia_send_keys") == pb.HIGH_RISK

    # Prompts name exact targets and HIGH_RISK uses explicit confirm approve language
    p_click = pb.format_confirmation_prompt("browser_click", {"ref": "e12", "element": "Sign in"})
    assert "Sign in" in p_click and "e12" in p_click

    p_type = pb.format_confirmation_prompt(
        "browser_type",
        {"ref": "e4", "element": "Search", "text": "playwright", "submit": True},
    )
    assert "Search" in p_type and "playwright" in p_type and "submit" in p_type

    p_key = pb.format_confirmation_prompt("browser_press_key", {"key": "Enter"})
    assert "Enter" in p_key

    p_uclick = pb.format_confirmation_prompt(
        "uia_click_control",
        {"title_re": "Notepad", "name": "Save", "control_type": "Button"},
    )
    assert "Notepad" in p_uclick and "Save" in p_uclick

    p_utype = pb.format_confirmation_prompt(
        "uia_type_text",
        {"title_re": "Notepad", "auto_id": "15", "text": "hello world"},
    )
    assert "Notepad" in p_utype and "hello world" in p_utype and "15" in p_utype

    p_send = pb.format_confirmation_prompt("uia_send_keys", {"title_re": "Terminal", "keys": "^c"})
    assert "Terminal" in p_send and "^c" in p_send

    spoken_hr = pb.format_spoken_prompt("uia_send_keys", {"title_re": "Terminal", "keys": "%{F4}"})
    assert "High risk" in spoken_hr and "Manual HUD approval" in spoken_hr and "Terminal" in spoken_hr

    # CliPermissionBroker --auto-approve-safe allows CONFIRM, blocks HIGH_RISK uia_send_keys
    broker = CliPermissionBroker(auto_approve_safe=True, interactive=False)
    assert broker.request_approval_sync("browser_click", {"ref": "e1", "element": "OK"}).approved is True
    assert broker.request_approval_sync("uia_type_text", {"title_re": "Notepad", "text": "x"}).approved is True
    denied_hr = broker.request_approval_sync("uia_send_keys", {"title_re": "Notepad", "keys": "%{F4}"})
    assert denied_hr.approved is False
    assert denied_hr.tier == pb.HIGH_RISK
    assert denied_hr.reason == "no_interactive_cli"


# ----------------------------------------------------------------------
# (b) Blocked tools exclusion & URL scheme validation
# ----------------------------------------------------------------------
def test_blocked_tools_excluded_and_invalid_urls_rejected() -> None:
    assert browser_mcp.is_blocked_browser_tool("browser_run_code_unsafe") is True
    assert browser_mcp.is_blocked_browser_tool("browser_evaluate") is True
    assert browser_mcp.is_blocked_browser_tool("webmcp_call_tool") is True
    assert browser_mcp.is_blocked_browser_tool("WEBMCP_list") is True
    assert browser_mcp.is_blocked_browser_tool("browser_snapshot") is False

    filtered = browser_mcp.filter_allowed_browser_tools([
        "browser_navigate",
        "browser_run_code_unsafe",
        "browser_evaluate",
        "webmcp_invoke",
        "webmcp_discover",
        "browser_click",
    ])
    assert filtered == ["browser_navigate", "browser_click"]

    factory_calls: List[Any] = []
    call_log: List[tuple[str, Dict[str, Any]]] = []

    def _fake_factory(params: Any, errlog: Any) -> _FakeMCPClient:
        factory_calls.append(params)
        return _FakeMCPClient(
            [
                "browser_navigate",
                "browser_snapshot",
                "browser_run_code_unsafe",
                "browser_evaluate",
                "webmcp_secret",
            ],
            call_log=call_log,
        )

    mgr = browser_mcp.PlaywrightMCPManager(
        client_factory=_fake_factory,
        npx_resolver=lambda: r"C:\Node\npx.cmd",
    )
    tools = browser_mcp.build_browser_tool_map(mgr)
    assert set(tools.keys()) == set(browser_mcp.BROWSER_TOOL_NAMES)
    assert "browser_run_code_unsafe" not in tools
    assert "browser_evaluate" not in tools
    assert not any(name.startswith("webmcp_") for name in tools)

    # Non-http/https schemes must be rejected BEFORE lazy-starting Playwright-MCP
    for bad_url in (
        "file:///C:/Windows/System32/drivers/etc/hosts",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "chrome://settings",
        "ftp://example.com/file",
        "http://",
        "",
        "https://example.com\nmalicious",
    ):
        res = tools["browser_navigate"](bad_url)
        assert res["ok"] is False, bad_url
    assert factory_calls == []  # Never spawned!

    # Direct calls to blocked tools are also denied without spawning
    assert mgr.call_tool("browser_run_code_unsafe", {"code": "1+1"})["ok"] is False
    assert mgr.call_tool("browser_evaluate", {"expression": "document.cookie"})["ok"] is False
    assert mgr.call_tool("webmcp_anything", {})["ok"] is False
    assert factory_calls == []

    # Allowed tool listing excludes blocked tools and reuses one connection
    listed = mgr.list_allowed_tools()
    assert listed["ok"] is True
    assert listed["tools"] == ["browser_navigate", "browser_snapshot"]
    assert len(factory_calls) == 1

    ok_nav = tools["browser_navigate"]("https://example.com/docs")
    assert ok_nav["ok"] is True
    assert len(factory_calls) == 1
    assert call_log == [("browser_navigate", {"url": "https://example.com/docs"})]

    mgr.close()


# ----------------------------------------------------------------------
# (c) Launch args (--isolated, --no-webmcp), npx.cmd, lazy start & teardown
# ----------------------------------------------------------------------
def test_launch_args_npx_resolution_and_task_runner_finally_teardown(
    isolated_data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_args = browser_mcp.build_playwright_mcp_args()
    assert default_args[0] == "@playwright/mcp@latest"
    assert default_args[1].startswith("--user-data-dir=")
    assert "--no-webmcp" in default_args
    assert "--isolated" not in default_args
    isolated_args = browser_mcp.build_playwright_mcp_args(profile_mode="isolated")
    assert isolated_args == ["@playwright/mcp@latest", "--isolated", "--no-webmcp"]
    headless_args = browser_mcp.build_playwright_mcp_args(profile_mode="isolated", headless=True)
    assert headless_args == ["@playwright/mcp@latest", "--isolated", "--no-webmcp", "--headless"]

    # Windows npx.cmd lookup
    monkeypatch.setattr(browser_mcp.sys, "platform", "win32")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda cmd: r"C:\Node\npx.cmd" if cmd == "npx.cmd" else None,
    )
    assert browser_mcp.resolve_npx_executable() == r"C:\Node\npx.cmd"

    # Capture StdioServerParameters passed into lazy client factory
    seen_params: List[Any] = []
    lifecycle: List[str] = []

    def _fake_factory(params: Any, errlog: Any) -> _FakeMCPClient:
        seen_params.append(params)
        return _FakeMCPClient(
            ["browser_navigate", "browser_snapshot", "browser_close"],
            lifecycle_log=lifecycle,
        )

    mgr = browser_mcp.PlaywrightMCPManager(
        headless=True,
        client_factory=_fake_factory,
        npx_resolver=lambda: r"C:\Node\npx.cmd",
    )
    # Not started yet on construction
    assert mgr.is_connected is False
    assert seen_params == []

    # Launch args check on first call (persistent profile default + --output-dir under DATA_DIR)
    tools = browser_mcp.build_browser_tool_map(mgr)
    assert tools["browser_navigate"]("https://example.com")["ok"] is True
    assert len(seen_params) == 1
    assert seen_params[0].command == r"C:\Node\npx.cmd"
    assert any(a.startswith("--user-data-dir=") for a in seen_params[0].args)
    assert "--isolated" not in seen_params[0].args
    assert "--no-webmcp" in seen_params[0].args
    assert "--headless" in seen_params[0].args
    assert "--output-dir" in seen_params[0].args
    out_idx = seen_params[0].args.index("--output-dir")
    assert Path(seen_params[0].args[out_idx + 1]) == isolated_data_dir / "playwright_tmp"
    assert mgr.is_connected is True
    assert mgr.close() is True
    assert mgr.is_connected is False
    assert lifecycle == ["enter", "exit"]

    # Idempotent close when already stopped
    assert mgr.close() is False

    # TaskRunner ALWAYS calls browser_manager.close() in finally (success & error & KeyboardInterrupt)
    class _SpyManager:
        def __init__(self) -> None:
            self.close_calls = 0

        def close(self) -> bool:
            self.close_calls += 1
            return True

    def _make_fake_client(mode: str) -> InteractionsClient:
        def _create(**kwargs: Any) -> Any:
            if mode == "plan_error":
                raise RuntimeError("boom during plan")
            if mode == "kbd":
                raise KeyboardInterrupt("user pressed Ctrl+C")
            schema = kwargs.get("response_format") or {}
            if schema:
                return types.SimpleNamespace(
                    id="i_plan",
                    output_text=json.dumps({
                        "steps": [
                            {
                                "description": "Read note",
                                "phase": "verification",
                                "tool_name": "read_file",
                                "tool_args": {"path": "a.txt"},
                                "expected_postcondition": "File read",
                            }
                        ],
                        "rationale": "Single read step",
                    }),
                    steps=[],
                )
            return types.SimpleNamespace(id="i_act", output_text="done", steps=[])

        fake_sdk = types.SimpleNamespace(interactions=types.SimpleNamespace(create=_create))
        return InteractionsClient(client=fake_sdk, permission_broker=CliPermissionBroker(interactive=False))

    store = CheckpointStore(isolated_data_dir / "tasks.db")

    spy_err = _SpyManager()
    runner_err = TaskRunner(
        interactions_client=_make_fake_client("plan_error"),
        store=store,
        tool_map={"read_file": lambda path: {"ok": True, "content": "hi"}},
        browser_manager=spy_err,
        enable_local_fallback=False,
    )
    out_err = runner_err.start_task("Trigger failure")
    assert out_err["status"] == "failed"
    assert spy_err.close_calls == 1

    spy_kbd = _SpyManager()
    runner_kbd = TaskRunner(
        interactions_client=_make_fake_client("kbd"),
        store=store,
        tool_map={"read_file": lambda path: {"ok": True, "content": "hi"}},
        browser_manager=spy_kbd,
        enable_local_fallback=False,
    )
    with pytest.raises(KeyboardInterrupt):
        runner_kbd.start_task("Trigger Ctrl+C")
    assert spy_kbd.close_calls == 1

    # Default tool map stays lean (no browser_* or uia_* unless opted in)
    lean_map = build_default_tool_map(base_dir=isolated_data_dir)
    assert not any(k.startswith(("browser_", "uia_")) for k in lean_map)

    full_map = build_default_tool_map(
        base_dir=isolated_data_dir,
        enable_browser=True,
        enable_uia=True,
        browser_manager=mgr,
        uia_desktop_factory=lambda: _FakeDesktop([]),
    )
    assert set(browser_mcp.BROWSER_TOOL_NAMES).issubset(full_map.keys())
    assert set(uia_tools.UIA_TOOL_NAMES).issubset(full_map.keys())


def test_cli_flags_enable_browser_and_uia_default_off(monkeypatch: pytest.MonkeyPatch, isolated_data_dir: Path) -> None:
    captured: List[Dict[str, Any]] = []

    class _FakeRunner:
        def __init__(self, **kwargs: Any) -> None:
            captured.append(kwargs)

        def start_task(self, goal: str) -> Dict[str, Any]:
            return {"task_id": "t1", "status": "completed", "steps": []}

        def close(self) -> None:
            captured[-1]["closed"] = True

    monkeypatch.setattr("jarvis.engine.task_runner.TaskRunner", _FakeRunner)

    rc_default = _cli_main(["--goal", "hi", "--workspace", str(isolated_data_dir), "--non-interactive"])
    assert rc_default == 0
    assert captured[-1]["enable_browser"] is False
    assert captured[-1]["enable_uia"] is False
    assert captured[-1]["closed"] is True

    rc_enabled = _cli_main([
        "--goal",
        "browse and click",
        "--workspace",
        str(isolated_data_dir),
        "--enable-browser",
        "--enable-uia",
        "--non-interactive",
    ])
    assert rc_enabled == 0
    assert captured[-1]["enable_browser"] is True
    assert captured[-1]["enable_uia"] is True
    assert captured[-1]["closed"] is True


# ----------------------------------------------------------------------
# (d) Snapshot truncation, UIA node/depth capping, timeouts & safety
# ----------------------------------------------------------------------
def test_browser_snapshot_truncation_and_wait_for_arg_mapping() -> None:
    long_tree = "A" * 20_000
    call_log: List[tuple[str, Dict[str, Any]]] = []

    def _fake_factory(params: Any, errlog: Any) -> _FakeMCPClient:
        return _FakeMCPClient(
            ["browser_snapshot", "browser_wait_for", "browser_close"],
            responses={
                "browser_snapshot": _FakeCallToolResult(long_tree),
                "browser_wait_for": _FakeCallToolResult("waited"),
            },
            call_log=call_log,
        )

    mgr = browser_mcp.PlaywrightMCPManager(
        client_factory=_fake_factory,
        npx_resolver=lambda: r"C:\Node\npx.cmd",
    )
    tools = browser_mcp.build_browser_tool_map(mgr)

    snap_default = tools["browser_snapshot"]()
    assert snap_default["ok"] is True
    assert snap_default["truncated"] is True
    assert snap_default["total_chars"] == 20_000
    assert len(snap_default["snapshot"]) == 12_000

    snap_small = tools["browser_snapshot"](max_chars=50)
    assert snap_small["ok"] is True
    assert snap_small["truncated"] is True
    assert len(snap_small["snapshot"]) == 50

    wait_res = tools["browser_wait_for"](text="Loaded", time_seconds=2.5)
    assert wait_res["ok"] is True
    assert ("browser_wait_for", {"text": "Loaded", "time": 2.5}) in call_log

    assert tools["browser_wait_for"]()["ok"] is False
    assert tools["browser_close"]()["ok"] is True


def test_uia_tree_capping_browser_guard_timeout_and_structured_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    action_log: List[tuple[str, Any]] = []
    # Build a 4-level deep tree with many sibling controls to verify both depth & node caps
    deep_leaf = _FakeControl("DeepLeaf", "Text", "leaf_1")
    level3 = _FakeControl("L3", "Group", "g3", children=[deep_leaf])
    level2_children = [_FakeControl(f"Btn{i}", "Button", f"b_{i}", action_log=action_log) for i in range(10)]
    level2_children.append(level3)
    level1 = _FakeControl("Panel", "Pane", "p1", children=level2_children)
    edit_box = _FakeControl(
        "Editor",
        "Edit",
        "edit_1",
        supports_set_edit=False,
        action_log=action_log,
    )
    notepad_win = _FakeControl(
        "Untitled - Notepad",
        "Window",
        "notepad_root",
        handle=1001,
        pid=2222,
        children=[level1, edit_box],
        action_log=action_log,
    )
    chrome_win = _FakeControl(
        "Example - Google Chrome",
        "Window",
        "chrome_root",
        handle=1002,
        pid=3333,
        children=[_FakeControl("Doc", "Document", "d1")],
    )
    hidden_win = _FakeControl("Hidden", "Window", "h1", visible=False, handle=1003, pid=4444)

    monkeypatch.setattr(
        uia_tools,
        "_lookup_process_name",
        lambda pid: {2222: "notepad.exe", 3333: "chrome.exe", 4444: "hidden.exe"}.get(int(pid), ""),
    )

    tools = uia_tools.build_uia_tool_map(desktop_factory=lambda: _FakeDesktop([notepad_win, chrome_win, hidden_win]))

    listed = tools["uia_list_windows"]()
    assert listed["ok"] is True
    assert listed["count"] == 2
    assert [w["process_name"] for w in listed["windows"]] == ["notepad.exe", "chrome.exe"]

    # Depth cap = 1 (root + immediate children only)
    insp_depth = tools["uia_inspect_window"]("Notepad", max_depth=1, max_nodes=120)
    assert insp_depth["ok"] is True
    assert insp_depth["truncated"] is True
    assert all("children" not in ch for ch in insp_depth["tree"]["children"])

    # Node cap = 4
    insp_nodes = tools["uia_inspect_window"]("Notepad", max_depth=5, max_nodes=4)
    assert insp_nodes["ok"] is True
    assert insp_nodes["truncated"] is True
    assert insp_nodes["node_count"] == 4

    # Browser executable refusal (mandatory no-deep-walk rule)
    insp_chrome = tools["uia_inspect_window"]("Chrome")
    assert insp_chrome["ok"] is False
    assert "browser_snapshot" in insp_chrome["error"]

    # Missing window / invalid regex / missing selector return structured errors
    assert tools["uia_inspect_window"]("NonExistentWindow")["ok"] is False
    assert tools["uia_inspect_window"]("[invalid")["ok"] is False
    assert tools["uia_click_control"]("Notepad")["ok"] is False
    assert tools["uia_click_control"]("Notepad", name="DoesNotExist")["ok"] is False

    # Structured click uses invoke() (no screen coordinates)
    click_res = tools["uia_click_control"]("Notepad", auto_id="b_0", control_type="Button")
    assert click_res["ok"] is True
    assert click_res["method"] == "invoke"
    assert ("invoke", "Btn0") in action_log

    # Literal text fallback escapes pywinauto metacharacters so ^/%/+/{} cannot trigger hotkeys
    type_res = tools["uia_type_text"]("Notepad", "a+b^c%d(e)", auto_id="edit_1")
    assert type_res["ok"] is True
    assert type_res["method"] == "type_keys_literal"
    assert ("type_keys", "a{+}b{^}c{%}d{(}e{)}") in action_log

    # HIGH_RISK send_keys sends raw spec
    send_res = tools["uia_send_keys"]("Notepad", "^s")
    assert send_res["ok"] is True
    assert ("type_keys", "^s") in action_log

    # Timeout guard returns structured error without hanging
    def _slow_desktop() -> _FakeDesktop:
        time.sleep(0.4)
        return _FakeDesktop([])

    slow_tools = uia_tools.build_uia_tool_map(timeout_s=0.05, desktop_factory=_slow_desktop)
    timed_out = slow_tools["uia_list_windows"]()
    assert timed_out["ok"] is False
    assert "timed out" in timed_out["error"].lower()

    # COM exception surfaces cleanly
    def _boom_desktop() -> _FakeDesktop:
        raise RuntimeError("COMError: -2147221008")

    err_tools = uia_tools.build_uia_tool_map(desktop_factory=_boom_desktop)
    err_res = err_tools["uia_list_windows"]()
    assert err_res["ok"] is False
    assert "COMError" in err_res["error"]


# ----------------------------------------------------------------------
# (e) Mutation browser/UIA tools ALWAYS trigger medium LLM verification
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "tool_name",
    [
        "browser_click",
        "browser_type",
        "browser_press_key",
        "uia_click_control",
        "uia_type_text",
        "uia_send_keys",
    ],
)
def test_mutation_browser_and_uia_tools_never_skip_llm_verify(tool_name: str) -> None:
    assert tool_name in BROWSER_MUTATION_TOOLS or tool_name in UIA_MUTATION_TOOLS
    assert tool_name in ALL_MUTATION_TOOLS

    act_res = InteractionResult(
        interaction=None,
        interaction_id="i_act",
        model="gemini-3.6-flash",
        thinking_level="low",
        text="clicked",
        tool_events=[
            ToolCallEvent(
                call_id="c1",
                name=tool_name,
                arguments={"ref": "e1"},
                result={"ok": True, "output": "done"},
                is_error=False,
                denied=False,
            )
        ],
    )
    assert _should_skip_verify_llm({"phase": "act"}, act_res) is False
    assert _should_skip_verify_llm({"phase": "verification"}, act_res) is False


def test_task_runner_runs_medium_verify_after_browser_click(isolated_data_dir: Path) -> None:
    seen_calls: List[Dict[str, Any]] = []

    def _create(**kwargs: Any) -> Any:
        seen_calls.append(kwargs)
        sys_inst = kwargs.get("system_instruction") or ""
        if "autonomous task planner" in sys_inst:
            return types.SimpleNamespace(
                id="p1",
                output_text=json.dumps({
                    "steps": [
                        {
                            "description": "Click submit button",
                            "phase": "verification",
                            "tool_name": "browser_click",
                            "tool_args": {"ref": "e5", "element": "Submit"},
                            "expected_postcondition": "Confirmation text shown",
                        }
                    ],
                    "rationale": "Single click step",
                }),
                steps=[],
            )
        if "strict step verifier" in sys_inst:
            return types.SimpleNamespace(
                id="v1",
                output_text=json.dumps({
                    "verified": True,
                    "goal_satisfied": True,
                    "reason": "Submit click confirmed",
                    "observed_outcome": "Clicked Submit",
                }),
                steps=[],
            )
        # First actor turn issues browser_click; second turn summarizes after function_result
        if isinstance(kwargs.get("input"), list):
            return types.SimpleNamespace(id="a2", output_text="Clicked Submit successfully", steps=[])
        return types.SimpleNamespace(
            id="a1",
            output_text="",
            steps=[
                types.SimpleNamespace(
                    type="function_call",
                    id="fc1",
                    name="browser_click",
                    arguments={"ref": "e5", "element": "Submit"},
                )
            ],
        )

    fake_sdk = types.SimpleNamespace(interactions=types.SimpleNamespace(create=_create))
    broker = CliPermissionBroker(auto_approve_safe=True, interactive=False)
    runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_sdk, permission_broker=broker),
        store=CheckpointStore(isolated_data_dir / "tasks.db"),
        tool_map={"browser_click": lambda ref, element: {"ok": True, "output": f"clicked {element}"}},
        permission_broker=broker,
        enable_local_fallback=False,
    )
    out = runner.start_task("Submit the form")
    assert out["status"] == "completed"

    verify_calls = [c for c in seen_calls if "strict step verifier" in (c.get("system_instruction") or "")]
    assert len(verify_calls) == 1
    assert verify_calls[0]["generation_config"]["thinking_level"] == "medium"


def test_dynamic_mcp_schema_mapping_target_vs_ref() -> None:
    target_calls: List[tuple[str, Dict[str, Any]]] = []
    target_schemas = {
        "browser_click": {"type": "object", "properties": {"target": {"type": "string"}}},
        "browser_type": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "text": {"type": "string"},
                "submit": {"type": "boolean"},
            },
        },
        "browser_wait_for": {
            "type": "object",
            "properties": {"text": {"type": "string"}, "time_seconds": {"type": "number"}},
        },
    }
    mgr_target = browser_mcp.PlaywrightMCPManager(
        client_factory=lambda p, e: _FakeMCPClient(
            list(target_schemas.keys()),
            call_log=target_calls,
            schemas=target_schemas,
        ),
        npx_resolver=lambda: r"C:\Node\npx.cmd",
    )
    t_map = browser_mcp.build_browser_tool_map(mgr_target)
    assert t_map["browser_click"](ref="e7", element="Submit")["ok"] is True
    assert t_map["browser_type"](ref="e8", text="hello", element="Search", submit=True)["ok"] is True
    assert t_map["browser_wait_for"](text="Done", time_seconds=3.0)["ok"] is True
    assert ("browser_click", {"target": "e7"}) in target_calls
    assert ("browser_type", {"target": "e8", "text": "hello", "submit": True}) in target_calls
    assert ("browser_wait_for", {"text": "Done", "time_seconds": 3.0}) in target_calls
    mgr_target.close()

    # Legacy ref-based schema keeps ref and element intact
    ref_calls: List[tuple[str, Dict[str, Any]]] = []
    ref_schemas = {
        "browser_click": {"type": "object", "properties": {"ref": {"type": "string"}, "element": {"type": "string"}}},
        "browser_type": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "element": {"type": "string"},
                "text": {"type": "string"},
                "submit": {"type": "boolean"},
            },
        },
        "browser_wait_for": {
            "type": "object",
            "properties": {"text": {"type": "string"}, "time": {"type": "number"}},
        },
    }
    mgr_ref = browser_mcp.PlaywrightMCPManager(
        client_factory=lambda p, e: _FakeMCPClient(
            list(ref_schemas.keys()),
            call_log=ref_calls,
            schemas=ref_schemas,
        ),
        npx_resolver=lambda: r"C:\Node\npx.cmd",
    )
    r_map = browser_mcp.build_browser_tool_map(mgr_ref)
    assert r_map["browser_click"](ref="e1", element="Go")["ok"] is True
    assert r_map["browser_type"](ref="e2", text="abc", element="Input", submit=False)["ok"] is True
    assert r_map["browser_wait_for"](text="Ready", time_seconds=1.5)["ok"] is True
    assert ("browser_click", {"ref": "e1", "element": "Go"}) in ref_calls
    assert ("browser_type", {"ref": "e2", "element": "Input", "text": "abc", "submit": False}) in ref_calls
    assert ("browser_wait_for", {"text": "Ready", "time": 1.5}) in ref_calls
    mgr_ref.close()


def test_uia_uwp_defaults_and_phase2_read_auto_verify() -> None:
    assert uia_tools.DEFAULT_MAX_UIA_DEPTH == 6
    assert uia_tools.DEFAULT_MAX_UIA_NODES == 200

    for tool_name, good_res, empty_res in (
        (
            "uia_list_windows",
            {"ok": True, "count": 1, "windows": [{"title": "Calculator"}]},
            {"ok": True, "count": 0, "windows": []},
        ),
        (
            "uia_inspect_window",
            {"ok": True, "node_count": 5, "tree": {"name": "Calculator"}},
            {"ok": True, "node_count": 0, "tree": {}},
        ),
        (
            "browser_snapshot",
            {"ok": True, "snapshot": "- button 'OK' [ref=e1]"},
            {"ok": True, "snapshot": "   "},
        ),
        (
            "browser_navigate",
            {"ok": True, "url": "https://example.com", "output": "Navigated to Example"},
            {"ok": True, "url": "https://example.com", "output": ""},
        ),
    ):
        ok_ev = InteractionResult(
            interaction=None,
            interaction_id="ok",
            model="gemini-3.6-flash",
            thinking_level="low",
            text="",
            tool_events=[ToolCallEvent("c1", tool_name, {}, good_res, is_error=False, denied=False)],
        )
        empty_ev = InteractionResult(
            interaction=None,
            interaction_id="empty",
            model="gemini-3.6-flash",
            thinking_level="low",
            text="",
            tool_events=[ToolCallEvent("c2", tool_name, {}, empty_res, is_error=False, denied=False)],
        )
        assert _should_skip_verify_llm({"phase": "act"}, ok_ev) is True, tool_name
        assert _should_skip_verify_llm({"phase": "act"}, empty_ev) is False, tool_name

