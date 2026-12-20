"""Tests for the thin cross-platform OS adapter layer and UI path resolution."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

from jarvis.core import paths
from jarvis.platform import OSAdapter, get_os_adapter


def test_windows_adapter_conforms_without_eager_com_imports() -> None:
    adapter = get_os_adapter("win32")
    assert isinstance(adapter, OSAdapter)
    assert adapter.platform_name == "win32"

    script = (
        "import sys\n"
        "from jarvis.platform import get_os_adapter\n"
        "a = get_os_adapter('win32')\n"
        "_ = (a.vault, a.shell, a.ui_automation, a.notifier, a.system_controls, a.browser_paths)\n"
        "forbidden = ['pywinauto', 'comtypes', 'uiautomation', 'pycaw', 'windows_toasts', 'winrt']\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "assert not loaded, f'Eager native imports: {loaded}'\n"
    )
    creationflags = 0x08000000 if sys.platform == "win32" else 0
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(paths.BASE_DIR),
        capture_output=True,
        text=True,
        creationflags=creationflags,
        timeout=20,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"


def test_macos_adapter_stubs_raise_pending() -> None:
    adapter = get_os_adapter("darwin")
    assert isinstance(adapter, OSAdapter)
    assert adapter.platform_name == "darwin"

    calls = (
        lambda: adapter.vault.get_secret("k"),
        lambda: adapter.vault.set_secret("k", "v"),
        lambda: adapter.vault.delete_secret("k"),
        lambda: adapter.vault.has_secret("k"),
        lambda: adapter.vault.set_json_secret("k", {"a": 1}),
        lambda: adapter.vault.get_json_secret("k"),
        lambda: adapter.vault.wipe_all_secrets(),
        lambda: adapter.shell.bring_hud_to_front(),
        lambda: adapter.shell.is_hud_window_focused(),
        lambda: adapter.shell.open_folder("/tmp"),
        lambda: adapter.shell.launch_hud_cmd(),
        lambda: adapter.ui_automation.list_windows(),
        lambda: adapter.ui_automation.inspect_window("Finder"),
        lambda: adapter.ui_automation.click_control("Finder", name="OK"),
        lambda: adapter.ui_automation.type_text("Finder", "hi"),
        lambda: adapter.ui_automation.send_keys("Finder", "a"),
        lambda: adapter.ui_automation.build_tool_map(),
        lambda: adapter.notifier.notify_approval_required({}),
        lambda: adapter.notifier.notify_task_finished("t1", "completed"),
        lambda: adapter.notifier.reset(),
        lambda: adapter.system_controls.set_volume(50),
        lambda: adapter.system_controls.set_brightness(50),
        lambda: adapter.system_controls.create_audio_device_watcher(),
        lambda: adapter.browser_paths.candidate_chromium_paths(),
        lambda: adapter.browser_paths.find_chromium_executable(),
    )
    for fn in calls:
        with pytest.raises(NotImplementedError, match="macOS adapter pending"):
            fn()


def test_unknown_platform_raises_not_implemented() -> None:
    with pytest.raises(NotImplementedError, match="Unsupported platform"):
        get_os_adapter("freebsd")


def test_resolve_ui_dir_source_and_frozen_layouts(tmp_path: Path) -> None:
    # Source monorepo layout
    src_ui = tmp_path / "apps" / "windows" / "ui"
    src_ui.mkdir(parents=True)
    assert paths.resolve_ui_dir(tmp_path) == src_ui

    # PyInstaller frozen bundle layout (_internal/ui)
    frozen_root = tmp_path / "frozen"
    frozen_ui = frozen_root / "ui"
    frozen_ui.mkdir(parents=True)
    assert paths.resolve_ui_dir(frozen_root) == frozen_ui

    # Real repo resolves to apps/windows/ui
    assert paths.resolve_ui_dir(paths.BASE_DIR) == paths.BASE_DIR / "apps" / "windows" / "ui"
