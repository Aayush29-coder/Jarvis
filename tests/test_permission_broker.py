"""Comprehensive tests for the fail-closed Permission Broker, HUD WebSocket flow, and audit logging."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
import time
import types

from fastapi.testclient import TestClient
import pytest

from jarvis.core import local_llm
from jarvis.core.server import create_app
from jarvis.memory import procedures
from jarvis.security import permission_broker as pb
import jarvis.core.settings_store as ss
from main import JarvisCore


def _read_audit_entries(data_dir: Path) -> list[dict]:
    audit_path = data_dir / "audit_log.jsonl"
    if not audit_path.exists():
        return []
    return [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_tool_classifications_and_fail_closed_unknown_default(isolated_data_dir: Path) -> None:
    # Auto-allow: read-only lookups & basic launchers/media controls
    for tool_name in (
        "recall_notes",
        "get_current_datetime",
        "browser_inspect_page",
        "list_open_taskbar_apps",
        "read_clipboard",
        "read_recent_emails",
        "search_internet",
        "open_app_or_url",
        "launch_jarvis_browser",
        "set_system_volume",
        "set_screen_brightness",
        "go_to_sleep",
    ):
        assert pb.classify_tool(tool_name) == pb.AUTO_ALLOW

    # Auto-allow: local gesture cursor toggles only; arbitrary input tools are gated below
    for tool_name in (
        "control_camera_gestures",
        "toggle_hand_gestures",
        "set_gesture_mode",
    ):
        assert pb.classify_tool(tool_name) == pb.AUTO_ALLOW

    # Gated: legacy arbitrary mouse/keyboard/UI/shortcut/dictation tools
    for tool_name in (
        "full_mouse_control",
        "smart_click_ui",
        "click_ui_sequence",
        "execute_visual_task",
        "quick_desktop_action",
        "execute_app_shortcut",
        "dictate_text",
    ):
        assert pb.classify_tool(tool_name) == pb.CONFIRM
    assert pb.classify_tool("full_keyboard_control") == pb.HIGH_RISK

    # Confirm: file/folder modifications, email, calls/SMS, browser DOM writes, macros, MCP/CAD writes
    for tool_name in (
        "organize_folder",
        "find_and_open_file",
        "export_onshape_stl",
        "browser_dom_action",
        "send_email",
        "handle_incoming_call",
        "set_reminder",
        "manage_daily_plan",
        "list_or_delete_reminders",
        "remember_note",
        "teach_macro",
        "call_mcp_tool",
        "write_clipboard",
    ):
        assert pb.classify_tool(tool_name) == pb.CONFIRM

    # Escalation to HIGH_RISK on destructive actions & scripts & unknown tools
    assert pb.classify_tool("execute_system_script", {"language": "powershell", "code": "Get-Process"}) == pb.HIGH_RISK
    assert pb.classify_tool("forget_memory", {"query": "secret"}) == pb.HIGH_RISK
    assert pb.classify_tool("delete_macro", {"trigger_phrase": "snap"}) == pb.HIGH_RISK
    assert pb.classify_tool("delete_procedure", {"procedure_id_or_query": "p1"}) == pb.HIGH_RISK
    assert pb.classify_tool("manage_daily_plan", {"action": "delete", "time_slot": "09:00"}) == pb.HIGH_RISK
    assert pb.classify_tool("list_or_delete_reminders", {"action": "delete", "keyword_or_id": "rem_1"}) == pb.HIGH_RISK
    assert pb.classify_tool("totally_unknown_tool", {"x": 1}) == pb.HIGH_RISK
    assert pb.classify_tool("") == pb.HIGH_RISK

    # Every tool registered on JarvisCore (even optional Onshape/Gestures) MUST have an explicit entry
    ss.save_settings({"enable_onshape": True, "gestures_enabled": True})
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.load_modules()
    missing = set(j.tool_registry.keys()) - set(pb.TOOL_RISK_TIERS.keys())
    assert missing == set(), f"Unclassified tools registered on JarvisCore: {sorted(missing)}"


def test_confirmation_prompts_include_exact_targets() -> None:
    p_folder = pb.format_confirmation_prompt("organize_folder", {"folder_name": r"C:\Users\Demo\ProjectFolder"})
    assert p_folder == r'Is "C:\Users\Demo\ProjectFolder" the file or folder you want to customize?'

    p_find = pb.format_confirmation_prompt("find_and_open_file", {"query": "quarterly_report_q4.pdf"})
    assert p_find == 'Is "quarterly_report_q4.pdf" the file or folder you want to customize?'

    p_stl = pb.format_confirmation_prompt("export_onshape_stl", {"filename": "gearbox_housing.stl"})
    assert p_stl == 'Is "gearbox_housing.stl" the file or folder you want to customize?'

    p_email = pb.format_confirmation_prompt(
        "send_email",
        {"to_email": "alice@example.com", "subject": "Flight Confirmation", "body": "Hi"},
    )
    assert "alice@example.com" in p_email
    assert "Flight Confirmation" in p_email

    p_browser = pb.format_confirmation_prompt(
        "browser_dom_action",
        {"action": "click", "target": "Submit Order"},
    )
    assert "click" in p_browser
    assert "Submit Order" in p_browser

    p_script = pb.format_confirmation_prompt(
        "execute_system_script",
        {"language": "powershell", "code": "Remove-Item ./temp.txt"},
    )
    assert "powershell" in p_script.lower()
    assert "Remove-Item ./temp.txt" in p_script


def test_broker_auto_allow_vs_no_hud_fail_closed_and_audit(isolated_data_dir: Path) -> None:
    broker = pb.PermissionBroker(default_timeout=1.0)
    assert broker.is_hud_connected() is False

    # AUTO_ALLOW bypasses approval even without HUD connected
    for tname, args in (("recall_notes", {"query": "hello"}), ("open_app_or_url", {"target": "https://example.com"})):
        dec = asyncio.run(broker.request_approval(tname, args))
        assert dec.approved is True
        assert dec.tier == pb.AUTO_ALLOW
        assert dec.reason == "auto_allow"

    # Gated tools MUST fail closed immediately when no HUD is connected and write audit records
    for tname, args, exp_tier in (
        ("organize_folder", {"folder_name": "Desktop"}, pb.CONFIRM),
        ("send_email", {"to_email": "bob@example.com", "subject": "Test"}, pb.CONFIRM),
        ("browser_dom_action", {"action": "navigate", "target": "https://example.com"}, pb.CONFIRM),
        ("execute_system_script", {"language": "python", "code": "print(1)"}, pb.HIGH_RISK),
        ("unregistered_danger_tool", {"path": "C:/temp"}, pb.HIGH_RISK),
    ):
        dec = asyncio.run(broker.request_approval(tname, args))
        assert dec.approved is False
        assert dec.tier == exp_tier
        assert dec.reason == "no_hud_connected"

    entries = _read_audit_entries(isolated_data_dir)
    assert len(entries) == 5
    assert [e["tool_name"] for e in entries] == [
        "organize_folder",
        "send_email",
        "browser_dom_action",
        "execute_system_script",
        "unregistered_danger_tool",
    ]
    assert all(e["approved"] is False and e["reason"] == "no_hud_connected" for e in entries)


def test_broker_approve_deny_timeout_and_disconnect(isolated_data_dir: Path) -> None:
    sent_payloads: list[dict] = []
    hud_alive = {"connected": True}

    async def _run_cases():
        broker = pb.PermissionBroker(
            default_timeout=0.35,
            hud_connected_fn=lambda: hud_alive["connected"],
            broadcast_fn=lambda p: sent_payloads.append(p),
        )

        # 1) Explicit Approve
        async def _approve_soon():
            while not sent_payloads:
                await asyncio.sleep(0.01)
            req = sent_payloads[-1]
            assert req["type"] == "approval_request"
            assert req["tier"] == pb.CONFIRM
            assert "Downloads" in req["question"]
            assert broker.resolve_approval(req["request_id"], approved=True) is True

        task1 = asyncio.create_task(_approve_soon())
        dec1 = await broker.request_approval("organize_folder", {"folder_name": "Downloads"})
        await task1
        assert dec1.approved is True
        assert dec1.reason == "user_approved"

        # 2) Explicit Deny
        sent_before = len(sent_payloads)

        async def _deny_soon():
            while len(sent_payloads) == sent_before:
                await asyncio.sleep(0.01)
            req = sent_payloads[-1]
            assert req["tier"] == pb.HIGH_RISK
            broker.resolve_approval(req["request_id"], approved=False)

        task2 = asyncio.create_task(_deny_soon())
        dec2 = await broker.request_approval(
            "execute_system_script",
            {"language": "python", "code": "print('secret_token=AIzaSyDummyGoogleKey1234567890abcdefg')"},
        )
        await task2
        assert dec2.approved is False
        assert dec2.reason == "user_denied"

        # 3) Timeout auto-denies cleanly
        dec3 = await broker.request_approval("send_email", {"to_email": "x@y.com", "subject": "Late"}, timeout=0.08)
        assert dec3.approved is False
        assert dec3.reason == "timeout"

        # 4) HUD disconnect cancels pending requests as denied immediately
        sent_before_dc = len(sent_payloads)

        async def _disconnect_soon():
            while len(sent_payloads) == sent_before_dc:
                await asyncio.sleep(0.01)
            hud_alive["connected"] = False
            assert broker.cancel_pending_on_disconnect() == 1

        task4 = asyncio.create_task(_disconnect_soon())
        dec4 = await broker.request_approval("browser_dom_action", {"action": "click", "target": "Delete"}, timeout=5.0)
        await task4
        assert dec4.approved is False
        assert dec4.reason == "hud_disconnected"

    asyncio.run(_run_cases())

    entries = _read_audit_entries(isolated_data_dir)
    assert [(e["tool_name"], e["approved"], e["reason"]) for e in entries] == [
        ("organize_folder", True, "user_approved"),
        ("execute_system_script", False, "user_denied"),
        ("send_email", False, "timeout"),
        ("browser_dom_action", False, "hud_disconnected"),
    ]
    # Audit log must never persist raw Google/Gemini key patterns
    raw_audit = (isolated_data_dir / "audit_log.jsonl").read_text(encoding="utf-8")
    assert "AIzaSyDummyGoogleKey" not in raw_audit


def test_central_enforcement_across_live_local_and_procedures(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Gemini Live dispatcher (`JarvisCore.execute_tool_call`) blocks denied & executes approved
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    called = []
    j.tool_registry["send_email"] = lambda **kw: called.append(("email", kw)) or {"status": "sent"}
    j.tool_registry["recall_notes"] = lambda query="": called.append(("recall", query)) or {"query": query}

    # No HUD connected -> send_email denied without executing
    res_denied, st_denied = asyncio.run(
        j.execute_tool_call("send_email", {"to_email": "a@b.com", "subject": "Hi", "body": "Yo"})
    )
    assert st_denied == "denied"
    assert res_denied["status"] == "denied"
    assert "send_email" in res_denied["message"]
    assert called == []

    # Read-only lookup executes immediately
    res_ok, st_ok = asyncio.run(j.execute_tool_call("recall_notes", {"query": "notes"}))
    assert st_ok == "ok"
    assert called == [("recall", "notes")]

    # With HUD approval mocked -> send_email runs
    sent = []

    def _approve_broadcast(payload):
        sent.append(payload)
        j.permission_broker.resolve_approval(payload["request_id"], approved=True)

    j.permission_broker = pb.PermissionBroker(
        core=j,
        hud_connected_fn=lambda: True,
        broadcast_fn=_approve_broadcast,
    )
    res_app, st_app = asyncio.run(
        j.execute_tool_call("send_email", {"to_email": "a@b.com", "subject": "Go", "body": "Body"})
    )
    assert st_app == "ok"
    assert res_app == {"status": "sent"}
    assert len(called) == 2

    # 2) Ollama local agent (`run_local_agent`) blocks unapproved gated tools cleanly without calling fn
    monkeypatch.setattr(local_llm, "is_ollama_available", lambda **kwargs: True)
    agent_script_calls = []

    def fake_script(language: str, code: str) -> dict:
        """Executes script."""
        agent_script_calls.append((language, code))
        return {"returncode": 0}

    recorded_msgs = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def chat(self, **kwargs):
            recorded_msgs.append(kwargs["messages"])
            if len(recorded_msgs) == 1:
                fn = types.SimpleNamespace(name="execute_system_script", arguments={"language": "python", "code": "print(1)"})
                return types.SimpleNamespace(message=types.SimpleNamespace(role="assistant", content="", tool_calls=[types.SimpleNamespace(function=fn)]))
            return types.SimpleNamespace(message=types.SimpleNamespace(role="assistant", content="Denied by user policy.", tool_calls=[]))

    monkeypatch.setattr(local_llm.ollama, "Client", FakeClient)
    pb.set_permission_broker(pb.PermissionBroker(default_timeout=0.1))  # no HUD -> fail closed

    out = local_llm.run_local_agent(
        "run python",
        system_prompt="sys",
        tool_map={"execute_system_script": fake_script},
        max_steps=3,
    )
    assert out["reply"] == "Denied by user policy."
    assert out["tools_used"][0]["status"] == "denied"
    assert agent_script_calls == []
    assert any('"status": "denied"' in str(m.get("content", "")) for m in recorded_msgs[-1] if isinstance(m, dict))

    # 3) Procedures replay (`try_execute_procedure`) enforces broker before invoking fn
    monkeypatch.setattr(procedures, "_get_proc_collection", lambda: None)
    pid = procedures.record_successful_trace(
        "search local notes for momentum",
        [{"tool": "recall_notes", "args": {"query": "momentum"}, "status": "ok"}],
    )
    assert pid is not None

    # Force a gated response by using a custom broker that denies recall_notes
    deny_broker = pb.PermissionBroker(
        default_timeout=0.1,
        hud_connected_fn=lambda: False,
    )
    monkeypatch.setattr(pb, "classify_tool", lambda name, args=None: pb.CONFIRM)
    replayed = []
    proc_res = procedures.try_execute_procedure(
        "search local notes for torque",
        {"recall_notes": lambda query: replayed.append(query) or {"query": query}},
        permission_broker=deny_broker,
    )
    assert proc_res is not None
    assert proc_res["source"] == "permission_denied"
    assert proc_res["tools_used"][0]["status"] == "denied"
    assert replayed == []


def test_websocket_approval_roundtrip_and_ui_elements(isolated_data_dir: Path) -> None:
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.load_modules()
    app = create_app(j)
    client = TestClient(app)

    outcome: list[pb.ApprovalDecision] = []

    with client.websocket_connect("/ws/telemetry") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": j.hud_session_token}))
        first = json.loads(ws.receive_text())
        assert first["type"] == "logs_init"
        assert j.permission_broker.is_hud_connected() is True

        # Trigger synchronous gated approval from a worker thread while reading/responding on WS
        def _worker():
            dec = j.permission_broker.request_approval_sync(
                "organize_folder",
                {"folder_name": "ProjectDocs"},
                timeout=3.0,
            )
            outcome.append(dec)

        th = threading.Thread(target=_worker, daemon=True)
        th.start()

        req_msg = None
        for _ in range(12):
            frame = json.loads(ws.receive_text())
            if frame.get("type") == "approval_request":
                req_msg = frame
                break
        assert req_msg is not None
        assert req_msg["tier"] == pb.CONFIRM
        assert req_msg["tool_name"] == "organize_folder"
        assert req_msg["target"] == "ProjectDocs"
        assert req_msg["question"] == 'Is "ProjectDocs" the file or folder you want to customize?'
        assert "ProjectDocs" in req_msg["raw_args"]

        ws.send_text(json.dumps({"type": "approval_response", "request_id": req_msg["request_id"], "approved": True}))
        resolved_msg = None
        for _ in range(12):
            frame = json.loads(ws.receive_text())
            if frame.get("type") == "approval_resolved":
                resolved_msg = frame
                break
        th.join(timeout=3.0)

    assert resolved_msg is not None
    assert resolved_msg["request_id"] == req_msg["request_id"]
    assert resolved_msg["approved"] is True
    assert resolved_msg["source"] == "hud"
    assert len(outcome) == 1
    assert outcome[0].approved is True
    assert outcome[0].reason == "user_approved"

    # HUD static assets must render modal + approval WS hooks cleanly without violating CSP
    root = Path(__file__).resolve().parent.parent
    hud_html = (root / "apps" / "windows" / "ui" / "hud.html").read_text(encoding="utf-8")
    app_js = (root / "apps" / "windows" / "ui" / "app.js").read_text(encoding="utf-8")
    assert "approvalBackdrop" in hud_html
    assert "approvalApproveBtn" in hud_html
    assert "approvalDenyBtn" in hud_html
    assert "approval_request" in app_js
    assert "approval_response" in app_js
    assert "approval_resolved" in app_js
    assert "document.hasFocus" in app_js

    # HUD module must not steal foreground focus or force on_top=True
    hud_py = (root / "apps" / "windows" / "shell" / "hud.py").read_text(encoding="utf-8")
    assert "SetForegroundWindow" not in hud_py


def test_spoken_prompt_formatting() -> None:
    s_folder = pb.format_spoken_prompt("organize_folder", {"folder_name": r"D:\Work\Invoices"}, pb.CONFIRM)
    assert s_folder == r'Is "D:\Work\Invoices" the folder you want to make these changes to? Say approve or deny.'

    s_file = pb.format_spoken_prompt("export_onshape_stl", {"filename": "bracket.stl"}, pb.CONFIRM)
    assert s_file == 'Is "bracket.stl" the file you want to make these changes to? Say approve or deny.'

    s_find_file = pb.format_spoken_prompt("find_and_open_file", {"query": "tax_return_2025.pdf"}, pb.CONFIRM)
    assert s_find_file == 'Is "tax_return_2025.pdf" the file you want to make these changes to? Say approve or deny.'

    s_email = pb.format_spoken_prompt("send_email", {"to_email": "bob@example.com", "subject": "Status"}, pb.CONFIRM)
    assert "bob@example.com" in s_email and "Status" in s_email and s_email.endswith("Say approve or deny.")

    s_high = pb.format_spoken_prompt("execute_system_script", {"language": "powershell", "code": "dir"}, pb.HIGH_RISK)
    assert "powershell" in s_high.lower()
    assert s_high.endswith("Manual HUD approval is required, or say deny to cancel.")

    s_del = pb.format_spoken_prompt("forget_memory", {"query": "passwords"}, pb.HIGH_RISK)
    assert "passwords" in s_del
    assert s_del.endswith("Manual HUD approval is required, or say deny to cancel.")


def test_voice_confirm_deny_ambiguity_and_offline_llm_blocking(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Voice-only mode (HUD disconnected) relaxes fail-closed ONLY when voice pipeline is active
    broadcasts: list[dict] = []
    spoken: list[str] = []
    voice_live = {"active": False}

    # Neither HUD nor voice active -> MUST still fail closed
    broker_closed = pb.PermissionBroker(
        default_timeout=1.0,
        hud_connected_fn=lambda: False,
        voice_active_fn=lambda: voice_live["active"],
    )
    dec_closed = asyncio.run(broker_closed.request_approval("organize_folder", {"folder_name": "Downloads"}))
    assert dec_closed.approved is False
    assert dec_closed.reason == "no_hud_connected"

    # Voice active (no HUD needed) -> speaks prompt & accepts voice "yes" / "approve"
    voice_live["active"] = True
    broker = pb.PermissionBroker(
        default_timeout=2.0,
        hud_connected_fn=lambda: False,
        voice_active_fn=lambda: voice_live["active"],
        broadcast_fn=lambda p: broadcasts.append(p),
        tts_speak_fn=lambda txt: spoken.append(txt),
        tts_cooldown_sec=0.0,
    )
    # Normal conversation unaffected when no approval is pending
    assert broker.handle_voice_transcript("yes") is False

    async def _run_voice_confirm_and_deny():
        # Approve via "yes"
        t_req1 = asyncio.create_task(broker.request_approval("organize_folder", {"folder_name": "Downloads"}))
        while not broker.has_pending_approval():
            await asyncio.sleep(0.01)
        broker.wait_for_tts(timeout=1.0)

        # Ambiguous phrase with BOTH approve & deny must be ignored and keep prompt pending
        assert broker.handle_voice_transcript("yes no wait") is False
        assert broker.has_pending_approval() is True

        # Clear approval phrase resolves cleanly
        assert broker.handle_voice_transcript("Yes, go ahead!") is True
        dec1 = await t_req1
        broker.wait_for_tts(timeout=1.0)
        assert dec1.approved is True
        assert dec1.source == "voice"

        # Deny via "cancel" on CONFIRM
        t_req2 = asyncio.create_task(broker.request_approval("send_email", {"to_email": "x@y.com", "subject": "Hi"}))
        while not broker.has_pending_approval():
            await asyncio.sleep(0.01)
        broker.wait_for_tts(timeout=1.0)
        assert broker.handle_voice_transcript("cancel") is True
        dec2 = await t_req2
        broker.wait_for_tts(timeout=1.0)
        assert dec2.approved is False
        assert dec2.source == "voice"
        assert dec2.reason == "user_denied"

    asyncio.run(_run_voice_confirm_and_deny())

    assert any("Downloads" in s and "Say approve or deny." in s for s in spoken)
    assert "Approved, working on it." in spoken
    assert "Cancelled." in spoken
    resolved_msgs = [b for b in broadcasts if b.get("type") == "approval_resolved"]
    assert len(resolved_msgs) == 2
    assert [(m["approved"], m["source"]) for m in resolved_msgs] == [(True, "voice"), (False, "voice")]

    # 2) Offline STT handler consumes approval transcript BEFORE Tier-0 procedures or Ollama LLM
    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.load_modules()
    j.offline_mode = True
    j.setup_required = False
    j.permission_broker = pb.PermissionBroker(
        core=j,
        hud_connected_fn=lambda: False,
        voice_active_fn=lambda: True,
        tts_speak_fn=lambda txt: spoken.append(txt),
        tts_cooldown_sec=0.0,
    )

    llm_calls = []
    proc_calls = []
    monkeypatch.setattr(procedures, "try_execute_procedure", lambda *a, **kw: proc_calls.append(a) or None)
    monkeypatch.setattr(local_llm, "run_local_agent", lambda *a, **kw: llm_calls.append(a) or {"reply": "should not run"})

    class _FakeSTT:
        def listen_and_transcribe(self, model_size="base.en"):
            return "approve"

    monkeypatch.setattr(j, "_get_offline_stt", lambda: _FakeSTT())

    async def _run_offline_intercept():
        t_app = asyncio.create_task(
            j.permission_broker.request_approval("organize_folder", {"folder_name": "Desktop"}, timeout=2.0)
        )
        while not j.permission_broker.has_pending_approval():
            await asyncio.sleep(0.01)
        j.permission_broker.wait_for_tts(timeout=1.0)
        reply = await j._run_offline_voice_turn()
        dec = await t_app
        return reply, dec

    reply_off, dec_off = asyncio.run(_run_offline_intercept())
    assert reply_off is None
    assert dec_off.approved is True
    assert proc_calls == []
    assert llm_calls == []


def test_voice_high_risk_requires_explicit_confirm_and_rejects_bare_yes(isolated_data_dir: Path) -> None:
    spoken: list[str] = []
    broker = pb.PermissionBroker(
        default_timeout=2.0,
        hud_connected_fn=lambda: False,
        voice_active_fn=lambda: True,
        tts_speak_fn=lambda txt: spoken.append(txt),
        tts_cooldown_sec=0.0,
    )

    async def _run_high_risk():
        t_req = asyncio.create_task(
            broker.request_approval("execute_system_script", {"language": "python", "code": "print(42)"})
        )
        while not broker.has_pending_approval():
            await asyncio.sleep(0.01)
        broker.wait_for_tts(timeout=1.0)

        # Bare "yes" / "yeah" / even "confirm approve" MUST NOT approve HIGH_RISK via voice
        assert broker.handle_voice_transcript("yes") is True
        broker.wait_for_tts(timeout=1.0)
        assert broker.has_pending_approval() is True

        assert broker.handle_voice_transcript("yeah") is True
        broker.wait_for_tts(timeout=1.0)
        assert broker.has_pending_approval() is True

        assert broker.handle_voice_transcript("confirm approve") is True
        broker.wait_for_tts(timeout=1.0)
        assert broker.has_pending_approval() is True

        # Direct resolve_approval(source="voice") must also fail closed for HIGH_RISK
        req_id = broker.get_active_pending_id()
        assert req_id is not None
        assert broker.resolve_approval(req_id, approved=True, source="voice") is False
        assert broker.has_pending_approval() is True

        # Voice denial cancels HIGH_RISK cleanly
        assert broker.handle_voice_transcript("no") is True
        dec = await t_req
        broker.wait_for_tts(timeout=1.0)
        assert dec.approved is False
        assert dec.source == "voice"

    asyncio.run(_run_high_risk())
    assert spoken.count("High risk action requires manual HUD approval, or say deny to cancel.") == 3


def test_voice_echo_window_and_post_tts_cooldown(isolated_data_dir: Path) -> None:
    now = {"t": 100.0}
    tts_started = threading.Event()
    tts_release = threading.Event()

    def _blocking_tts(_text: str) -> None:
        tts_started.set()
        tts_release.wait(timeout=2.0)

    broker = pb.PermissionBroker(
        default_timeout=2.0,
        hud_connected_fn=lambda: False,
        voice_active_fn=lambda: True,
        tts_speak_fn=_blocking_tts,
        tts_cooldown_sec=0.30,
        clock_fn=lambda: now["t"],
    )

    async def _run_echo_test():
        t_req = asyncio.create_task(broker.request_approval("organize_folder", {"folder_name": "Downloads"}))
        while not tts_started.is_set():
            await asyncio.sleep(0.005)

        # 1) While TTS is actively playing, mic suppressed & transcripts ignored
        assert broker.is_mic_suppressed() is True
        assert broker.handle_voice_transcript("yes") is False
        assert broker.has_pending_approval() is True

        # Release TTS -> now within 300ms post-TTS cooldown (t=100.0..100.29)
        tts_release.set()
        broker.wait_for_tts(timeout=1.0)
        now["t"] = 100.15
        assert broker.is_tts_cooldown_active() is True
        assert broker.is_mic_suppressed() is True
        assert broker.handle_voice_transcript("yes") is False
        assert broker.has_pending_approval() is True

        # Advance clock past 300ms cooldown -> transcript accepted
        now["t"] = 100.35
        assert broker.is_tts_cooldown_active() is False
        assert broker.is_mic_suppressed() is False
        assert broker.handle_voice_transcript("yes") is True
        dec = await t_req
        broker.wait_for_tts(timeout=1.0)
        assert dec.approved is True
        assert dec.source == "voice"

    asyncio.run(_run_echo_test())


def test_race_safety_voice_vs_hud_and_audit_source(isolated_data_dir: Path) -> None:
    broadcasts: list[dict] = []
    broker = pb.PermissionBroker(
        default_timeout=2.0,
        hud_connected_fn=lambda: True,
        voice_active_fn=lambda: True,
        broadcast_fn=lambda p: broadcasts.append(p),
        tts_speak_fn=lambda _t: None,
        tts_cooldown_sec=0.0,
    )

    async def _run_race():
        t_req = asyncio.create_task(broker.request_approval("send_email", {"to_email": "x@y.com", "subject": "Race"}))
        while not broker.has_pending_approval():
            await asyncio.sleep(0.01)
        broker.wait_for_tts(timeout=1.0)

        req_id = broker.get_active_pending_id()
        assert req_id is not None

        # Fire HUD Deny and Voice Approve nearly simultaneously from two threads
        barrier = threading.Barrier(2)
        results: list[tuple[str, bool]] = []
        res_lock = threading.Lock()

        def _hud_click():
            barrier.wait(timeout=1.0)
            ok = broker.resolve_approval(req_id, approved=False, source="hud")
            with res_lock:
                results.append(("hud", ok))

        def _voice_say():
            barrier.wait(timeout=1.0)
            ok = broker.handle_voice_transcript("approve")
            with res_lock:
                results.append(("voice", ok))

        t1 = threading.Thread(target=_hud_click)
        t2 = threading.Thread(target=_voice_say)
        t1.start()
        t2.start()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

        dec = await t_req
        broker.wait_for_tts(timeout=1.0)
        return dec

    dec = asyncio.run(_run_race())
    assert dec.source in {"hud", "voice"}
    assert dec.approved is (dec.source == "voice")

    entries = _read_audit_entries(isolated_data_dir)
    assert len(entries) == 1
    assert entries[0]["source"] == dec.source
    assert entries[0]["approved"] is dec.approved
    resolved = [b for b in broadcasts if b.get("type") == "approval_resolved"]
    assert len(resolved) == 1
    assert resolved[0]["source"] == dec.source


def test_gemini_live_input_transcription_intercepts_approval(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvis.memory import memory

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.load_modules()
    j.setup_required = False
    j.api_key_ready = True
    executed_folder: list[dict] = []
    j.tool_registry["organize_folder"] = lambda **kw: executed_folder.append(kw) or {"status": "organized"}
    j.permission_broker = pb.PermissionBroker(
        core=j,
        hud_connected_fn=lambda: False,
        voice_active_fn=lambda: True,
        tts_speak_fn=lambda _t: None,
        tts_cooldown_sec=0.0,
    )

    saved_turns: list[tuple[str, str]] = []
    monkeypatch.setattr(memory, "append_session_turn", lambda _p, _s, u, a: saved_turns.append((u, a)))
    monkeypatch.setattr(memory, "consolidate_session_memory", lambda *_a, **_kw: None)

    sent_tool_resps: list[Any] = []

    class _FakeSession:
        async def send_client_content(self, **_kw):
            return None

        async def send_realtime_input(self, **_kw):
            return None

        async def send_tool_response(self, function_responses):
            sent_tool_resps.extend(function_responses)
            j.request_sleep()

        async def receive(self):
            # 1) Gemini requests a gated tool call
            fcall = types.SimpleNamespace(id="call_1", name="organize_folder", args={"folder_name": "Downloads"})
            yield types.SimpleNamespace(
                server_content=None,
                tool_call=types.SimpleNamespace(function_calls=[fcall]),
            )
            # 2) Wait until broker has queued approval & finished brief TTS setup
            while not j.permission_broker.has_pending_approval():
                await asyncio.sleep(0.01)
            j.permission_broker.wait_for_tts(timeout=1.0)
            # 3) Emit spoken "approve" transcription while live tool task awaits approval
            yield types.SimpleNamespace(
                tool_call=None,
                server_content=types.SimpleNamespace(
                    interrupted=False,
                    input_transcription=types.SimpleNamespace(text="approve"),
                    output_transcription=None,
                    model_turn=None,
                    turn_complete=True,
                ),
            )
            while not j.sleep_event.is_set():
                await asyncio.sleep(0.01)

    class _FakeLiveConnect:
        async def __aenter__(self):
            return _FakeSession()

        async def __aexit__(self, *args):
            return False

    j.client = types.SimpleNamespace(
        aio=types.SimpleNamespace(
            live=types.SimpleNamespace(connect=lambda **_kw: _FakeLiveConnect())
        )
    )

    asyncio.run(j._run_live_session(initial_prompt="organize downloads"))
    assert executed_folder == [{"folder_name": "Downloads"}]
    assert len(sent_tool_resps) == 1
    assert sent_tool_resps[0].response["status"] == "completed"
    assert sent_tool_resps[0].response["execution_status"] == "completed"
    assert sent_tool_resps[0].response["detail_status"] == "organized"
    # Consumed "approve" must NOT be logged or forwarded as normal conversation text
    assert all("approve" not in u.lower() for u, _ in saved_turns)


def test_strict_live_ordering_mic_pause_and_full_completion_before_tool_response(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import inspect
    from google.genai import types as genai_types
    from jarvis.memory import memory
    import main as main_mod

    # 1) Prompt rule and BLOCKING tool declaration enforcement
    expected_rule = (
        "Never tell the user an action is completed until you receive a tool response confirming status=completed."
    )
    assert expected_rule in inspect.getsource(JarvisCore._run_live_session)
    assert expected_rule in inspect.getsource(JarvisCore._run_local_fallback)

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.load_modules()
    j.setup_required = False
    j.api_key_ready = True

    def organize_folder(folder_name: str = "Downloads"):
        """Organize folder."""
        return {"status": "ok"}

    decl = main_mod._build_function_declaration(organize_folder)
    assert getattr(decl, "behavior", None) == genai_types.Behavior.BLOCKING

    # 2) Strict live ordering: mic paused during approval, output paused during approval+exec,
    #    and tool runs to full completion BEFORE session.send_tool_response fires.
    events: list[str] = []
    spoken: list[str] = []
    sent_realtime_audio: list[dict] = []
    played_audio: list[bytes] = []
    flushed: list[str] = []
    sent_tool_resps: list = []
    mic_paused_observed: list[bool] = []
    audio_paused_observed: list[bool] = []
    allow_stt = threading.Event()

    def _slow_organize(folder_name: str = "Downloads"):
        events.append("tool_start")
        assert sent_tool_resps == []
        assert j.live_audio_paused is True
        time.sleep(0.06)
        events.append("tool_done")
        return {"status": "organized", "folder": folder_name}

    j.tool_registry["organize_folder"] = _slow_organize
    j.speaker = types.SimpleNamespace(
        enqueue=lambda d: played_audio.append(d),
        flush=lambda: flushed.append("flush"),
    )

    def _mock_stt_listen():
        allow_stt.wait(timeout=2.0)
        return "approve"

    j.permission_broker = pb.PermissionBroker(
        core=j,
        hud_connected_fn=lambda: False,
        voice_active_fn=lambda: True,
        tts_speak_fn=lambda txt: spoken.append(txt),
        tts_cooldown_sec=0.0,
        stt_listen_fn=_mock_stt_listen,
    )

    monkeypatch.setattr(memory, "append_session_turn", lambda *_a, **_kw: None)
    monkeypatch.setattr(memory, "consolidate_session_memory", lambda *_a, **_kw: None)

    class _FakeSession:
        async def send_client_content(self, **_kw):
            return None

        async def send_realtime_input(self, **kw):
            sent_realtime_audio.append(kw)
            return None

        async def send_tool_response(self, function_responses):
            events.append("send_tool_response")
            sent_tool_resps.extend(function_responses)
            j.request_sleep()

        async def receive(self):
            # Confirm mic forwarding works before tool call
            if getattr(j, "mic_queue", None) is not None:
                j.mic_queue.put_nowait(b"\x01\x02" * 16)
            for _ in range(25):
                if sent_realtime_audio:
                    break
                await asyncio.sleep(0.01)

            # Gemini asks for gated tool call
            fcall = types.SimpleNamespace(id="call_sync_1", name="organize_folder", args={"folder_name": "Downloads"})
            yield types.SimpleNamespace(
                server_content=None,
                tool_call=types.SimpleNamespace(function_calls=[fcall]),
            )

            while not j.permission_broker.has_pending_approval():
                await asyncio.sleep(0.01)
            j.permission_broker.wait_for_tts(timeout=1.0)

            mic_paused_observed.append(j.is_live_mic_paused())
            audio_paused_observed.append(j.live_audio_paused)
            pre_pause_audio_count = len(sent_realtime_audio)

            # Any mic PCM queued during pending approval must NOT go to Gemini Live
            if getattr(j, "mic_queue", None) is not None:
                j.mic_queue.put_nowait(b"\x09\x09" * 16)
            # Any model audio chunk arriving while paused must NOT play on speaker
            yield types.SimpleNamespace(
                tool_call=None,
                server_content=types.SimpleNamespace(
                    interrupted=False,
                    input_transcription=None,
                    output_transcription=None,
                    model_turn=types.SimpleNamespace(
                        parts=[types.SimpleNamespace(inline_data=types.SimpleNamespace(data=b"blocked_tts"))]
                    ),
                    turn_complete=False,
                ),
            )
            await asyncio.sleep(0.04)
            assert len(sent_realtime_audio) == pre_pause_audio_count

            # Trigger local STT approval listener
            allow_stt.set()

            while not j.sleep_event.is_set():
                await asyncio.sleep(0.01)

    class _FakeLiveConnect:
        async def __aenter__(self):
            return _FakeSession()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    j.client = types.SimpleNamespace(
        aio=types.SimpleNamespace(
            live=types.SimpleNamespace(connect=lambda **_kw: _FakeLiveConnect())
        )
    )

    assert getattr(main_mod, "JarvisCore", None) is JarvisCore
    asyncio.run(j._run_live_session(initial_prompt="organize downloads"))

    assert mic_paused_observed == [True]
    assert audio_paused_observed == [True]
    assert b"blocked_tts" not in played_audio
    assert "flush" in flushed
    assert "Approved, working on it." in spoken
    assert events == ["tool_start", "tool_done", "send_tool_response"]
    assert len(sent_tool_resps) == 1
    assert sent_tool_resps[0].response["status"] == "completed"
    assert sent_tool_resps[0].response["execution_status"] == "completed"
    assert sent_tool_resps[0].response["detail_status"] == "organized"
    assert j.live_audio_paused is False


def test_single_permission_per_task_and_120s_expiry(isolated_data_dir: Path) -> None:
    now = {"t": 1000.0}
    prompts: list[dict] = []

    def _on_broadcast(payload: dict) -> None:
        if payload.get("type") == "approval_request":
            prompts.append(payload)
            rid = payload["request_id"]
            threading.Timer(0.01, lambda: broker.resolve_approval(rid, approved=True, source="hud")).start()

    broker = pb.PermissionBroker(
        default_timeout=2.0,
        hud_connected_fn=lambda: True,
        voice_active_fn=lambda: False,
        broadcast_fn=_on_broadcast,
        tts_cooldown_sec=0.0,
        clock_fn=lambda: now["t"],
    )

    async def _run_task_grant_flow():
        t1 = broker.begin_task("task_one")
        assert broker.get_active_task_id() == t1

        # 3 sequential CONFIRM tools under task_one -> ONLY ONE prompt!
        d1 = await broker.request_approval("organize_folder", {"folder_name": "Downloads"}, task_id=t1)
        d2 = await broker.request_approval("find_and_open_file", {"file_name": "report.pdf"}, task_id=t1)
        d3 = await broker.request_approval("set_reminder", {"title": "Standup"}, task_id=t1)
        assert d1.approved is True and d1.source == "hud"
        assert d2.approved is True and d2.source == "task_grant"
        assert d3.approved is True and d3.source == "task_grant"
        assert len(prompts) == 1

        # New task clears the previous task_grant and prompts fresh
        t2 = broker.begin_task("task_two")
        assert broker.get_active_task_id() == t2
        d4 = await broker.request_approval("organize_folder", {"folder_name": "Desktop"}, task_id=t2)
        assert d4.approved is True and d4.source == "hud"
        assert len(prompts) == 2

        # Advancing clock > 120s expires the grant even for the same task_id
        now["t"] += pb.TASK_IDLE_TIMEOUT_SEC + 1.0
        d5 = await broker.request_approval("set_reminder", {"title": "Expired check"}, task_id=t2)
        assert d5.approved is True and d5.source == "hud"
        assert len(prompts) == 3

        broker.end_task(t2)
        assert broker.get_active_task_id() is None

    asyncio.run(_run_task_grant_flow())
    entries = _read_audit_entries(isolated_data_dir)
    assert [e["source"] for e in entries] == ["hud", "task_grant", "task_grant", "hud", "hud"]


def test_batch_consolidation_single_prompt(isolated_data_dir: Path) -> None:
    prompts: list[dict] = []
    spoken: list[str] = []
    executed: list[tuple[str, dict]] = []

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.load_modules()

    def _on_broadcast(payload: dict) -> None:
        if payload.get("type") == "approval_request":
            prompts.append(payload)
            rid = payload["request_id"]
            threading.Timer(0.01, lambda: j.permission_broker.resolve_approval(rid, approved=True, source="hud")).start()

    j.permission_broker = pb.PermissionBroker(
        core=j,
        default_timeout=2.0,
        hud_connected_fn=lambda: True,
        voice_active_fn=lambda: True,
        broadcast_fn=_on_broadcast,
        tts_speak_fn=lambda txt: spoken.append(txt),
        tts_cooldown_sec=0.0,
    )

    j.tool_registry["full_mouse_control"] = lambda **kw: executed.append(("full_mouse_control", kw)) or {"status": "ok"}
    j.tool_registry["organize_folder"] = lambda **kw: executed.append(("organize_folder", kw)) or {"status": "organized"}
    j.tool_registry["write_clipboard"] = lambda **kw: executed.append(("write_clipboard", kw)) or {"status": "copied"}

    async def _run_batch():
        tid = j.permission_broker.begin_task("batch_task")
        res = await j.execute_tool_batch(
            [
                ("full_mouse_control", {"action": "move", "x": 100, "y": 200}),
                ("organize_folder", {"folder_name": "Downloads"}),
                ("write_clipboard", {"text": "summary"}),
            ],
            task_id=tid,
        )
        j.permission_broker.end_task(tid)
        return res

    batch_out = asyncio.run(_run_batch())
    assert [status for _, status in batch_out] == ["ok", "ok", "ok"]
    assert [j._format_live_tool_response(res, st)["status"] for res, st in batch_out] == [
        "completed",
        "completed",
        "completed",
    ]
    assert [name for name, _ in executed] == ["full_mouse_control", "organize_folder", "write_clipboard"]

    # Entire multi-tool batch produced ONE consolidated approval prompt and ONE spoken question
    assert len(prompts) == 1
    assert "full_mouse_control" in prompts[0]["question"]
    assert "organize_folder" in prompts[0]["question"]
    assert "write_clipboard" in prompts[0]["question"]
    assert len([s for s in spoken if "Say approve or deny" in s or "Manual HUD approval" in s]) == 1

    entries = _read_audit_entries(isolated_data_dir)
    assert len(entries) == 3
    assert entries[0]["tool_name"] == "full_mouse_control"
    assert entries[0]["source"] == "hud"
    assert entries[1]["tool_name"] == "organize_folder"
    assert entries[1]["source"] == "task_grant"
    assert entries[2]["tool_name"] == "write_clipboard"
    assert entries[2]["source"] == "task_grant"


def test_keyboard_mouse_cursor_tools_auto_allow_execute_without_prompt(isolated_data_dir: Path) -> None:
    auto_allow_gesture_tools = (
        "control_camera_gestures",
        "toggle_hand_gestures",
        "set_gesture_mode",
    )
    gated_input_tools = (
        "full_mouse_control",
        "full_keyboard_control",
        "smart_click_ui",
        "click_ui_sequence",
        "execute_visual_task",
        "quick_desktop_action",
        "execute_app_shortcut",
        "dictate_text",
    )

    prompts: list[dict] = []
    executed: list[str] = []

    j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
    j.load_modules()
    # Even with BOTH HUD and voice disconnected, AUTO_ALLOW gesture toggles run without prompting;
    # arbitrary input tools MUST fail closed without approval.
    j.permission_broker = pb.PermissionBroker(
        core=j,
        hud_connected_fn=lambda: False,
        voice_active_fn=lambda: False,
        broadcast_fn=lambda p: prompts.append(p) if p.get("type") == "approval_request" else None,
        tts_cooldown_sec=0.0,
    )

    for tool_name in auto_allow_gesture_tools:
        assert pb.classify_tool(tool_name) == pb.AUTO_ALLOW
        j.tool_registry[tool_name] = (lambda n: lambda **_kw: executed.append(n) or {"status": "ok"})(tool_name)
    for tool_name in gated_input_tools:
        expected = pb.HIGH_RISK if tool_name == "full_keyboard_control" else pb.CONFIRM
        assert pb.classify_tool(tool_name) == expected
        j.tool_registry[tool_name] = (lambda n: lambda **_kw: executed.append(n) or {"status": "ok"})(tool_name)

    async def _run_all():
        results = []
        for tool_name in auto_allow_gesture_tools + gated_input_tools:
            results.append((tool_name, await j.execute_tool_call(tool_name, {"target": "test"})))
        return results

    outcomes = asyncio.run(_run_all())
    assert executed == list(auto_allow_gesture_tools)
    for name, (_res, status) in outcomes:
        if name in auto_allow_gesture_tools:
            assert status == "ok"
        else:
            assert status == "denied"
    assert prompts == []
    audit = _read_audit_entries(isolated_data_dir)
    assert len(audit) == len(gated_input_tools)
    assert all(e["approved"] is False for e in audit)



