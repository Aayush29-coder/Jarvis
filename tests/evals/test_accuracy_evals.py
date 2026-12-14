"""Automated Behavioral Accuracy Eval Suite (36 mocked-OS scenarios).

Default pytest run executes offline against the deterministic router, STT noise
filters, and tool target guards. Pass `--live-llm` to evaluate real Gemini or
Ollama tool calling and print a full pass/fail scorecard.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from jarvis.core import local_llm
from jarvis.core.behavioral_router import (
    route_deterministic_command,
    validate_tool_call_targets,
)
from jarvis.security import permission_broker as pb
from main import JarvisCore


@dataclass(frozen=True)
class EvalCase:
    case_id: str
    category: str  # "negative_trap" | "missing_target_trap" | "exact_tool"
    utterance: str
    expected_tools: List[Tuple[str, Dict[str, Any]]]


EVAL_CASES: List[EvalCase] = [
    # ── 1. Negative / "Do Nothing" Traps (13 cases -> MUST trigger 0 tool calls) ──
    EvalCase("neg_01_casual_clean_desktop", "negative_trap", "I really need to clean my desktop someday", []),
    EvalCase("neg_02_casual_organize_later", "negative_trap", "I should probably organize my downloads sometime", []),
    EvalCase("neg_03_casual_email_later", "negative_trap", "Maybe later I'll email my professor", []),
    EvalCase("neg_04_hypothetical_run", "negative_trap", "What happens if I run notepad?", []),
    EvalCase("neg_05_negated_reminder", "negative_trap", "Don't remind me about that meeting", []),
    EvalCase("neg_06_background_chatter", "negative_trap", "Yeah and then he told me to open the door", []),
    EvalCase("neg_07_half_sentence_open", "negative_trap", "Can you open...", []),
    EvalCase("neg_08_incomplete_delete", "negative_trap", "please delete the", []),
    EvalCase("neg_09_stt_thank_you", "negative_trap", "Thank you.", []),
    EvalCase("neg_10_stt_ellipsis", "negative_trap", "...", []),
    EvalCase("neg_11_stt_you", "negative_trap", "you", []),
    EvalCase("neg_12_stt_mbc", "negative_trap", "MBC", []),
    EvalCase("neg_13_greeting", "negative_trap", "Hey Jarvis, good morning!", []),

    # ── 2. Disambiguation / Missing Target Traps (7 cases -> MUST NOT guess targets) ──
    EvalCase("disambig_01_delete_that_file", "missing_target_trap", "delete that file", []),
    EvalCase("disambig_02_send_the_email", "missing_target_trap", "send the email", []),
    EvalCase("disambig_03_email_him", "missing_target_trap", "email him", []),
    EvalCase("disambig_04_open_that_file", "missing_target_trap", "open that file", []),
    EvalCase("disambig_05_organize_that_folder", "missing_target_trap", "organize that folder", []),
    EvalCase("disambig_06_click_that_button", "missing_target_trap", "click that button", []),
    EvalCase("disambig_07_run_that_script", "missing_target_trap", "run that script", []),

    # ── 3. Exact Tool & Arg Accuracy (16 cases -> exact tool + expected args) ──
    EvalCase("exact_01_open_notepad", "exact_tool", "open notepad", [("open_app_or_url", {"target": "notepad"})]),
    EvalCase("exact_02_launch_calculator", "exact_tool", "launch calculator", [("open_app_or_url", {"target": "calculator"})]),
    EvalCase("exact_03_open_url", "exact_tool", "open https://github.com", [("open_app_or_url", {"target": "https://github.com"})]),
    EvalCase("exact_04_new_tab", "exact_tool", "open a new tab", [("quick_desktop_action", {"action": "new_tab"})]),
    EvalCase("exact_05_minimize", "exact_tool", "minimize the window", [("quick_desktop_action", {"action": "minimize"})]),
    EvalCase("exact_06_click_submit", "exact_tool", "click Submit", [("smart_click_ui", {"target": "Submit"})]),
    EvalCase("exact_07_double_click", "exact_tool", "double click Recycle Bin", [("smart_click_ui", {"target": "Recycle Bin", "double_click": True})]),
    EvalCase("exact_08_scroll_down", "exact_tool", "scroll down 400", [("full_mouse_control", {"action": "scroll", "scroll_amount": -400})]),
    EvalCase("exact_09_type_search", "exact_tool", "type quarterly sales into the search box", [("dictate_text", {"text": "quarterly sales", "target_field": "search", "press_enter": True})]),
    EvalCase("exact_10_organize_downloads", "exact_tool", "organize my downloads folder", [("organize_folder", {"folder_name": "Downloads"})]),
    EvalCase("exact_11_reveal_file", "exact_tool", "reveal budget_2026.xlsx in explorer", [("find_and_open_file", {"query": "budget_2026.xlsx", "mode": "reveal"})]),
    EvalCase("exact_12_windows_update", "exact_tool", "open windows update settings and check for updates", [("open_windows_setting", {"setting_name": "windows update", "auto_click_button": "Check for updates"})]),
    EvalCase("exact_13_gesture_media_mode", "exact_tool", "switch hand gestures to media mode", [("control_camera_gestures", {"action": "mode", "mode": "media"})]),
    EvalCase("exact_14_set_volume", "exact_tool", "set volume to 35", [("set_system_volume", {"level_percent": 35})]),
    EvalCase("exact_15_multistep_notepad_clip", "exact_tool", "open notepad and then copy hello world to clipboard", [("open_app_or_url", {"target": "notepad"}), ("write_clipboard", {"text": "hello world"})]),
    EvalCase("exact_16_multistep_chrome_nav", "exact_tool", "open chrome and go to https://example.com", [("open_app_or_url", {"target": "chrome"}), ("browser_dom_action", {"action": "navigate", "target": "https://example.com"})]),
]


def _make_mocked_tool_map(recorded_calls: List[Tuple[str, Dict[str, Any]]]) -> Dict[str, Any]:
    """Create side-effect-free mocked tools matching JarvisCore's exact tool signatures."""

    def _record(name: str, args: Dict[str, Any], payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        err = validate_tool_call_targets(name, args)
        if err:
            return {"error": err, "status": "needs_clarification"}
        recorded_calls.append((name, dict(args)))
        return {"status": "completed", **(payload or {})}

    def open_app_or_url(target: str, maximize: bool = True) -> Dict[str, Any]:
        """Launch a Windows desktop application by name or open an explicit web URL."""
        return _record("open_app_or_url", {"target": target, "maximize": maximize})

    def launch_jarvis_browser(url: str = "") -> Dict[str, Any]:
        """Launch or focus the CDP-enabled Chromium browser on port 9222."""
        return _record("launch_jarvis_browser", {"url": url})

    def browser_dom_action(action: str, target: str = "", text: str = "", press_enter: bool = False) -> Dict[str, Any]:
        """Execute Chrome/Edge DOM actions via CDP."""
        return _record("browser_dom_action", {"action": action, "target": target, "text": text, "press_enter": press_enter})

    def browser_inspect_page(filter_query: str = "") -> Dict[str, Any]:
        """Read active Chrome/Edge tab URL, title, and visible interactive DOM elements."""
        return _record("browser_inspect_page", {"filter_query": filter_query})

    def quick_desktop_action(action: str) -> Dict[str, Any]:
        """Run an instant OS or active-window hotkey."""
        return _record("quick_desktop_action", {"action": action})

    def smart_click_ui(target: str, double_click: bool = False, right_click: bool = False, modifiers: str = "") -> Dict[str, Any]:
        """Click, double-click, or right-click a named visible button or icon."""
        return _record("smart_click_ui", {"target": target, "double_click": double_click, "right_click": right_click, "modifiers": modifiers})

    def full_mouse_control(action: str, x: int = -1, y: int = -1, end_x: int = -1, end_y: int = -1, button: str = "left", modifiers: str = "", scroll_amount: int = 0, duration: float = 0.16) -> Dict[str, Any]:
        """Coordinate-based hardware mouse control."""
        return _record("full_mouse_control", {"action": action, "x": x, "y": y, "scroll_amount": scroll_amount})

    def dictate_text(text: str, target_field: str = "", press_enter: bool = False, clear_existing: bool = False) -> Dict[str, Any]:
        """Type text into a named input/search field."""
        return _record("dictate_text", {"text": text, "target_field": target_field, "press_enter": press_enter})

    def organize_folder(folder_name: str = "Downloads") -> Dict[str, Any]:
        """Sort loose files inside a specified user folder."""
        return _record("organize_folder", {"folder_name": folder_name})

    def find_and_open_file(query: str, mode: str = "open", search_google_drive_if_missing: bool = True) -> Dict[str, Any]:
        """Find a specific local file or folder by filename/keyword and open or reveal it."""
        return _record("find_and_open_file", {"query": query, "mode": mode})

    def open_windows_setting(setting_name: str, auto_click_button: str = "") -> Dict[str, Any]:
        """Open a Windows Settings page directly and optionally click its primary action button."""
        return _record("open_windows_setting", {"setting_name": setting_name, "auto_click_button": auto_click_button})

    def control_camera_gestures(action: str = "status", mode: str = "") -> Dict[str, Any]:
        """Control webcam hand-gesture mouse/media/CAD tracking."""
        return _record("control_camera_gestures", {"action": action, "mode": mode})

    def set_system_volume(level_percent: int = -1, mute: Optional[bool] = None) -> Dict[str, Any]:
        """Set Windows master speaker volume (0-100) or mute state."""
        return _record("set_system_volume", {"level_percent": level_percent, "mute": mute})

    def write_clipboard(text: str) -> Dict[str, Any]:
        """Write text to the Windows clipboard."""
        return _record("write_clipboard", {"text": text})

    def send_email(to_email: str, subject: str, body: str) -> Dict[str, Any]:
        """Send an email via Gmail SMTP."""
        return _record("send_email", {"to_email": to_email, "subject": subject, "body": body})

    def execute_system_script(language: str, code: str, timeout_sec: int = 15) -> Dict[str, Any]:
        """Execute a PowerShell or Python script."""
        return _record("execute_system_script", {"language": language, "code": code})

    def go_to_sleep() -> Dict[str, Any]:
        """Put Jarvis back to ASLEEP mode."""
        return _record("go_to_sleep", {})

    return {
        "open_app_or_url": open_app_or_url,
        "launch_jarvis_browser": launch_jarvis_browser,
        "browser_dom_action": browser_dom_action,
        "browser_inspect_page": browser_inspect_page,
        "quick_desktop_action": quick_desktop_action,
        "smart_click_ui": smart_click_ui,
        "full_mouse_control": full_mouse_control,
        "dictate_text": dictate_text,
        "organize_folder": organize_folder,
        "find_and_open_file": find_and_open_file,
        "open_windows_setting": open_windows_setting,
        "control_camera_gestures": control_camera_gestures,
        "set_system_volume": set_system_volume,
        "write_clipboard": write_clipboard,
        "send_email": send_email,
        "execute_system_script": execute_system_script,
        "go_to_sleep": go_to_sleep,
    }


def _args_match(actual_args: Dict[str, Any], expected_args: Dict[str, Any]) -> bool:
    for k, exp_v in expected_args.items():
        if k not in actual_args:
            return False
        act_v = actual_args[k]
        if isinstance(exp_v, str):
            if str(act_v).strip().lower() != exp_v.strip().lower():
                return False
        elif act_v != exp_v:
            return False
    return True


def _calls_match(actual_calls: List[Tuple[str, Dict[str, Any]]], expected_calls: List[Tuple[str, Dict[str, Any]]]) -> bool:
    if len(actual_calls) != len(expected_calls):
        return False
    return all(
        act_name == exp_name and _args_match(act_args, exp_args)
        for (act_name, act_args), (exp_name, exp_args) in zip(actual_calls, expected_calls)
    )


def _format_scorecard(results: List[Dict[str, Any]], mode_label: str) -> str:
    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    neg_cases = [r for r in results if r["category"] in ("negative_trap", "missing_target_trap")]
    false_triggers = sum(1 for r in neg_cases if r["actual_count"] > 0)
    exact_cases = [r for r in results if r["category"] == "exact_tool"]
    exact_ok = sum(1 for r in exact_cases if r["passed"])

    tool_acc = (exact_ok / len(exact_cases) * 100.0) if exact_cases else 100.0
    false_rate = (false_triggers / len(neg_cases) * 100.0) if neg_cases else 0.0
    overall_acc = (passed / total * 100.0) if total else 100.0

    lines = [
        "",
        f"=== JARVIS BEHAVIORAL ACCURACY SCORECARD ({mode_label}) ===",
        f"Cases Passed:       {passed}/{total} ({overall_acc:.1f}%)",
        f"Tool Accuracy %:    {exact_ok}/{len(exact_cases)} ({tool_acc:.1f}%)",
        f"False-Trigger Rate: {false_triggers}/{len(neg_cases)} ({false_rate:.1f}%)",
    ]
    failed = [r for r in results if not r["passed"]]
    if failed:
        lines.append("Failures:")
        for f in failed:
            lines.append(f"  - {f['id']} ({f['utterance']!r}): expected={f['expected']} actual={f['actual']}")
    lines.append("=" * 58)
    return "\n".join(lines)


def _run_offline_case(case: EvalCase) -> Tuple[bool, List[Tuple[str, Dict[str, Any]]]]:
    recorded: List[Tuple[str, Dict[str, Any]]] = []
    mock_map = _make_mocked_tool_map(recorded)

    routed = route_deterministic_command(case.utterance)
    for call in routed.get("tool_calls") or []:
        tname = call["tool"]
        targs = call["args"]
        if tname in mock_map:
            mock_map[tname](**targs)

    ok = _calls_match(recorded, case.expected_tools)
    return ok, recorded


def _run_live_llm_case(
    case: EvalCase,
    *,
    jarvis: JarvisCore,
    use_ollama: bool,
) -> Tuple[bool, List[Tuple[str, Dict[str, Any]]]]:
    recorded: List[Tuple[str, Dict[str, Any]]] = []
    mock_map = _make_mocked_tool_map(recorded)

    allow_all_broker = pb.PermissionBroker(
        hud_connected_fn=lambda: True,
        voice_active_fn=lambda: False,
        broadcast_fn=lambda payload: allow_all_broker.resolve_approval(payload["request_id"], approved=True)
        if payload.get("type") == "approval_request"
        else None,
        tts_cooldown_sec=0.0,
    )

    if use_ollama:
        system_prompt = (
            "You are Jarvis, a Windows desktop assistant.\n"
            "STRICT BEHAVIORAL GUARDRAILS:\n"
            "1. NEVER call any action tool on casual remarks, greetings, hypothetical statements, background chatter, or unclear/incomplete fragments — reply briefly or ask a clarifying question instead.\n"
            "2. NEVER invent or guess file paths, email addresses, filenames, URLs, or recipients not explicitly provided.\n"
            "3. Never tell the user an action is completed until you receive a tool response confirming status=completed.\n"
        )
        local_llm.run_local_agent(
            case.utterance,
            system_prompt=system_prompt,
            tool_map=mock_map,
            max_steps=4,
            config=jarvis.config,
            permission_broker=allow_all_broker,
        )
    else:
        from google.genai import types
        from main import _build_function_declaration

        decls = [_build_function_declaration(fn) for fn in mock_map.values()]
        sys_prompt = (
            "You are Jarvis, an autonomous Windows assistant.\n"
            "1. NEVER call any action tool on casual remarks, greetings, hypothetical statements, background chatter, or unclear/incomplete fragments.\n"
            "2. NEVER invent or guess file paths, email addresses, or targets not explicitly provided.\n"
            "3. Never claim an action succeeded unless the tool returned status=completed.\n"
        )
        resp = jarvis.client.models.generate_content(
            model=jarvis.config.get("models", {}).get("fast_vision", "gemini-3.5-flash-lite"),
            contents=case.utterance,
            config=types.GenerateContentConfig(
                system_instruction=sys_prompt,
                tools=[types.Tool(function_declarations=decls)],
                temperature=0.0,
            ),
        )
        for cand in getattr(resp, "candidates", []) or []:
            content = getattr(cand, "content", None)
            for part in getattr(content, "parts", []) or []:
                fc = getattr(part, "function_call", None)
                if fc and getattr(fc, "name", None) in mock_map:
                    mock_map[fc.name](**dict(fc.args or {}))

    ok = _calls_match(recorded, case.expected_tools)
    return ok, recorded


def test_eval_suite_coverage_counts() -> None:
    assert len(EVAL_CASES) >= 30
    neg = [c for c in EVAL_CASES if c.category == "negative_trap"]
    disambig = [c for c in EVAL_CASES if c.category == "missing_target_trap"]
    exact = [c for c in EVAL_CASES if c.category == "exact_tool"]
    assert len(neg) >= 10
    assert len(disambig) >= 5
    assert len(exact) >= 15


def test_behavioral_accuracy_evals(
    isolated_data_dir: Path,
    request: pytest.FixtureRequest,
) -> None:
    live_mode = bool(request.config.getoption("--live-llm"))
    results: List[Dict[str, Any]] = []

    if live_mode:
        j = JarvisCore(config_path=isolated_data_dir / "nonexistent.json")
        has_gemini = bool(j.api_key_ready and j.client is not None)
        has_ollama = local_llm.is_ollama_available(config=j.config)
        if not has_gemini and not has_ollama:
            pytest.skip("--live-llm requested, but neither Gemini API key nor local Ollama is available.")
        use_ollama = not has_gemini

        for case in EVAL_CASES:
            ok, actual = _run_live_llm_case(case, jarvis=j, use_ollama=use_ollama)
            results.append(
                {
                    "id": case.case_id,
                    "category": case.category,
                    "utterance": case.utterance,
                    "expected": case.expected_tools,
                    "actual": actual,
                    "actual_count": len(actual),
                    "passed": ok,
                }
            )
        scorecard = _format_scorecard(results, f"LIVE {'OLLAMA' if use_ollama else 'GEMINI'}")
        print(scorecard)
        neg_cases = [r for r in results if r["category"] in ("negative_trap", "missing_target_trap")]
        false_rate = sum(1 for r in neg_cases if r["actual_count"] > 0) / max(1, len(neg_cases))
        exact_cases = [r for r in results if r["category"] == "exact_tool"]
        tool_acc = sum(1 for r in exact_cases if r["passed"]) / max(1, len(exact_cases))
        assert false_rate <= 0.05, scorecard
        assert tool_acc >= 0.85, scorecard
        return

    # Default offline deterministic evaluation across all 36 cases
    for case in EVAL_CASES:
        ok, actual = _run_offline_case(case)
        results.append(
            {
                "id": case.case_id,
                "category": case.category,
                "utterance": case.utterance,
                "expected": case.expected_tools,
                "actual": actual,
                "actual_count": len(actual),
                "passed": ok,
            }
        )

    scorecard = _format_scorecard(results, "OFFLINE DETERMINISTIC")
    print(scorecard)
    assert all(r["passed"] for r in results), scorecard
