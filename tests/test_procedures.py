"""Smoke tests for Tier-0 Procedural Memory (procedures.py)."""

from pathlib import Path
import time
import pytest

from jarvis.memory import procedures


@pytest.fixture(autouse=True)
def _disable_chroma_in_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Avoid loading ONNX embedding weights during fast <5s unit smoke tests
    monkeypatch.setattr(procedures, "_get_proc_collection", lambda: None)


def test_record_parameterization_sanitization_and_safety_gates(isolated_data_dir: Path) -> None:
    # Unsafe destructive tool must be refused
    assert (
        procedures.record_successful_trace(
            "organize downloads",
            [{"tool": "organize_folder", "args": {"folder_name": "Downloads"}, "status": "ok"}],
        )
        is None
    )

    # Soft error output must be refused even for cacheable read-only tools
    assert (
        procedures.record_successful_trace(
            "inspect browser page",
            [
                {
                    "tool": "browser_inspect_page",
                    "args": {"filter_query": ""},
                    "status": "ok",
                    "output": {"status": "cdp_not_connected"},
                }
            ],
        )
        is None
    )

    # Portable path sanitization
    sample_path = str(isolated_data_dir / "notes.txt")
    sanitized = procedures.sanitize_to_portable(sample_path)
    assert "{{DATA_DIR}}" in sanitized

    # Parameterized recording
    pid = procedures.record_successful_trace(
        "search local notes for electrochemistry",
        [{"tool": "recall_notes", "args": {"query": "electrochemistry"}, "status": "ok", "output": {"query": "electrochemistry"}}],
    )
    assert pid is not None
    procs = {p["id"]: p for p in procedures.list_saved_procedures()["procedures"]}
    assert "{{query}}" in procs[pid]["intent_template"]


def test_safe_cacheable_tools_excludes_mutating_and_write_tools(isolated_data_dir: Path) -> None:
    disallowed_tools = [
        "manage_daily_plan",
        "list_or_delete_reminders",
        "browser_dom_action",
        "open_app_or_url",
        "quick_desktop_action",
        "find_and_open_file",
        "open_windows_setting",
        "set_system_volume",
        "set_screen_brightness",
        "take_screen_snip",
        "launch_jarvis_browser",
        "set_reminder",
        "remember_note",
        "forget_memory",
        "update_user_profile",
        "organize_folder",
        "write_clipboard",
        "dictate_text",
        "control_camera_gestures",
        "list_mcp_tools",
        "call_mcp_tool",
        "export_onshape_stl",
        "send_email",
    ]
    for tool_name in disallowed_tools:
        assert tool_name not in procedures.SAFE_CACHEABLE_TOOLS
        assert (
            procedures.record_successful_trace(
                f"run {tool_name} automatically",
                [{"tool": tool_name, "args": {"action": "delete"}, "status": "ok"}],
            )
            is None
        )

    # Even if an old DB row exists for a disallowed tool, replay MUST be blocked
    procedures._ensure_initialized()
    conn = procedures._get_conn()
    invoked = []
    registry = {}
    for idx, tname in enumerate(("manage_daily_plan", "list_or_delete_reminders", "browser_dom_action")):
        phrase = f"legacy replay command {idx}"
        conn.execute(
            """
            INSERT INTO procedures
            (id, intent_template, regex_pattern, params_json, steps_json,
             risk_level, status, success_count, fail_count, last_used, created_at)
            VALUES (?,?,?,?,?, 'safe', 'active', 1, 0, '', '2026-01-01T00:00:00')
            """,
            (
                f"legacy_{idx}",
                phrase,
                f"^{phrase}$",
                "[]",
                f'[{{"tool": "{tname}", "args": {{}}}}]',
            ),
        )
        registry[tname] = lambda **_kw: invoked.append(tname) or {"status": "ok"}
    conn.commit()

    for idx in range(3):
        assert procedures.try_execute_procedure(f"legacy replay command {idx}", registry) is None
    assert invoked == []

    # Genuine read-only lookup tools remain permitted
    for ro_tool in ("recall_notes", "get_current_datetime", "browser_inspect_page"):
        assert ro_tool in procedures.SAFE_CACHEABLE_TOOLS


def test_replay_new_slot_and_self_healing_stale(isolated_data_dir: Path) -> None:
    pid = procedures.record_successful_trace(
        "search local notes for electrochemistry",
        [{"tool": "recall_notes", "args": {"query": "electrochemistry"}, "status": "ok", "output": {"query": "electrochemistry"}}],
    )
    assert pid is not None

    seen = []

    def mock_recall(query: str):
        seen.append(query)
        return {
            "query": query,
            "keyword": {"facts": [{"key": "topic", "value": "Torque and inertia"}], "turns": []},
            "semantic": [],
        }

    t0 = time.perf_counter()
    res = procedures.try_execute_procedure(
        "search local notes for rotational motion",
        {"recall_notes": mock_recall},
    )
    dt_ms = (time.perf_counter() - t0) * 1000
    assert res is not None
    assert res["source"] == "procedure_cache"
    assert seen == ["rotational motion"]
    assert dt_ms < 50.0
    assert "{" not in res["reply"] and "}" not in res["reply"]

    # Soft error marks procedure stale and returns None
    res_soft = procedures.try_execute_procedure(
        "search local notes for optics",
        {"recall_notes": lambda query: {"status": "error", "error": "db locked"}},
    )
    assert res_soft is None
    row = [p for p in procedures.list_saved_procedures()["procedures"] if p["id"] == pid][0]
    assert row["status"] == "stale"

    # Re-record reactivates; exception marks stale
    pid2 = procedures.record_successful_trace(
        "search local notes for electrochemistry",
        [{"tool": "recall_notes", "args": {"query": "electrochemistry"}, "status": "ok"}],
    )
    assert pid2 == pid

    def broken(query: str):
        raise RuntimeError("boom")

    assert procedures.try_execute_procedure("search local notes for waves", {"recall_notes": broken}) is None
    row2 = [p for p in procedures.list_saved_procedures()["procedures"] if p["id"] == pid][0]
    assert row2["status"] == "stale"
