# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 6.x --onedir spec for Jarvis."""

import importlib.util
import os
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

block_cipher = None

datas = [("ui", "ui")]
if os.path.exists("default_procedures.json"):
    datas.append(("default_procedures.json", "."))
if os.path.exists("models"):
    datas.append(("models", "models"))
if os.path.exists("browser_extension"):
    datas.append(("browser_extension", "browser_extension"))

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
    "openwakeword",
    "rapidocr_onnxruntime",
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

for extra_pkg in ("uvicorn", "mcp", "google.genai"):
    try:
        if importlib.util.find_spec(extra_pkg) is not None:
            hiddenimports += collect_submodules(extra_pkg)
    except Exception:
        pass

debug_console = os.environ.get("JARVIS_DEBUG_CONSOLE", "0") == "1"

a = Analysis(
    ["main.py"],
    pathex=[],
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
