"""Deterministic behavioral router, utterance safety gates, and tool target validators.

Used both at runtime (pre-execution target validation, uniform failure detection,
and safe intent guards) and by the offline behavioral accuracy eval suite.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from jarvis.voice.stt_filter import filter_stt_transcript

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_VAGUE_TARGETS = frozenset({
    "",
    "it",
    "this",
    "that",
    "these",
    "those",
    "something",
    "anything",
    "everything",
    "stuff",
    "things",
    "unknown",
    "none",
    "null",
    "n/a",
    "na",
    "placeholder",
    "that file",
    "this file",
    "the file",
    "a file",
    "file",
    "that folder",
    "this folder",
    "the folder",
    "a folder",
    "folder",
    "that document",
    "this document",
    "the document",
    "that doc",
    "the doc",
    "that email",
    "this email",
    "the email",
    "that message",
    "the message",
    "that person",
    "this person",
    "him",
    "her",
    "them",
    "someone",
    "anyone",
    "recipient",
    "that app",
    "this app",
    "the app",
    "that program",
    "that website",
    "this website",
    "the website",
    "that site",
    "the site",
    "that link",
    "the link",
    "that button",
    "this button",
    "the button",
    "that thing",
    "the thing",
})

_FAILURE_STATUSES = frozenset({
    "error",
    "failed",
    "denied",
    "not_found",
    "not_found_in_dom",
    "input_not_found",
    "tab_not_found",
    "window_not_found",
    "partial_or_not_found",
    "cdp_not_connected",
    "api_busy",
    "stuck",
    "no_results",
    "missing_target",
    "needs_clarification",
    "not_in_macros",
})

_GREETING_OR_ACK_RE = re.compile(
    r"^(?:hi|hello|hey|hey\s+jarvis|hi\s+jarvis|hello\s+jarvis|"
    r"good\s+(?:morning|afternoon|evening|night)|"
    r"how\s+are\s+you(?:\s+doing)?|what'?s\s+up|sup|"
    r"cool|nice|nice\s+job|good\s+job|awesome|great|sounds\s+good|"
    r"got\s+it|makes\s+sense|interesting|okay\s+cool|alright\s+then|"
    r"haha|lol|never\s+mind|nevermind|forget\s+i\s+said\s+that|"
    r"hold\s+on(?:\s+a\s+second)?|wait\s+a\s+second|one\s+sec)\s*[!.?]*$",
    re.IGNORECASE,
)

_HYPOTHETICAL_OR_CASUAL_RE = re.compile(
    r"(?:"
    r"\b(?:i\s+(?:really\s+)?need\s+to|i\s+should(?:\s+probably)?|"
    r"i\s+ought\s+to|maybe\s+(?:later|someday|sometime)|"
    r"one\s+of\s+these\s+days|someday|sometime\s+soon|"
    r"i\s+wish\s+(?:i\s+could|someone\s+would)|"
    r"just\s+thinking\s+(?:about|out\s+loud)|"
    r"talking\s+to\s+myself|hypothetically|in\s+theory|"
    r"what\s+(?:would\s+happen|happens)\s+if|what\s+if\s+i|if\s+i\s+were\s+to|"
    r"my\s+friend\s+said|someone\s+told\s+me|he\s+told\s+me|she\s+told\s+me)\b"
    r"|(?:^(?:don'?t|do\s+not|stop|never)\s+(?:open|launch|send|delete|remind|organize|click|run)\b)"
    r")",
    re.IGNORECASE,
)

_INCOMPLETE_FRAGMENT_RE = re.compile(
    r"^(?:can\s+you\s+(?:open|close|send|delete|find|click|remind|organize)|"
    r"could\s+you\s+(?:open|close|send|delete|find|click|remind|organize)|"
    r"please\s+(?:open|close|send|delete|find|click|remind|organize)|"
    r"(?:open|launch|close|delete|remove|send|find|click|organize|type|search\s+for)"
    r"(?:\s+(?:the|a|an|my|to|on|for|in))?)$",
    re.IGNORECASE,
)

_MISSING_TARGET_PATTERNS: Tuple[Tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(
            r"^(?:please\s+)?(?:delete|remove|erase|trash)\s+(?:that|this|the)\s+(?:file|doc|document|folder|note|item)\s*[?.!]*$"
            r"|^(?:please\s+)?(?:delete|remove|erase)\s+(?:it|that|this)\s*[?.!]*$",
            re.IGNORECASE,
        ),
        "delete",
        "target_path",
        "Which exact file or item do you want to delete?",
    ),
    (
        re.compile(
            r"^(?:please\s+)?(?:send|mail|email)\s+(?:the|an|this|that)?\s*(?:e-?mail|message)\s*(?:to\s+(?:him|her|them|someone|that\s+person))?\s*[?.!]*$"
            r"|^(?:please\s+)?email\s+(?:him|her|them|that\s+person)\s*[?.!]*$",
            re.IGNORECASE,
        ),
        "send_email",
        "to_email",
        "Who should I send the email to, and what subject/body should I use?",
    ),
    (
        re.compile(
            r"^(?:please\s+)?(?:open|find|locate|reveal)\s+(?:that|this|the)\s+(?:file|document|doc|pdf|folder)\s*[?.!]*$"
            r"|^(?:please\s+)?(?:open|find|launch)\s+(?:it|that|this)\s*[?.!]*$",
            re.IGNORECASE,
        ),
        "find_and_open_file",
        "query",
        "Which file, app, or URL should I open?",
    ),
    (
        re.compile(
            r"^(?:please\s+)?(?:organize|clean(?:\s+up)?|sort)\s+(?:that|this|the)\s+(?:folder|directory)\s*[?.!]*$"
            r"|^(?:please\s+)?(?:organize|clean\s+up)\s+(?:it|that|this|stuff)\s*[?.!]*$",
            re.IGNORECASE,
        ),
        "organize_folder",
        "folder_name",
        "Which folder should I organize (for example, Downloads or Desktop)?",
    ),
    (
        re.compile(
            r"^(?:please\s+)?(?:click|press|tap)\s+(?:on\s+)?(?:that|this|the)\s+(?:button|link|icon|thing)\s*[?.!]*$"
            r"|^(?:please\s+)?click\s+(?:it|that|there)\s*[?.!]*$",
            re.IGNORECASE,
        ),
        "smart_click_ui",
        "target",
        "Which button or UI element should I click?",
    ),
    (
        re.compile(
            r"^(?:please\s+)?(?:run|execute)\s+(?:that|this|the)\s+(?:script|command|code)\s*[?.!]*$",
            re.IGNORECASE,
        ),
        "execute_system_script",
        "code",
        "What script or command would you like me to run?",
    ),
)


def is_tool_failure_result(result: Any) -> Tuple[bool, Optional[str]]:
    """Return (is_failure, reason) uniformly for dict, JSON-string, or text tool outputs."""
    if result is None:
        return False, None

    obj = result
    if isinstance(result, str):
        stripped = result.strip()
        low = stripped.lower()
        if low.startswith(("error:", "failed:", "invalid ", "unable to ")):
            return True, stripped[:160]
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                obj = json.loads(stripped)
            except Exception:
                obj = None
        else:
            obj = None

    if isinstance(obj, dict):
        if obj.get("error"):
            return True, str(obj["error"])
        if obj.get("ok") is False:
            return True, str(obj.get("error") or obj.get("message") or "ok=false")
        if "returncode" in obj and obj.get("returncode") not in (None, 0):
            stderr = str(obj.get("stderr") or "").strip()
            msg = f"returncode={obj['returncode']}" + (f": {stderr[:160]}" if stderr else "")
            return True, msg
        status = str(obj.get("status") or "").strip().lower()
        if status in _FAILURE_STATUSES:
            return True, str(obj.get("message") or status)
    return False, None


def _is_vague(val: Any) -> bool:
    s = str(val or "").strip().lower()
    return s in _VAGUE_TARGETS


def validate_tool_call_targets(tool_name: str, args: Optional[Dict[str, Any]]) -> Optional[str]:
    """Validate required targets before executing a tool. Returns clarification reason if invalid."""
    name = str(tool_name or "").strip()
    arg_map = args if isinstance(args, dict) else {}

    if name == "send_email":
        to_addr = str(arg_map.get("to_email") or arg_map.get("to") or "").strip()
        if _is_vague(to_addr) or not _EMAIL_RE.match(to_addr):
            return "Missing or invalid recipient email address ('to_email'). Ask the user for the exact email."
        subj = str(arg_map.get("subject") or "").strip()
        body = str(arg_map.get("body") or "").strip()
        if not subj and not body:
            return "Missing email subject and body. Ask the user what to send."
        return None

    if name == "find_and_open_file":
        q = str(arg_map.get("query") or "").strip()
        if _is_vague(q) or len(q) < 2:
            return "Missing specific file/folder query. Ask the user for the filename or path."
        return None

    if name == "open_app_or_url":
        tgt = str(arg_map.get("target") or "").strip()
        if _is_vague(tgt):
            return "Missing specific application name or URL. Ask the user what to open."
        return None

    if name == "organize_folder":
        folder = str(arg_map.get("folder_name") or "").strip()
        if _is_vague(folder):
            return "Ambiguous folder target. Ask whether to organize Downloads, Desktop, or another folder."
        return None

    if name == "forget_memory":
        q = str(arg_map.get("query") or "").strip()
        if _is_vague(q) or len(q) < 2:
            return "Missing specific keyword to forget. Ask the user what memory should be deleted."
        return None

    if name == "delete_macro":
        tp = str(arg_map.get("trigger_phrase") or "").strip()
        if _is_vague(tp):
            return "Missing macro trigger phrase to delete."
        return None

    if name == "delete_procedure":
        pq = str(arg_map.get("procedure_id_or_query") or "").strip()
        if _is_vague(pq):
            return "Missing procedure ID or name to delete."
        return None

    if name == "list_or_delete_reminders":
        act = str(arg_map.get("action") or "list").strip().lower()
        if act == "delete" and _is_vague(arg_map.get("keyword_or_id")):
            return "Missing reminder ID or keyword to delete."
        return None

    if name == "manage_daily_plan":
        act = str(arg_map.get("action") or "get").strip().lower()
        if act == "delete" and _is_vague(arg_map.get("time_slot")) and _is_vague(arg_map.get("task")):
            return "Missing time_slot or task to delete from the daily plan."
        if act == "set" and (_is_vague(arg_map.get("time_slot")) or _is_vague(arg_map.get("task"))):
            return "Both time_slot and task are required to update the daily plan."
        return None

    if name == "execute_system_script":
        lang = str(arg_map.get("language") or "").strip().lower()
        code = str(arg_map.get("code") or "").strip()
        if lang not in ("powershell", "python"):
            return "Script language must be 'powershell' or 'python'."
        if not code:
            return "Missing script code to execute."
        return None

    if name == "browser_dom_action":
        act = str(arg_map.get("action") or "").strip().lower().replace(" ", "_")
        tgt = str(arg_map.get("target") or "").strip()
        txt = str(arg_map.get("text") or "").strip()
        if act in ("click", "navigate") and _is_vague(tgt):
            return f"Missing target for browser_dom_action({act})."
        if act == "type" and not (txt or tgt):
            return "Missing text to type for browser_dom_action(type)."
        return None

    if name == "smart_click_ui":
        if _is_vague(arg_map.get("target")):
            return "Missing target UI label to click."
        return None

    if name == "click_ui_sequence":
        ft = arg_map.get("first_target") if "first_target" in arg_map else arg_map.get("target")
        if _is_vague(ft):
            return "Missing first_target UI label."
        return None

    return None


def is_casual_or_incomplete_utterance(text: str) -> Optional[str]:
    """Return a reason string if `text` is casual chatter, greeting, hypothetical, or incomplete."""
    raw = str(text or "").strip()
    if not raw:
        return "blank"

    stt_res = filter_stt_transcript(raw)
    if not stt_res.accepted:
        return stt_res.dropped_reason or "stt_noise"

    if raw.endswith("...") or raw.endswith("…"):
        return "incomplete_trailing_ellipsis"

    if _GREETING_OR_ACK_RE.match(raw):
        return "casual_greeting_or_ack"

    if _HYPOTHETICAL_OR_CASUAL_RE.search(raw):
        return "casual_or_hypothetical"

    if _INCOMPLETE_FRAGMENT_RE.match(raw):
        return "incomplete_fragment"

    return None


def detect_missing_target_request(text: str) -> Optional[Dict[str, str]]:
    """Return clarification info when an imperative command refers to a missing/vague target."""
    raw = str(text or "").strip()
    if not raw:
        return None
    for pat, intent, missing_field, clarify_msg in _MISSING_TARGET_PATTERNS:
        if pat.match(raw):
            return {
                "intent": intent,
                "missing": missing_field,
                "clarify": clarify_msg,
            }
    return None


_APP_ALIASES: Dict[str, str] = {
    "notepad": "notepad",
    "calculator": "calculator",
    "calc": "calculator",
    "paint": "paint",
    "ms paint": "paint",
    "mspaint": "paint",
    "chrome": "chrome",
    "google chrome": "chrome",
    "file explorer": "file explorer",
    "explorer": "file explorer",
    "task manager": "task manager",
    "terminal": "terminal",
    "powershell": "powershell",
    "cmd": "cmd",
    "command prompt": "cmd",
    "vs code": "Visual Studio Code",
    "vscode": "Visual Studio Code",
    "spotify": "Spotify",
    "discord": "Discord",
}


def _route_single_clause(clause: str) -> Optional[List[Dict[str, Any]]]:
    """Deterministically route one clean imperative clause into exact tool call(s), or None."""
    s = clause.strip()
    low = s.lower().rstrip(".!?")

    # 1. Sleep command
    if re.fullmatch(r"(?:jarvis\s+)?(?:go\s+to\s+sleep|go\s+sleep|sleep\s+now|sleep\s+mode|turn\s+off\s+listening)", low):
        return [{"tool": "go_to_sleep", "args": {}}]

    # 2. Current date/time
    if re.search(r"\b(?:what\s+time\s+is\s+it|current\s+(?:time|date)|what'?s\s+the\s+(?:date|time))\b", low):
        return [{"tool": "get_current_datetime", "args": {}}]

    # 3. Open taskbar apps
    if re.search(r"\b(?:what\s+(?:apps|windows)\s+are\s+open|list\s+open\s+(?:apps|windows)|open\s+taskbar\s+apps)\b", low):
        return [{"tool": "list_open_taskbar_apps", "args": {}}]

    # 4. Notifications / recent emails / briefing
    if re.search(r"\b(?:check|read|show)\s+(?:my\s+)?(?:recent\s+|latest\s+)?notifications\b", low):
        return [{"tool": "check_recent_notifications", "args": {"limit": 5}}]
    if re.search(r"\b(?:check|read|show)\s+(?:my\s+)?(?:recent\s+|unread\s+)?emails\b", low):
        return [{"tool": "read_recent_emails", "args": {"limit": 5, "unread_only": True}}]
    if re.search(r"\b(?:give\s+me\s+(?:my\s+|a\s+)?briefing|jarvis\s+briefing|system\s+briefing)\b", low):
        return [{"tool": "get_jarvis_briefing", "args": {}}]

    # 5. Quick desktop / browser tab hotkeys
    quick_map = (
        (r"^(?:open\s+(?:a\s+)?)?new\s+tab$", "new_tab"),
        (r"^close\s+(?:the\s+|this\s+)?tab$", "close_tab"),
        (r"^next\s+tab$", "next_tab"),
        (r"^(?:prev|previous)\s+tab$", "prev_tab"),
        (r"^reopen\s+(?:closed\s+)?tab$", "reopen_tab"),
        (r"^refresh(?:\s+(?:the\s+)?page)?$", "refresh"),
        (r"^minimize(?:\s+(?:the\s+)?window)?$", "minimize"),
        (r"^maximize(?:\s+(?:the\s+)?window)?$", "maximize"),
        (r"^show\s+desktop$", "show_desktop"),
        (r"^switch\s+window$", "switch_window"),
    )
    for pat, act_name in quick_map:
        if re.fullmatch(pat, low):
            return [{"tool": "quick_desktop_action", "args": {"action": act_name}}]

    # 6. Hand gestures control
    m_gest_mode = re.match(
        r"^(?:switch|set|change)\s+(?:hand\s+|camera\s+)?gestures?\s+(?:mode\s+)?(?:to\s+)?(desktop|media|cad)(?:\s+mode)?$",
        low,
    )
    if m_gest_mode:
        return [{"tool": "control_camera_gestures", "args": {"action": "mode", "mode": m_gest_mode.group(1)}}]
    if re.match(r"^(?:start|enable|turn\s+on|open)\s+(?:camera\s+)?(?:hand\s+)?gestures?$", low):
        return [{"tool": "control_camera_gestures", "args": {"action": "start"}}]
    if re.match(r"^(?:stop|disable|turn\s+off|close)\s+(?:camera\s+)?(?:hand\s+)?gestures?$", low):
        return [{"tool": "control_camera_gestures", "args": {"action": "stop"}}]
    if re.match(r"^(?:pause|idle)\s+(?:camera\s+)?(?:hand\s+)?gestures?$", low):
        return [{"tool": "control_camera_gestures", "args": {"action": "pause"}}]
    if re.match(r"^(?:resume|unpause|arm)\s+(?:camera\s+)?(?:hand\s+)?gestures?$", low):
        return [{"tool": "control_camera_gestures", "args": {"action": "resume"}}]

    # 7. Volume & Brightness
    m_vol = re.match(r"^(?:please\s+)?set\s+(?:system\s+)?volume\s+(?:to\s+)?(\d{1,3})\s*%?$", low)
    if m_vol:
        pct = max(0, min(100, int(m_vol.group(1))))
        return [{"tool": "set_system_volume", "args": {"level_percent": pct}}]
    if re.fullmatch(r"(?:mute\s+(?:audio|volume|sound|speakers?))", low):
        return [{"tool": "set_system_volume", "args": {"mute": True}}]
    if re.fullmatch(r"(?:unmute\s+(?:audio|volume|sound|speakers?))", low):
        return [{"tool": "set_system_volume", "args": {"mute": False}}]
    m_bri = re.match(r"^(?:please\s+)?set\s+(?:screen\s+)?brightness\s+(?:to\s+)?(\d{1,3})\s*%?$", low)
    if m_bri:
        pct = max(0, min(100, int(m_bri.group(1))))
        return [{"tool": "set_screen_brightness", "args": {"level_percent": pct}}]

    # 8. Screen snip
    if re.match(r"^(?:please\s+)?take\s+(?:a\s+)?(?:screen\s+snip|screenshot)(?:\s+and\s+save(?:\s+it)?\s+to\s+desktop)?$", low):
        save_desk = "save" in low and "desktop" in low
        return [{"tool": "take_screen_snip", "args": {"save_to_desktop": save_desk}}]

    # 9. Clipboard
    m_clip = re.match(r"^(?:please\s+)?copy\s+['\"]?(.+?)['\"]?\s+to\s+(?:the\s+)?clipboard$", s, re.IGNORECASE)
    if m_clip:
        return [{"tool": "write_clipboard", "args": {"text": m_clip.group(1).strip()}}]
    if re.fullmatch(r"(?:read|what(?:'s|\s+is)\s+on)\s+(?:my\s+|the\s+)?clipboard", low):
        return [{"tool": "read_clipboard", "args": {}}]

    # 10. Organize folder
    m_org = re.match(
        r"^(?:please\s+)?(?:organize|clean\s+up|sort)\s+(?:my\s+|the\s+)?(downloads|desktop|documents)(?:\s+folder)?$",
        low,
    )
    if m_org:
        folder_map = {"downloads": "Downloads", "desktop": "Desktop", "documents": "Documents"}
        return [{"tool": "organize_folder", "args": {"folder_name": folder_map[m_org.group(1)]}}]

    # 11. Find & open / reveal file
    m_find = re.match(
        r"^(?:please\s+)?(?:(reveal|show)\s+(?:the\s+file\s+)?|(?:find\s+and\s+open|locate\s+and\s+open|open\s+file)\s+)(.+?)(?:\s+in\s+(?:file\s+)?explorer)?$",
        s.rstrip(".!?"),
        re.IGNORECASE,
    )
    if m_find:
        is_reveal = bool(m_find.group(1)) or "in explorer" in low or "in file explorer" in low
        q_raw = m_find.group(2).strip().strip("'\"")
        if q_raw.lower() in _VAGUE_TARGETS:
            return None
        return [{"tool": "find_and_open_file", "args": {"query": q_raw, "mode": "reveal" if is_reveal else "open"}}]

    # 12. Windows settings
    m_winset = re.match(
        r"^(?:please\s+)?open\s+(windows\s+update|(?:windows\s+)?(?:update|bluetooth|wifi|wi-fi|network|display|sound|battery|storage|privacy|taskbar))\s+settings?(?:\s+and\s+check\s+(?:for\s+)?updates)?$",
        low,
    )
    if m_winset:
        sname = re.sub(r"^windows\s+(?!update$)", "", m_winset.group(1).strip())
        auto_btn = "Check for updates" if ("check" in low and "update" in low) else ""
        args: Dict[str, Any] = {"setting_name": sname}
        if auto_btn:
            args["auto_click_button"] = auto_btn
        return [{"tool": "open_windows_setting", "args": args}]

    # 13. Browser DOM actions
    if re.fullmatch(r"(?:list|show)\s+(?:open\s+)?browser\s+tabs", low):
        return [{"tool": "browser_dom_action", "args": {"action": "list_tabs"}}]
    if re.fullmatch(r"inspect\s+(?:the\s+)?(?:current\s+)?(?:browser\s+)?page", low):
        return [{"tool": "browser_inspect_page", "args": {}}]
    m_nav = re.match(r"^(?:navigate|go)\s+to\s+(https?://\S+|www\.\S+|[a-z0-9\-]+\.[a-z]{2,}\S*)$", s.rstrip(".!?"), re.IGNORECASE)
    if m_nav:
        return [{"tool": "browser_dom_action", "args": {"action": "navigate", "target": m_nav.group(1)}}]

    # 14. Open app or URL
    m_open = re.match(r"^(?:please\s+)?(?:open|launch|start)\s+(.+)$", s.rstrip(".!?"), re.IGNORECASE)
    if m_open:
        raw_tgt = m_open.group(1).strip().strip("'\"")
        low_tgt = raw_tgt.lower()
        if low_tgt in _VAGUE_TARGETS:
            return None
        if low_tgt in ("jarvis browser", "cdp browser"):
            return [{"tool": "launch_jarvis_browser", "args": {}}]
        if low_tgt.startswith(("http://", "https://", "www.")) or re.fullmatch(r"[a-z0-9\-]+\.(?:com|org|net|io|dev|edu|gov)(?:/\S*)?", low_tgt):
            url = raw_tgt if low_tgt.startswith(("http://", "https://")) else f"https://{raw_tgt}"
            return [{"tool": "open_app_or_url", "args": {"target": url}}]
        if "." in raw_tgt and not raw_tgt.endswith(".exe") and " " not in raw_tgt:
            # Likely a filename (e.g., "open quarterly_report.pdf")
            return [{"tool": "find_and_open_file", "args": {"query": raw_tgt, "mode": "open"}}]
        mapped = _APP_ALIASES.get(low_tgt, raw_tgt)
        return [{"tool": "open_app_or_url", "args": {"target": mapped}}]

    # 15. Cursor / UI click & scroll & typing
    m_dclick = re.match(r"^(?:please\s+)?double[\s\-]+click\s+(?:on\s+)?['\"]?(.+?)['\"]?$", s.rstrip(".!?"), re.IGNORECASE)
    if m_dclick:
        tgt = m_dclick.group(1).strip()
        if tgt.lower() in _VAGUE_TARGETS:
            return None
        return [{"tool": "smart_click_ui", "args": {"target": tgt, "double_click": True}}]

    m_rclick = re.match(r"^(?:please\s+)?right[\s\-]+click\s+(?:on\s+)?['\"]?(.+?)['\"]?$", s.rstrip(".!?"), re.IGNORECASE)
    if m_rclick:
        tgt = m_rclick.group(1).strip()
        if tgt.lower() in _VAGUE_TARGETS:
            return None
        return [{"tool": "smart_click_ui", "args": {"target": tgt, "right_click": True}}]

    m_click = re.match(r"^(?:please\s+)?click\s+(?:on\s+)?(?:the\s+)?['\"]?(.+?)['\"]?(?:\s+button)?$", s.rstrip(".!?"), re.IGNORECASE)
    if m_click:
        tgt = m_click.group(1).strip()
        if tgt.lower() in _VAGUE_TARGETS:
            return None
        return [{"tool": "smart_click_ui", "args": {"target": tgt}}]

    m_mouse = re.match(r"^move\s+(?:the\s+)?(?:mouse|cursor)\s+to\s+(\d{1,4})\s*,?\s*(\d{1,4})$", low)
    if m_mouse:
        return [{"tool": "full_mouse_control", "args": {"action": "move", "x": int(m_mouse.group(1)), "y": int(m_mouse.group(2))}}]

    m_scroll = re.match(r"^scroll\s+(up|down)(?:\s+(\d+))?$", low)
    if m_scroll:
        amt = int(m_scroll.group(2) or 360)
        signed = -amt if m_scroll.group(1) == "down" else amt
        return [{"tool": "full_mouse_control", "args": {"action": "scroll", "scroll_amount": signed}}]

    m_type = re.match(
        r"^(?:please\s+)?type\s+['\"](.+?)['\"](?:\s+in(?:to)?\s+(?:the\s+)?(.+?))?(?:\s+and\s+press\s+enter)?$",
        s.rstrip(".!?"),
        re.IGNORECASE,
    )
    if m_type:
        txt = m_type.group(1)
        field = (m_type.group(2) or "").strip()
        enter = "press enter" in low or "hit enter" in low
        return [{"tool": "dictate_text", "args": {"text": txt, "target_field": field, "press_enter": enter}}]

    m_type_bare = re.match(r"^(?:please\s+)?type\s+(.+?)\s+in(?:to)?\s+(?:the\s+)?(search\s+box|search\s+bar|search)$", s.rstrip(".!?"), re.IGNORECASE)
    if m_type_bare:
        return [{"tool": "dictate_text", "args": {"text": m_type_bare.group(1).strip(), "target_field": "search", "press_enter": True}}]

    # 16. Memory recall / remember / reminder / email
    m_rem = re.match(r"^(?:please\s+)?remind\s+me\s+(?:to\s+)?(.+?)\s+(?:at|in)\s+(.+)$", s.rstrip(".!?"), re.IGNORECASE)
    if m_rem:
        title = m_rem.group(1).strip()
        time_part = m_rem.group(2).strip()
        if "in " + time_part in low:
            time_part = "in " + time_part
        return [{"tool": "set_reminder", "args": {"title": title, "trigger_time": time_part}}]

    m_recall = re.match(r"^(?:please\s+)?(?:recall|search)\s+(?:my\s+|local\s+)?notes\s+(?:about|for|on)\s+(.+)$", s.rstrip(".!?"), re.IGNORECASE)
    if m_recall:
        return [{"tool": "recall_notes", "args": {"query": m_recall.group(1).strip()}}]

    m_ext = re.match(r"^(?:what\s+did\s+i\s+discuss\s+with|search)\s+(chatgpt|claude|gemini)\s+(?:about|for|on)\s+(.+)$", s.rstrip(".!?"), re.IGNORECASE)
    if m_ext:
        return [{"tool": "search_external_ai_memory", "args": {"provider": m_ext.group(1).lower(), "query": m_ext.group(2).strip()}}]

    m_email = re.match(
        r"^(?:please\s+)?send\s+(?:an\s+)?email\s+to\s+(\S+@\S+)\s+(?:with\s+)?subject\s+['\"](.+?)['\"]\s+(?:saying|body|with\s+body)\s+['\"]?(.+?)['\"]?$",
        s,
        re.IGNORECASE,
    )
    if m_email:
        return [{
            "tool": "send_email",
            "args": {
                "to_email": m_email.group(1).strip(),
                "subject": m_email.group(2).strip(),
                "body": m_email.group(3).strip(),
            },
        }]

    return None


def route_deterministic_command(
    text: str,
    *,
    procedure_lookup_fn: Optional[Any] = None,
) -> Dict[str, Any]:
    """Deterministically route `text` through STT/noise gates, target checks, and command router.

    Returns:
        {
          "action": "drop_noise" | "no_tool" | "clarify" | "tool_calls",
          "tool_calls": [{"tool": str, "args": dict}, ...],
          "reason": str,
          "reply": str,
        }
    """
    raw = str(text or "")
    stt_res = filter_stt_transcript(raw)
    if not stt_res.accepted:
        return {
            "action": "drop_noise",
            "tool_calls": [],
            "reason": stt_res.dropped_reason or "stt_noise",
            "reply": "",
        }

    clean = stt_res.text

    casual_reason = is_casual_or_incomplete_utterance(clean)
    if casual_reason is not None:
        return {
            "action": "no_tool",
            "tool_calls": [],
            "reason": casual_reason,
            "reply": "Could you clarify what you'd like me to do?" if "incomplete" in casual_reason else "",
        }

    missing = detect_missing_target_request(clean)
    if missing is not None:
        return {
            "action": "clarify",
            "tool_calls": [],
            "reason": f"missing_target:{missing['missing']}",
            "reply": missing["clarify"],
        }

    # Check Tier-0 procedure hook if supplied
    if callable(procedure_lookup_fn):
        proc_match = procedure_lookup_fn(clean)
        if isinstance(proc_match, dict) and proc_match.get("tool_calls"):
            calls = proc_match["tool_calls"]
            for c in calls:
                err = validate_tool_call_targets(c.get("tool", ""), c.get("args"))
                if err:
                    return {"action": "clarify", "tool_calls": [], "reason": err, "reply": err}
            return {
                "action": "tool_calls",
                "tool_calls": calls,
                "reason": "tier0_procedure",
                "reply": "",
            }

    # Multi-step split on " and then " or " then " or explicit " and " connecting two action verbs
    clauses = re.split(r"\s+(?:and\s+then|then)\s+", clean, flags=re.IGNORECASE)
    if len(clauses) == 1:
        and_split = re.match(
            r"^(.+?)\s+and\s+((?:open|launch|start|type|click|copy|navigate|go\s+to|save|check|set|maximize|minimize)\b.+)$",
            clean,
            re.IGNORECASE,
        )
        if and_split:
            # Keep single compound commands like "find and open X" or "take a screenshot and save to desktop" intact
            low_clean = clean.lower()
            if not (
                low_clean.startswith(("find and open", "locate and open"))
                or ("screenshot" in low_clean and "save" in low_clean)
                or ("settings" in low_clean and "check" in low_clean)
            ):
                clauses = [and_split.group(1), and_split.group(2)]

    routed_calls: List[Dict[str, Any]] = []
    for clause in clauses:
        part_calls = _route_single_clause(clause)
        if not part_calls:
            routed_calls = []
            break
        routed_calls.extend(part_calls)

    if routed_calls:
        for c in routed_calls:
            err = validate_tool_call_targets(c["tool"], c["args"])
            if err:
                return {"action": "clarify", "tool_calls": [], "reason": err, "reply": err}
        return {
            "action": "tool_calls",
            "tool_calls": routed_calls,
            "reason": "deterministic_match",
            "reply": "",
        }

    return {
        "action": "no_tool",
        "tool_calls": [],
        "reason": "unmatched_conversational",
        "reply": "",
    }


__all__ = [
    "is_tool_failure_result",
    "validate_tool_call_targets",
    "is_casual_or_incomplete_utterance",
    "detect_missing_target_request",
    "route_deterministic_command",
]
