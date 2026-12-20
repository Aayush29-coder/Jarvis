"""Central, fail-closed Permission Broker for JARVIS tool execution (HUD + Hands-Free Voice)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import inspect
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from jarvis.core import paths
from jarvis.security.secrets_manager import redact_secrets

_LOG = logging.getLogger(__name__)

AUTO_ALLOW = "AUTO_ALLOW"
CONFIRM = "CONFIRM"
HIGH_RISK = "HIGH_RISK"
VALID_TIERS = frozenset({AUTO_ALLOW, CONFIRM, HIGH_RISK})

AUTONOMY_STRICT = "strict"
AUTONOMY_BALANCED = "balanced"
AUTONOMY_AUTONOMOUS = "autonomous"
AUTONOMY_MODES = (AUTONOMY_STRICT, AUTONOMY_BALANCED, AUTONOMY_AUTONOMOUS)
DEFAULT_AUTONOMY_MODE = AUTONOMY_BALANCED

# Routine UI/browser/screen-click actions eligible for auto-allow in 'balanced' mode
# ONLY when they do NOT match the Sensitive-Action Escalator.
BALANCED_AUTO_ALLOW_TOOLS = frozenset({
    "browser_click",
    "browser_type",
    "browser_press_key",
    "uia_click_control",
    "uia_type_text",
    "screen_click_point",
})

# Sensitive-action keyword escalator (destructive, financial, auth, outbound-send).
# Checked on normalized tool target/element/text/URL/description/path/command fields.
SENSITIVE_ACTION_KEYWORDS: Tuple[str, ...] = (
    "place order",
    "card number",
    "sign out",
    "log out",
    "logout",
    "factory reset",
    "drop table",
    "clear all",
    "empty trash",
    "credit card",
    "routing number",
    "verification code",
    "security code",
    "secret key",
    "api key",
    "private key",
    "force push",
    "upgrade plan",
    "buy",
    "pay",
    "payment",
    "checkout",
    "purchase",
    "billing",
    "refund",
    "transfer",
    "invoice",
    "subscribe",
    "delete",
    "remove",
    "uninstall",
    "format",
    "erase",
    "wipe",
    "destroy",
    "purge",
    "truncate",
    "reset",
    "send",
    "post",
    "publish",
    "submit",
    "reply",
    "forward",
    "broadcast",
    "tweet",
    "deploy",
    "merge",
    "password",
    "passcode",
    "otp",
    "2fa",
    "mfa",
    "cvv",
    "credential",
    "token",
    "ssn",
)

_SENSITIVE_ACTION_RE = re.compile(
    r"(?<!\w)(?:"
    + "|".join(re.escape(k) for k in sorted(SENSITIVE_ACTION_KEYWORDS, key=len, reverse=True))
    + r")(?!\w)",
    re.IGNORECASE,
)

_SENSITIVE_INSPECT_KEYS: Tuple[str, ...] = (
    "target",
    "element",
    "text",
    "url",
    "description",
    "path",
    "file_path",
    "filepath",
    "filename",
    "dest",
    "destination",
    "target_path",
    "folder_name",
    "folder_path",
    "folder",
    "to",
    "to_email",
    "subject",
    "title",
    "title_re",
    "window_title_re",
    "name",
    "auto_id",
    "query",
    "command",
    "keys",
    "label",
    "ref",
)

TTS_COOLDOWN_SEC = 0.30
TASK_IDLE_TIMEOUT_SEC = 120.0

# Explicit classification table covering all registered tools across main.py and jarvis/.
# Any unknown or unclassified tool defaults fail-closed to HIGH_RISK.
TOOL_RISK_TIERS: Dict[str, str] = {
    # ── AUTO_ALLOW: Read-only lookups, basic launchers/media, and keyboard/mouse/cursor control ──
    "browser_inspect_page": AUTO_ALLOW,
    "inspect_active_app": AUTO_ALLOW,
    "analyze_screen": AUTO_ALLOW,
    "list_open_taskbar_apps": AUTO_ALLOW,
    "read_clipboard": AUTO_ALLOW,
    "search_internet": AUTO_ALLOW,
    "search_external_ai_memory": AUTO_ALLOW,
    "check_recent_notifications": AUTO_ALLOW,
    "read_recent_emails": AUTO_ALLOW,
    "get_current_datetime": AUTO_ALLOW,
    "search_all_memory": AUTO_ALLOW,
    "recall_notes": AUTO_ALLOW,
    "search_past_chats": AUTO_ALLOW,
    "start_new_chat": AUTO_ALLOW,
    "get_jarvis_briefing": AUTO_ALLOW,
    "search_local_documents": AUTO_ALLOW,
    "list_mcp_tools": AUTO_ALLOW,
    "list_onshape_documents": AUTO_ALLOW,
    "list_onshape_parts": AUTO_ALLOW,
    "list_saved_procedures": AUTO_ALLOW,
    "list_cameras": AUTO_ALLOW,
    "ask_local_brain": AUTO_ALLOW,
    "open_app_or_url": AUTO_ALLOW,
    "launch_jarvis_browser": AUTO_ALLOW,
    "set_system_volume": AUTO_ALLOW,
    "set_screen_brightness": AUTO_ALLOW,
    "go_to_sleep": AUTO_ALLOW,
    # Gesture cursor toggles remain local AUTO_ALLOW; arbitrary input tools are gated below
    "control_camera_gestures": AUTO_ALLOW,
    "toggle_hand_gestures": AUTO_ALLOW,
    "set_gesture_mode": AUTO_ALLOW,
    # Task engine built-in read-only filesystem tools
    "list_directory": AUTO_ALLOW,
    "read_file": AUTO_ALLOW,
    "search_files": AUTO_ALLOW,
    # Task engine Phase 2: Playwright-MCP browser read/nav/lifecycle tools
    "browser_navigate": AUTO_ALLOW,
    "browser_snapshot": AUTO_ALLOW,
    "browser_find": AUTO_ALLOW,
    "browser_navigate_back": AUTO_ALLOW,
    "browser_wait_for": AUTO_ALLOW,
    "browser_close": AUTO_ALLOW,
    # Task engine Phase 2: Native Windows UIA read-only tools
    "uia_list_windows": AUTO_ALLOW,
    "uia_inspect_window": AUTO_ALLOW,
    # Task engine Phase 4: Strict fallback screen-vision read-only tools
    "screen_capture": AUTO_ALLOW,
    "screen_analyze": AUTO_ALLOW,

    # ── CONFIRM: File/folder changes, comms, browser DOM writes, desktop input, plan/memory/macro writes, MCP/CAD ──
    "full_mouse_control": CONFIRM,
    "smart_click_ui": CONFIRM,
    "click_ui_sequence": CONFIRM,
    "execute_visual_task": CONFIRM,
    "quick_desktop_action": CONFIRM,
    "execute_app_shortcut": CONFIRM,
    "dictate_text": CONFIRM,
    "organize_folder": CONFIRM,
    "find_and_open_file": CONFIRM,
    "write_file": CONFIRM,
    "export_onshape_stl": CONFIRM,
    "browser_dom_action": CONFIRM,
    "browser_click": CONFIRM,
    "browser_type": CONFIRM,
    "browser_press_key": CONFIRM,
    "uia_click_control": CONFIRM,
    "uia_type_text": CONFIRM,
    "screen_click_point": CONFIRM,
    "open_windows_setting": CONFIRM,
    "teach_macro": CONFIRM,
    "take_screen_snip": CONFIRM,
    "write_clipboard": CONFIRM,
    "send_email": CONFIRM,
    "handle_incoming_call": CONFIRM,
    "set_reminder": CONFIRM,
    "manage_daily_plan": CONFIRM,
    "list_or_delete_reminders": CONFIRM,
    "remember_note": CONFIRM,
    "update_user_profile": CONFIRM,
    "call_mcp_tool": CONFIRM,
    "look_at_camera": CONFIRM,
    "toggle_live_camera": CONFIRM,

    # ── HIGH_RISK: Arbitrary code/script/keystroke execution & destructive deletes ──
    "full_keyboard_control": HIGH_RISK,
    "execute_system_script": HIGH_RISK,
    "run_shell_command": HIGH_RISK,
    "uia_send_keys": HIGH_RISK,
    "forget_memory": HIGH_RISK,
    "delete_macro": HIGH_RISK,
    "delete_procedure": HIGH_RISK,
}

_FILE_FOLDER_TOOLS = frozenset({"organize_folder", "find_and_open_file", "export_onshape_stl"})
_FILE_ARG_KEYS = (
    "folder_name",
    "folder_path",
    "folder",
    "file_path",
    "filepath",
    "path",
    "filename",
    "dest",
    "destination",
    "target_path",
    "directory",
    "dir",
)

# Deterministic voice confirmation matching (strict anchored phrases; any negation disqualifies)
_VOICE_NEGATION_RE = re.compile(
    r"(?<!\w)(?:not|never|don't|dont|do\s+not|cannot|can't|cant|won't|wont|"
    r"wait|hold|pause|no|nope|nah|deny|denied|reject|rejected|cancel|cancelled|canceled|stop|abort)(?!\w)"
)
_NEGATED_APPROVAL_RE = re.compile(
    r"(?<!\w)(?:do\s+not|don't|dont|never|not|no|cannot|can't|cant|won't|wont)\s+"
    r"(?:ever\s+)?(?:confirm\s+)?(?:yes\s+)?(?:approve|approved|confirm|go\s+ahead|proceed|execute|do\s+it)(?!\w)"
)
_DENY_RE = re.compile(
    r"(?<!\w)(?:no|nope|nah|deny|denied|cancel|cancelled|canceled|stop|abort|reject|rejected|don't|dont|do\s+not|never|not)(?!\w)"
)
_CONFIRM_APPROVE_RE = re.compile(
    r"^(?:yes|yeah|approve|approved|confirm|go\s+ahead|proceed|do\s+it|"
    r"yes\s+approve|yes\s+confirm|yes\s+go\s+ahead|yes\s+proceed|yes\s+do\s+it|"
    r"confirm\s+approve|yes\s+execute|approve\s+script|confirm\s+delete)$"
)
_HIGH_RISK_APPROVE_RE = re.compile(
    r"^(?:confirm\s+approve|yes\s+approve|yes\s+execute|approve\s+script|confirm\s+delete)$"
)


def parse_voice_decision(text: str) -> Optional[str]:
    """Parse a normalized voice transcript strictly into ``'approve'``, ``'deny'``, or ``None``.

    Rules:
      - Any explicit negated approval (e.g. ``"do not approve"``, ``"do not confirm approve"``)
        immediately returns ``'deny'``.
      - Any negation/hesitation token (``not``, ``never``, ``don't``, ``wait``, ``hold``, ``no``,
        etc.) disqualifies approval.
      - Pure deny tokens return ``'deny'``; mixed/ambiguous approve+deny phrases return ``None``.
      - Approval requires an exact anchored approval phrase with zero negation tokens.
    """
    norm = _normalize_voice_text(text)
    if not norm:
        return None
    if _NEGATED_APPROVAL_RE.search(norm):
        return "deny"
    has_negation = bool(_VOICE_NEGATION_RE.search(norm))
    has_deny = bool(_DENY_RE.search(norm))
    is_anchored_approve = bool(_CONFIRM_APPROVE_RE.fullmatch(norm))
    if is_anchored_approve and not has_negation:
        return "approve"
    if has_deny and not re.search(r"(?<!\w)(?:yes|yeah|approve|approved|confirm|go\s+ahead|proceed|do\s+it)(?!\w)", norm):
        return "deny"
    return None


def _normalize_voice_text(text: str) -> str:
    s = str(text or "").strip().lower().replace("\u2019", "'").replace("`", "'")
    s = re.sub(r"[^a-z0-9'\s]+", " ", s)
    s = re.sub(r"(?<!\w)'+|'+(?!\w)", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def classify_tool(tool_name: str, args: Optional[Dict[str, Any]] = None) -> str:
    """Return risk tier (AUTO_ALLOW, CONFIRM, or HIGH_RISK). Unknown tools fail closed to HIGH_RISK."""
    name = str(tool_name or "").strip()
    if not name or name not in TOOL_RISK_TIERS:
        return HIGH_RISK

    base_tier = TOOL_RISK_TIERS[name]
    arg_map = args if isinstance(args, dict) else {}

    # Escalate dual-purpose tools to HIGH_RISK when performing deletion
    if name in ("manage_daily_plan", "list_or_delete_reminders"):
        if str(arg_map.get("action") or "").strip().lower() == "delete":
            return HIGH_RISK

    return base_tier


def normalize_autonomy_mode(mode: Optional[str], *, default: str = DEFAULT_AUTONOMY_MODE, strict_validation: bool = False) -> str:
    """Normalize an autonomy mode string to 'strict', 'balanced', or 'autonomous'."""
    raw = str(mode or "").strip().lower()
    if not raw:
        return default
    if raw in AUTONOMY_MODES:
        return raw
    if strict_validation:
        raise ValueError(
            f"Invalid autonomy_mode '{mode}'. Expected one of: {', '.join(AUTONOMY_MODES)}."
        )
    return default


def find_sensitive_action_match(tool_name: str, args: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Inspect target/element/text/URL/description fields for sensitive-action keywords.

    Returns the matched normalized keyword/phrase if escalation is required, else None.
    """
    arg_map = args if isinstance(args, dict) else {}
    parts: List[str] = []
    target_str = extract_target(tool_name, arg_map)
    if target_str and target_str != tool_name:
        parts.append(target_str)
    for key in _SENSITIVE_INSPECT_KEYS:
        val = arg_map.get(key)
        if val is None:
            continue
        text = str(val).strip()
        if text:
            parts.append(text[:2000])
    if not parts:
        return None
    blob = re.sub(r"[_\-]+", " ", " ".join(parts))
    blob = re.sub(r"\s+", " ", blob)
    m = _SENSITIVE_ACTION_RE.search(blob)
    if not m:
        return None
    return m.group(0).strip().lower()


def evaluate_effective_tier(
    tool_name: str,
    args: Optional[Dict[str, Any]] = None,
    *,
    autonomy_mode: str = AUTONOMY_STRICT,
    allowed_similar_tools: Optional[Any] = None,
) -> Tuple[str, str]:
    """Evaluate effective risk tier under an autonomy mode, escalator, and task grants.

    Returns ``(effective_tier, reason)`` where:
      - ``AUTO_ALLOW`` tools always auto-run.
      - ``HIGH_RISK`` tools ALWAYS remain ``HIGH_RISK`` (hard floor across all modes
        and never bypassed by ``allow_similar_for_task``).
      - Sensitive keyword matches ALWAYS escalate back to ``CONFIRM`` even in
        ``balanced`` / ``autonomous`` modes or with an allow-similar task grant.
    """
    name = str(tool_name or "").strip()
    arg_map = args if isinstance(args, dict) else {}
    base_tier = classify_tool(name, arg_map)

    if base_tier == AUTO_ALLOW:
        return AUTO_ALLOW, "auto_allow"
    if base_tier == HIGH_RISK:
        return HIGH_RISK, "high_risk_floor"

    sensitive_hit = find_sensitive_action_match(name, arg_map)
    if sensitive_hit is not None:
        return CONFIRM, f"sensitive_escalated:{sensitive_hit}"

    if allowed_similar_tools and name in allowed_similar_tools:
        return AUTO_ALLOW, "allow_similar_task_grant"

    eff_mode = normalize_autonomy_mode(autonomy_mode, default=AUTONOMY_STRICT)
    if eff_mode == AUTONOMY_AUTONOMOUS:
        return AUTO_ALLOW, "autonomy_autonomous"
    if eff_mode == AUTONOMY_BALANCED and name in BALANCED_AUTO_ALLOW_TOOLS:
        return AUTO_ALLOW, "autonomy_balanced"
    return CONFIRM, "confirm_required"


def _is_file_or_folder_tool(tool_name: str, arg_map: Dict[str, Any]) -> bool:
    if tool_name in _FILE_FOLDER_TOOLS:
        return True
    if any(k in arg_map and str(arg_map.get(k) or "").strip() for k in _FILE_ARG_KEYS):
        low = tool_name.lower()
        if any(tok in low for tok in ("file", "folder", "dir", "path", "export", "customize")):
            return True
    return False


def _detect_file_or_folder_noun(tool_name: str, arg_map: Dict[str, Any], target: str) -> str:
    if tool_name == "organize_folder":
        return "folder"
    if tool_name == "export_onshape_stl":
        return "file"
    for k in ("file_path", "filepath", "filename"):
        if str(arg_map.get(k) or "").strip():
            return "file"
    for k in ("folder_name", "folder_path", "folder", "directory", "dir"):
        if str(arg_map.get(k) or "").strip():
            return "folder"
    if Path(target).suffix:
        return "file"
    if "file" in tool_name.lower() and "folder" not in tool_name.lower():
        return "file"
    return "folder"


def _extract_file_folder_target(tool_name: str, arg_map: Dict[str, Any]) -> str:
    for key in _FILE_ARG_KEYS + ("query", "part_id", "onshape_url_or_did", "target"):
        val = str(arg_map.get(key) or "").strip()
        if val:
            return val
    if tool_name == "organize_folder":
        return "Downloads"
    if tool_name == "export_onshape_stl":
        return "export.stl"
    return "(unspecified target)"


def _format_uia_selector(arg_map: Dict[str, Any]) -> str:
    parts: List[str] = []
    for key in ("name", "auto_id", "control_type"):
        val = str(arg_map.get(key) or "").strip()
        if val:
            parts.append(f'{key}="{val}"')
    return ", ".join(parts) or "(unspecified control)"


def _truncate_preview(raw: Any, limit: int = 60) -> str:
    text = redact_secrets(" ".join(str(raw or "").split()))
    return (text[:limit] + "...") if len(text) > limit else text


def extract_target(tool_name: str, args: Optional[Dict[str, Any]] = None) -> str:
    """Extract the concise primary target string for display and auditing."""
    name = str(tool_name or "").strip()
    arg_map = args if isinstance(args, dict) else {}

    if _is_file_or_folder_tool(name, arg_map):
        return _extract_file_folder_target(name, arg_map)

    if name == "send_email":
        to_addr = str(arg_map.get("to_email") or arg_map.get("to") or "(unknown recipient)").strip()
        subj = str(arg_map.get("subject") or "").strip()
        return f"{to_addr} ({subj})" if subj else to_addr

    if name == "handle_incoming_call":
        act = str(arg_map.get("action") or "answer").strip()
        sms = str(arg_map.get("sms_reply") or "").strip()
        return f"{act}: {sms}" if sms else act

    if name == "browser_dom_action":
        act = str(arg_map.get("action") or "interact").strip()
        tgt = str(arg_map.get("target") or "").strip()
        txt = str(arg_map.get("text") or "").strip()
        detail = tgt or txt
        return f"{act} -> {detail}" if detail else act

    if name == "browser_navigate":
        return str(arg_map.get("url") or "").strip() or "(unspecified URL)"

    if name == "browser_wait_for":
        wait_txt = str(arg_map.get("text") or "").strip()
        if wait_txt:
            return _truncate_preview(wait_txt)
        wait_sec = arg_map.get("time_seconds")
        return f"{wait_sec}s" if wait_sec is not None else "browser wait"

    if name == "browser_click":
        elem = str(arg_map.get("element") or "").strip()
        ref = str(arg_map.get("ref") or "").strip()
        if elem and ref:
            return f"{elem} [ref={ref}]"
        return elem or (f"ref={ref}" if ref else "(unspecified element)")

    if name == "browser_type":
        elem = str(arg_map.get("element") or "").strip()
        ref = str(arg_map.get("ref") or "").strip()
        txt = _truncate_preview(arg_map.get("text") or "")
        loc = f"{elem} [ref={ref}]" if (elem and ref) else (elem or (f"ref={ref}" if ref else "input"))
        suffix = " (submit)" if arg_map.get("submit") else ""
        return f'{loc} text="{txt}"{suffix}'

    if name == "browser_press_key":
        key = str(arg_map.get("key") or "").strip()
        return f"key:{key}" if key else "(unspecified key)"

    if name == "uia_list_windows":
        return "visible windows"

    if name == "uia_inspect_window":
        return str(arg_map.get("title_re") or "").strip() or "(unspecified window)"

    if name == "uia_click_control":
        win = str(arg_map.get("title_re") or "(unspecified window)").strip()
        return f'window="{win}" ({_format_uia_selector(arg_map)})'

    if name == "uia_type_text":
        win = str(arg_map.get("title_re") or "(unspecified window)").strip()
        txt = _truncate_preview(arg_map.get("text") or "")
        return f'window="{win}" ({_format_uia_selector(arg_map)}) text="{txt}"'

    if name == "uia_send_keys":
        win = str(arg_map.get("title_re") or "(unspecified window)").strip()
        keys = _truncate_preview(arg_map.get("keys") or "")
        return f'window="{win}" keys="{keys}"'

    if name == "screen_capture":
        win = str(arg_map.get("window_title_re") or "").strip()
        return f'window="{win}"' if win else "primary monitor"

    if name == "screen_analyze":
        q = _truncate_preview(arg_map.get("question") or "(screen analysis)")
        win = str(arg_map.get("window_title_re") or "").strip()
        return f'window="{win}" "{q}"' if win else q

    if name == "screen_click_point":
        x_val = arg_map.get("x")
        y_val = arg_map.get("y")
        desc = _truncate_preview(arg_map.get("description") or "(unspecified target)")
        win = str(arg_map.get("window_title_re") or "").strip()
        base = f'({x_val}, {y_val}) "{desc}"'
        return f'{base} in "{win}"' if win else base

    if name == "execute_system_script":
        lang = str(arg_map.get("language") or "script").strip()
        code = " ".join(str(arg_map.get("code") or "").split())
        snippet = (code[:80] + "...") if len(code) > 80 else code
        return f"{lang}: {snippet}" if snippet else lang

    if name == "call_mcp_tool":
        srv = str(arg_map.get("server_name") or "").strip()
        mtool = str(arg_map.get("tool_name") or "").strip()
        if srv and mtool:
            return f"{srv}.{mtool}"
        return srv or mtool or name

    if name == "manage_daily_plan":
        act = str(arg_map.get("action") or "update").strip()
        detail = str(arg_map.get("task") or arg_map.get("time_slot") or "").strip()
        return f"{act}: {detail}" if detail else act

    if name == "list_or_delete_reminders":
        act = str(arg_map.get("action") or "list").strip()
        kw = str(arg_map.get("keyword_or_id") or "").strip()
        return f"{act}: {kw}" if kw else act

    for key in (
        "target",
        "query",
        "keyword_or_id",
        "procedure_id_or_query",
        "trigger_phrase",
        "setting_name",
        "title",
        "task",
        "key",
        "command",
        "value",
        "goal",
        "text",
        "first_target",
        "mode",
        "action",
    ):
        val = str(arg_map.get(key) or "").strip()
        if val:
            return (val[:120] + "...") if len(val) > 120 else val

    return name or "unknown"


def format_confirmation_prompt(tool_name: str, args: Optional[Dict[str, Any]] = None) -> str:
    """Generate a specific, plain-English confirmation question naming the exact target."""
    return redact_secrets(_format_confirmation_prompt_raw(tool_name, args))


def _format_confirmation_prompt_raw(tool_name: str, args: Optional[Dict[str, Any]] = None) -> str:
    name = str(tool_name or "").strip()
    arg_map = args if isinstance(args, dict) else {}

    if _is_file_or_folder_tool(name, arg_map):
        target = _extract_file_folder_target(name, arg_map)
        return f'Is "{target}" the file or folder you want to customize?'

    if name == "send_email":
        to_addr = str(arg_map.get("to_email") or arg_map.get("to") or "(unknown recipient)").strip()
        subj = str(arg_map.get("subject") or "(no subject)").strip()
        return f'Send an email to "{to_addr}" with subject "{subj}"?'

    if name == "handle_incoming_call":
        act = str(arg_map.get("action") or "answer").strip()
        sms = str(arg_map.get("sms_reply") or "").strip()
        if sms:
            return f'Perform incoming call action "{act}" with SMS reply "{sms}"?'
        return f'Perform incoming call action "{act}" on Phone Link?'

    if name == "browser_dom_action":
        act = str(arg_map.get("action") or "interact").strip()
        tgt = str(arg_map.get("target") or "").strip()
        txt = str(arg_map.get("text") or "").strip()
        if tgt and txt:
            return f'Execute browser action "{act}" on "{tgt}" with text "{txt}"?'
        if tgt:
            return f'Execute browser action "{act}" on "{tgt}"?'
        if txt:
            return f'Execute browser action "{act}" with text "{txt}"?'
        return f'Execute browser action "{act}" in Chrome?'

    if name == "browser_click":
        elem = str(arg_map.get("element") or "(unknown element)").strip()
        ref = str(arg_map.get("ref") or "").strip()
        ref_part = f" (ref={ref})" if ref else ""
        return f'Click browser element "{elem}"{ref_part}?'

    if name == "browser_type":
        elem = str(arg_map.get("element") or "(unknown element)").strip()
        ref = str(arg_map.get("ref") or "").strip()
        txt = _truncate_preview(arg_map.get("text") or "", limit=120)
        ref_part = f" (ref={ref})" if ref else ""
        submit_part = " and submit" if arg_map.get("submit") else ""
        return f'Type "{txt}" into browser element "{elem}"{ref_part}{submit_part}?'

    if name == "browser_press_key":
        key = str(arg_map.get("key") or "(unspecified key)").strip()
        return f'Press key "{key}" in the browser?'

    if name == "uia_click_control":
        win = str(arg_map.get("title_re") or "(unspecified window)").strip()
        return f'Click control ({_format_uia_selector(arg_map)}) in window matching "{win}"?'

    if name == "uia_type_text":
        win = str(arg_map.get("title_re") or "(unspecified window)").strip()
        txt = _truncate_preview(arg_map.get("text") or "", limit=120)
        return f'Type "{txt}" into control ({_format_uia_selector(arg_map)}) in window matching "{win}"?'

    if name == "uia_send_keys":
        win = str(arg_map.get("title_re") or "(unspecified window)").strip()
        keys = _truncate_preview(arg_map.get("keys") or "", limit=120)
        return f'Send keys "{keys}" to window matching "{win}"?'

    if name == "screen_click_point":
        x_val = arg_map.get("x")
        y_val = arg_map.get("y")
        desc = _truncate_preview(arg_map.get("description") or "(unspecified target)", limit=120)
        win = str(arg_map.get("window_title_re") or "").strip()
        prompt = f'Click screen point ({x_val}, {y_val}) \u2014 "{desc}"'
        return f'{prompt} (window: "{win}")' if win else prompt

    if name == "execute_system_script":
        lang = str(arg_map.get("language") or "system").strip()
        code = str(arg_map.get("code") or "").strip()
        preview = (code[:200] + "...") if len(code) > 200 else (code or "(empty script)")
        return f"Execute {lang} script? Preview: {preview}"

    target = extract_target(name, arg_map)
    if target and target != name:
        return redact_secrets(f'Allow "{name}" on target "{target}"?')
    return redact_secrets(f'Allow "{name}" to run?')


def format_spoken_prompt(
    tool_name: str,
    args: Optional[Dict[str, Any]] = None,
    tier: Optional[str] = None,
) -> str:
    """Generate a natural, concise spoken confirmation question naming the exact target."""
    return redact_secrets(_format_spoken_prompt_raw(tool_name, args, tier=tier))


def _format_spoken_prompt_raw(
    tool_name: str,
    args: Optional[Dict[str, Any]] = None,
    tier: Optional[str] = None,
) -> str:
    name = str(tool_name or "").strip()
    arg_map = args if isinstance(args, dict) else {}
    eff_tier = tier or classify_tool(name, arg_map)
    target = extract_target(name, arg_map)

    if eff_tier == HIGH_RISK:
        if name == "uia_send_keys":
            win = str(arg_map.get("title_re") or "target window").strip()
            keys = _truncate_preview(arg_map.get("keys") or "", limit=80)
            return (
                f'High risk action: send keys "{keys}" to window "{win}". '
                "Manual HUD approval is required, or say deny to cancel."
            )
        if name == "execute_system_script":
            lang = str(arg_map.get("language") or "system").strip()
            return (
                f"High risk action: execute a {lang} script on your computer. "
                "Manual HUD approval is required, or say deny to cancel."
            )
        if name == "forget_memory":
            return (
                f'High risk action: permanently delete memory matching "{target}". '
                "Manual HUD approval is required, or say deny to cancel."
            )
        if name in ("delete_macro", "delete_procedure") or (
            name in ("manage_daily_plan", "list_or_delete_reminders")
            and str(arg_map.get("action") or "").strip().lower() == "delete"
        ):
            return (
                f'High risk action: delete "{target}" using {name.replace("_", " ")}. '
                "Manual HUD approval is required, or say deny to cancel."
            )
        return (
            f'High risk action: run "{name or "unknown"}" on "{target}". '
            "Manual HUD approval is required, or say deny to cancel."
        )

    if _is_file_or_folder_tool(name, arg_map):
        noun = _detect_file_or_folder_noun(name, arg_map, target)
        return f'Is "{target}" the {noun} you want to make these changes to? Say approve or deny.'

    if name == "send_email":
        to_addr = str(arg_map.get("to_email") or arg_map.get("to") or "(unknown recipient)").strip()
        subj = str(arg_map.get("subject") or "(no subject)").strip()
        return f'Send email to "{to_addr}" about "{subj}"? Say approve or deny.'

    if name == "handle_incoming_call":
        act = str(arg_map.get("action") or "answer").strip()
        sms = str(arg_map.get("sms_reply") or "").strip()
        if sms:
            return f'Phone call action {act} with reply "{sms}". Say approve or deny.'
        return f'Phone call action {act}. Say approve or deny.'

    if name == "browser_dom_action":
        act = str(arg_map.get("action") or "interact").strip()
        tgt = str(arg_map.get("target") or "").strip()
        txt = str(arg_map.get("text") or "").strip()
        if tgt:
            return f'Browser action {act} on "{tgt}". Say approve or deny.'
        if txt:
            return f'Browser action {act} with text "{txt}". Say approve or deny.'
        return f"Browser action {act}. Say approve or deny."

    if name == "browser_click":
        elem = str(arg_map.get("element") or "element").strip()
        return f'Click browser element "{elem}". Say approve or deny.'

    if name == "browser_type":
        elem = str(arg_map.get("element") or "input").strip()
        txt = _truncate_preview(arg_map.get("text") or "")
        return f'Type "{txt}" into browser element "{elem}". Say approve or deny.'

    if name == "browser_press_key":
        key = str(arg_map.get("key") or "key").strip()
        return f'Press browser key "{key}". Say approve or deny.'

    if name == "uia_click_control":
        win = str(arg_map.get("title_re") or "window").strip()
        return f'Click control ({_format_uia_selector(arg_map)}) in "{win}". Say approve or deny.'

    if name == "uia_type_text":
        win = str(arg_map.get("title_re") or "window").strip()
        txt = _truncate_preview(arg_map.get("text") or "")
        return f'Type "{txt}" into "{win}". Say approve or deny.'

    if name == "screen_click_point":
        x_val = arg_map.get("x")
        y_val = arg_map.get("y")
        desc = _truncate_preview(arg_map.get("description") or "screen point", limit=80)
        return f'Click screen point {x_val}, {y_val} for "{desc}". Say approve or deny.'

    label = name.replace("_", " ") if name else "this action"
    if target and target != name:
        return f'Confirm {label} on "{target}". Say approve or deny.'
    return f"Confirm {label}. Say approve or deny."


def _format_batch_prompts(
    items: Sequence[Tuple[str, Dict[str, Any], str, str]],
    highest_tier: str,
) -> Tuple[str, str, str]:
    """Return (question, spoken_prompt, target_summary) for a multi-tool task batch."""
    parts = [f'{name} ("{tgt}")' for name, _args, _t, tgt in items]
    summary = "; ".join(f"{name}:{tgt}" for name, _args, _t, tgt in items)
    if len(parts) <= 3:
        desc = ", ".join(parts)
    else:
        desc = ", ".join(parts[:3]) + f", and {len(parts) - 3} more"

    question = f"Approve {len(items)} actions for this task: {desc}?"
    if highest_tier == HIGH_RISK:
        spoken = (
            f"High risk task requires {len(items)} actions: {', '.join(n.replace('_', ' ') for n, *_ in items[:3])}. "
            "Manual HUD approval is required, or say deny to cancel."
        )
    else:
        spoken = (
            f"This task needs {len(items)} actions: {', '.join(n.replace('_', ' ') for n, *_ in items[:3])}. "
            "Say approve or deny."
        )
    return question, spoken, summary


@dataclass(frozen=True)
class ApprovalDecision:
    approved: bool
    tier: str
    tool_name: str
    target: str
    question: str
    request_id: str
    reason: str
    source: str = "system"


@dataclass
class _PendingRequest:
    request_id: str
    tool_name: str
    tier: str
    target: str
    question: str
    done_event: threading.Event
    loop: Optional[asyncio.AbstractEventLoop] = None
    fut: Optional[asyncio.Future] = None
    approved: bool = False
    reason: str = "timeout"
    source: str = "timeout"
    logged: bool = False
    task_id: Optional[str] = None
    batch_items: Optional[List[Tuple[str, str, str]]] = None  # [(tool_name, tier, target), ...]


def make_denied_result(tool_name: str, decision: Optional[ApprovalDecision] = None) -> Dict[str, Any]:
    """Return a structured refusal payload so models acknowledge denial cleanly without retrying."""
    reason = decision.reason if decision is not None else "denied"
    tier = decision.tier if decision is not None else classify_tool(tool_name)
    return {
        "status": "denied",
        "execution_status": "denied",
        "tool": tool_name,
        "tier": tier,
        "reason": reason,
        "message": (
            f"User denied permission for {tool_name} ({reason}). "
            "Do not retry this action unless the user explicitly asks again."
        ),
    }


def _format_raw_args(args: Any) -> str:
    try:
        return json.dumps(args or {}, indent=2, ensure_ascii=False, default=str)
    except Exception:
        return str(args or {})


class PermissionBroker:
    """Central, fail-closed approval & task-grant broker across HUD and hands-free voice."""

    def __init__(
        self,
        core: Any = None,
        audit_log_path: Optional[Path] = None,
        default_timeout: float = 60.0,
        hud_connected_fn: Optional[Callable[[], bool]] = None,
        broadcast_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
        voice_active_fn: Optional[Callable[[], bool]] = None,
        tts_speak_fn: Optional[Callable[[str], Any]] = None,
        tts_stop_fn: Optional[Callable[[], Any]] = None,
        stt_listen_fn: Optional[Callable[[], str]] = None,
        tts_cooldown_sec: float = TTS_COOLDOWN_SEC,
        task_idle_timeout_sec: float = TASK_IDLE_TIMEOUT_SEC,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._core = core
        self._explicit_audit_path = Path(audit_log_path) if audit_log_path is not None else None
        self.default_timeout = max(0.05, float(default_timeout))
        self._hud_connected_fn = hud_connected_fn
        self._broadcast_fn = broadcast_fn
        self._voice_active_fn = voice_active_fn
        self._tts_speak_fn = tts_speak_fn
        self._tts_stop_fn = tts_stop_fn
        self._stt_listen_fn = stt_listen_fn
        self.tts_cooldown_sec = max(0.0, float(tts_cooldown_sec))
        self.task_idle_timeout_sec = max(1.0, float(task_idle_timeout_sec))
        self._clock = clock_fn

        self._lock = threading.Lock()
        self._audit_lock = threading.Lock()
        self._tts_lock = threading.Lock()
        self._pending: Dict[str, _PendingRequest] = {}
        self._tts_playing: bool = False
        self._tts_cooldown_until: float = 0.0
        self._last_tts_thread: Optional[threading.Thread] = None

        self._active_task_id: Optional[str] = None
        self._task_started_at: float = 0.0
        self._task_grants: Dict[str, Dict[str, Any]] = {}

    def attach_core(self, core: Any) -> None:
        self._core = core

    def begin_task(self, task_id: Optional[str] = None) -> str:
        """Start a fresh task scope and revoke any previous task permission grants."""
        tid = str(task_id or "").strip() or f"task_{secrets.token_urlsafe(8)}"
        with self._lock:
            self._task_grants.clear()
            self._active_task_id = tid
            self._task_started_at = self._clock()
        return tid

    def end_task(self, task_id: Optional[str] = None) -> None:
        """Clear task-scoped permission grant when a turn/task finishes."""
        with self._lock:
            if task_id is None or str(task_id) == self._active_task_id:
                self._active_task_id = None
                self._task_started_at = 0.0
                self._task_grants.clear()
            else:
                self._task_grants.pop(str(task_id), None)

    def get_active_task_id(self) -> Optional[str]:
        with self._lock:
            return self._active_task_id

    def _effective_task_id(self, task_id: Optional[str]) -> Optional[str]:
        if task_id is not None and str(task_id).strip():
            return str(task_id).strip()
        with self._lock:
            return self._active_task_id

    def _check_and_refresh_task_grant(self, task_id: Optional[str], required_tier: str) -> bool:
        if not task_id:
            return False
        with self._lock:
            grant = self._task_grants.get(task_id)
            if not grant or not grant.get("granted"):
                return False
            now = self._clock()
            if (now - float(grant.get("last_used", 0.0))) > self.task_idle_timeout_sec:
                self._task_grants.pop(task_id, None)
                if self._active_task_id == task_id:
                    self._active_task_id = None
                    self._task_started_at = 0.0
                return False
            if required_tier == HIGH_RISK:
                return False
            if grant.get("tier_cap") != CONFIRM:
                return False
            grant["last_used"] = now
            return True

    def _store_task_grant(self, task_id: Optional[str], tier_cap: str) -> None:
        # Hard security cap: NEVER cache HIGH_RISK task-wide grants.
        if not task_id or tier_cap == HIGH_RISK:
            return
        now = self._clock()
        with self._lock:
            self._task_grants[task_id] = {
                "granted": True,
                "tier_cap": CONFIRM,
                "granted_at": now,
                "last_used": now,
            }

    def _get_audit_log_path(self) -> Path:
        if self._explicit_audit_path is not None:
            return self._explicit_audit_path
        override = os.environ.get("JARVIS_DATA_DIR", "").strip()
        if override:
            return Path(override) / "audit_log.jsonl"
        return paths.DATA_DIR / "audit_log.jsonl"

    def is_hud_connected(self) -> bool:
        if self._hud_connected_fn is not None:
            try:
                return bool(self._hud_connected_fn())
            except Exception:
                return False
        if self._core is None:
            return False
        t_clients = getattr(self._core, "telemetry_ws_clients", None) or ()
        w_clients = getattr(self._core, "ws_clients", None) or ()
        return bool(len(t_clients) > 0 or len(w_clients) > 0)

    def is_voice_active(self) -> bool:
        """Return True only when an unmuted voice pipeline (TTS + STT listener) is actively listening."""
        if self._voice_active_fn is not None:
            try:
                return bool(self._voice_active_fn())
            except Exception:
                return False
        if self._core is None:
            return False
        if getattr(self._core, "muted", False):
            return False
        checker = getattr(self._core, "is_voice_approval_active", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                return False
        return bool(
            getattr(self._core, "live_active", False)
            or getattr(self._core, "voice_listener_active", False)
        )

    def has_pending_approval(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def get_active_pending_id(self) -> Optional[str]:
        with self._lock:
            req = next(iter(self._pending.values()), None)
            return req.request_id if req is not None else None

    def is_tts_cooldown_active(self) -> bool:
        """Return True while prompt TTS is playing or within post-TTS cooldown."""
        return bool(self._tts_playing or self._clock() < self._tts_cooldown_until)

    def is_mic_suppressed(self) -> bool:
        """Return True when audio_gate should suppress capture during approval TTS/cooldown."""
        return self.is_tts_cooldown_active()

    def is_live_mic_paused(self) -> bool:
        """Pause Gemini Live realtime mic streaming whenever any approval is pending or TTS plays."""
        return bool(self.has_pending_approval() or self.is_tts_cooldown_active())

    def wait_for_tts(self, timeout: float = 2.0) -> None:
        """Wait for any spawned approval TTS thread to finish (primarily for test determinism)."""
        th = self._last_tts_thread
        if th is not None and th.is_alive():
            th.join(timeout=timeout)

    def _should_use_tts(self) -> bool:
        return self._tts_speak_fn is not None or self.is_voice_active()

    def _flush_core_mic_queue(self) -> None:
        if self._core is None:
            return
        q = getattr(self._core, "mic_queue", None)
        if q is None:
            return
        while True:
            try:
                q.get_nowait()
            except Exception:
                break

    def _stop_tts(self) -> None:
        if self._tts_stop_fn is not None:
            try:
                self._tts_stop_fn()
            except Exception:
                pass
        if self._core is not None:
            pocket = getattr(self._core, "_pocket_tts", None)
            if pocket is not None and hasattr(pocket, "stop_speaking"):
                try:
                    pocket.stop_speaking()
                except Exception:
                    pass
            stopper = getattr(self._core, "stop_speaking", None)
            if callable(stopper):
                try:
                    stopper()
                except Exception:
                    pass

    def _speak_blocking(self, text: str) -> None:
        msg = str(text or "").strip()
        if not msg:
            return
        with self._tts_lock:
            self._tts_playing = True
            self._flush_core_mic_queue()
            try:
                if self._tts_speak_fn is not None:
                    res = self._tts_speak_fn(msg)
                    if inspect.isawaitable(res):
                        try:
                            asyncio.run(res)
                        except RuntimeError:
                            pass
                    return
                if self._core is not None and callable(getattr(self._core, "_get_offline_tts", None)):
                    tts = self._core._get_offline_tts()
                    voice = "alba"
                    if isinstance(getattr(self._core, "settings", None), dict):
                        voice = str(self._core.settings.get("offline_tts_voice") or "alba")
                    tts.speak(
                        msg,
                        voice=voice,
                        on_speaking_change=getattr(self._core, "_on_offline_tts_state", None),
                    )
                    return
                from jarvis.voice.voice_offline import OfflineTTS
                OfflineTTS().speak(msg)
            except Exception as exc:
                _LOG.warning("Approval TTS playback warning: %s", exc)
            finally:
                self._flush_core_mic_queue()
                self._tts_cooldown_until = self._clock() + self.tts_cooldown_sec
                self._tts_playing = False

    def _spawn_speech(self, text: str, *, after_cb: Optional[Callable[[], None]] = None) -> None:
        if not self._should_use_tts():
            if after_cb is not None:
                after_cb()
            return
        self._tts_playing = True

        def _runner() -> None:
            try:
                self._speak_blocking(text)
            finally:
                if after_cb is not None:
                    after_cb()

        t = threading.Thread(target=_runner, daemon=True, name="approval-tts")
        self._last_tts_thread = t
        t.start()

    def _has_pending(self, request_id: str) -> bool:
        with self._lock:
            return request_id in self._pending

    def _run_offline_stt_approval_loop(self, request_id: str) -> None:
        """Listen exclusively for voice approval/denial using OfflineSTT (works in Live & Offline)."""
        while self._has_pending(request_id):
            if getattr(self._core, "muted", False):
                return
            if self.is_tts_cooldown_active():
                time.sleep(0.04)
                continue

            transcript = ""
            try:
                if self._stt_listen_fn is not None:
                    transcript = str(self._stt_listen_fn() or "").strip()
                elif self._core is not None and callable(getattr(self._core, "_get_offline_stt", None)):
                    stt = self._core._get_offline_stt()
                    stt_model = "base.en"
                    if isinstance(getattr(self._core, "settings", None), dict):
                        stt_model = str(self._core.settings.get("offline_stt_model") or "base.en")
                    transcript = str(
                        stt.listen_and_transcribe(
                            model_size=stt_model,
                            max_seconds=4.0,
                            silence_sec=0.7,
                            min_speech_sec=0.25,
                        )
                        or ""
                    ).strip()
                else:
                    return
            except Exception as exc:
                _LOG.warning("Approval STT listen warning: %s", exc)
                return

            if not self._has_pending(request_id):
                return
            if transcript:
                self.handle_voice_transcript(transcript)

    def _maybe_start_offline_stt_listener(self, request_id: str) -> None:
        # Run OfflineSTT approval listener even when live_active=True (Gemini mic is paused!)
        can_stt = (
            self._stt_listen_fn is not None
            or (
                self._core is not None
                and getattr(self._core, "voice_listener_active", False)
                and callable(getattr(self._core, "_get_offline_stt", None))
            )
        )
        if not can_stt:
            return
        t = threading.Thread(
            target=self._run_offline_stt_approval_loop,
            args=(request_id,),
            daemon=True,
            name="approval-stt",
        )
        t.start()

    def _write_audit_entry(
        self,
        *,
        tool_name: str,
        tier: str,
        target: str,
        approved: bool,
        reason: str,
        request_id: str,
        source: str,
        task_id: Optional[str] = None,
    ) -> None:
        entry = {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "request_id": request_id,
            "task_id": task_id or "",
            "tool_name": tool_name,
            "tier": tier,
            "target": redact_secrets(target)[:220],
            "approved": bool(approved),
            "reason": reason,
            "source": source,
        }
        log_path = self._get_audit_log_path()
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            with self._audit_lock:
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(line)
        except Exception as exc:
            _LOG.error("Failed to write permission audit log %s: %s", log_path, exc)

    def _schedule_broadcast(self, payload: Dict[str, Any]) -> None:
        if self._broadcast_fn is not None:
            try:
                res = self._broadcast_fn(payload)
                if inspect.isawaitable(res):
                    target_loop = self._find_active_loop()
                    if target_loop is not None and target_loop.is_running():
                        try:
                            running_here = asyncio.get_running_loop()
                        except RuntimeError:
                            running_here = None
                        if running_here is target_loop:
                            target_loop.create_task(res)
                        else:
                            asyncio.run_coroutine_threadsafe(res, target_loop)
                    else:
                        asyncio.run(res)
            except Exception:
                pass
            return

        target_loop = self._find_active_loop()
        if target_loop is not None and target_loop.is_running():
            try:
                running_here = asyncio.get_running_loop()
            except RuntimeError:
                running_here = None
            if running_here is target_loop:
                target_loop.create_task(self._dispatch_async(payload))
            else:
                asyncio.run_coroutine_threadsafe(self._dispatch_async(payload), target_loop)

    def _find_active_loop(self) -> Optional[asyncio.AbstractEventLoop]:
        if self._core is None:
            return None
        core_loop = getattr(self._core, "loop", None)
        if core_loop is not None and core_loop.is_running():
            return core_loop
        for attr in ("telemetry_ws_clients", "ws_clients"):
            for ws in list(getattr(self._core, attr, None) or ()):
                ws_loop = getattr(ws, "_jarvis_loop", None)
                if ws_loop is not None and ws_loop.is_running():
                    return ws_loop
        return None

    def _finalize_pending(
        self,
        request_id: str,
        approved: bool,
        reason: str,
        *,
        source: str = "system",
        speak_feedback: bool = False,
    ) -> Optional[_PendingRequest]:
        with self._lock:
            pending = self._pending.pop(request_id, None)
            if pending is None:
                return None
            pending.approved = bool(approved)
            pending.reason = reason
            pending.source = source
            should_log = not pending.logged
            pending.logged = True

        if bool(approved) and pending.task_id and pending.tier == CONFIRM:
            self._store_task_grant(pending.task_id, pending.tier)

        if should_log:
            if pending.batch_items:
                for idx, (b_tool, b_tier, b_target) in enumerate(pending.batch_items):
                    item_source = source if (idx == 0 or not approved) else "task_grant"
                    item_reason = reason if (idx == 0 or not approved) else "task_grant"
                    self._write_audit_entry(
                        tool_name=b_tool,
                        tier=b_tier,
                        target=b_target,
                        approved=bool(approved),
                        reason=item_reason,
                        request_id=pending.request_id,
                        source=item_source,
                        task_id=pending.task_id,
                    )
            else:
                self._write_audit_entry(
                    tool_name=pending.tool_name,
                    tier=pending.tier,
                    target=pending.target,
                    approved=bool(approved),
                    reason=reason,
                    request_id=pending.request_id,
                    source=source,
                    task_id=pending.task_id,
                )

        if source in ("hud", "voice"):
            self._stop_tts()
            self._flush_core_mic_queue()

        pending.done_event.set()
        if pending.fut is not None and pending.loop is not None:
            try:
                running_loop = None
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    running_loop = None
                if running_loop is pending.loop:
                    if not pending.fut.done():
                        pending.fut.set_result(bool(approved))
                elif not pending.loop.is_closed():
                    pending.loop.call_soon_threadsafe(
                        lambda f=pending.fut, val=bool(approved): (not f.done()) and f.set_result(val)
                    )
            except Exception:
                pass

        self._schedule_broadcast(
            {
                "type": "approval_resolved",
                "request_id": pending.request_id,
                "tool_name": pending.tool_name,
                "approved": bool(approved),
                "reason": reason,
                "source": source,
            }
        )

        if speak_feedback and self._should_use_tts():
            self._spawn_speech("Approved, working on it." if approved else "Cancelled.")

        return pending

    def resolve_approval(
        self,
        request_id: str,
        approved: bool,
        reason: str = "",
        source: str = "hud",
    ) -> bool:
        """Resolve a pending approval request (first wins; late duplicates ignored safely)."""
        req_id = str(request_id or "").strip()
        if not req_id:
            return False
        ok = approved is True
        norm_source = str(source or "hud").strip().lower()
        if ok and norm_source == "voice":
            with self._lock:
                pending = self._pending.get(req_id)
                if pending is not None and pending.tier == HIGH_RISK:
                    _LOG.warning(
                        "Rejected voice approval attempt for HIGH_RISK tool '%s' (%s).",
                        pending.tool_name,
                        req_id,
                    )
                    return False
        eff_reason = reason or ("user_approved" if ok else "user_denied")
        speak_feedback = norm_source == "voice"
        return (
            self._finalize_pending(
                req_id,
                ok,
                eff_reason,
                source=source,
                speak_feedback=speak_feedback,
            )
            is not None
        )

    def handle_voice_transcript(self, text: str) -> bool:
        """Deterministically intercept spoken approval/denial transcripts while a request is pending.

        Returns True when the transcript was consumed for a pending approval decision (or high-risk
        block notice), False when no approval is pending or the utterance should pass to normal handling.
        """
        with self._lock:
            pending = next(iter(self._pending.values()), None)

        if pending is None:
            return False

        # Echo protection: ignore spoken transcripts captured while TTS is speaking or cooling down
        if self.is_tts_cooldown_active():
            return False

        decision = parse_voice_decision(text)
        if decision is None:
            return False

        if decision == "deny":
            self.resolve_approval(
                pending.request_id,
                approved=False,
                reason="user_denied",
                source="voice",
            )
            return True

        # decision == "approve"
        if pending.tier == HIGH_RISK:
            self._spawn_speech("High risk action requires manual HUD approval, or say deny to cancel.")
            return True
        self.resolve_approval(
            pending.request_id,
            approved=True,
            reason="user_approved",
            source="voice",
        )
        return True

    def cancel_pending_on_disconnect(self, reason: str = "hud_disconnected") -> int:
        """Fail-closed deny all queued/active approvals if no authenticated HUD remains connected."""
        with self._lock:
            ids = list(self._pending.keys())
        cancelled = 0
        for req_id in ids:
            if self._finalize_pending(req_id, False, reason, source="hud") is not None:
                cancelled += 1
        return cancelled

    def _build_payload(
        self,
        *,
        request_id: str,
        tier: str,
        tool_name: str,
        question: str,
        spoken_prompt: str,
        target: str,
        raw_args: Any,
        timeout_sec: float,
    ) -> Dict[str, Any]:
        return {
            "type": "approval_request",
            "request_id": request_id,
            "tier": tier,
            "tool_name": tool_name,
            "question": redact_secrets(question),
            "spoken_prompt": redact_secrets(spoken_prompt),
            "target": redact_secrets(target),
            "raw_args": redact_secrets(_format_raw_args(raw_args)),
            "timeout_sec": round(float(timeout_sec), 2),
        }

    async def _dispatch_async(self, payload: Dict[str, Any]) -> bool:
        if self._broadcast_fn is not None:
            res = self._broadcast_fn(payload)
            if inspect.isawaitable(res):
                await res
            return True

        if self._core is None:
            return False

        sent = 0
        for attr in ("telemetry_ws_clients", "ws_clients"):
            client_set = getattr(self._core, attr, None)
            if not client_set:
                continue
            dead = []
            for ws in list(client_set):
                try:
                    lock = getattr(ws, "_jarvis_send_lock", None)
                    if lock is not None:
                        async with lock:
                            await ws.send_json(payload)
                    else:
                        await ws.send_json(payload)
                    sent += 1
                except Exception:
                    dead.append(ws)
            for ws in dead:
                client_set.discard(ws)
        return sent > 0

    def _dispatch_sync(self, payload: Dict[str, Any]) -> bool:
        if self._broadcast_fn is not None:
            res = self._broadcast_fn(payload)
            if inspect.isawaitable(res):
                loop = getattr(self._core, "loop", None)
                if loop is not None and loop.is_running():
                    asyncio.run_coroutine_threadsafe(res, loop).result(timeout=5.0)
                else:
                    asyncio.run(res)
            return True

        if self._core is None:
            return False

        loop = getattr(self._core, "loop", None)
        if loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._dispatch_async(payload), loop)
            return bool(fut.result(timeout=5.0))

        try:
            return bool(asyncio.run(self._dispatch_async(payload)))
        except RuntimeError:
            return False

    async def request_approval(
        self,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        task_id: Optional[str] = None,
    ) -> ApprovalDecision:
        """Evaluate tool policy asynchronously and await user decision via HUD and/or voice."""
        name = str(tool_name or "").strip()
        arg_map = dict(args) if isinstance(args, dict) else {}
        tier = classify_tool(name, arg_map)
        target = extract_target(name, arg_map)
        question = format_confirmation_prompt(name, arg_map)
        spoken_prompt = format_spoken_prompt(name, arg_map, tier=tier)
        eff_task_id = self._effective_task_id(task_id)

        if tier == AUTO_ALLOW:
            return ApprovalDecision(
                approved=True,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id="",
                reason="auto_allow",
                source="auto",
            )

        if self._check_and_refresh_task_grant(eff_task_id, tier):
            grant_id = f"tg_{secrets.token_urlsafe(8)}"
            self._write_audit_entry(
                tool_name=name,
                tier=tier,
                target=target,
                approved=True,
                reason="task_grant",
                request_id=grant_id,
                source="task_grant",
                task_id=eff_task_id,
            )
            return ApprovalDecision(
                approved=True,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=grant_id,
                reason="task_grant",
                source="task_grant",
            )

        request_id = f"apr_{secrets.token_urlsafe(12)}"
        tout = self.default_timeout if timeout is None else max(0.05, float(timeout))
        hud_ok = self.is_hud_connected()
        voice_ok = self.is_voice_active()

        if not hud_ok and not voice_ok:
            self._write_audit_entry(
                tool_name=name,
                tier=tier,
                target=target,
                approved=False,
                reason="no_hud_connected",
                request_id=request_id,
                source="system",
                task_id=eff_task_id,
            )
            return ApprovalDecision(
                approved=False,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=request_id,
                reason="no_hud_connected",
                source="system",
            )

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        pending = _PendingRequest(
            request_id=request_id,
            tool_name=name,
            tier=tier,
            target=target,
            question=question,
            done_event=threading.Event(),
            loop=loop,
            fut=fut,
            task_id=eff_task_id,
        )
        with self._lock:
            self._pending[request_id] = pending

        payload = self._build_payload(
            request_id=request_id,
            tier=tier,
            tool_name=name,
            question=question,
            spoken_prompt=spoken_prompt,
            target=target,
            raw_args=arg_map,
            timeout_sec=tout,
        )
        delivered = False
        if hud_ok:
            try:
                delivered = await self._dispatch_async(payload)
            except Exception as exc:
                _LOG.error("Failed broadcasting approval request %s: %s", request_id, exc)
                delivered = False

        if not delivered and not voice_ok:
            self._finalize_pending(request_id, False, "hud_dispatch_failed", source="hud")
            return ApprovalDecision(
                approved=False,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=request_id,
                reason="hud_dispatch_failed",
                source="hud",
            )

        self._spawn_speech(
            spoken_prompt,
            after_cb=lambda rid=request_id: self._maybe_start_offline_stt_listener(rid),
        )

        try:
            await asyncio.wait_for(fut, timeout=tout)
        except asyncio.TimeoutError:
            self._finalize_pending(request_id, False, "timeout", source="timeout")
        except asyncio.CancelledError:
            self._finalize_pending(request_id, False, "cancelled", source="system")
            raise

        return ApprovalDecision(
            approved=pending.approved,
            tier=tier,
            tool_name=name,
            target=target,
            question=question,
            request_id=request_id,
            reason=pending.reason,
            source=pending.source,
        )

    def request_approval_sync(
        self,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        task_id: Optional[str] = None,
    ) -> ApprovalDecision:
        """Synchronous worker-thread entry point for PermissionBroker approval."""
        name = str(tool_name or "").strip()
        arg_map = dict(args) if isinstance(args, dict) else {}
        tier = classify_tool(name, arg_map)
        target = extract_target(name, arg_map)
        question = format_confirmation_prompt(name, arg_map)
        spoken_prompt = format_spoken_prompt(name, arg_map, tier=tier)
        eff_task_id = self._effective_task_id(task_id)

        if tier == AUTO_ALLOW:
            return ApprovalDecision(
                approved=True,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id="",
                reason="auto_allow",
                source="auto",
            )

        if self._check_and_refresh_task_grant(eff_task_id, tier):
            grant_id = f"tg_{secrets.token_urlsafe(8)}"
            self._write_audit_entry(
                tool_name=name,
                tier=tier,
                target=target,
                approved=True,
                reason="task_grant",
                request_id=grant_id,
                source="task_grant",
                task_id=eff_task_id,
            )
            return ApprovalDecision(
                approved=True,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=grant_id,
                reason="task_grant",
                source="task_grant",
            )

        tout = self.default_timeout if timeout is None else max(0.05, float(timeout))
        core_loop = self._find_active_loop()
        if core_loop is not None and core_loop.is_running():
            try:
                running_here = asyncio.get_running_loop()
            except RuntimeError:
                running_here = None
            if running_here is not core_loop:
                fut = asyncio.run_coroutine_threadsafe(
                    self.request_approval(name, arg_map, timeout=tout, task_id=eff_task_id),
                    core_loop,
                )
                return fut.result(timeout=tout + 5.0)

        request_id = f"apr_{secrets.token_urlsafe(12)}"
        hud_ok = self.is_hud_connected()
        voice_ok = self.is_voice_active()

        if not hud_ok and not voice_ok:
            self._write_audit_entry(
                tool_name=name,
                tier=tier,
                target=target,
                approved=False,
                reason="no_hud_connected",
                request_id=request_id,
                source="system",
                task_id=eff_task_id,
            )
            return ApprovalDecision(
                approved=False,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=request_id,
                reason="no_hud_connected",
                source="system",
            )

        pending = _PendingRequest(
            request_id=request_id,
            tool_name=name,
            tier=tier,
            target=target,
            question=question,
            done_event=threading.Event(),
            task_id=eff_task_id,
        )
        with self._lock:
            self._pending[request_id] = pending

        payload = self._build_payload(
            request_id=request_id,
            tier=tier,
            tool_name=name,
            question=question,
            spoken_prompt=spoken_prompt,
            target=target,
            raw_args=arg_map,
            timeout_sec=tout,
        )
        delivered = False
        if hud_ok:
            try:
                delivered = self._dispatch_sync(payload)
            except Exception as exc:
                _LOG.error("Failed broadcasting sync approval request %s: %s", request_id, exc)
                delivered = False

        if not delivered and not voice_ok:
            self._finalize_pending(request_id, False, "hud_dispatch_failed", source="hud")
            return ApprovalDecision(
                approved=False,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=request_id,
                reason="hud_dispatch_failed",
                source="hud",
            )

        self._spawn_speech(
            spoken_prompt,
            after_cb=lambda rid=request_id: self._maybe_start_offline_stt_listener(rid),
        )

        completed = pending.done_event.wait(timeout=tout)
        if not completed:
            self._finalize_pending(request_id, False, "timeout", source="timeout")

        return ApprovalDecision(
            approved=pending.approved,
            tier=tier,
            tool_name=name,
            target=target,
            question=question,
            request_id=request_id,
            reason=pending.reason,
            source=pending.source,
        )

    async def request_batch_approval(
        self,
        calls: Sequence[Tuple[str, Dict[str, Any]]],
        timeout: Optional[float] = None,
        task_id: Optional[str] = None,
    ) -> List[ApprovalDecision]:
        """Consolidate all unapproved gated calls in one batch into a single approval prompt."""
        eff_task_id = self._effective_task_id(task_id)
        normalized: List[Tuple[str, Dict[str, Any], str, str, str]] = []
        results: Dict[int, ApprovalDecision] = {}
        gated_indices: List[int] = []

        for idx, (raw_name, raw_args) in enumerate(calls):
            name = str(raw_name or "").strip()
            arg_map = dict(raw_args) if isinstance(raw_args, dict) else {}
            tier = classify_tool(name, arg_map)
            target = extract_target(name, arg_map)
            question = format_confirmation_prompt(name, arg_map)
            normalized.append((name, arg_map, tier, target, question))

            if tier == AUTO_ALLOW:
                results[idx] = ApprovalDecision(
                    approved=True,
                    tier=tier,
                    tool_name=name,
                    target=target,
                    question=question,
                    request_id="",
                    reason="auto_allow",
                    source="auto",
                )
            elif self._check_and_refresh_task_grant(eff_task_id, tier):
                grant_id = f"tg_{secrets.token_urlsafe(8)}"
                self._write_audit_entry(
                    tool_name=name,
                    tier=tier,
                    target=target,
                    approved=True,
                    reason="task_grant",
                    request_id=grant_id,
                    source="task_grant",
                    task_id=eff_task_id,
                )
                results[idx] = ApprovalDecision(
                    approved=True,
                    tier=tier,
                    tool_name=name,
                    target=target,
                    question=question,
                    request_id=grant_id,
                    reason="task_grant",
                    source="task_grant",
                )
            else:
                gated_indices.append(idx)

        if not gated_indices:
            return [results[i] for i in range(len(calls))]

        if len(gated_indices) == 1:
            gidx = gated_indices[0]
            name, arg_map, _t, _tgt, _q = normalized[gidx]
            results[gidx] = await self.request_approval(
                name,
                arg_map,
                timeout=timeout,
                task_id=eff_task_id,
            )
            return [results[i] for i in range(len(calls))]

        # Consolidated prompt covering all gated calls in the batch
        batch_items = [
            (normalized[i][0], normalized[i][1], normalized[i][2], normalized[i][3])
            for i in gated_indices
        ]
        highest_tier = HIGH_RISK if any(item[2] == HIGH_RISK for item in batch_items) else CONFIRM
        question, spoken_prompt, summary = _format_batch_prompts(batch_items, highest_tier)

        request_id = f"apr_{secrets.token_urlsafe(12)}"
        tout = self.default_timeout if timeout is None else max(0.05, float(timeout))
        hud_ok = self.is_hud_connected()
        voice_ok = self.is_voice_active()

        if not hud_ok and not voice_ok:
            for item_name, _a, item_tier, item_tgt in batch_items:
                self._write_audit_entry(
                    tool_name=item_name,
                    tier=item_tier,
                    target=item_tgt,
                    approved=False,
                    reason="no_hud_connected",
                    request_id=request_id,
                    source="system",
                    task_id=eff_task_id,
                )
            for gidx in gated_indices:
                name, _a, tier, target, q = normalized[gidx]
                results[gidx] = ApprovalDecision(
                    approved=False,
                    tier=tier,
                    tool_name=name,
                    target=target,
                    question=q,
                    request_id=request_id,
                    reason="no_hud_connected",
                    source="system",
                )
            return [results[i] for i in range(len(calls))]

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        pending = _PendingRequest(
            request_id=request_id,
            tool_name=f"batch ({len(batch_items)} actions)",
            tier=highest_tier,
            target=summary,
            question=question,
            done_event=threading.Event(),
            loop=loop,
            fut=fut,
            task_id=eff_task_id,
            batch_items=[(item[0], item[2], item[3]) for item in batch_items],
        )
        with self._lock:
            self._pending[request_id] = pending

        payload = self._build_payload(
            request_id=request_id,
            tier=highest_tier,
            tool_name=pending.tool_name,
            question=question,
            spoken_prompt=spoken_prompt,
            target=summary,
            raw_args=[{"tool": item[0], "args": item[1]} for item in batch_items],
            timeout_sec=tout,
        )
        delivered = False
        if hud_ok:
            try:
                delivered = await self._dispatch_async(payload)
            except Exception as exc:
                _LOG.error("Failed broadcasting batch approval %s: %s", request_id, exc)
                delivered = False

        if not delivered and not voice_ok:
            self._finalize_pending(request_id, False, "hud_dispatch_failed", source="hud")
            for gidx in gated_indices:
                name, _a, tier, target, q = normalized[gidx]
                results[gidx] = ApprovalDecision(
                    approved=False,
                    tier=tier,
                    tool_name=name,
                    target=target,
                    question=q,
                    request_id=request_id,
                    reason="hud_dispatch_failed",
                    source="hud",
                )
            return [results[i] for i in range(len(calls))]

        self._spawn_speech(
            spoken_prompt,
            after_cb=lambda rid=request_id: self._maybe_start_offline_stt_listener(rid),
        )

        try:
            await asyncio.wait_for(fut, timeout=tout)
        except asyncio.TimeoutError:
            self._finalize_pending(request_id, False, "timeout", source="timeout")
        except asyncio.CancelledError:
            self._finalize_pending(request_id, False, "cancelled", source="system")
            raise

        for pos, gidx in enumerate(gated_indices):
            name, _a, tier, target, q = normalized[gidx]
            src = pending.source if (pos == 0 or not pending.approved) else "task_grant"
            rsn = pending.reason if (pos == 0 or not pending.approved) else "task_grant"
            results[gidx] = ApprovalDecision(
                approved=pending.approved,
                tier=tier,
                tool_name=name,
                target=target,
                question=q,
                request_id=request_id,
                reason=rsn,
                source=src,
            )
        return [results[i] for i in range(len(calls))]

    def request_batch_approval_sync(
        self,
        calls: Sequence[Tuple[str, Dict[str, Any]]],
        timeout: Optional[float] = None,
        task_id: Optional[str] = None,
    ) -> List[ApprovalDecision]:
        """Synchronous worker-thread entry point for batch-consolidated approval."""
        eff_task_id = self._effective_task_id(task_id)
        core_loop = self._find_active_loop()
        tout = self.default_timeout if timeout is None else max(0.05, float(timeout))
        if core_loop is not None and core_loop.is_running():
            try:
                running_here = asyncio.get_running_loop()
            except RuntimeError:
                running_here = None
            if running_here is not core_loop:
                fut = asyncio.run_coroutine_threadsafe(
                    self.request_batch_approval(calls, timeout=tout, task_id=eff_task_id),
                    core_loop,
                )
                return fut.result(timeout=tout + 5.0)
        return asyncio.run(self.request_batch_approval(calls, timeout=tout, task_id=eff_task_id))


_BROKER_LOCK = threading.Lock()
_DEFAULT_BROKER: Optional[PermissionBroker] = None


def get_permission_broker() -> PermissionBroker:
    """Return the process-wide fail-closed PermissionBroker singleton."""
    global _DEFAULT_BROKER
    with _BROKER_LOCK:
        if _DEFAULT_BROKER is None:
            _DEFAULT_BROKER = PermissionBroker()
        return _DEFAULT_BROKER


def set_permission_broker(broker: Optional[PermissionBroker]) -> None:
    """Install or clear the process-wide PermissionBroker singleton."""
    global _DEFAULT_BROKER
    with _BROKER_LOCK:
        _DEFAULT_BROKER = broker


__all__ = [
    "AUTO_ALLOW",
    "CONFIRM",
    "HIGH_RISK",
    "VALID_TIERS",
    "TTS_COOLDOWN_SEC",
    "TASK_IDLE_TIMEOUT_SEC",
    "TOOL_RISK_TIERS",
    "ApprovalDecision",
    "PermissionBroker",
    "classify_tool",
    "extract_target",
    "format_confirmation_prompt",
    "format_spoken_prompt",
    "parse_voice_decision",
    "make_denied_result",
    "get_permission_broker",
    "set_permission_broker",
]
