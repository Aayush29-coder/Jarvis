# JARVIS — Local Autonomous Windows Assistant

## Owner & Style
- **User Context:** Loaded dynamically at runtime from `DATA_DIR / "settings.json"` (`user_name`, `user_context`) via `settings_store.py`.
- **Target Platform:** Windows 10/11 (Python 3.10+, optional NVIDIA GPU for local Ollama acceleration).
- **Communication style:** Straightforward, concise, direct, and practical. Never sugarcoat or pad answers.
- **Scope:** Strictly local Windows desktop assistant.

## Module Map
- `main.py`: FastAPI/Uvicorn orchestration (`127.0.0.1:8000`), `JarvisCore` event loop, multi-turn `gemini-4-live` voice session, wake greeting, dual-layer voice sleep (`go_to_sleep` + transcript regex), and real-time turn persistence.
- `model_router.py`: Centralized Gemini 4 smart model router (`gemini-3.5-flash-lite`, `gemini-4-hydrogen`, `gemini-4-carbon`, `gemini-4-live`), `v1beta` client builder, Live config sanitizer, API guardrails, and automatic Carbon -> Hydrogen fallback.
- `server.py`: FastAPI routes (`/hud`, `/api/hud/action`, `/api/hud/command`, `/api/settings`, `/api/settings/test`, `/ws/telemetry`).
- `actions.py`:
  - **Tier 0 Chrome CDP (`127.0.0.1:9222`):** `launch_jarvis_browser`, `browser_inspect_page`, and `browser_dom_action` for <30ms DOM/ShadowDOM clicks, typing, and tab control with zero screenshots.
  - **Tier 1/2/3 Desktop UI:** Native Win32 `SendInput` mouse/Unicode keyboard driver, `quick_desktop_action`, RAM-cached Start Menu launcher, `click_ui_sequence` with 20x12 tile-grid settle detection, `list_open_taskbar_apps()`, `analyze_screen()`, and compact `execute_visual_task`.
- `gestures.py`: Local 60 FPS MediaPipe Tasks (`HandLandmarker`) controller with One-Euro pointer smoothing, automatic CAD mode detection (Onshape, Blender, Fusion, 3D Viewer), and hardware mouse/wheel injection (0 API tokens).
- `memory.py`: Persistent profile, daily schedule plan, reminders, `append_session_turn`, shared ChromaDB client (`get_chroma_client()`), and background `consolidate_session_memory` fact extraction.
- `ai_memory_bridge.py` & `browser_extension/`: Cross-AI Memory Bridge (`DATA_DIR / "external_ai_memory.db"` SQLite + FTS5, ChromaDB `external_ai_memory`, DPAPI pairing token, ChatGPT/Claude/Gemini export importer) and Manifest V3 browser extension (`manifest.json`, `background.js`, `content.js`, `popup.html`, `popup.js`) for localhost-only auto-sync. Load unpacked from **Memory & Sync -> Open Extension Folder** in `chrome://extensions` (or `edge://extensions`) with Developer mode enabled, paste the pairing token into the popup, and click **Save & Test**.
- `procedures.py` & `default_procedures.json`: Portable Tier-0 Procedural Memory engine (SQLite `procedures` + ChromaDB `jarvis_procedures`) for <30ms 0-token replay of safe parameterized workflows with self-healing stale fallback.
- `audio_gate.py` & `device_watcher.py` (`jarvis/voice/`): Offline `openwakeword` (`hey_jarvis`) ONNX wake detector (0 tokens while `ASLEEP`), mic mute gate, and audio device hot-swap watcher.
- `voice_offline.py` (`jarvis/voice/`): 100% offline CPU voice engine (`OfflineSTT` via `faster-whisper` int8 + `sounddevice`, `OfflineTTS` via Kyutai `pocket-tts` CPU streaming with `.safetensors` voice caching, `prepare_for_speech()`, and instant barge-in `stop_speaking()`).
- `local_llm.py`: Offline local Ollama brain (`127.0.0.1:11434`, default `qwen3.5:4b`, `keep_alive="5m"`) with `is_ollama_available()` (0.5s timeout), `local_chat()`, `local_vision_chat()`, `run_local_agent()`, `classify_intent()`, and `ask_local_brain` tool (0 API tokens).
- `secrets_manager.py`: Windows DPAPI-encrypted binary vault (`DATA_DIR / "vault.bin"`, stdlib `ctypes` `CryptProtectData`/`CryptUnprotectData` with `CRYPTPROTECT_UI_FORBIDDEN`, `pPromptStruct=None`, atomic write, user-only ACL) exposing `get_secret()`, `set_secret()`, `delete_secret()`, `has_secret()`, `wipe_all_secrets()`, `set_json_secret()`, and `get_json_secret()`.
- `settings_store.py`: Atomic non-secret user preferences (`DATA_DIR / "settings.json"`) with `load_settings()`, `save_settings()`, `needs_first_run_setup()`, and plugin/mode configuration.
- `cad_api.py`: Direct Onshape REST API client (`cad.onshape.com/api`, Basic Auth via `secrets_manager`) with `parse_onshape_url()`, `list_onshape_documents()`, `list_onshape_parts()`, and `export_onshape_stl()` (saves binary mm `.stl` into `DATA_DIR / "exports"`).
- `mcp_client.py`: Dynamic MCP client plugin (`DATA_DIR / "mcp_servers.json"`, stdio with `CREATE_NO_WINDOW` and Streamable HTTP) exposing `list_mcp_tools()` and `call_mcp_tool()`.
- `telemetry.py`: Zero-token hardware (`psutil` CPU/RAM/battery, `pynvml` GPU/VRAM/temp) and live Jarvis diagnostics collector (`get_telemetry_snapshot()`).
- `camera.py`, `comms.py`, `watchdog.py`: DirectShow laptop webcam vision, Windows `wpndatabase.db` Phone Link monitor + Gmail IMAP/SMTP, and 2-second reminder/battery daemon.
- `jarvis/platform/`: Thin OS adapter layer (`base.py`, `__init__.py`) with lazy Windows implementations (`windows/{uia.py,notifier.py,vault_dpapi.py,system.py}`) and typed macOS stubs (`macos/{accessibility.py,notifier.py,vault_keychain.py,system.py}`).
- `apps/windows/shell/{tray.py,hud.py,status_dot.py}` & `apps/windows/ui/hud.html`: System tray controller, frameless `pywebview` Live Telemetry HUD (`apps/windows/ui/hud.html` via `/ws/telemetry` & `/api/hud/action`), and always-on-top status dot (`ASLEEP`, `LISTENING`, `SPEAKING`, `EXECUTING`, `MUTED`).
- `apps/windows/packaging/jarvis.spec`, `apps/windows/packaging/jarvis.iss`, `apps/windows/scripts/{build_exe.ps1,setup_jarvis.ps1}`: PyInstaller 6.x `--onedir` build configuration (`Jarvis.exe`, `JARVIS_DEBUG_CONSOLE=1` toggle, pre-build `pytest` gate), Inno Setup installer, and Windows setup script.
- `apps/macos/`: Scaffolded macOS client directory (`ui/`, `packaging/`, `scripts/`, `README.md` sidecar API contract).

## Mandatory Engineering Rules
1. **Zero-token sleep:** Keep idle wake-word detection, watchdog polling, and hand-gesture tracking 100% local so `ASLEEP` state draws zero API tokens.
2. **Windowless Windows execution:** Always pass `creationflags=0x08000000` (`CREATE_NO_WINDOW`) on background `subprocess.Popen` / `subprocess.run` calls, keep `use_colors=False` in `uvicorn.Config`, and guard `sys.stdout`/`sys.stderr` when running under `pythonw.exe`.
3. **Fastest-tier priority:** Never route browser interactions through full-screen vision when Tier 0 CDP (`browser_dom_action` / `smart_click_ui`) can act directly on the DOM, and never run deep UIA COM tree walks on browser executables.
4. **Always verify edits:** Run `python -m py_compile` on every modified `.py` file and run `pytest` (configured in `pyproject.toml`, isolated via `tests/conftest.py`; Windows-only tests auto-skip off `win32` via `@pytest.mark.windows`) before finishing a task.
5. **No hardcoded drive paths or personal info in source code:** Never write literal drive paths or personal identifiers (names, email addresses, passwords) in any `.py` file. All paths must be resolved via `paths.py` (`APP_DIR`, `DATA_DIR`, and the named constants it exports). Secrets belong in Windows Credential Manager (`secrets_manager.py`) and user preferences belong in `DATA_DIR / "settings.json"` (`settings_store.py`).
