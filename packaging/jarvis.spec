# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 6.x --onedir spec for Jarvis."""

import importlib.util
import os
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

ROOT_DIR = os.path.abspath(os.path.join(SPECPATH, ".."))

block_cipher = None

datas = [(os.path.join(ROOT_DIR, "ui"), "ui")]
if os.path.exists(os.path.join(ROOT_DIR, "config", "default_procedures.json")):
    datas.append((os.path.join(ROOT_DIR, "config", "default_procedures.json"), "config"))
if os.path.exists(os.path.join(ROOT_DIR, "models/gesture_recognizer.task")):
    datas.append((os.path.join(ROOT_DIR, "models/gesture_recognizer.task"), "models"))
elif os.path.exists(os.path.join(ROOT_DIR, "models")):
    datas.append((os.path.join(ROOT_DIR, "models"), "models"))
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
    "clr",
    "clr_loader",
    "pythonnet",
    "python_multipart",
    "multipart",
    "chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2",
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
    "windows_toasts",
]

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

for extra_pkg in ("uvicorn", "mcp", "google.genai", "jarvis", "windows_toasts", "winrt"):
    try:
        if importlib.util.find_spec(extra_pkg) is not None:
            hiddenimports += collect_submodules(extra_pkg)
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

# Security leak guard: never bundle runtime user data, secrets, DBs, logs, or tests.
_SENSITIVE_BASENAMES = {
    ".env",
    "vault.bin",
    "session.token",
    "settings.json",
    "window_state.json",
    "token.json",
    "google_oauth.json",
}
_SENSITIVE_SUFFIXES = (".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".log")


def _is_blocked_bundle_entry(entry) -> bool:
    dest = str(entry[0] or "").replace("\\", "/")
    src = str(entry[1] or "").replace("\\", "/")
    base = dest.rsplit("/", 1)[-1].lower()
    src_base = src.rsplit("/", 1)[-1].lower()
    parts = [p.lower() for p in dest.split("/") if p]
    if base in _SENSITIVE_BASENAMES or src_base in _SENSITIVE_BASENAMES:
        return True
    if base.startswith(".env.") or src_base.startswith(".env."):
        return True
    if base.endswith(_SENSITIVE_SUFFIXES) or src_base.endswith(_SENSITIVE_SUFFIXES):
        return True
    if any(p in {"tests", ".git"} for p in parts):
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
