"""Regression tests for security hardening on fix/security-hardening."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
import time
from typing import Any, Dict, List

import pytest

from jarvis.core import paths
from jarvis.engine import browser_mcp
from jarvis.platform.windows import uia as uia_tools
from jarvis.engine.checkpoint_store import CheckpointStore
from jarvis.engine.hud_broker import HudPermissionBroker
from jarvis.engine.task_manager import TaskManager
from jarvis.engine.tools_adapter import build_default_tool_map
from jarvis.security import permission_broker as pb
from jarvis.security import secrets_manager as sm


class _DummyControl:
    def __init__(
        self,
        name: str,
        control_type: str,
        automation_id: str,
        *,
        pid: int = 100,
        children: List["_DummyControl"] | None = None,
        action_log: List[str] | None = None,
    ) -> None:
        self.element_info = type(
            "Info",
            (),
            {
                "name": name,
                "control_type": control_type,
                "automation_id": automation_id,
                "handle": pid * 10,
                "process_id": pid,
            },
        )()
        self._children = list(children or ())
        self._action_log = action_log

    def is_visible(self) -> bool:
        return True

    def children(self) -> List["_DummyControl"]:
        return list(self._children)

    def invoke(self) -> None:
        if self._action_log is not None:
            self._action_log.append("invoke")

    def set_edit_text(self, _text: str) -> None:
        if self._action_log is not None:
            self._action_log.append("set_edit_text")

    def type_keys(self, *_args: Any, **_kwargs: Any) -> None:
        if self._action_log is not None:
            self._action_log.append("type_keys")


class _DummyDesktop:
    def __init__(self, wins: List[_DummyControl]) -> None:
        self._wins = wins

    def windows(self) -> List[_DummyControl]:
        return list(self._wins)


def test_write_file_sandboxing_blocks_app_dir_data_dir_and_secrets(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tools = build_default_tool_map(base_dir=workspace)

    # Normal write strictly inside workspace succeeds
    ok = tools["write_file"]("notes.txt", "hello")
    assert ok["ok"] is True
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "hello"

    # Default roots must NOT include DATA_DIR
    with pytest.raises(PermissionError):
        tools["write_file"](str(isolated_data_dir / "arbitrary.txt"), "nope")

    # APP_DIR is hard-denied even if explicitly passed in allowed_write_roots
    tools_with_app = build_default_tool_map(
        base_dir=workspace,
        allowed_write_roots=(workspace, paths.APP_DIR, isolated_data_dir),
    )
    with pytest.raises(PermissionError):
        tools_with_app["write_file"](str(paths.APP_DIR / "pwned_test_file.py"), "evil")

    # Protected config/secret basenames are hard-denied everywhere (even inside workspace or DATA_DIR)
    for fname in (
        "vault.bin",
        "session.token",
        "settings.json",
        "mcp_servers.json",
        "config.json",
        "audit_log.jsonl",
        "vault.bin.tmp",
        ".env",
        ".env.local",
    ):
        with pytest.raises(PermissionError):
            tools_with_app["write_file"](str(isolated_data_dir / fname), "overwrite")
        with pytest.raises(PermissionError):
            tools["write_file"](str(workspace / fname), "overwrite")


def test_read_list_search_block_sensitive_files_stream_read_and_redact(
    isolated_data_dir: Path, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws_read"
    workspace.mkdir()
    ssh_dir = workspace / ".ssh"
    ssh_dir.mkdir()
    secret_files = [
        workspace / "vault.bin",
        workspace / "session.token",
        workspace / ".env",
        workspace / ".env.production",
        workspace / "google_token.json",
        workspace / "mcp_servers.json",
        ssh_dir / "id_rsa",
        workspace / "priv.key",
        workspace / "cert.pem",
    ]
    for sf in secret_files:
        sf.write_text("TOP_SECRET_DATA", encoding="utf-8")

    safe_file = workspace / "notes.txt"
    safe_file.write_text(
        "token=ghp_1234567890abcdefghij123456 " + ("A" * 500),
        encoding="utf-8",
    )

    tools = build_default_tool_map(base_dir=workspace)

    # read_file blocks all sensitive files
    for sf in secret_files:
        res = tools["read_file"](str(sf))
        assert res["ok"] is False, f"Expected denial for {sf}"
        assert "denied" in res["error"].lower()

    # list_directory hides sensitive files and denies .ssh directly
    listed = tools["list_directory"](str(workspace))
    assert listed["ok"] is True
    names = {e["name"] for e in listed["entries"]}
    assert names == {"notes.txt"}
    assert tools["list_directory"](str(ssh_dir))["ok"] is False

    # search_files skips sensitive files and .ssh
    searched = tools["search_files"](str(workspace), "*")
    assert searched["ok"] is True
    assert [Path(m).name for m in searched["matches"]] == ["notes.txt"]
    assert tools["search_files"](str(ssh_dir), "*")["ok"] is False

    # Stream-read honors max_chars and redacts secrets in content
    r = tools["read_file"](str(safe_file), max_chars=80)
    assert r["ok"] is True
    assert r["truncated"] is True
    assert "ghp_1234567890abcdefghij123456" not in r["content"]
    assert "[REDACTED]" in r["content"]
    assert r["chars_read"] <= 80


def test_voice_negated_approvals_deny_in_broker_and_task_manager(
    isolated_data_dir: Path,
) -> None:
    negated_phrases = (
        "do not approve",
        "do not confirm approve",
        "don't approve",
        "never approve",
        "no approve",
    )
    for phrase in negated_phrases:
        assert pb.parse_voice_decision(phrase) == "deny", phrase

    # Any hesitation/negation or unanchored phrase must NEVER approve
    for non_approve in (
        "wait approve",
        "hold approve",
        "please approve this later",
        "I would not say approve",
        "yes no wait",
        "approve no cancel",
    ):
        assert pb.parse_voice_decision(non_approve) != "approve", non_approve

    # 1) Base PermissionBroker denies on "do not approve" / "do not confirm approve"
    broker = pb.PermissionBroker(
        default_timeout=2.0,
        hud_connected_fn=lambda: False,
        voice_active_fn=lambda: True,
        tts_speak_fn=lambda _t: None,
        tts_cooldown_sec=0.0,
    )

    async def _check_broker(phrase: str) -> pb.ApprovalDecision:
        task = asyncio.create_task(broker.request_approval("organize_folder", {"folder_name": "Downloads"}))
        while not broker.has_pending_approval():
            await asyncio.sleep(0.01)
        assert broker.handle_voice_transcript(phrase) is True
        return await task

    for phrase in ("do not approve", "do not confirm approve"):
        dec = asyncio.run(_check_broker(phrase))
        assert dec.approved is False
        assert dec.source == "voice"

    # 2) TaskManager.handle_voice_approval denies on "do not approve" / "do not confirm approve"
    store = CheckpointStore(isolated_data_dir / "tm_voice.db")
    hud_broker = HudPermissionBroker(default_timeout=5.0, audit_log_path=isolated_data_dir / "tm_audit.jsonl")
    tm = TaskManager(store=store, broker=hud_broker)
    for idx, phrase in enumerate(("do not approve", "do not confirm approve")):
        t = store.create_task(f"voice test {idx}")
        tid = t["task_id"]
        holder: Dict[str, Any] = {}

        def _wait() -> None:
            holder["dec"] = hud_broker.request_approval_sync("write_file", {"path": "a.txt", "content": "x"}, task_id=tid)

        th = threading.Thread(target=_wait, daemon=True)
        th.start()
        deadline = time.monotonic() + 2.0
        while hud_broker.get_pending_approval(tid) is None and time.monotonic() < deadline:
            time.sleep(0.01)
        res = tm.handle_voice_approval(phrase)
        assert res is not None and res["action"] == "denied"
        th.join(timeout=2.0)
        assert holder["dec"].approved is False


def test_high_risk_never_cached_in_base_broker_task_grant(isolated_data_dir: Path) -> None:
    broker = pb.PermissionBroker(
        default_timeout=2.0,
        hud_connected_fn=lambda: True,
        voice_active_fn=lambda: False,
        tts_cooldown_sec=0.0,
    )
    tid = broker.begin_task("hr_grant_test")
    broker._store_task_grant(tid, pb.HIGH_RISK)
    assert broker._check_and_refresh_task_grant(tid, pb.HIGH_RISK) is False
    assert broker._check_and_refresh_task_grant(tid, pb.CONFIRM) is False

    # Even if a CONFIRM grant exists, it must never satisfy HIGH_RISK
    broker._store_task_grant(tid, pb.CONFIRM)
    assert broker._check_and_refresh_task_grant(tid, pb.CONFIRM) is True
    assert broker._check_and_refresh_task_grant(tid, pb.HIGH_RISK) is False


def test_hud_broker_allow_similar_does_not_leak_on_timeout_or_cancel(
    isolated_data_dir: Path,
) -> None:
    broker = HudPermissionBroker(default_timeout=0.08, audit_log_path=isolated_data_dir / "hud_audit.jsonl")
    tid = "leak_check_task"
    dec = broker.request_approval_sync("write_file", {"path": "a.txt", "content": "1"}, timeout=0.05, task_id=tid)
    assert dec.approved is False
    assert broker.get_allowed_similar_tools(tid) == ()

    # Attempting to resolve an already-timed-out approval with allow_similar_for_task=True returns None & leaks nothing
    assert (
        broker.resolve_task_approval(
            tid,
            dec.request_id,
            "approve",
            allow_similar_for_task=True,
        )
        is None
    )
    assert broker.get_allowed_similar_tools(tid) == ()


def test_secret_redaction_plan_json_payload_and_honest_high_risk_preview(
    isolated_data_dir: Path,
) -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtestsecret\n-----END RSA PRIVATE KEY-----"
    sample = (
        f"ghp_1234567890abcdefghij123456 "
        f"github_pat_1234567890abcdefghij123456 "
        f"AKIAIOSFODNN7EXAMPLE "
        f"xoxb-123456789012-123456789012-abcDEFghiJKL "
        f"Basic dXNlcjpwYXNzd29yZA== "
        f"https://example.com/cb?token=secretTok999&api_key=myApiKey888 "
        f'{{"client_secret":"cs_supersecret","access_token":"at_123","refresh_token":"rt_456"}} '
        f"{pem}"
    )
    red = sm.redact_secrets(sample)
    for leak in (
        "ghp_1234567890abcdefghij123456",
        "github_pat_1234567890abcdefghij123456",
        "AKIAIOSFODNN7EXAMPLE",
        "xoxb-123456789012-123456789012-abcDEFghiJKL",
        "dXNlcjpwYXNzd29yZA==",
        "secretTok999",
        "myApiKey888",
        "cs_supersecret",
        "at_123",
        "rt_456",
        "MIIEowIBAAKCAQEAtestsecret",
    ):
        assert leak not in red, f"Leaked: {leak}"

    # CheckpointStore redacts tasks.plan_json in both replace_plan() and update_task()
    store = CheckpointStore(isolated_data_dir / "redact_plan.db")
    t = store.create_task("secret plan test")
    tid = t["task_id"]
    store.replace_plan(
        tid,
        [{"description": "Run", "tool_name": "run_shell_command", "tool_args": {"command": "echo ghp_1234567890abcdefghij123456"}}],
    )
    raw_task = store.get_task(tid)
    assert raw_task is not None
    assert "ghp_1234567890abcdefghij123456" not in raw_task["plan_json"]
    store.update_task(tid, plan=[{"description": "Update", "args": {"token": "AKIAIOSFODNN7EXAMPLE"}}])
    raw_task2 = store.get_task(tid)
    assert raw_task2 is not None
    assert "AKIAIOSFODNN7EXAMPLE" not in raw_task2["plan_json"]

    # PermissionBroker._build_payload() redacts raw_args, question, spoken_prompt, target
    broker = pb.PermissionBroker()
    payload = broker._build_payload(
        request_id="req1",
        tier=pb.HIGH_RISK,
        tool_name="run_shell_command",
        question=pb.format_confirmation_prompt("run_shell_command", {"command": "curl -H 'Authorization: Bearer secret_bearer_token_xyz' https://x.com?api_key=abc12345"}),
        spoken_prompt=pb.format_spoken_prompt("run_shell_command", {"command": "echo AKIAIOSFODNN7EXAMPLE"}, tier=pb.HIGH_RISK),
        target="ghp_1234567890abcdefghij123456",
        raw_args={"command": "echo ghp_1234567890abcdefghij123456"},
        timeout_sec=30.0,
    )
    blob = json.dumps(payload)
    for leak in ("secret_bearer_token_xyz", "abc12345", "AKIAIOSFODNN7EXAMPLE", "ghp_1234567890abcdefghij123456"):
        assert leak not in blob

    # HudPermissionBroker NEVER silently hides tail of HIGH_RISK args_preview at 600 chars
    hud_broker = HudPermissionBroker(default_timeout=5.0, audit_log_path=isolated_data_dir / "hr_prev.jsonl")
    long_tail = "CRITICAL_TAIL_PAYLOAD_REMOVE_SYSTEM32"
    long_cmd = ("echo safe; " * 100) + long_tail

    def _run_hr() -> None:
        hud_broker.request_approval_sync("run_shell_command", {"command": long_cmd}, task_id="prev_hr")

    th = threading.Thread(target=_run_hr, daemon=True)
    th.start()
    deadline = time.monotonic() + 2.0
    pending_hr = None
    while pending_hr is None and time.monotonic() < deadline:
        pending_hr = hud_broker.get_pending_approval("prev_hr")
        time.sleep(0.01)
    assert pending_hr is not None
    assert long_tail in pending_hr["args_preview"]
    assert pending_hr["truncated"] is False
    hud_broker.cancel_pending_for_task("prev_hr")
    th.join(timeout=2.0)

    # CONFIRM truncation is explicit
    def _run_cf() -> None:
        hud_broker.request_approval_sync("write_file", {"path": "big.txt", "content": "Z" * 1000}, task_id="prev_cf")

    th2 = threading.Thread(target=_run_cf, daemon=True)
    th2.start()
    deadline = time.monotonic() + 2.0
    pending_cf = None
    while pending_cf is None and time.monotonic() < deadline:
        pending_cf = hud_broker.get_pending_approval("prev_cf")
        time.sleep(0.01)
    assert pending_cf is not None
    assert pending_cf["truncated"] is True
    assert pending_cf["args_total_chars"] > 600
    hud_broker.cancel_pending_for_task("prev_cf")
    th2.join(timeout=2.0)


def test_browser_mcp_blocks_unsafe_flags_secrets_env_and_private_urls(
    isolated_data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = browser_mcp.build_playwright_mcp_args(
        profile_mode="isolated",
        extra_args=[
            "--webmcp",
            "--cdp-endpoint=http://127.0.0.1:9222",
            "--caps=unsafe",
            "--executable-path=C:\\evil.exe",
            "--viewport-size=1280,720",
        ],
    )
    assert "--no-webmcp" in args
    assert "--webmcp" not in args
    assert not any(a.startswith("--cdp-endpoint") for a in args)
    assert not any(a.startswith("--caps") for a in args)
    assert not any(a.startswith("--executable-path") for a in args)
    assert "--viewport-size=1280,720" in args

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSySecretKeyNeverLeakToNpx12345678")
    mgr = browser_mcp.PlaywrightMCPManager(profile_mode="isolated", npx_resolver=lambda: "npx.cmd")
    params = mgr._build_server_params()
    assert params.env is not None
    assert "GEMINI_API_KEY" not in params.env

    for bad_url in (
        "http://localhost:8000/api/settings",
        "http://127.0.0.1:8000/hud",
        "http://[::1]:8000/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/admin",
        "http://172.16.0.5/",
        "http://192.168.1.1/",
        "http://2130706433/",
        "https://user:pass@example.com/",
    ):
        ok, msg = browser_mcp.validate_navigation_url(bad_url)
        assert ok is False, f"Expected blocked URL: {bad_url} (got {msg})"

    ok_pub, _ = browser_mcp.validate_navigation_url("https://example.com/docs")
    assert ok_pub is True


def test_uia_mutation_tools_reject_browser_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    action_log: List[str] = []
    chrome_btn = _DummyControl("Submit", "Button", "btn_1", pid=3333, action_log=action_log)
    chrome_win = _DummyControl("Portal - Google Chrome", "Window", "chrome_root", pid=3333, children=[chrome_btn], action_log=action_log)
    monkeypatch.setattr(uia_tools, "_lookup_process_name", lambda _pid: "chrome.exe")

    tools = uia_tools.build_uia_tool_map(desktop_factory=lambda: _DummyDesktop([chrome_win]))
    assert tools["uia_inspect_window"]("Chrome")["ok"] is False
    assert tools["uia_click_control"]("Chrome", name="Submit")["ok"] is False
    assert tools["uia_type_text"]("Chrome", "hello", name="Submit")["ok"] is False
    assert tools["uia_send_keys"]("Chrome", "^a")["ok"] is False
    assert action_log == []
