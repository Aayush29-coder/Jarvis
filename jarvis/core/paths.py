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
UI_DIR   - Active UI static assets directory:
           • Source mode                             → BASE_DIR / "apps" / "windows" / "ui"
           • Frozen PyInstaller bundle               → BASE_DIR / "ui"
DATA_DIR - Mutable runtime data (databases, logs, exports):
           • JARVIS_DATA_DIR env var if set
           • win32: %LOCALAPPDATA%\\Jarvis
           • darwin: ~/Library/Application Support/Jarvis
           • linux/other: $XDG_DATA_HOME/jarvis (fallback ~/.local/share/jarvis)
"""

import os
from pathlib import Path
import sys
from typing import Mapping, Optional


def resolve_data_dir(
    *,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    home: Optional[Path] = None,
) -> Path:
    """Resolve the platform-appropriate writable runtime data directory."""
    cur_platform = sys.platform if platform is None else platform
    cur_env = os.environ if env is None else env
    cur_home = Path.home() if home is None else Path(home)

    override = str(cur_env.get("JARVIS_DATA_DIR", "") or "").strip()
    if override:
        return Path(override)

    if cur_platform == "win32":
        local_app_data = str(cur_env.get("LOCALAPPDATA", "") or "").strip()
        if local_app_data:
            return Path(local_app_data) / "Jarvis"
        return cur_home / "AppData" / "Local" / "Jarvis"

    if cur_platform == "darwin":
        return cur_home / "Library" / "Application Support" / "Jarvis"

    xdg_data_home = str(cur_env.get("XDG_DATA_HOME", "") or "").strip()
    if xdg_data_home:
        return Path(xdg_data_home) / "jarvis"
    return cur_home / ".local" / "share" / "jarvis"


def resolve_ui_dir(base_dir: Optional[Path] = None) -> Path:
    """Resolve the UI static assets directory for source and PyInstaller frozen layouts."""
    root = BASE_DIR if base_dir is None else Path(base_dir)
    win_ui = root / "apps" / "windows" / "ui"
    if win_ui.exists():
        return win_ui
    return root / "ui"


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
UI_DIR: Path = resolve_ui_dir(APP_DIR)

# ---------------------------------------------------------------------------
# DATA_DIR – writable runtime data (db, logs, exports, json backups)
# ---------------------------------------------------------------------------
DATA_DIR: Path = resolve_data_dir()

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
    "resolve_data_dir",
    "resolve_ui_dir",
    "BASE_DIR",
    "RESOURCE_DIR",
    "APP_DIR",
    "UI_DIR",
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
