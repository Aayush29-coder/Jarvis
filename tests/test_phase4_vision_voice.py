"""Phase 4 tests: multimodal InteractionsClient, fallback vision tools, voice-triggered approvals, and HUD/API wiring.

All screen capture, window enumeration, clicks, LLM calls, and voice transcripts
are 100% mocked so tests run completely offline with zero popups.
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from jarvis.core.server import create_app
from jarvis.engine.checkpoint_store import CheckpointStore, strip_base64_blobs
from jarvis.engine.hud_broker import HighRiskConfirmationError, HudPermissionBroker
from jarvis.engine.interactions_client import (
    DEFAULT_STEP_TIMEOUT_S,
    EXECUTOR_CHAIN,
    InteractionResult,
    InteractionsClient,
    ToolCallEvent,
    build_multimodal_input,
    normalize_input_payload,
)
from jarvis.engine.task_manager import TaskManager, parse_task_command
from jarvis.engine.task_runner import (
    PlanOutput,
    PlanStep,
    TaskRunner,
    VerificationOutput,
    _cli_main,
    _should_skip_verify_llm,
)
from jarvis.engine.tools_adapter import ALL_MUTATION_TOOLS
from jarvis.engine.vision_tools import (
    ScreenAnalysisOutput,
    VisionToolsManager,
    cleanup_vision_tmp,
    get_vision_tmp_dir,
)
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


def _make_fake_client(handler: Callable[[Dict[str, Any], int], Any]) -> Tuple[Any, List[Dict[str, Any]]]:
    calls: List[Dict[str, Any]] = []

    class _FakeInteractionsAPI:
        def create(self, **kwargs: Any) -> Any:
            calls.append(dict(kwargs))
            return handler(kwargs, len(calls))

    return SimpleNamespace(interactions=_FakeInteractionsAPI()), calls


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _make_fake_sct_factory(
    *,
    width: int = 2560,
    height: int = 1440,
    mon_left: int = 0,
    mon_top: int = 0,
    color: Tuple[int, int, int] = (30, 90, 180),
) -> Tuple[Callable[[], Any], List[Dict[str, int]]]:
    grabs: List[Dict[str, int]] = []

    class _FakeShot:
        def __init__(self, w: int, h: int) -> None:
            self.size = (w, h)
            img = Image.new("RGB", (w, h), color)
            self.rgb = img.tobytes()

    class _FakeMSS:
        def __init__(self) -> None:
            self.monitors = [
                {"left": mon_left, "top": mon_top, "width": width, "height": height},
                {"left": mon_left, "top": mon_top, "width": width, "height": height},
            ]

        def __enter__(self) -> "_FakeMSS":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def grab(self, region: Mapping[str, int]) -> _FakeShot:
            r = dict(region)
            grabs.append(r)
            return _FakeShot(int(r["width"]), int(r["height"]))

    return _FakeMSS, grabs


# ---------------------------------------------------------------------------
# (a) Multimodal text-before-image payload handling in InteractionsClient
# ---------------------------------------------------------------------------
def test_interactions_client_multimodal_text_before_image() -> None:
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (200, 50, 50)).save(buf, format="JPEG")
    jpeg_bytes = buf.getvalue()
    expected_b64 = base64.b64encode(jpeg_bytes).decode("ascii")

    # Helper puts text first, JPEG inline block second
    blocks = build_multimodal_input("Find the Save button", [jpeg_bytes])
    assert blocks == [
        {"type": "text", "text": "Find the Save button"},
        {"type": "image", "data": expected_b64, "mime_type": "image/jpeg"},
    ]

    # Reorders image-first input so text always precedes image
    reordered = normalize_input_payload(
        [
            {"type": "image", "data": f"data:image/jpeg;base64,{expected_b64}"},
            {"type": "text", "text": "Inspect this window"},
        ]
    )
    assert [b["type"] for b in reordered] == ["text", "image"]
    assert reordered[0]["text"] == "Inspect this window"
    assert reordered[1]["data"] == expected_b64
    assert reordered[1]["mime_type"] == "image/jpeg"

    # Function result lists remain untouched
    fn_items = [{"type": "function_result", "name": "read_file", "call_id": "c1", "result": {"ok": True}}]
    assert normalize_input_payload(fn_items) == fn_items

    # create_turn preserves turn-scoped params, timeout, and text-before-image order
    fake_client, calls = _make_fake_client(
        lambda _kw, idx: _make_interaction(f"mm_{idx}", output_text="I see the Save button.")
    )
    ic = InteractionsClient(client=fake_client)
    inter, used_thinking, _lat = ic.create_turn(
        input_payload=[
            {"type": "image", "data": expected_b64, "mime_type": "image/jpeg"},
            {"type": "text", "text": "What is shown?"},
        ],
        model="gemini-3.6-flash",
        phase="verify",
        system_instruction="Be concise.",
        previous_interaction_id="prev_123",
    )
    assert inter.id == "mm_1"
    assert used_thinking == "medium"
    assert len(calls) == 1
    sent = calls[0]
    assert sent["model"] == "gemini-3.6-flash"
    assert sent["system_instruction"] == "Be concise."
    assert sent["previous_interaction_id"] == "prev_123"
    assert sent["timeout"] == DEFAULT_STEP_TIMEOUT_S
    assert [b["type"] for b in sent["input"]] == ["text", "image"]
    assert sent["input"][1]["mime_type"] == "image/jpeg"
    assert sent["input"][1]["data"] == expected_b64

    # run_with_tools sends images on round 1 only (not duplicated in function_result round 2)
    def _tool_handler(_kw: Dict[str, Any], idx: int) -> Any:
        if idx == 1:
            return _make_interaction("rt_1", function_calls=[("call_1", "noop", {})])
        return _make_interaction("rt_2", output_text="done")

    fake_client2, calls2 = _make_fake_client(_tool_handler)
    ic2 = InteractionsClient(client=fake_client2)
    res2 = ic2.run_with_tools(
        input_payload="Look and call noop",
        images=[jpeg_bytes],
        model="gemini-3.6-flash",
        phase="act",
        tool_map={"noop": lambda: {"ok": True}},
        system_instruction="Sys",
    )
    assert res2.text == "done"
    assert [b["type"] for b in calls2[0]["input"]] == ["text", "image"]
    assert calls2[1]["input"][0]["type"] == "function_result"
    assert calls2[1]["system_instruction"] == "Sys"

    with pytest.raises(ValueError):
        build_multimodal_input("empty", [b""])


# ---------------------------------------------------------------------------
# (b) screen_capture downscaling, coordinate mapping, focus checks & SQLite bloat guard
# ---------------------------------------------------------------------------
def test_screen_capture_downscales_maps_coords_cleans_up_and_blocks_sqlite_base64(
    isolated_data_dir: Path,
) -> None:
    sct_factory, _grabs = _make_fake_sct_factory(width=2560, height=1440)
    clicks: List[Tuple[int, int, str, bool]] = []
    win_state = {
        "focused": True,
        "info": {
            "hwnd": 4242,
            "title": "CustomCanvasApp",
            "left": 200,
            "top": 100,
            "right": 2200,
            "bottom": 1300,
            "is_foreground": True,
        },
    }

    analysis_calls: List[Dict[str, Any]] = []

    def _analysis_handler(kw: Dict[str, Any], idx: int) -> Any:
        analysis_calls.append(kw)
        if idx == 1:
            raise RuntimeError("503 Service Unavailable")
        payload = ScreenAnalysisOutput(
            description="Found Save icon on toolbar.",
            found=True,
            image_x=640,
            image_y=384,
            element_label="Save",
            confidence="high",
        ).model_dump_json()
        return _make_interaction(f"va_{idx}", output_text=payload)

    fake_client, _raw = _make_fake_client(_analysis_handler)
    vmgr = VisionToolsManager(
        interactions_client=InteractionsClient(client=fake_client),
        model_chain=EXECUTOR_CHAIN,
        max_retention=2,
        sct_factory=sct_factory,
        window_finder=lambda _re: dict(win_state["info"]),
        foreground_checker=lambda _w: bool(win_state["focused"]),
        click_fn=lambda x, y, btn, dbl: clicks.append((x, y, btn, dbl)),
    )

    # 1) Full monitor downscale 2560x1440 -> 1280x720, metadata only (no base64)
    cap = vmgr.screen_capture()
    assert cap["ok"] is True
    assert cap["width"] == 1280
    assert cap["height"] == 720
    assert cap["original_width"] == 2560
    assert cap["original_height"] == 1440
    assert cap["scale_x"] == 2.0
    assert cap["scale_y"] == 2.0
    assert cap["offset_x"] == 0
    assert cap["offset_y"] == 0
    cap_path = Path(cap["path"])
    assert cap_path.is_file()
    assert cap_path.parent.resolve() == get_vision_tmp_dir().resolve()
    assert "base64" not in json.dumps(cap).lower()
    with Image.open(cap_path) as im:
        assert im.size == (1280, 720)
        assert im.format == "JPEG"

    # 2) Window capture + screen_analyze fails over across EXECUTOR_CHAIN & maps coords accurately
    # Window is 2000x1200 at (200, 100); downscaled to 1280x768 -> scale=1.5625
    # image point (640, 384) -> screen point (200 + 640*1.5625, 100 + 384*1.5625) = (1200, 700)
    analysis = vmgr.screen_analyze("Where is the Save icon?", window_title_re="CustomCanvasApp")
    assert analysis["ok"] is True
    assert analysis["model"] == EXECUTOR_CHAIN[1]
    assert analysis["x"] == 1200
    assert analysis["y"] == 700
    assert analysis["window_title"] == "CustomCanvasApp"
    assert [b["type"] for b in analysis_calls[0]["input"]] == ["text", "image"]
    assert "data" not in analysis
    assert len(json.dumps(analysis)) < 1500

    # 3) Rolling retention caps leftover files in vision_tmp
    vmgr.screen_capture()
    vmgr.screen_capture()
    remaining = list(get_vision_tmp_dir().glob("*.jpg"))
    assert len(remaining) <= 2

    # 4) screen_click_point verifies window focus and bounds before clicking
    win_state["focused"] = False
    shifted = vmgr.screen_click_point(1200, 700, "Save icon", window_title_re="CustomCanvasApp")
    assert shifted["ok"] is False
    assert "focus shifted" in shifted["error"].lower()
    assert clicks == []

    win_state["focused"] = True
    outside = vmgr.screen_click_point(50, 50, "Outside point", window_title_re="CustomCanvasApp")
    assert outside["ok"] is False
    assert "outside" in outside["error"].lower()
    assert clicks == []

    clicked = vmgr.screen_click_point(1200, 700, "Save icon", window_title_re="CustomCanvasApp", button="left", double=True)
    assert clicked["ok"] is True
    assert clicks == [(1200, 700, "left", True)]

    # 5) close() deletes tracked temp captures
    vmgr.close()
    assert cleanup_vision_tmp(max_files=0, tmp_dir=get_vision_tmp_dir()) == 0
    assert list(get_vision_tmp_dir().glob("*.jpg")) == []

    # 6) SQLite bloat guard strips accidental base64 blobs from task_steps.actual_result
    huge_b64 = base64.b64encode(b"x" * 2048).decode("ascii")
    assert "omitted" in strip_base64_blobs(f"data:image/jpeg;base64,{huge_b64}")
    assert "omitted" in strip_base64_blobs(json.dumps({"ok": True, "image_base64": huge_b64}))

    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    task = store.create_task("Vision bloat guard test")
    store.replace_plan(
        task["task_id"],
        [{"description": "Capture", "phase": "act", "tool_name": "screen_capture", "expected_postcondition": "ok"}],
    )
    saved_step = store.record_step_checkpoint(
        task["task_id"],
        0,
        status="verified",
        actual_result={"ok": True, "image_base64": huge_b64, "note": "compact"},
    )
    assert huge_b64 not in saved_step["actual_result"]
    assert "base64_omitted" in saved_step["actual_result"]
    assert len(saved_step["actual_result"]) < 300


# ---------------------------------------------------------------------------
# (c) PermissionBroker tiers/prompts & mandatory LLM verification for screen_click_point
# ---------------------------------------------------------------------------
def test_permission_broker_vision_tiers_prompts_and_verify_rules() -> None:
    assert pb.classify_tool("screen_capture") == pb.AUTO_ALLOW
    assert pb.classify_tool("screen_analyze") == pb.AUTO_ALLOW
    assert pb.classify_tool("screen_click_point") == pb.CONFIRM
    assert "screen_click_point" in ALL_MUTATION_TOOLS

    prompt = pb.format_confirmation_prompt(
        "screen_click_point",
        {"x": 640, "y": 480, "description": "Save button"},
    )
    assert prompt == 'Click screen point (640, 480) \u2014 "Save button"'

    prompt_win = pb.format_confirmation_prompt(
        "screen_click_point",
        {"x": 640, "y": 480, "description": "Save button", "window_title_re": "Editor"},
    )
    assert 'Click screen point (640, 480) \u2014 "Save button"' in prompt_win
    assert "Editor" in prompt_win

    # screen_capture & screen_analyze may auto-verify on clean non-empty ok=True output
    cap_ok = InteractionResult(
        interaction=None,
        interaction_id="i1",
        model="gemini-3.6-flash",
        thinking_level="low",
        text="",
        tool_events=[
            ToolCallEvent(
                call_id="c1",
                name="screen_capture",
                arguments={},
                result={"ok": True, "path": "x.jpg", "width": 1280, "height": 720},
            )
        ],
    )
    assert _should_skip_verify_llm({"phase": "act"}, cap_ok) is True

    cap_empty = InteractionResult(
        interaction=None,
        interaction_id="i2",
        model="gemini-3.6-flash",
        thinking_level="low",
        text="",
        tool_events=[
            ToolCallEvent(
                call_id="c2",
                name="screen_capture",
                arguments={},
                result={"ok": True, "path": "", "width": 0, "height": 0},
            )
        ],
    )
    assert _should_skip_verify_llm({"phase": "act"}, cap_empty) is False

    ana_ok = InteractionResult(
        interaction=None,
        interaction_id="i3",
        model="gemini-3.6-flash",
        thinking_level="low",
        text="",
        tool_events=[
            ToolCallEvent(
                call_id="c3",
                name="screen_analyze",
                arguments={"question": "What is visible?"},
                result={"ok": True, "found": True, "description": "A toolbar with Save and Export buttons."},
            )
        ],
    )
    assert _should_skip_verify_llm({"phase": "act"}, ana_ok) is True

    # screen_click_point MUST NEVER skip LLM verification (even with phase="verification")
    click_ok = InteractionResult(
        interaction=None,
        interaction_id="i4",
        model="gemini-3.6-flash",
        thinking_level="low",
        text="",
        tool_events=[
            ToolCallEvent(
                call_id="c4",
                name="screen_click_point",
                arguments={"x": 100, "y": 200, "description": "Save"},
                result={"ok": True, "x": 100, "y": 200, "description": "Save"},
            )
        ],
    )
    assert _should_skip_verify_llm({"phase": "act"}, click_ok) is False
    assert _should_skip_verify_llm({"phase": "verification"}, click_ok) is False


# ---------------------------------------------------------------------------
# (d) Voice-triggered approvals: CONFIRM approve, deny any, block HIGH_RISK
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("phrase", ["approve", "yes approve", "confirm", "go ahead"])
def test_voice_approve_resolves_confirm_task_approvals(isolated_data_dir: Path, phrase: str) -> None:
    executed: List[str] = []

    def _factory(**kwargs: Any) -> TaskRunner:
        state = {"called": False}

        def handler(req: Dict[str, Any], idx: int) -> Any:
            sys_inst = str(req.get("system_instruction") or "")
            if req.get("response_format") and "planner" in sys_inst.lower():
                return _make_interaction(
                    f"vp_{idx}",
                    output_text=PlanOutput(
                        steps=[
                            PlanStep(
                                description="Click Save point",
                                phase="act",
                                tool_name="screen_click_point",
                                tool_args={"x": 500, "y": 400, "description": "Save"},
                                expected_postcondition="clicked",
                            )
                        ]
                    ).model_dump_json(),
                )
            if req.get("response_format") and "verifier" in sys_inst.lower():
                assert req["generation_config"]["thinking_level"] == "medium"
                return _make_interaction(
                    f"vv_{idx}",
                    output_text=VerificationOutput(verified=True, reason="clicked ok", goal_satisfied=True).model_dump_json(),
                )
            if not state["called"]:
                state["called"] = True
                return _make_interaction(
                    f"va_{idx}",
                    function_calls=[("vc_1", "screen_click_point", {"x": 500, "y": 400, "description": "Save"})],
                )
            return _make_interaction(f"vd_{idx}", output_text="Done.")

        fake_client, _ = _make_fake_client(handler)
        return TaskRunner(
            interactions_client=InteractionsClient(client=fake_client, permission_broker=kwargs["permission_broker"]),
            store=kwargs["store"],
            tool_map={"screen_click_point": lambda **kw: (executed.append("clicked") or {"ok": True, **kw})},
            permission_broker=kwargs["permission_broker"],
            enable_local_fallback=False,
            on_event=kwargs["on_event"],
        )

    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    mgr = TaskManager(store=store, runner_factory=_factory, approval_timeout_s=5.0)
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.task_manager = mgr
    try:
        tid = mgr.start_task("Click Save", autonomy_mode="strict")["task_id"]
        assert _wait_until(lambda: mgr.broker.get_pending_approval(tid) is not None)
        pending = mgr.broker.get_pending_approval(tid)
        assert pending is not None
        assert pending["voice_hint"] == "Voice: say 'approve' or 'deny'"
        assert pending["voice_approvable"] is True

        # Ambiguous phrase must keep pending
        assert j.handle_voice_approval_transcript("approve no cancel") is None
        assert mgr.broker.get_pending_approval(tid) is not None

        res = j.handle_voice_approval_transcript(phrase)
        assert res is not None
        assert res["action"] == "approved"
        assert res["source"] == "task_manager"
        assert mgr.wait_for_task(tid, timeout=5.0)
        assert executed == ["clicked"]
    finally:
        mgr.shutdown()


@pytest.mark.parametrize("tool_name,tool_args", [
    ("run_shell_command", {"command": "Write-Output 'hi'"}),
    ("uia_send_keys", {"title_re": "Notepad", "keys": "^a"}),
])
@pytest.mark.parametrize("deny_phrase", ["deny", "reject", "cancel", "stop"])
def test_voice_blocks_high_risk_approve_and_allows_deny(
    isolated_data_dir: Path,
    tool_name: str,
    tool_args: Dict[str, Any],
    deny_phrase: str,
) -> None:
    executed: List[str] = []

    def _factory(**kwargs: Any) -> TaskRunner:
        state = {"called": False}

        def handler(req: Dict[str, Any], idx: int) -> Any:
            sys_inst = str(req.get("system_instruction") or "")
            if req.get("response_format") and "planner" in sys_inst.lower():
                return _make_interaction(
                    f"hp_{idx}",
                    output_text=PlanOutput(
                        steps=[
                            PlanStep(
                                description=f"Run {tool_name}",
                                phase="act",
                                tool_name=tool_name,
                                tool_args=tool_args,
                                expected_postcondition="handled",
                            )
                        ]
                    ).model_dump_json(),
                )
            if req.get("response_format") and "verifier" in sys_inst.lower():
                return _make_interaction(
                    f"hv_{idx}",
                    output_text=VerificationOutput(verified=True, reason="denied cleanly", goal_satisfied=True).model_dump_json(),
                )
            if not state["called"]:
                state["called"] = True
                return _make_interaction(
                    f"ha_{idx}",
                    function_calls=[("hc_1", tool_name, tool_args)],
                )
            return _make_interaction(f"hd_{idx}", output_text="Done.")

        fake_client, _ = _make_fake_client(handler)
        return TaskRunner(
            interactions_client=InteractionsClient(client=fake_client, permission_broker=kwargs["permission_broker"]),
            store=kwargs["store"],
            tool_map={tool_name: lambda **_kw: (executed.append(tool_name) or {"ok": True})},
            permission_broker=kwargs["permission_broker"],
            enable_local_fallback=False,
            on_event=kwargs["on_event"],
        )

    store = CheckpointStore(isolated_data_dir / "jarvis_memory.db")
    mgr = TaskManager(store=store, runner_factory=_factory, approval_timeout_s=5.0)
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.task_manager = mgr
    try:
        tid = mgr.start_task(f"Attempt {tool_name}")["task_id"]
        assert _wait_until(lambda: mgr.broker.get_pending_approval(tid) is not None)
        pending = mgr.broker.get_pending_approval(tid)
        assert pending is not None
        assert pending["tier"] == pb.HIGH_RISK
        assert pending["voice_hint"] == "Manual HUD approval required"
        assert pending["voice_approvable"] is False
        aid = pending["approval_id"]

        # Direct HudPermissionBroker voice bypass must be rejected even with confirm_high_risk=True
        with pytest.raises(HighRiskConfirmationError):
            mgr.broker.resolve_task_approval(
                tid,
                aid,
                "approve",
                confirm_high_risk=True,
                source="voice",
            )

        # Spoken confirmations MUST keep HIGH_RISK pending & emit approval_voice_blocked warning
        for confirm_phrase in ("approve", "yes approve", "confirm", "confirm approve", "go ahead"):
            blocked = j.handle_voice_approval_transcript(confirm_phrase)
            assert blocked is not None
            assert blocked["action"] == "blocked_high_risk"
            assert "manual hud" in blocked["message"].lower()
            assert mgr.broker.get_pending_approval(tid) is not None
            assert executed == []

        events = mgr.get_events_since(tid)
        assert any(e["type"] == "approval_voice_blocked" for e in events)

        # Spoken rejection denies immediately
        denied = j.handle_voice_approval_transcript(deny_phrase)
        assert denied is not None
        assert denied["action"] == "denied"
        assert mgr.wait_for_task(tid, timeout=5.0)
        assert executed == []
        assert mgr.broker.get_pending_approval(tid) is None
    finally:
        mgr.shutdown()


# ---------------------------------------------------------------------------
# (e) API, CLI, /task auto-enable, UIA->vision fallback, and HUD badge wiring
# ---------------------------------------------------------------------------
def test_api_cli_auto_enable_vision_and_hud_badges(isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) parse_task_command auto-enables vision on screen/visual goals and --vision/--no-vision flags
    p_auto = parse_task_command("/task look at the screen and tell me what error popup is visible")
    assert p_auto is not None and p_auto["enable_vision"] is True

    p_flag = parse_task_command("/task --vision inspect calculator canvas")
    assert p_flag is not None and p_flag["enable_vision"] is True

    p_off = parse_task_command("/task --no-vision look at the screen")
    assert p_off is not None and p_off["enable_vision"] is False

    # 2) POST /api/tasks forwards enable_vision=True
    seen_opts: List[Dict[str, Any]] = []

    def _rec_factory(**kwargs: Any) -> TaskRunner:
        seen_opts.append({"enable_vision": kwargs.get("enable_vision")})

        def handler(req: Dict[str, Any], idx: int) -> Any:
            if req.get("response_format") and "planner" in str(req.get("system_instruction") or "").lower():
                return _make_interaction(
                    f"ap_{idx}",
                    output_text=PlanOutput(
                        steps=[PlanStep(description="Done", phase="act", expected_postcondition="ok")]
                    ).model_dump_json(),
                )
            if req.get("response_format"):
                return _make_interaction(
                    f"av_{idx}",
                    output_text=VerificationOutput(verified=True, reason="ok", goal_satisfied=True).model_dump_json(),
                )
            return _make_interaction(f"aa_{idx}", output_text="done")

        fake_client, _ = _make_fake_client(handler)
        return TaskRunner(
            interactions_client=InteractionsClient(client=fake_client, permission_broker=kwargs["permission_broker"]),
            store=kwargs["store"],
            tool_map={},
            permission_broker=kwargs["permission_broker"],
            enable_local_fallback=False,
            on_event=kwargs["on_event"],
        )

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent_config.json")
    j.task_manager = TaskManager(store=CheckpointStore(isolated_data_dir / "jarvis_memory.db"), runner_factory=_rec_factory)
    app = create_app(j)
    auth = TestClient(app, headers={"X-Jarvis-Session-Token": j.hud_session_token})
    try:
        r = auth.post("/api/tasks", json={"goal": "Check custom UI", "enable_vision": True})
        assert r.status_code == 200
        tid = r.json()["task_id"]
        assert j.task_manager.wait_for_task(tid, timeout=5.0)
        assert seen_opts == [{"enable_vision": True}]
    finally:
        j.task_manager.shutdown()

    # 3) CLI --enable-vision flag passes enable_vision=True to TaskRunner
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
    rc = _cli_main(["--goal", "Look at canvas", "--enable-vision", "--non-interactive"])
    assert rc == 0
    assert cli_seen.get("enable_vision") is True

    # 4) UIA empty control tree auto-enables fallback vision tools in TaskRunner
    emitted: List[Dict[str, Any]] = []
    state = {"inspected": False}

    def _fb_handler(req: Dict[str, Any], idx: int) -> Any:
        sys_inst = str(req.get("system_instruction") or "")
        if req.get("response_format") and "planner" in sys_inst.lower():
            return _make_interaction(
                f"fp_{idx}",
                output_text=PlanOutput(
                    steps=[
                        PlanStep(
                            description="Inspect canvas window via UIA",
                            phase="act",
                            tool_name="uia_inspect_window",
                            tool_args={"title_re": "Canvas"},
                            expected_postcondition="controls found",
                        )
                    ]
                ).model_dump_json(),
            )
        if req.get("response_format") and "verifier" in sys_inst.lower():
            return _make_interaction(
                f"fv_{idx}",
                output_text=VerificationOutput(verified=True, reason="fallback enabled", goal_satisfied=True).model_dump_json(),
            )
        if not state["inspected"]:
            state["inspected"] = True
            return _make_interaction(
                f"fa_{idx}",
                function_calls=[("fc_1", "uia_inspect_window", {"title_re": "Canvas"})],
            )
        return _make_interaction(f"fd_{idx}", output_text="UIA empty, vision enabled")

    fake_fb_client, _ = _make_fake_client(_fb_handler)
    fb_runner = TaskRunner(
        interactions_client=InteractionsClient(client=fake_fb_client),
        store=CheckpointStore(isolated_data_dir / "fb_memory.db"),
        tool_map={
            "uia_inspect_window": lambda title_re: {
                "ok": True,
                "node_count": 1,
                "tree": {"name": title_re, "control_type": "Window", "automation_id": ""},
            }
        },
        auto_enable_vision=True,
        enable_vision=False,
        enable_local_fallback=False,
        on_event=emitted.append,
    )
    out = fb_runner.start_task("Inspect Canvas app")
    assert out["status"] == "completed"
    assert fb_runner.enable_vision is True
    assert {"screen_capture", "screen_analyze", "screen_click_point"} <= set(fb_runner.tool_map.keys())
    assert any(e["type"] == "vision_auto_enabled" for e in emitted)

    # 5) HUD markup/JS/CSS badges & Vision checkbox (zero inline onclick)
    hud_html = (_ROOT / "apps" / "windows" / "ui" / "hud.html").read_text(encoding="utf-8")
    app_js = (_ROOT / "apps" / "windows" / "ui" / "app.js").read_text(encoding="utf-8")
    app_css = (_ROOT / "apps" / "windows" / "ui" / "app.css").read_text(encoding="utf-8")

    assert "onclick=" not in hud_html.lower()
    assert 'id="taskEnableVision"' in hud_html
    assert 'id="taskApprovalVoiceBadge"' in hud_html
    assert "Voice: say 'approve' or 'deny'" in app_js
    assert "Manual HUD approval required" in app_js
    assert "approval_voice_blocked" in app_js
    assert "enable_vision" in app_js
    assert ".approval-voice-badge" in app_css
