"""
jarvis/core/paths.py — Centralised path resolution for Jarvis.

Rules
-----
* Never hardcode drive letters or personal user info in source code.
* Import BASE_DIR, RESOURCE_DIR, APP_DIR, DATA_DIR, and helpers from here everywhere else.

Resolution logic
----------------
BASE_DIR / RESOURCE_DIR / APP_DIR - Directory that holds bundled assets / models / ui / config:
           • If running as a PyInstaller frozen exe  → sys._MEIPASS
           • Otherwise                               → project root (walking up from jarvis/core/paths.py)
DATA_DIR - Mutable runtime data (databases, logs, exports):
           • JARVIS_DATA_DIR env var if set
           • Otherwise %LOCALAPPDATA%\\Jarvis
"""

import os
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# BASE_DIR / RESOURCE_DIR / APP_DIR – read-only bundled assets (ui, models, config, etc.)
# ---------------------------------------------------------------------------
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    # Running inside a PyInstaller bundle
    BASE_DIR: Path = Path(sys._MEIPASS)
else:
    BASE_DIR: Path = Path(__file__).resolve().parents[2]

RESOURCE_DIR: Path = BASE_DIR
APP_DIR: Path = RESOURCE_DIR

# ---------------------------------------------------------------------------
# DATA_DIR – writable runtime data (db, logs, exports, json backups)
# ---------------------------------------------------------------------------
_env_override = os.environ.get("JARVIS_DATA_DIR", "").strip()
if _env_override:
    DATA_DIR: Path = Path(_env_override)
else:
    _localappdata = os.environ.get("LOCALAPPDATA") or os.path.expandvars("%LOCALAPPDATA%")
    DATA_DIR: Path = Path(_localappdata) / "Jarvis"

# Ensure the data directory exists on first import so callers never have to.
DATA_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Convenience resolved paths used across multiple modules
# ---------------------------------------------------------------------------
DB_PATH: Path = DATA_DIR / "jarvis_memory.db"
CHROMA_DIR: Path = DATA_DIR / "chroma_db"
MEMORY_JSON: Path = DATA_DIR / "memory.json"
MACROS_JSON: Path = DATA_DIR / "macros.json"
CHROME_PROFILE_DIR: Path = DATA_DIR / "chrome_profile"
BROWSER_PROFILE_DIR: Path = DATA_DIR / "browser_profile"
WEBVIEW2_CACHE_DIR: Path = DATA_DIR / "webview2_cache"
LOG_DIR: Path = DATA_DIR / "logs"
AUDIT_LOG_JSONL: Path = DATA_DIR / "audit_log.jsonl"
DEFAULT_PROCEDURES_JSON: Path = RESOURCE_DIR / "config" / "default_procedures.json"

# Ensure log directory exists too
LOG_DIR.mkdir(parents=True, exist_ok=True)

__all__ = [
    "BASE_DIR",
    "RESOURCE_DIR",
    "APP_DIR",
    "DATA_DIR",
    "DB_PATH",
    "CHROMA_DIR",
    "MEMORY_JSON",
    "MACROS_JSON",
    "CHROME_PROFILE_DIR",
    "BROWSER_PROFILE_DIR",
    "WEBVIEW2_CACHE_DIR",
    "LOG_DIR",
    "AUDIT_LOG_JSONL",
    "DEFAULT_PROCEDURES_JSON",
]
