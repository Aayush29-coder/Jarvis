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

from paths import DATA_DIR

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
    "gestures": True,
    "wake_word": True,
}


def default_settings() -> Dict[str, Any]:
    """Return fresh, machine-portable default settings."""
    has_onshape = False
    try:
        from secrets_manager import has_secret
        has_onshape = has_secret("onshape.access_key") and has_secret("onshape.secret_key")
    except Exception:
        pass

    plugins = dict(_DEFAULT_PLUGINS)
    plugins["cad_api"] = has_onshape

    return {
        "setup_completed": False,
        "user_name": "",
        "user_context": "",
        "default_mode": "cloud",
        "ollama_model": "qwen3.5:4b",
        "offline_stt_model": "base.en",
        "offline_tts_voice": "alba",
        "speak_offline_text_replies": False,
        "doc_search_root": str(Path.home() / "Documents"),
        "auto_open_hud": True,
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
    if isinstance(raw.get("ollama_model"), str) and raw["ollama_model"].strip():
        base["ollama_model"] = raw["ollama_model"].strip()
    if raw.get("offline_stt_model") in ("tiny.en", "base.en", "small.en"):
        base["offline_stt_model"] = raw["offline_stt_model"]
    if isinstance(raw.get("offline_tts_voice"), str) and raw["offline_tts_voice"].strip():
        base["offline_tts_voice"] = raw["offline_tts_voice"].strip()
    if "speak_offline_text_replies" in raw:
        base["speak_offline_text_replies"] = bool(raw["speak_offline_text_replies"])
    if isinstance(raw.get("doc_search_root"), str) and raw["doc_search_root"].strip():
        base["doc_search_root"] = raw["doc_search_root"].strip()
    if "auto_open_hud" in raw:
        base["auto_open_hud"] = bool(raw["auto_open_hud"])

    raw_plugins = raw.get("enabled_plugins")
    if isinstance(raw_plugins, dict):
        for k in _DEFAULT_PLUGINS:
            if k in raw_plugins:
                base["enabled_plugins"][k] = bool(raw_plugins[k])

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
            current = _normalize_settings(merged)

        spath.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = spath.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(current, indent=2), encoding="utf-8")
        os.replace(tmp_path, spath)
        return current


def reset_settings() -> Dict[str, Any]:
    """Reset settings.json back to fresh default_settings() (for Factory Reset)."""
    spath = _get_settings_path()
    fresh = default_settings()
    fresh["setup_completed"] = False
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
        from secrets_manager import has_secret
        if has_secret("gemini_api_key"):
            return False
    except Exception:
        pass
    return True
