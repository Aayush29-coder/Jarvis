"""Unit tests for PyInstaller frozen path resolution and --hud subprocess dispatch."""

import importlib
from pathlib import Path
import sys
import pytest

import main
import paths


def test_paths_app_dir_resolves_meipass_when_frozen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_internal = tmp_path / "_internal"
    fake_internal.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(fake_internal), raising=False)

    reloaded = importlib.reload(paths)
    try:
        assert reloaded.APP_DIR == fake_internal
    finally:
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.delattr(sys, "_MEIPASS", raising=False)
        importlib.reload(paths)


def test_get_hud_launch_cmd_switches_on_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert main.get_hud_launch_cmd() == [sys.executable, "--hud"]

    monkeypatch.delattr(sys, "frozen", raising=False)
    cmd = main.get_hud_launch_cmd()
    assert cmd[0] == sys.executable
    assert cmd[1].endswith("hud.py")
