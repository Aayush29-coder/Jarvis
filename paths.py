"""
paths.py — Centralised path resolution for Jarvis.

Rules
-----
* Never hardcode drive letters or personal user info in source code.
* Import APP_DIR, DATA_DIR, and helpers from here everywhere else.

Resolution logic
----------------
APP_DIR  - Directory that holds bundled assets / models:
           • If running as a PyInstaller frozen exe  → sys._MEIPASS
           • Otherwise                               → directory containing this file
DATA_DIR - Mutable runtime data (databases, logs, exports):
           • JARVIS_DATA_DIR env var if set
           • Otherwise %LOCALAPPDATA%\\Jarvis
"""

import os
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# APP_DIR – read-only bundled assets (models, static files, etc.)
# ---------------------------------------------------------------------------
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    # Running inside a PyInstaller one-file bundle
    APP_DIR: Path = Path(sys._MEIPASS)
else:
    APP_DIR: Path = Path(__file__).resolve().parent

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
LOG_DIR: Path = DATA_DIR / "logs"

# Ensure log directory exists too
LOG_DIR.mkdir(parents=True, exist_ok=True)

__all__ = [
    "APP_DIR",
    "DATA_DIR",
    "DB_PATH",
    "CHROMA_DIR",
    "MEMORY_JSON",
    "MACROS_JSON",
    "CHROME_PROFILE_DIR",
    "LOG_DIR",
]
