# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 6.x --onedir spec for Jarvis."""

import importlib.util
import os
import sys
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules, copy_metadata

IS_WINDOWS = sys.platform == "win32"
ROOT_DIR = os.path.abspath(os.path.join(SPECPATH, "..", "..", ".."))

block_cipher = None

datas = [(os.path.join(ROOT_DIR, "apps", "windows", "ui"), "ui")]
if os.path.exists(os.path.join(ROOT_DIR, "config", "default_procedures.json")):
    datas.append((os.path.join(ROOT_DIR, "config", "default_procedures.json"), "config"))
for _model_rel in ("models/gesture_recognizer.task", "models/hand_landmarker.task"):
    _model_path = os.path.join(ROOT_DIR, *_model_rel.split("/"))
    if os.path.exists(_model_path):
        datas.append((_model_path, "models"))
if os.path.exists(os.path.join(ROOT_DIR, "browser_extension")):
    datas.append((os.path.join(ROOT_DIR, "browser_extension"), "browser_extension"))

binaries = []
hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "google.genai",
    "mcp",
    "mss",
    "PIL",
    "pydantic",
    "fastapi",
    "uvicorn",
    "httpx",
    "python_multipart",
    "multipart",
    "chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2",
    # Explicit TaskEngine & notifier submodules so lazy __getattr__ re-exports never fail when frozen.
    "jarvis.engine",
    "jarvis.engine.checkpoint_store",
    "jarvis.engine.interactions_client",
    "jarvis.engine.task_runner",
    "jarvis.engine.task_manager",
    "jarvis.engine.tools_adapter",
    "jarvis.engine.browser_mcp",
    "jarvis.engine.hud_broker",
    "jarvis.engine.vision_tools",
    "jarvis.platform",
    "jarvis.platform.base",
    "jarvis.platform.windows",
    "jarvis.platform.windows.uia",
    "jarvis.platform.windows.notifier",
    "jarvis.platform.windows.vault_dpapi",
    "jarvis.platform.windows.system",
    "apps.windows.shell.hud",
]

if IS_WINDOWS:
    hiddenimports += [
        "pywinauto",
        "comtypes",
        "clr",
        "clr_loader",
        "pythonnet",
        "windows_toasts",
        "winrt",
        "winrt.windows.ui.notifications",
        "winrt.windows.data.xml.dom",
        "winrt.windows.foundation",
        "winrt.windows.foundation.collections",
        "winrt.windows.storage.streams",
    ]

_COLLECT_ALL_PKGS = [
    "chromadb",
    "onnxruntime",
    "tokenizers",
    "webview",
    "faster_whisper",
    "ctranslate2",
    "pocket_tts",
    "sounddevice",
    "_sounddevice_data",
    "huggingface_hub",
    "safetensors",
    "mediapipe",
    "cv2_enumerate_cameras",
    "openwakeword",
    "rapidocr_onnxruntime",
]
if IS_WINDOWS:
    _COLLECT_ALL_PKGS.append("windows_toasts")

for pkg in _COLLECT_ALL_PKGS:
    try:
        if importlib.util.find_spec(pkg) is not None:
            d, b, h = collect_all(pkg)
            datas += d
            binaries += b
            hiddenimports += h
    except Exception:
        pass

for data_pkg in ("sentencepiece",):
    try:
        if importlib.util.find_spec(data_pkg) is not None:
            datas += collect_data_files(data_pkg)
    except Exception:
        pass

_EXTRA_SUBMODULE_PKGS = [
    "uvicorn",
    "fastapi",
    "pydantic",
    "httpx",
    "mcp",
    "google.genai",
    "mss",
    "PIL",
    "jarvis",
]
if IS_WINDOWS:
    _EXTRA_SUBMODULE_PKGS += ["pywinauto", "comtypes", "windows_toasts", "winrt"]

for extra_pkg in _EXTRA_SUBMODULE_PKGS:
    try:
        if importlib.util.find_spec(extra_pkg) is not None:
            hiddenimports += collect_submodules(extra_pkg)
    except Exception:
        pass

_METADATA_DISTS = [
    "google-genai",
    "mcp",
    "mss",
    "pillow",
    "pydantic",
    "fastapi",
    "uvicorn",
    "httpx",
]
if IS_WINDOWS:
    _METADATA_DISTS += [
        "pywinauto",
        "comtypes",
        "windows-toasts",
        "winrt-runtime",
        "winrt-Windows.UI.Notifications",
        "winrt-Windows.Data.Xml.Dom",
        "winrt-Windows.Foundation",
        "winrt-Windows.Foundation.Collections",
        "winrt-Windows.Storage.Streams",
    ]

for dist_name in _METADATA_DISTS:
    try:
        datas += copy_metadata(dist_name)
    except Exception:
        pass

debug_console = os.environ.get("JARVIS_DEBUG_CONSOLE", "0") == "1"

a = Analysis(
    [os.path.join(ROOT_DIR, "main.py")],
    pathex=[ROOT_DIR],
    binaries=binaries,
    datas=datas,
    hiddenimports=list(dict.fromkeys(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "IPython", "pytest"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

# Security leak guard: never bundle runtime user data, secrets, DBs, temp caches, logs, or tests.
_SENSITIVE_BASENAMES = {
    ".env",
    "vault.bin",
    "session.token",
    "settings.json",
    "config.json",
    "mcp_servers.json",
    "window_state.json",
    "token.json",
    "google_oauth.json",
    "google_token.json",
    "macros.json",
    "memory.json",
    "user_profile.json",
    "output.txt",
}
_SENSITIVE_SUFFIXES = (
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite3",
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".log",
)
_BLOCKED_DIR_NAMES = {
    "tests",
    ".git",
    "playwright_tmp",
    "vision_tmp",
    "browser_profile",
    "chrome_profile",
    "chroma_db",
    "logs",
    ".playwright-mcp",
    "scratch",
}


def _is_blocked_bundle_entry(entry) -> bool:
    dest = str(entry[0] or "").replace("\\", "/")
    src = str(entry[1] or "").replace("\\", "/")
    base = dest.rsplit("/", 1)[-1].lower()
    src_base = src.rsplit("/", 1)[-1].lower()
    parts = [p.lower() for p in dest.split("/") if p]
    src_parts = [p.lower() for p in src.split("/") if p]
    if base in _SENSITIVE_BASENAMES or src_base in _SENSITIVE_BASENAMES:
        return True
    if base.startswith(".env.") or src_base.startswith(".env."):
        return True
    if base.endswith(_SENSITIVE_SUFFIXES) or src_base.endswith(_SENSITIVE_SUFFIXES):
        return True
    if any(p in _BLOCKED_DIR_NAMES for p in parts) or any(p in _BLOCKED_DIR_NAMES for p in src_parts):
        return True
    return False


a.datas = [entry for entry in a.datas if not _is_blocked_bundle_entry(entry)]
a.binaries = [entry for entry in a.binaries if not _is_blocked_bundle_entry(entry)]

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Jarvis",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=debug_console,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=os.path.join(SPECPATH, "version_info.txt") if IS_WINDOWS else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Jarvis",
)
