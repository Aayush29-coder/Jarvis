"""Shared pytest isolation fixtures for Jarvis smoke tests."""

from pathlib import Path
import sys

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def pytest_configure(config: pytest.Config) -> None:
    """Register platform markers so cross-platform test runs stay warning-free."""
    config.addinivalue_line(
        "markers",
        "windows: mark test as requiring Windows-only APIs (auto-skipped off win32).",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Auto-skip tests marked ``@pytest.mark.windows`` on non-Windows platforms."""
    if sys.platform == "win32":
        return
    skip_win = pytest.mark.skip(reason="Windows-only test (sys.platform != 'win32')")
    for item in items:
        if "windows" in item.keywords:
            item.add_marker(skip_win)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register optional --live-llm flag for behavioral accuracy evals."""
    parser.addoption(
        "--live-llm",
        action="store_true",
        default=False,
        help="Run behavioral accuracy evals against live Gemini or local Ollama.",
    )


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ALL data paths and cached module singletons to an isolated tmp_path."""
    data_dir = tmp_path / "jarvis_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("JARVIS_DATA_DIR", str(data_dir))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    from jarvis.core import paths

    monkeypatch.setattr(paths, "DATA_DIR", data_dir)
    monkeypatch.setattr(paths, "DB_PATH", data_dir / "jarvis_memory.db")
    monkeypatch.setattr(paths, "CHROMA_DIR", data_dir / "chroma_db")
    monkeypatch.setattr(paths, "MEMORY_JSON", data_dir / "memory.json")
    monkeypatch.setattr(paths, "MACROS_JSON", data_dir / "macros.json")
    monkeypatch.setattr(paths, "CHROME_PROFILE_DIR", data_dir / "chrome_profile")
    monkeypatch.setattr(paths, "LOG_DIR", log_dir)
    monkeypatch.setattr(paths, "AUDIT_LOG_JSONL", data_dir / "audit_log.jsonl")

    assert paths.DATA_DIR.resolve().is_relative_to(tmp_path.resolve()), (
        f"paths.DATA_DIR ({paths.DATA_DIR}) is not isolated inside {tmp_path}"
    )

    # Patch settings_store & secrets_manager cached constants
    from jarvis.core import settings_store

    monkeypatch.setattr(settings_store, "DATA_DIR", data_dir, raising=False)
    monkeypatch.setattr(settings_store, "SETTINGS_PATH", data_dir / "settings.json")

    from jarvis.security import secrets_manager

    monkeypatch.setattr(secrets_manager, "DATA_DIR", data_dir, raising=False)

    # Reset memory.py DB/Chroma state if already imported
    if "jarvis.memory.memory" in sys.modules:
        from jarvis.memory import memory

        old_conn = getattr(memory._tls, "conn", None)
        if old_conn is not None:
            try:
                old_conn.close()
            except Exception:
                pass
        memory._tls.conn = None
        monkeypatch.setattr(memory, "DATA_DIR", data_dir)
        monkeypatch.setattr(memory, "_DB_PATH", data_dir / "jarvis_memory.db")
        monkeypatch.setattr(memory, "_CHROMA_DIR", data_dir / "chroma_db")
        monkeypatch.setattr(memory, "_MEMORY_JSON", data_dir / "memory.json")
        monkeypatch.setattr(memory, "_DB_READY", False)
        monkeypatch.setattr(memory, "_chroma_client", None)
        monkeypatch.setattr(memory, "_chroma_ef", None)
        monkeypatch.setattr(memory, "_chroma_collection", None)

    # Reset procedures.py DB/Chroma state if already imported
    if "jarvis.memory.procedures" in sys.modules:
        from jarvis.memory import procedures

        old_pconn = getattr(procedures._TLS, "conn", None)
        if old_pconn is not None:
            try:
                old_pconn.close()
            except Exception:
                pass
        procedures._TLS.conn = None
        monkeypatch.setattr(procedures, "DATA_DIR", data_dir)
        monkeypatch.setattr(procedures, "DB_PATH", data_dir / "jarvis_memory.db")
        monkeypatch.setattr(procedures, "_PROC_COLLECTION", None)
        monkeypatch.setattr(procedures, "_INITIALIZED", False)

    if "jarvis.core.mcp_client" in sys.modules:
        from jarvis.core import mcp_client

        monkeypatch.setattr(mcp_client, "DATA_DIR", data_dir)
        monkeypatch.setattr(mcp_client, "MCP_SERVERS_PATH", data_dir / "mcp_servers.json")

    if "jarvis.memory.ai_memory_bridge" in sys.modules:
        from jarvis.memory import ai_memory_bridge

        old_ext = getattr(ai_memory_bridge._TLS, "conn", None)
        if old_ext is not None:
            try:
                old_ext.close()
            except Exception:
                pass
        ai_memory_bridge._TLS.conn = None
        ai_memory_bridge._TLS.db_path = None
        monkeypatch.setattr(ai_memory_bridge, "_EXT_COLLECTION", None)

    if "jarvis.security.permission_broker" in sys.modules:
        from jarvis.security import permission_broker
        permission_broker.set_permission_broker(None)

    if "jarvis.engine.checkpoint_store" in sys.modules:
        from jarvis.engine import checkpoint_store
        if checkpoint_store._DEFAULT_STORE is not None:
            checkpoint_store._DEFAULT_STORE.close()
        monkeypatch.setattr(checkpoint_store, "_DEFAULT_STORE", None)

    if "jarvis.engine.task_runner" in sys.modules:
        from jarvis.engine import task_runner
        task_runner.clear_model_cooldowns()

    if "jarvis.engine.task_manager" in sys.modules:
        from jarvis.engine import task_manager
        task_manager.reset_task_manager()

    yield data_dir

    if "jarvis.engine.task_manager" in sys.modules:
        from jarvis.engine import task_manager
        task_manager.reset_task_manager()

    if "jarvis.security.permission_broker" in sys.modules:
        from jarvis.security import permission_broker
        permission_broker.set_permission_broker(None)

    if "jarvis.engine.checkpoint_store" in sys.modules:
        from jarvis.engine import checkpoint_store
        if checkpoint_store._DEFAULT_STORE is not None:
            checkpoint_store._DEFAULT_STORE.close()
        checkpoint_store._DEFAULT_STORE = None

    if "jarvis.engine.task_runner" in sys.modules:
        from jarvis.engine import task_runner
        task_runner.clear_model_cooldowns()

    # Clean up thread-local SQLite handles before tmp_path teardown on Windows
    for mod_name, tls_attr in (
        ("jarvis.memory.memory", "_tls"),
        ("jarvis.memory.procedures", "_TLS"),
        ("jarvis.memory.ai_memory_bridge", "_TLS"),
    ):
        if mod_name in sys.modules:
            mod = sys.modules[mod_name]
            tls_obj = getattr(mod, tls_attr, None)
            conn = getattr(tls_obj, "conn", None) if tls_obj else None
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                tls_obj.conn = None
