"""Two-phase deferred Factory Reset for Windows (avoids SQLite WAL WinError 32 & shutdown re-saves).

Phase 1 (`trigger_factory_reset`):
  1. Flips global `IS_FACTORY_RESETTING = True` to immediately block all persistence hooks.
  2. Stops background subsystems (audio watcher, speaker, gestures, sleep_event).
  3. Checkpoints (`PRAGMA wal_checkpoint(TRUNCATE)`), switches `journal_mode=DELETE`,
     and closes every registered/known SQLite connection cleanly across threads.
  4. Writes `%LOCALAPPDATA%\\Jarvis\\factory_reset.pending` (or `JARVIS_DATA_DIR`).
  5. Requests server shutdown and optionally spawns a clean relaunch + exits immediately.

Phase 2 (`apply_pending_factory_reset`):
  Runs at the VERY TOP of process startup BEFORE SQLite, Vault, Settings, logging file
  handlers, Memory & Sync, or pywebview initialize:
  - Deletes all user data files, WAL/SHM sidecars, synced external AI caches/indexes,
    `chrome_profile/`, WebView2 user data dir, and stray runtime cwd `.db*` / `settings.json` /
    `vault.bin` files with retry on `PermissionError` (up to 3.0s at 0.2s intervals).
  - Never silently swallows `PermissionError` — reports every path that still failed.
  - Removes `factory_reset.pending` ONLY after all targets are gone.

This module intentionally avoids top-level imports of database, vault, settings, logging,
or pywebview modules so it is safe to run before initialization.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set
import weakref

FACTORY_RESET_SENTINEL = "factory_reset.pending"
IS_FACTORY_RESETTING: bool = False

_STATE_LOCK = threading.Lock()
_CONN_LOCK = threading.Lock()
_REGISTERED_CONNS: "weakref.WeakSet[sqlite3.Connection]" = weakref.WeakSet()

_DATA_FILE_NAMES = (
    "jarvis_memory.db",
    "jarvis_memory.db-wal",
    "jarvis_memory.db-shm",
    "jarvis_memory.db-journal",
    "external_ai_memory.db",
    "external_ai_memory.db-wal",
    "external_ai_memory.db-shm",
    "external_ai_memory.db-journal",
    "settings.json",
    "settings.json.tmp",
    "vault.bin",
    "vault.bin.tmp",
    "macros.json",
    "memory.json",
    "mcp_servers.json",
    "window_state.json",
    "session.token",
    "flight_recorder.jsonl",
    "flight_recorder.jsonl.1",
    "audit_log.jsonl",
    ".memory_migrated",
    "hud_error.log",
    "crash.log",
    "jarvis_boot.log",
)

_DATA_DIR_NAMES = (
    "chroma_db",
    "chrome_profile",
    "external_ai_memory",
    "external_chats",
    "memory_sync",
    "ai_exports",
    "logs",
    "voices",
    "webview2",
    "webview2_cache",
    "webview",
    "WebView2",
    "EBWebView",
    "pywebview",
)

_CWD_STRAY_NAMES = (
    "settings.json",
    "settings.json.tmp",
    "vault.bin",
    "vault.bin.tmp",
    "macros.json",
    "memory.json",
    "session.token",
    "flight_recorder.jsonl",
    ".memory_migrated",
    "hud_error.log",
    "crash.log",
    "jarvis_boot.log",
)

_DB_GLOBS = ("*.db", "*.db-wal", "*.db-shm", "*.db-journal")
_EXPORT_KEYWORDS = ("chatgpt", "claude", "gemini", "external_ai", "export")


def resolve_app_data_dir(app_data_dir: Optional[Path] = None) -> Path:
    """Resolve app data directory purely from argument/env without side-effect imports."""
    if app_data_dir is not None:
        return Path(app_data_dir)
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    if override:
        return Path(override)
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "Jarvis"
    return Path.home() / ".jarvis"


def get_sentinel_path(app_data_dir: Optional[Path] = None) -> Path:
    return resolve_app_data_dir(app_data_dir) / FACTORY_RESET_SENTINEL


def is_factory_resetting() -> bool:
    """Return True once Factory Reset has been triggered in this process."""
    with _STATE_LOCK:
        return bool(IS_FACTORY_RESETTING)


def set_factory_resetting(active: bool) -> bool:
    """Update the global in-memory reset guard."""
    global IS_FACTORY_RESETTING
    with _STATE_LOCK:
        IS_FACTORY_RESETTING = bool(active)
        return IS_FACTORY_RESETTING


def register_sqlite_connection(conn: sqlite3.Connection) -> None:
    """Track an active SQLite connection so Factory Reset can checkpoint & close all threads."""
    if conn is None:
        return
    with _CONN_LOCK:
        _REGISTERED_CONNS.add(conn)


def _checkpoint_and_close_conn(conn: Any) -> bool:
    if conn is None:
        return False
    for pragma in ("PRAGMA wal_checkpoint(TRUNCATE)", "PRAGMA journal_mode=DELETE"):
        try:
            conn.execute(pragma)
        except Exception:
            pass
    try:
        conn.close()
        return True
    except Exception:
        return False


def close_all_sqlite_connections(
    extra_connections: Optional[Sequence[sqlite3.Connection]] = None,
) -> int:
    """Checkpoint WAL, switch to DELETE journal mode, and close every live SQLite connection."""
    seen_ids: Set[int] = set()
    to_close: List[Any] = []

    def _add(conn: Any) -> None:
        if conn is None:
            return
        cid = id(conn)
        if cid not in seen_ids:
            seen_ids.add(cid)
            to_close.append(conn)

    with _CONN_LOCK:
        for c in list(_REGISTERED_CONNS):
            _add(c)
        _REGISTERED_CONNS.clear()

    if extra_connections:
        for c in extra_connections:
            _add(c)

    # Also clear known module-level thread-local handles (only if already imported)
    module_specs = (
        ("jarvis.memory.memory", "_tls", "conn", ("_DB_READY", False)),
        ("jarvis.memory.procedures", "_TLS", "conn", ("_INITIALIZED", False)),
        ("jarvis.memory.ai_memory_bridge", "_TLS", "conn", ("_EXT_COLLECTION", None)),
    )
    for mod_name, tls_name, attr_name, (flag_name, flag_val) in module_specs:
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        tls_obj = getattr(mod, tls_name, None)
        if tls_obj is not None:
            conn = getattr(tls_obj, attr_name, None)
            _add(conn)
            try:
                setattr(tls_obj, attr_name, None)
            except Exception:
                pass
            if hasattr(tls_obj, "db_path"):
                try:
                    setattr(tls_obj, "db_path", None)
                except Exception:
                    pass
        try:
            setattr(mod, flag_name, flag_val)
        except Exception:
            pass

    mem_mod = sys.modules.get("jarvis.memory.memory")
    if mem_mod is not None:
        for attr in ("_chroma_client", "_chroma_ef", "_chroma_collection"):
            try:
                setattr(mem_mod, attr, None)
            except Exception:
                pass

    proc_mod = sys.modules.get("jarvis.memory.procedures")
    if proc_mod is not None:
        try:
            setattr(proc_mod, "_PROC_COLLECTION", None)
        except Exception:
            pass

    closed = 0
    for conn in to_close:
        if _checkpoint_and_close_conn(conn):
            closed += 1
    return closed


def _stop_jarvis_subsystems(jarvis: Any) -> None:
    if jarvis is None:
        return
    jarvis.setup_required = True
    jarvis.api_key_ready = False
    jarvis.client = None
    if hasattr(jarvis, "_pending_external_promotions"):
        try:
            jarvis._pending_external_promotions.clear()
        except Exception:
            pass

    sleep_ev = getattr(jarvis, "sleep_event", None)
    if sleep_ev is not None:
        try:
            loop = getattr(jarvis, "loop", None)
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(sleep_ev.set)
            else:
                sleep_ev.set()
        except Exception:
            pass

    watcher = getattr(jarvis, "audio_device_watcher", None)
    if watcher is not None and hasattr(watcher, "stop"):
        try:
            watcher.stop()
        except Exception:
            pass

    if hasattr(jarvis, "stop_speaking"):
        try:
            jarvis.stop_speaking()
        except Exception:
            pass

    speaker = getattr(jarvis, "speaker", None)
    if speaker is not None and hasattr(speaker, "_stop"):
        try:
            speaker._stop.set()
            speaker.flush()
        except Exception:
            pass

    gc = getattr(jarvis, "gesture_controller", None)
    if gc is not None and hasattr(gc, "stop"):
        try:
            gc.stop()
        except Exception:
            pass


def _build_default_relaunch_cmd() -> List[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable]
    main_script = Path(__file__).resolve().parents[2] / "main.py"
    return [sys.executable, str(main_script)]


def trigger_factory_reset(
    *,
    app_data_dir: Optional[Path] = None,
    working_dir: Optional[Path] = None,
    jarvis: Any = None,
    server: Any = None,
    extra_connections: Optional[Sequence[sqlite3.Connection]] = None,
    relaunch: bool = False,
    exit_process: bool = False,
    relaunch_cmd: Optional[List[str]] = None,
    exit_fn: Callable[[int], Any] = os._exit,
    delay_exit_sec: float = 0.25,
) -> Dict[str, Any]:
    """Execute Phase 1 of Factory Reset: guard writes, close SQLite WAL, write sentinel, optionally relaunch/exit."""
    set_factory_resetting(True)
    target_dir = resolve_app_data_dir(app_data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    eff_cwd = Path(working_dir) if working_dir is not None else Path.cwd()

    # Stop background workers / audio / gestures BEFORE closing DB handles
    _stop_jarvis_subsystems(jarvis)

    # Checkpoint WAL, switch journal_mode=DELETE, and close every live SQLite connection
    closed_conns = close_all_sqlite_connections(extra_connections=extra_connections)

    # Write sentinel file atomically so next boot wipes 100% of user data BEFORE init
    sentinel = target_dir / FACTORY_RESET_SENTINEL
    payload = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "app_data_dir": str(target_dir),
        "working_dir": str(eff_cwd),
        "closed_connections": closed_conns,
    }
    tmp = sentinel.with_suffix(".pending.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, sentinel)

    if server is not None:
        try:
            server.should_exit = True
        except Exception:
            pass

    if relaunch or exit_process:
        cmd = list(relaunch_cmd) if relaunch_cmd else _build_default_relaunch_cmd()

        def _finish_teardown() -> None:
            if relaunch:
                try:
                    env = dict(os.environ)
                    env.pop("JARVIS_SESSION_TOKEN", None)
                    env.pop("JARVIS_HUD_TOKEN", None)
                    env.pop("JARVIS_BACKEND_MANAGED", None)
                    spawn_kwargs: Dict[str, Any] = {
                        "cwd": str(eff_cwd),
                        "env": env,
                        "close_fds": True,
                    }
                    if sys.platform == "win32":
                        spawn_kwargs["creationflags"] = 0x08000000 | 0x00000008  # CREATE_NO_WINDOW | DETACHED_PROCESS
                    subprocess.Popen(cmd, **spawn_kwargs)
                except Exception as exc:
                    try:
                        sys.stderr.write(f"[FactoryReset] Relaunch failed: {exc}\n")
                        sys.stderr.flush()
                    except Exception:
                        pass
            exit_fn(0)

        t = threading.Timer(max(0.0, float(delay_exit_sec)), _finish_teardown)
        t.daemon = True
        t.start()

    return {
        "ok": True,
        "status": "reset_scheduled",
        "factory_resetting": True,
        "sentinel": str(sentinel),
        "closed_connections": closed_conns,
        "relaunching": bool(relaunch),
    }


def _collect_reset_targets(target_dir: Path, working_dir: Optional[Path]) -> List[Path]:
    targets: List[Path] = []
    seen: Set[str] = set()

    def _add(p: Path) -> None:
        try:
            key = os.path.normcase(str(p.resolve(strict=False)))
        except Exception:
            key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            targets.append(p)

    if target_dir.exists():
        for name in _DATA_FILE_NAMES:
            p = target_dir / name
            if p.exists() or p.is_symlink():
                _add(p)
        for pattern in _DB_GLOBS:
            for p in sorted(target_dir.glob(pattern)):
                _add(p)
        for p in sorted(target_dir.glob("flight_recorder*.jsonl*")):
            _add(p)
        for p in sorted(target_dir.glob("audit_log*.jsonl*")):
            _add(p)
        for p in sorted(target_dir.iterdir()):
            if (
                p.is_file()
                and p.suffix.lower() in (".json", ".md", ".txt", ".zip")
                and p.name != FACTORY_RESET_SENTINEL
                and any(kw in p.name.lower() for kw in _EXPORT_KEYWORDS)
            ):
                _add(p)
        for dname in _DATA_DIR_NAMES:
            d = target_dir / dname
            if d.exists() or d.is_symlink():
                _add(d)

    if working_dir is not None and working_dir.exists():
        for name in _CWD_STRAY_NAMES:
            p = working_dir / name
            if p.exists() or p.is_symlink():
                _add(p)
        for pattern in _DB_GLOBS:
            for p in sorted(working_dir.glob(pattern)):
                _add(p)

    return targets


def _remove_path_with_retry(
    path: Path,
    *,
    timeout_sec: float,
    interval_sec: float,
) -> Optional[str]:
    """Delete a file or directory tree, retrying PermissionError/OSError briefly."""
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    last_err: Optional[str] = None

    while True:
        if not path.exists() and not path.is_symlink():
            return None
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            return None
        except FileNotFoundError:
            return None
        except (PermissionError, OSError) as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if time.monotonic() >= deadline:
                return last_err
            time.sleep(max(0.01, float(interval_sec)))


def apply_pending_factory_reset(
    app_data_dir: Optional[Path] = None,
    *,
    working_dir: Optional[Path] = None,
    retry_timeout_sec: float = 3.0,
    retry_interval_sec: float = 0.2,
    log_fn: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Execute Phase 2 of Factory Reset BEFORE SQLite/Vault/Settings/Logging/WebView2 init."""
    target_dir = resolve_app_data_dir(app_data_dir)
    sentinel = target_dir / FACTORY_RESET_SENTINEL
    if not sentinel.exists():
        return {"ran": False, "deleted": [], "failed": [], "sentinel_removed": False}

    def _report(msg: str) -> None:
        if callable(log_fn):
            try:
                log_fn(msg)
                return
            except Exception:
                pass
        try:
            sys.stderr.write(f"[FactoryReset] {msg}\n")
            sys.stderr.flush()
        except Exception:
            pass

    eff_cwd = Path(working_dir) if working_dir is not None else None
    if eff_cwd is None:
        try:
            meta = json.loads(sentinel.read_text(encoding="utf-8"))
            raw_cwd = str(meta.get("working_dir") or "").strip()
            if raw_cwd:
                eff_cwd = Path(raw_cwd)
        except Exception:
            eff_cwd = None
    if eff_cwd is None:
        eff_cwd = Path.cwd()

    # Best-effort guard in case any connection slipped open in the same process
    close_all_sqlite_connections()

    targets = _collect_reset_targets(target_dir, eff_cwd)
    deleted: List[str] = []
    failed: List[Dict[str, str]] = []

    for path in targets:
        err = _remove_path_with_retry(
            path,
            timeout_sec=retry_timeout_sec,
            interval_sec=retry_interval_sec,
        )
        if err is None:
            deleted.append(str(path))
        else:
            failed.append({"path": str(path), "error": err})
            _report(f"FAILED to delete {path}: {err}")

    sentinel_removed = False
    if not failed:
        s_err = _remove_path_with_retry(
            sentinel,
            timeout_sec=retry_timeout_sec,
            interval_sec=retry_interval_sec,
        )
        if s_err is None:
            sentinel_removed = True
            set_factory_resetting(False)
            _report(f"Wipe complete ({len(deleted)} item(s) removed). Continuing cold first-run boot.")
        else:
            failed.append({"path": str(sentinel), "error": s_err})
            _report(f"FAILED to remove sentinel {sentinel}: {s_err}")
    else:
        _report(
            f"Retaining {sentinel} because {len(failed)} path(s) could not be deleted; "
            "next startup will retry."
        )

    return {
        "ran": True,
        "deleted": deleted,
        "failed": failed,
        "sentinel_removed": sentinel_removed,
    }


__all__ = [
    "FACTORY_RESET_SENTINEL",
    "IS_FACTORY_RESETTING",
    "resolve_app_data_dir",
    "get_sentinel_path",
    "is_factory_resetting",
    "set_factory_resetting",
    "register_sqlite_connection",
    "close_all_sqlite_connections",
    "trigger_factory_reset",
    "apply_pending_factory_reset",
]
