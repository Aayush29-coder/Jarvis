"""
settings_store.py — Portable, atomic non-secret user settings store for Jarvis.

Persists preferences in DATA_DIR / "settings.json" via atomic temp-file writes.
Never stores plaintext API keys or passwords (those live in secrets_manager).
"""

from __future__ import annotations

import os
import json
from pathlib import Path
import threading
from typing import Any, Dict

from jarvis.core.paths import DATA_DIR

_LOCK = threading.Lock()


def _get_settings_path() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    base = Path(override) if override else DATA_DIR
    return base / "settings.json"


SETTINGS_PATH: Path = _get_settings_path()

_DEFAULT_PLUGINS = {
    "doc_search": True,
    "procedures": True,
    "cad_api": False,
    "mcp_client": True,
    "gestures": False,
    "wake_word": True,
}

_VALID_GESTURE_SENSITIVITIES = ("strict", "balanced", "fast")
_VALID_GESTURE_MODES = ("desktop", "media", "cad")
_VALID_MEDIA_SEEK_STYLES = ("arrows", "tracks")
_VALID_GESTURE_CURSOR_MODES = ("relative", "absolute")
_VALID_RESPONSE_STYLES = ("detailed", "concise")
_VALID_CLOUD_MODEL_MODES = ("auto", "fast", "balanced", "deep")
_VALID_THEME_MODES = ("auto", "light", "dark")
_VALID_ACCENT_COLORS = ("mono", "terracotta", "slate", "sage")
_VALID_PILL_POSITIONS = ("top-center", "bottom-center")
_VALID_AUTONOMY_MODES = ("strict", "balanced", "autonomous")
_VALID_API_TIERS = ("free", "paid", "paid_priority")
_VALID_BROWSER_PROFILE_MODES = ("persistent", "isolated", "extension")


def _normalize_folder_list(raw_list: Any) -> list[str]:
    if not isinstance(raw_list, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned:
            continue
        key = os.path.normcase(cleaned)
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def default_settings() -> Dict[str, Any]:
    """Return fresh, machine-portable default settings."""
    plugins = dict(_DEFAULT_PLUGINS)
    plugins["cad_api"] = False
    plugins["gestures"] = False

    return {
        "setup_completed": False,
        "user_name": "",
        "user_context": "",
        "default_mode": "cloud",
        "cloud_model_mode": "auto",
        "response_style": "detailed",
        "local_model": "qwen3.5:4b",
        "ollama_model": "qwen3.5:4b",
        "offline_stt_model": "base.en",
        "offline_tts_voice": "alba",
        "microphone_device_name": "",
        "speak_offline_text_replies": True,
        "enable_onshape": False,
        "gestures_enabled": False,
        "gesture_camera_name": "",
        "gesture_camera_index": None,
        "gesture_camera_backend": None,
        "gesture_sensitivity": "balanced",
        "gesture_mode": "desktop",
        "gesture_cursor_mode": "relative",
        "gesture_media_seek_style": "arrows",
        "doc_search_root": str(Path.home() / "Documents"),
        "doc_search_folders": [],
        "auto_open_hud": True,
        "theme_mode": "auto",
        "accent_color": "mono",
        "pill_position": "top-center",
        "autonomy_mode": "balanced",
        "notifications_enabled": True,
        "api_tier": "free",
        "browser_profile_mode": "persistent",
        "enabled_plugins": plugins,
    }


def _normalize_settings(raw: Any) -> Dict[str, Any]:
    base = default_settings()
    if not isinstance(raw, dict):
        return base

    if "setup_completed" in raw:
        base["setup_completed"] = bool(raw["setup_completed"])
    if isinstance(raw.get("user_name"), str):
        base["user_name"] = raw["user_name"].strip()
    if isinstance(raw.get("user_context"), str):
        base["user_context"] = raw["user_context"].strip()
    if raw.get("default_mode") in ("cloud", "local"):
        base["default_mode"] = raw["default_mode"]
    rstyle = str(raw.get("response_style") or "").strip().lower()
    if rstyle in _VALID_RESPONSE_STYLES:
        base["response_style"] = rstyle
    cm_mode = str(raw.get("cloud_model_mode") or "").strip().lower()
    if cm_mode in _VALID_CLOUD_MODEL_MODES:
        base["cloud_model_mode"] = cm_mode

    model_val = ""
    if isinstance(raw.get("local_model"), str) and raw["local_model"].strip():
        model_val = raw["local_model"].strip()
    elif isinstance(raw.get("ollama_model"), str) and raw["ollama_model"].strip():
        model_val = raw["ollama_model"].strip()
    if model_val:
        base["local_model"] = model_val
        base["ollama_model"] = model_val

    if raw.get("offline_stt_model") in ("tiny.en", "base.en", "small.en"):
        base["offline_stt_model"] = raw["offline_stt_model"]
    if isinstance(raw.get("offline_tts_voice"), str) and raw["offline_tts_voice"].strip():
        base["offline_tts_voice"] = raw["offline_tts_voice"].strip()
    if isinstance(raw.get("microphone_device_name"), str):
        base["microphone_device_name"] = raw["microphone_device_name"].strip()
    if "speak_offline_text_replies" in raw:
        base["speak_offline_text_replies"] = bool(raw["speak_offline_text_replies"])

    if "enable_onshape" in raw:
        base["enable_onshape"] = bool(raw["enable_onshape"])
    if "gestures_enabled" in raw:
        base["gestures_enabled"] = bool(raw["gestures_enabled"])

    if isinstance(raw.get("gesture_camera_name"), str):
        base["gesture_camera_name"] = raw["gesture_camera_name"].strip()
    for int_key in ("gesture_camera_index", "gesture_camera_backend"):
        val = raw.get(int_key)
        if val is None or val == "":
            base[int_key] = None
        else:
            try:
                base[int_key] = int(val)
            except Exception:
                base[int_key] = None

    sens = str(raw.get("gesture_sensitivity") or "").strip().lower()
    if sens in _VALID_GESTURE_SENSITIVITIES:
        base["gesture_sensitivity"] = sens

    gmode = str(raw.get("gesture_mode") or "").strip().lower()
    if gmode == "cad" and base["enable_onshape"]:
        base["gesture_mode"] = "cad"
    elif gmode in ("desktop", "media"):
        base["gesture_mode"] = gmode

    seek_style = str(raw.get("gesture_media_seek_style") or "").strip().lower()
    if seek_style in _VALID_MEDIA_SEEK_STYLES:
        base["gesture_media_seek_style"] = seek_style

    cmode = str(raw.get("gesture_cursor_mode") or "").strip().lower()
    if cmode in _VALID_GESTURE_CURSOR_MODES:
        base["gesture_cursor_mode"] = cmode

    if isinstance(raw.get("doc_search_root"), str) and raw["doc_search_root"].strip():
        base["doc_search_root"] = raw["doc_search_root"].strip()
    if "doc_search_folders" in raw:
        base["doc_search_folders"] = _normalize_folder_list(raw.get("doc_search_folders"))
    if "auto_open_hud" in raw:
        base["auto_open_hud"] = bool(raw["auto_open_hud"])

    tmode = str(raw.get("theme_mode") or "").strip().lower()
    if tmode in _VALID_THEME_MODES:
        base["theme_mode"] = tmode

    accent = str(raw.get("accent_color") or "").strip().lower()
    if accent in _VALID_ACCENT_COLORS:
        base["accent_color"] = accent

    ppos = str(raw.get("pill_position") or "").strip().lower().replace("_", "-")
    if ppos in ("top", "top-center"):
        base["pill_position"] = "top-center"
    elif ppos in ("bottom", "bottom-center"):
        base["pill_position"] = "bottom-center"
    elif ppos in _VALID_PILL_POSITIONS:
        base["pill_position"] = ppos

    amode = str(raw.get("autonomy_mode") or "").strip().lower()
    if amode in _VALID_AUTONOMY_MODES:
        base["autonomy_mode"] = amode
    if "notifications_enabled" in raw:
        base["notifications_enabled"] = bool(raw["notifications_enabled"])

    atier = str(raw.get("api_tier") or "").strip().lower()
    if atier in _VALID_API_TIERS:
        base["api_tier"] = atier

    bpmode = str(raw.get("browser_profile_mode") or "").strip().lower()
    if bpmode in _VALID_BROWSER_PROFILE_MODES:
        base["browser_profile_mode"] = bpmode

    raw_plugins = raw.get("enabled_plugins")
    if isinstance(raw_plugins, dict):
        for k in _DEFAULT_PLUGINS:
            if k in raw_plugins:
                base["enabled_plugins"][k] = bool(raw_plugins[k])
        if "cad_api" in raw_plugins and "enable_onshape" not in raw:
            base["enable_onshape"] = bool(raw_plugins["cad_api"])
        if "gestures" in raw_plugins and "gestures_enabled" not in raw:
            base["gestures_enabled"] = bool(raw_plugins["gestures"])

    # Keep top-level toggles synchronized with enabled_plugins
    base["enabled_plugins"]["cad_api"] = bool(base["enable_onshape"])
    base["enabled_plugins"]["gestures"] = bool(base["gestures_enabled"])

    return base


def load_settings() -> Dict[str, Any]:
    """Load settings from DATA_DIR / 'settings.json', filling portable defaults."""
    spath = _get_settings_path()
    with _LOCK:
        if not spath.exists():
            return default_settings()
        try:
            data = json.loads(spath.read_text(encoding="utf-8"))
            return _normalize_settings(data)
        except Exception:
            return default_settings()


def save_settings(patch: Dict[str, Any]) -> Dict[str, Any]:
    """Atomically merge `patch` into DATA_DIR / 'settings.json' and return full settings."""
    from jarvis.core.reset import is_factory_resetting
    if is_factory_resetting():
        return default_settings()
    spath = _get_settings_path()
    with _LOCK:
        current = default_settings()
        if spath.exists():
            try:
                loaded = json.loads(spath.read_text(encoding="utf-8"))
                current = _normalize_settings(loaded)
            except Exception:
                pass

        if isinstance(patch, dict):
            merged = dict(current)
            for key, val in patch.items():
                if key == "enabled_plugins" and isinstance(val, dict):
                    plugs = dict(merged["enabled_plugins"])
                    for pk, pv in val.items():
                        if pk in _DEFAULT_PLUGINS:
                            plugs[pk] = bool(pv)
                    merged["enabled_plugins"] = plugs
                elif key in current:
                    merged[key] = val

            if "ollama_model" in patch and "local_model" not in patch:
                merged["local_model"] = patch["ollama_model"]
            elif "local_model" in patch and "ollama_model" not in patch:
                merged["ollama_model"] = patch["local_model"]

            raw_p = patch.get("enabled_plugins") if isinstance(patch.get("enabled_plugins"), dict) else {}
            if "enable_onshape" in patch:
                merged["enabled_plugins"]["cad_api"] = bool(patch["enable_onshape"])
            elif "cad_api" in raw_p:
                merged["enable_onshape"] = bool(raw_p["cad_api"])

            if "gestures_enabled" in patch:
                merged["enabled_plugins"]["gestures"] = bool(patch["gestures_enabled"])
            elif "gestures" in raw_p:
                merged["gestures_enabled"] = bool(raw_p["gestures"])

            current = _normalize_settings(merged)

        spath.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = spath.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(current, indent=2), encoding="utf-8")
        os.replace(tmp_path, spath)
        return current


def reset_settings() -> Dict[str, Any]:
    """Reset settings.json back to fresh default_settings() (for Factory Reset)."""
    from jarvis.core.reset import is_factory_resetting
    fresh = default_settings()
    fresh["setup_completed"] = False
    if is_factory_resetting():
        return fresh
    spath = _get_settings_path()
    with _LOCK:
        spath.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = spath.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(fresh, indent=2), encoding="utf-8")
        os.replace(tmp_path, spath)
    return fresh


def needs_first_run_setup() -> bool:
    """Return True if onboarding wizard should be displayed on launch."""
    settings = load_settings()
    if settings.get("setup_completed"):
        return False
    if settings.get("default_mode") == "local":
        return False
    try:
        from jarvis.security.secrets_manager import has_secret
        if has_secret("gemini_api_key"):
            return False
    except Exception:
        pass
    return True
