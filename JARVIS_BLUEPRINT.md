# JARVIS Blueprint — Living Project Specification

> **Repository State (audited 2026-12-18)**
> - **Checked-out branch:** `feat/hud-task-integration` (based on `feat/browser-uia-control` `1154700` -> `feat/task-engine-core` `7c5cd81`).
> - **Base branch:** `master` (`59063db` — *"fix: two-phase Windows factory reset without WAL file locks"*). On `master`, `jarvis/engine/` is empty. Sections covering `jarvis/engine/*` (Phase 1 + Phase 2 + Phase 3), `/api/tasks*`, built-in fs/shell/browser/UIA tools, `viewTasks` HUD panel, `tests/test_task_engine.py`, `tests/test_phase2_browser_uia.py`, and `tests/test_phase3_hud_tasks.py` remain tagged **`[feat/task-engine-core — unmerged]`** / **`[feat/browser-uia-control — unmerged]`** / **`[feat/hud-task-integration — unmerged]`** until merged into `master`.
> - **Secrets Policy:** This blueprint contains zero API keys, tokens, emails, personal names, or machine-specific drive paths.

---

## 1. One-Shot Rebuild Header

To recreate Jarvis cleanly inside an empty Windows 10/11 directory using Antigravity:

1. **Prerequisites:** Windows 10/11 (x64, build 17763+), Python 3.10–3.12 (lockfile generated on Python `3.10.11`; current local `.venv` runs Python `3.12.10`), optional NVIDIA GPU for CUDA/Ollama acceleration, optional Ollama on `127.0.0.1:11434` (default model `qwen3.5:4b`).
2. **Scaffold the tree:** Create the exact directory layout in Section 2 (`jarvis/{audio,core,desktop,engine,memory,security,tools,vision,voice}/`, `ui/`, `browser_extension/`, `config/`, `models/`, `packaging/`, `scripts/`, `tests/evals/`).
3. **Create the virtual environment & install dependencies:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install --upgrade pip
   .\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
   .\.venv\Scripts\python.exe -m pip install -e ".[dev,voice]"
   ```
   *(If targeting the Interactions API TaskEngine on `feat/task-engine-core`, pin `google-genai==2.34.0` — see Section 3 for version drift notes.)*
4. **Add static assets & config:**
   - `config/default_procedures.json` (starter Tier-0 procedures: `starter_open_notepad`, `starter_open_calculator`).
   - MediaPipe task bundles in `models/`: `hand_landmarker.task` and `gesture_recognizer.task`.
   - Manifest V3 extension in `browser_extension/` (`manifest.json`, `background.js`, `content.js`, `popup.html`, `popup.js`).
5. **Implement modules bottom-up:**
   1. `jarvis/core/paths.py`, `jarvis/core/reset.py`, `jarvis/security/secrets_manager.py`, `jarvis/core/settings_store.py`.
   2. `jarvis/core/model_router.py`, `jarvis/core/flight_recorder.py`, `jarvis/core/behavioral_router.py`, `jarvis/core/telemetry.py`.
   3. `jarvis/security/permission_broker.py`.
   4. `jarvis/memory/{memory,procedures,ai_memory_bridge,waterfall}.py`.
   5. `jarvis/audio/device_watcher.py`, `jarvis/voice/{stt_filter,voice_offline,audio_gate}.py`.
   6. `jarvis/core/{local_llm,mcp_client}.py`, `jarvis/tools/{actions,cad_api,comms}.py`, `jarvis/vision/{camera,gestures}.py`.
   7. `main.py`, `jarvis/core/{server,watchdog}.py`, `jarvis/desktop/{hud,tray,status_dot}.py`, root `tray.py`, `ui/{hud.html,app.css,app.js}`.
   8. *(Optional, from `feat/task-engine-core` / `feat/browser-uia-control`)* `jarvis/engine/{__init__,checkpoint_store,interactions_client,tools_adapter,browser_mcp,uia_tools,task_runner}.py`, plus the Task API routes and built-in/browser/UIA tool risk tiers.
6. **Verify before running:**
   ```powershell
   .\.venv\Scripts\python.exe -m py_compile main.py tray.py
   .\.venv\Scripts\python.exe -m pytest
   ```
   All tests in `tests/` must pass against isolated temp dirs (`tests/conftest.py` auto-redirects `JARVIS_DATA_DIR` and resets singletons).
7. **Build distributable (optional):** `.\scripts\build_exe.ps1` (runs `pytest` gate then PyInstaller `--onedir` using `packaging/jarvis.spec`), followed by `iscc packaging\jarvis.iss` for the Inno Setup installer.

---

## 2. System Architecture & Module Map

### 2.1 Repository Directory Tree

```text
<repo_root>/
├── main.py                              # Entrypoint, JarvisCore event loop, Gemini Live session, CLI (--hud / --backend)
├── tray.py                              # Compatibility shim -> jarvis.desktop.tray.main()
├── pyproject.toml                       # Package metadata (jarvis v0.9.0), deps, optional extras (dev, voice), pytest config
├── requirements.txt                     # Minimal unpinned dependency list
├── requirements-lock.txt                # Exact pinned lockfile (Python 3.10.11 baseline)
├── GEMINI.md                            # Repo-level Antigravity rules
├── JARVIS_BLUEPRINT.md                  # This living blueprint
├── LICENSE / THIRD-PARTY-LICENSES.txt
├── config/
│   └── default_procedures.json          # Starter Tier-0 safe procedure definitions
├── jarvis/
│   ├── __init__.py
│   ├── audio/
│   │   ├── __init__.py
│   │   └── device_watcher.py            # Windows Core Audio IMMNotificationClient + 1.5s poll hot-swap watcher
│   ├── core/
│   │   ├── __init__.py
│   │   ├── behavioral_router.py         # Deterministic utterance gates, target validation, failure detection, zero-LLM router
│   │   ├── flight_recorder.py           # Thread-safe rotating JSONL trace logger (10 MB, secret redaction)
│   │   ├── local_llm.py                 # Local Ollama brain (qwen3.5:4b), tool-calling loop, vision chat, intent classifier
│   │   ├── mcp_client.py                # Dynamic MCP client (stdio CREATE_NO_WINDOW + Streamable HTTP)
│   │   ├── model_router.py              # Gemini 4 smart router, v1beta client, Live/Generate config guardrails, Carbon->Hydrogen fallback
│   │   ├── paths.py                     # Centralized BASE_DIR/APP_DIR/RESOURCE_DIR & DATA_DIR (%LOCALAPPDATA%\Jarvis) resolution
│   │   ├── reset.py                     # Two-phase Windows WAL-safe Factory Reset (sentinel + pre-init wipe)
│   │   ├── server.py                    # FastAPI app factory, session/bridge auth, CSP/CORS/TrustedHost, REST + WS routes
│   │   ├── settings_store.py            # Atomic non-secret user preferences (DATA_DIR/settings.json)
│   │   ├── telemetry.py                 # Zero-token CPU/RAM/GPU/VRAM/battery + AC/battery power-profile collector
│   │   └── watchdog.py                  # 2s async daemon (reminders, battery alerts, WPN/Phone Link calls & messages)
│   ├── desktop/
│   │   ├── __init__.py
│   │   ├── hud.py                       # pywebview native shell (pill/drawer/workspace), Win32 chrome, Job Object cleanup
│   │   ├── status_dot.py                # Always-on-top tkinter status dot (click: mute, right-click: wake/sleep)
│   │   └── tray.py                      # pystray controller, single-instance mutex, spawns core/HUD/dot with shared token
│   ├── engine/                          # EMPTY on master; populated on [feat/task-engine-core] / [feat/browser-uia-control] / [feat/hud-task-integration]:
│   │   ├── __init__.py                  # [feat/task-engine-core] Lazy __getattr__ re-exports (avoids runpy warning)
│   │   ├── browser_mcp.py               # [feat/browser-uia-control] Playwright-MCP stdio adapter (mcp v2 Client + safety filters)
│   │   ├── checkpoint_store.py          # [feat/task-engine-core] SQLite WAL durable tasks + task_steps store
│   │   ├── hud_broker.py                # [feat/hud-task-integration] Non-blocking HudPermissionBroker (threading.Event, HIGH_RISK confirm)
│   │   ├── interactions_client.py       # [feat/task-engine-core] google-genai Interactions API wrapper & failover constants
│   │   ├── task_manager.py              # [feat/hud-task-integration] Background TaskManager, SSE ring buffer, parse_task_command()
│   │   ├── task_runner.py               # [feat/task-engine-core] Plan->Act->Verify->Re-plan loop, cancel/pause hooks, CLI entrypoint
│   │   ├── tools_adapter.py             # [feat/task-engine-core] Built-in fs/shell tools + optional browser/UIA wiring + CliPermissionBroker
│   │   └── uia_tools.py                 # [feat/browser-uia-control] pywinauto UIA backend tree tools (strictly capped, no coords)
│   ├── memory/
│   │   ├── __init__.py
│   │   ├── ai_memory_bridge.py          # Cross-AI bridge (ChatGPT/Claude/Gemini/MD/ZIP importer, DPAPI pairing token, SQLite+Chroma)
│   │   ├── memory.py                    # Persistent SQLite + FTS5 + ChromaDB memory, chat sessions CRUD, reminders, daily plan
│   │   ├── procedures.py                # Tier-0 Procedural Memory (SQLite + ChromaDB, safe whitelist, auto-stale healing)
│   │   └── waterfall.py                 # 3-tier FTS5 waterfall (own_memory -> jarvis_chats -> external_ai_chats) + file log indexer
│   ├── security/
│   │   ├── __init__.py
│   │   ├── permission_broker.py         # Fail-closed AUTO_ALLOW/CONFIRM/HIGH_RISK broker, HUD+voice sync, task grants, audit log
│   │   └── secrets_manager.py           # Windows DPAPI vault (vault.bin), ACL locking, session.token helpers, redact_secrets()
│   ├── tools/
│   │   ├── __init__.py
│   │   ├── actions.py                   # Tier-0 Chrome CDP, Win32 SendInput, Start Menu cache, OCR/visual clicks, scripts, web search
│   │   ├── cad_api.py                   # Direct Onshape REST API (documents, parts, binary mm STL export; opt-in)
│   │   └── comms.py                     # Windows wpndatabase.db reader + Gmail IMAP/SMTP tools
│   ├── vision/
│   │   ├── __init__.py
│   │   ├── camera.py                    # DirectShow webcam capture + Live camera frame streaming loop
│   │   └── gestures.py                  # MediaPipe HandLandmarker/GestureRecognizer, One-Euro + metric pinch + relative trackpad
│   └── voice/
│       ├── __init__.py
│       ├── audio_gate.py                # Offline openWakeWord (hey_jarvis) ONNX gate + TTS/tail-cooldown mic suppression
│       ├── stt_filter.py                # Whisper silence/hallucination/energy filter before Tier-0 or LLMs
│       └── voice_offline.py             # OfflineSTT (faster-whisper int8) + OfflineTTS (pocket-tts CPU streaming & barge-in)
├── browser_extension/                   # Manifest V3 "Jarvis Memory Bridge" (localhost-only ChatGPT/Claude/Gemini passive sync)
│   ├── manifest.json
│   ├── background.js
│   ├── content.js
│   ├── popup.html
│   └── popup.js
├── models/
│   ├── gesture_recognizer.task
│   └── hand_landmarker.task
├── packaging/
│   ├── jarvis.spec                      # PyInstaller 6.x --onedir spec with sensitive-file blocklist & JARVIS_DEBUG_CONSOLE toggle
│   └── jarvis.iss                       # Inno Setup 7 x64 per-user installer -> release/JarvisSetup-v1.0.0.exe
├── scripts/
│   ├── build_exe.ps1                    # Runs pytest gate, cleans build/dist, invokes PyInstaller (-DebugConsole switch)
│   ├── dump_last_glitch.py              # CLI trace viewer for flight_recorder.jsonl (--minutes/--file/--turn/--all/--tail)
│   └── setup_jarvis.ps1                 # Installs requirements.txt, creates Startup shortcut -> pythonw tray.py, launches tray
├── ui/
│   ├── hud.html                         # Frameless shell DOM (pill, quick drawer, chat/memory/procedures/tasks/settings/onboarding, approval cards)
│   ├── app.css                          # Theme/accent styling (auto/light/dark; mono/terracotta/slate/sage; task panel & approval tier cards)
│   └── app.js                           # HUD SPA logic, pywebview bridge, WS reconnect, authenticated SSE task streams, X-Jarvis-Session-Token auth
└── tests/                               # 19 test modules on master (+ test_task_engine.py, test_phase2_browser_uia.py, test_phase3_hud_tasks.py)
```

*(Runtime-generated and gitignored directories/files — never commit: `.venv/`, `build/`, `dist/`, `release/`, `chrome_profile/`, `*.db*`, `*.log`, `settings.json`, `memory.json`, `macros.json`, `.memory_migrated`, `.agents/`.)*

### 2.2 Module Responsibilities & Data Flow

| Module | Key Public Classes / Functions | Core Responsibility |
| --- | --- | --- |
| `main.py` | `Priority`, `AudioSpeakerPlayer`, `OfflineTTSPlayer`, `JarvisCore`, `build_uvicorn_config`, `get_hud_launch_cmd`, `request_graceful_shutdown`, `watch_hud_process`, `should_auto_open_hud`, `main` | Runs deferred Factory Reset before imports, sets DPI awareness, dispatches `--hud` when frozen/invoked directly, pops/generates `HUD_SESSION_TOKEN`, binds `127.0.0.1:8000` (with `use_colors=False`), launches background tasks (`event_loop`, `start_watchdog`, `camera_stream_loop`, optional `start_audio_gate`), runs `gemini-4-live` multi-turn voice session + text turns + Tier-0 + offline fallback. |
| `jarvis/core/paths.py` | `BASE_DIR`, `RESOURCE_DIR`, `APP_DIR`, `DATA_DIR`, `DB_PATH`, `CHROMA_DIR`, `MEMORY_JSON`, `MACROS_JSON`, `CHROME_PROFILE_DIR`, `LOG_DIR`, `AUDIT_LOG_JSONL`, `DEFAULT_PROCEDURES_JSON` | Single source of truth for read-only bundled assets (`sys._MEIPASS` when frozen) vs. writable runtime data (`JARVIS_DATA_DIR` override or `%LOCALAPPDATA%\Jarvis`). |
| `jarvis/core/reset.py` | `FACTORY_RESET_SENTINEL`, `IS_FACTORY_RESETTING`, `register_sqlite_connection`, `close_all_sqlite_connections`, `trigger_factory_reset`, `apply_pending_factory_reset` | Zero side-effect-import two-phase reset: blocks writes, checkpoints WAL + switches to `DELETE`, closes all thread-local connections, writes sentinel, relaunches; next boot wipes targets with retry before DB/vault/logging/WebView2 init. |
| `jarvis/core/model_router.py` | `FAST_MODEL`, `COMPLEX_MODEL`, `DEEP_MODEL`, `LIVE_MODEL`, `LIVE_API_VERSION`, `select_cloud_model`, `sanitize_thinking_level`, `build_gemini_client`, `build_live_connect_config`, `build_generate_config`, `generate_content_with_routing`, `is_carbon_fallback_error` | Deterministic cloud mode routing (`auto`/`fast`/`balanced`/`deep`), `v1beta` client construction, Gemini 4 guardrails, legacy Live model ID upgrade (`gemini-3.8-live` -> `gemini-4-live`), Carbon -> Hydrogen billing/quota fallback. |
| `jarvis/core/behavioral_router.py` | `is_tool_failure_result`, `validate_tool_call_targets`, `is_casual_or_incomplete_utterance`, `detect_missing_target_request`, `route_deterministic_command` | Pre-LLM STT/casual/missing-target gates, uniform tool failure detection, deterministic single/compound OS command routing (0 tokens). |
| `jarvis/core/flight_recorder.py` | `MAX_FLIGHT_BYTES` (10 MB), `FlightRecorder`, `begin_turn`/`end_turn`, `sanitize_value`, `record_stt_transcript`, `record_gesture_event`, `record_llm_tool_call`, `record_permission_decision`, `record_tool_result`, `record_tts_output` | Context-var `turn_id` tracing to `DATA_DIR/flight_recorder.jsonl` with `.1`–`.3` backups and recursive secret redaction. |
| `jarvis/core/local_llm.py` | `DEFAULT_OLLAMA_HOST`, `DEFAULT_LOCAL_MODEL` (`qwen3.5:4b`), `is_ollama_available`, `list_ollama_models`, `local_chat`, `local_vision_chat`, `classify_intent`, `run_local_agent`, `register_tools` (`ask_local_brain`) | Offline Ollama chat/vision/tool-calling agent loop (AC/battery VRAM-aware `num_ctx`, tool output truncation at 2400 chars, context-length 400 compaction retry, PermissionBroker gating). |
| `jarvis/core/mcp_client.py` | `MCPClientManager`, `ensure_mcp_config`, `list_mcp_tools`, `call_mcp_tool`, `register_tools` | Connects on demand to servers in `DATA_DIR/mcp_servers.json` via stdio (`_WindowlessPopen` enforcing `CREATE_NO_WINDOW`) or Streamable HTTP. |
| `jarvis/core/server.py` | `create_app`, `CommandPayload`, `MutePayload` | FastAPI server with CSP/HSTS-free local headers, `TrustedHostMiddleware`, localhost+extension CORS, `X-Jarvis-Session-Token` & `X-Jarvis-Bridge-Token` auth, REST routes, `/ws`, `/ws/telemetry`. |
| `jarvis/core/settings_store.py` | `SETTINGS_PATH`, `default_settings`, `load_settings`, `save_settings`, `reset_settings`, `needs_first_run_setup` | Thread-safe atomic JSON write (`settings.json.tmp` -> `os.replace`) keeping `enable_onshape`/`gestures_enabled` synced with `enabled_plugins`. |
| `jarvis/core/telemetry.py` | `is_on_battery`, `get_local_power_profile`, `get_telemetry_snapshot` | Zero-token hardware stats (`psutil`, optional `pynvml`) + VRAM/AC/battery scaling profile (`num_ctx`: 4096–16384, `keep_alive`: `2m`/`5m`). |
| `jarvis/core/watchdog.py` | `OfflineVoiceAnnouncer`, `start_watchdog` | Polls every 2s (configurable) for due reminders/daily plan, low battery (600s dedup), and `wpndatabase.db` Phone Link calls/notifications (600s dedup). |
| `jarvis/audio/device_watcher.py` | `PORTAUDIO_DISCONNECT_CODES`, `AudioDeviceSnapshot`, `AudioChangeEvent`, `is_audio_disconnect_error`, `reinitialize_sounddevice`, `AudioDeviceWatcher` | Core Audio default Capture/Render hot-swap monitor with 1.5s poll fallback for Bluetooth HFP/A2DP transitions; safe no-op off Windows. |
| `jarvis/desktop/hud.py` | `HudApi`, `get_window_state_path`, `clamp_window_geometry`, `load_window_state`, `save_window_state`, `apply_window_chrome`, `main` | Frameless `pywebview` shell supporting `pill`, `drawer`, and `workspace` modes, DWM dark titlebar & rounded corners, `Local\JarvisHudShowEvent` signaling, `private_mode=True` WebView2 storage, Win32 Job Object (`KILL_ON_JOB_CLOSE`) for child backend cleanup. |
| `jarvis/desktop/tray.py` | `JarvisTrayApp`, `main` | Single-instance mutex (`Local\JarvisTraySingletonMutex`), spawns `main.py`, `hud.py`, `status_dot.py` with shared `JARVIS_SESSION_TOKEN`, polls `/status` every 1s. *(See Section 7.4 caveat on unauthenticated tray requests.)* |
| `jarvis/desktop/status_dot.py` | `STATE_COLORS`, `main` | 20×20 topmost click-through-style `WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE` tkinter orb; left-click `/toggle_mute`, right-click `/wake` or `/sleep`. |
| `jarvis/memory/memory.py` | `get_chroma_client`, `create_chat_session`, `ensure_chat_session`, `list_chat_sessions`, `get_chat_session_messages`, `get_recent_session_history`, `rename_chat_session`, `delete_chat_session`, `append_session_turn`, `load_user_context_prompt`, `register_tools` (12 tools) | Primary SQLite + FTS5 (`turns`, `facts`, `chat_sessions`, `chat_summaries`, `reminders`, `daily_plan`, `user_profile`) + shared ChromaDB `PersistentClient` (`jarvis_memories`, ONNX `all-MiniLM-L6-v2`). |
| `jarvis/memory/procedures.py` | `SAFE_CACHEABLE_TOOLS`, `sanitize_to_portable`, `resolve_runtime_tokens`, `record_successful_trace`, `try_execute_procedure`, `format_tool_reply`, `list_saved_procedures`, `delete_procedure`, `register_tools` | Records only strictly read-only `SAFE_CACHEABLE_TOOLS` workflows; replays via anchored regex (>=2 static words) or ChromaDB (`jarvis_procedures`, sim >=0.88 / >=0.82 with regex); marks `stale` on any error. |
| `jarvis/memory/ai_memory_bridge.py` | `VALID_PROVIDERS`, `MAX_UPLOAD_BYTES` (50 MB), `MAX_ZIP_ENTRIES` (500), `MAX_ZIP_ENTRY_BYTES` (50 MB), `MAX_ZIP_UNCOMPRESSED_BYTES` (200 MB), `MAX_ZIP_RATIO` (100.0), `MAX_INGEST_MESSAGES` (100), `MAX_MESSAGE_BYTES` (32 KB), `ingest_messages`, `import_export_file`, `get_or_create_bridge_token`, `rotate_bridge_token`, `verify_bridge_token`, `search_external_memory`, `list_external_threads`, `delete_external_thread` | Cross-AI ingestion/import (ChatGPT `mapping`, Claude `chat_messages`, Gemini JSON/Takeout `MyActivity.json`, MD/TXT, bomb-guarded ZIP) into `external_ai_memory.db` + ChromaDB `external_ai_memory`. |
| `jarvis/memory/waterfall.py` | `ALL_MEMORY_TIERS`, `should_trigger_preturn_recall`, `sync_external_file_logs_to_fts`, `recall_memory_waterfall`, `flush_pending_external_promotions` | Always cascades deterministically across `own_memory -> jarvis_chats -> external_ai_chats` via FTS5 BM25 + escaped `LIKE` fallback, with injection-guard regexes and incremental `(mtime_ns, size)` file log indexing. |
| `jarvis/security/permission_broker.py` | `AUTO_ALLOW`, `CONFIRM`, `HIGH_RISK`, `TOOL_RISK_TIERS`, `classify_tool`, `extract_target`, `format_confirmation_prompt`, `format_spoken_prompt`, `ApprovalDecision`, `make_denied_result`, `PermissionBroker` | Fail-closed central gate (unknown tools -> `HIGH_RISK`), batch consolidation, 120s task-scoped grants, voice confirmation sync (`confirm approve` required for `HIGH_RISK`), TTS echo cooldown (0.30s), disconnects deny pending requests, redacted JSONL audit log. |
| `jarvis/security/secrets_manager.py` | `CRYPTPROTECT_UI_FORBIDDEN`, `redact_secrets`, `get_secret`, `set_secret`, `delete_secret`, `has_secret`, `set_json_secret`, `get_json_secret`, `wipe_all_secrets`, `write_session_token_file`, `read_session_token_file`, `remove_session_token_file` | Current-user Windows DPAPI vault (`vault.bin`) with entropy `JarvisAssistant-DPAPI-Vault-v1`, fail-closed writes (never overwrites unreadable vault), `icacls` user-only ACL, regex redaction. |
| `jarvis/tools/actions.py` | `register_tools` (29 tools: CDP, desktop, mouse/keyboard, visual, script, macro, file, volume/brightness, snip, clipboard, dictate, search, gestures) | Tier-0 Chrome CDP (`127.0.0.1:9222`), Win32 `SendInput`, Start Menu cache, OCR/visual clicks, PowerShell/Python script runner, DuckDuckGo web fallback, `search_external_ai_memory`. |
| `jarvis/tools/cad_api.py` | `parse_onshape_url`, `list_onshape_documents`, `list_onshape_parts`, `export_onshape_stl`, `register_tools` | Opt-in (`enable_onshape`) Onshape REST client (`cad.onshape.com/api`, Basic Auth from DPAPI vault), exports binary mm `.stl`. |
| `jarvis/tools/comms.py` | `fetch_wpn_notifications`, `register_tools` (`check_recent_notifications`, `handle_incoming_call`, `send_email`, `read_recent_emails`) | Reads Windows Phone Link / toast SQLite DB and Gmail IMAP/SMTP using vault credentials. |
| `jarvis/vision/camera.py` | `camera_stream_loop`, `register_tools` (`look_at_camera`, `toggle_live_camera`) | DirectShow webcam frame capture and Live camera JPEG streaming. |
| `jarvis/vision/gestures.py` | `OneEuroFilter`, `MetricPinchDetector`, `CursorMotionGuard`, `GestureStabilizer`, `LandmarkSmoother`, `HandGestureController`, `list_available_cameras`, `resolve_gesture_camera`, `register_tools` (3 tools) | Rotation-invariant MediaPipe Tasks gesture engine (`desktop`, `media`, `cad` modes), relative trackpad acceleration + open-palm clutch, 3D metric pinch hysteresis, teleport guard, virtual-camera MSMF priority, 0 API tokens. |
| `jarvis/voice/audio_gate.py` | `process_audio_chunk`, `start_audio_gate` | 16 kHz / 1280-sample (80 ms) ONNX `openwakeword` (`hey_jarvis`) gate; suppresses mic during mute, TTS playback, approval prompts, and tail cooldown (0.50s default). |
| `jarvis/voice/stt_filter.py` | `MIN_PEAK_FRAME_RMS` (`0.008`), `MIN_WHOLE_AUDIO_RMS` (`0.003`), `STTFilterResult`, `compute_audio_energy_metrics`, `filter_stt_transcript` | Drops silence hallucinations, subtitle outros, non-English scripts on `.en`, single stray fillers, repeated loops, and low-energy/high-compression Whisper output while preserving short control/approval words. |
| `jarvis/voice/voice_offline.py` | `BUILTIN_VOICES`, `list_input_microphones`, `resolve_input_microphone`, `list_available_voices`, `prepare_for_speech`, `OfflineSTT`, `OfflineTTS` | 100% offline CPU STT (`faster-whisper` int8) and TTS (Kyutai `pocket-tts` streaming with `.safetensors` voice cache and instant barge-in). |
| `jarvis/engine/*` **`[feat/task-engine-core]`** | `CheckpointStore`, `InteractionsClient`, `TaskRunner`, `CliPermissionBroker`, `build_default_tool_map`, `PLANNER_CHAIN`, `EXECUTOR_CHAIN`, `ALL_MUTATION_TOOLS` | Autonomous `Plan -> Act -> Verify -> Re-plan` engine over `google-genai` Interactions API with durable SQLite checkpoints, role-based failover, Ollama fallback, `finally:` browser teardown, and CLI runner (`python -m jarvis.engine.task_runner`). |
| `jarvis/engine/browser_mcp.py` **`[feat/browser-uia-control]`** | `PlaywrightMCPManager`, `BROWSER_TOOL_NAMES`, `BROWSER_MUTATION_TOOLS`, `BLOCKED_BROWSER_TOOL_NAMES`, `is_blocked_browser_tool`, `validate_navigation_url`, `resolve_npx_executable`, `build_playwright_mcp_args`, `adapt_browser_tool_args`, `truncate_snapshot`, `build_browser_tool_map` | Lazy single-session `@playwright/mcp@latest --isolated --no-webmcp --output-dir <DATA_DIR>/playwright_tmp` stdio client built on `mcp 2.3.0` (`Client` + `stdio_client`, `npx.cmd` on Windows, `CREATE_NO_WINDOW` + Job Object cleanup, `os.devnull` errlog). Caches live `input_schema["properties"]` from `list_tools()` to dynamically map `ref`/`target`, `element`, and `time`/`time_seconds`. Exposes 8 `browser_*` tools, blocks `browser_run_code_unsafe`/`browser_evaluate`/`webmcp_*`, rejects non-http/https schemes before spawning, truncates snapshots at `12000` chars. |
| `jarvis/engine/uia_tools.py` **`[feat/browser-uia-control]`** | `UIA_SAFE_READ_TOOLS`, `UIA_MUTATION_TOOLS`, `UIA_TOOL_NAMES`, `build_uia_tool_map` | Structured Windows UIA automation via lazy-imported `pywinauto` (`backend="uia"`, zero raw coordinates). Exposes 5 `uia_*` tools with daemon-thread wall-clock timeout guard (`10s` default, COM init/uninit), UWP-friendly hard-capped depth/nodes (`6`/`200` default, `6`/`300` max), browser executable refusal (routes to `browser_snapshot`), UIA Invoke/ValuePattern first, and literal `type_keys` escaping. |
| `jarvis/engine/hud_broker.py` **`[feat/hud-task-integration]`** | `DEFAULT_HUD_APPROVAL_TIMEOUT_S` (`300.0`), `HighRiskConfirmationError`, `HudPermissionBroker` | Thread-safe `PermissionBroker` subclass for background `TaskRunner` workers: `AUTO_ALLOW` runs immediately; `CONFIRM`/`HIGH_RISK` emit `approval_required` and block only the worker thread on `threading.Event` (default `300s` -> auto-deny `"hud_timeout"`); enforces `confirm_high_risk=True` on `HIGH_RISK` (keeps pending on reject; blocks generic WS bypass); `cancel_pending_for_task()` / `cancel_all_pending()` wake waits immediately on pause/cancel/shutdown. |
| `jarvis/engine/task_manager.py` **`[feat/hud-task-integration]`** | `MAX_EVENT_HISTORY` (`250`), `TaskManager`, `compute_step_counts`, `parse_task_command`, `get_task_manager`, `set_task_manager`, `reset_task_manager` | Singleton background `TaskRunner` orchestrator with daemon worker threads, per-task ring-buffered SSE event hub (`snapshot` + replay + live stream), FastAPI lifespan/shutdown teardown (cancels tasks, denies approvals, closes Playwright-MCP), optional WS `task_event` broadcast, and zero-LLM `parse_task_command()` routing (`/task [--browser] [--uia] [--model] [--no-local-fallback] <goal>` + explicit multi-step desktop/browser/file requests). |

### 2.3 Runtime Data Flow

```text
[Wake Word / HUD Text / Voice]
        │
        ▼
  stt_filter.py (noise/hallucination gate)
        │
        ▼
  JarvisCore (main.py) / /api/hud/command (server.py)
   ├── Tier-0 Procedural Cache (procedures.py, <30ms, 0 tokens, read-only tools only)
   ├── Pre-turn Memory Waterfall (waterfall.py: own_memory -> jarvis_chats -> external_ai_chats)
   ├── Cloud Mode: model_router.py (gemini-3.5-flash-lite / gemini-4-hydrogen / gemini-4-carbon / gemini-4-live)
   │      └── Billing/quota error on Carbon -> automatic Hydrogen fallback; Cloud outage -> Ollama fallback
   └── Offline Mode: local_llm.py (Ollama qwen3.5:4b, AC/battery num_ctx profile)
        │
        ▼ (every tool call)
  behavioral_router.validate_tool_call_targets()
        │
        ▼
  PermissionBroker (AUTO_ALLOW | CONFIRM | HIGH_RISK; fail-closed; HUD WS + voice approval; audit_log.jsonl)
        │
        ▼
  Tool Execution (CDP / Win32 / MCP / Onshape / Memory / Comms / Camera / Gestures)
        │
        ▼
  flight_recorder.jsonl + memory.py (turns/FTS5/ChromaDB) + HUD WebSocket (/ws, /ws/telemetry)
```

*(On `feat/task-engine-core`, standalone autonomous tasks run through `TaskRunner -> InteractionsClient -> CheckpointStore -> PermissionBroker -> tools_adapter`.)*

---

## 3. Runtime & SDK Constraints (Critical Workarounds)

### 3.1 Python & Pinned Dependencies (Lockfile vs. Active `.venv`)

| Package | `requirements-lock.txt` (Python `3.10.11` baseline) | Current `.venv` (`Python 3.12.10`) | Notes |
| --- | --- | --- | --- |
| `google-genai` | `2.33.0` | **`2.34.0`** | **Drift:** `feat/task-engine-core` targets `2.34.0` (`Client.interactions` requires `>=2.3.0`). Update lockfile when merging. |
| `chromadb` | `1.5.9` | `1.5.9` | Uses local ONNX `DefaultEmbeddingFunction` (`all-MiniLM-L6-v2`). |
| `fastapi` | `0.162.5` | `0.165.0` | Minor drift between lockfile and active `.venv`. |
| `uvicorn` | `0.54.0` | `0.55.0` | Always configure `use_colors=False` under `pythonw.exe`. |
| `mcp` | `2.3.0` | `2.3.0` | Pinned in `requirements.txt` (`mcp==2.3.0`) and `pyproject.toml` (`>=2.0.0,<3.0.0`). v2.x uses `mcp.Client` + `stdio_client` (`CallToolResult.is_error`, `structured_content`) with built-in Windows `CREATE_NO_WINDOW` + Job Object cleanup. |
| `pywinauto` **`[feat/browser-uia-control]`** | *(not in lockfile yet)* | **`0.6.9`** | Pinned in `requirements.txt` (`pywinauto==0.6.9`) and `pyproject.toml` (`>=0.6.9,<1.0.0`) for native Windows UIA (`backend="uia"`). |
| `mediapipe` | `1.2.3` | `1.2.3` | Tasks API (`hand_landmarker.task` / `gesture_recognizer.task`). |
| `numpy` | `2.2.6` | `2.5.5` | Major/minor drift in `.venv` vs. Python 3.10 lockfile. |
| `ollama` | `0.6.3` | `0.6.4` | Fallback omits `think` kwarg on `TypeError` for older clients. |
| `onnxruntime` | `1.23.2` | `1.32.0` | Powers `openwakeword`, `rapidocr-onnxruntime`, and ChromaDB embeddings. |
| `pywebview` | `6.2.1` | `6.2.1` | WebView2 runtime (`private_mode=True`). |
| `pywin32` / `uiautomation` | `312` / `2.0.29` | `312` / `2.0.29` | Win32 APIs and non-browser UIA (never deep-walk browsers). |
| `pytest` | `9.2.0` | `9.2.0` | Configured via `pyproject.toml` (`testpaths=["tests"]`, `addopts="-v --tb=short"`). |
| Optional `[voice]` | *(not in lockfile)* | `faster-whisper 1.2.1`, `pocket-tts 4.0.1`, `sounddevice 0.5.6`, `torch 2.15.0+cpu` | Installed separately via `pip install -e ".[voice]"`. |

*(Also notable: `requirements.txt` is mostly unpinned and omits several runtime deps like `chromadb`, `mediapipe`, `ollama`, `pywebview`; Phase 2 pins `mcp==2.3.0` and `pywinauto==0.6.9` in `requirements.txt` — refresh `requirements-lock.txt` when merging.)*

### 3.2 Gemini / `google-genai` SDK Critical Workarounds

1. **No `minimal` thinking on Gemini 4 / 3.8 / 3.6 Flash:**
   - On `master` (`jarvis/core/model_router.py`), `sanitize_thinking_level()` coerces empty or `"minimal"` to `"medium"` for `gemini-4-hydrogen` and `gemini-4-carbon`; fast models (`gemini-3.5-flash-lite`) default to `"minimal"`.
   - On `feat/task-engine-core` (`interactions_client.py`), `_NO_MINIMAL_PREFIXES` also covers `gemini-3.8-flash` and `gemini-3.6-flash` (coercing `"minimal"` to `"low"`).
2. **Minimum output tokens on Gemini 4 text models:**
   - `model_router.py`: `DEFAULT_COMPLEX_MAX_OUTPUT_TOKENS = 32768` enforced on `gemini-4-hydrogen` / `gemini-4-carbon`.
   - `interactions_client.py` `[feat/task-engine-core]`: leaves `max_output_tokens` unset by default, and enforces `>= 16384` (`DEFAULT_PLANNING_MIN_OUTPUT_TOKENS`) when explicitly supplied for planning/recovery turns to prevent truncated JSON plans.
3. **Explicit caching unsupported on `gemini-4-hydrogen`:**
   - `EXPLICIT_CACHE_UNSUPPORTED_MODELS = frozenset({COMPLEX_MODEL})`. `build_generate_config()` strips `cached_content` and `create_explicit_cache_if_supported()` returns `None` for Hydrogen.
4. **Gemini 4 Live (`v1beta`) config sanitizer:**
   - `build_live_connect_config()` always uses `api_version="v1beta"`, `response_modalities=["AUDIO"]`, enables `output_audio_transcription` (and optional `input_audio_transcription`) + `session_resumption`, strips `code_execution` / `thinking_config` / `thinking_level`, NEVER sends `proactive_audio=False`, and auto-upgrades empty or `gemini-3.8-live` / legacy `gemini-(3.8|2.[05])-.*(live|native-audio)` IDs to `gemini-4-live`.
5. **No deprecated Gemini 2.5 model IDs:** Enforced by `tests/test_hygiene.py`.
6. **`_gaos` `429 Retry-After` sleep bypass (`google-genai==2.34.0`) `[feat/task-engine-core]`:**
   - In `google-genai 2.34.0`, `google.genai._gaos.google_genai._DEFAULT_MAX_RETRIES = 2` translates to `max_retries = 3` when `retry_options` is omitted; `attempts=1` still executes 2 calls if status matches; `http_status_codes=[]` is treated as **falsy** and falls back to `['408', '409', '429', '5XX']`, so a `429` with `Retry-After: 3600` triggers `time.sleep(3600)`. Also `BaseApiClient.retry_args` mutates `attempts=0` to `1` in place.
   - **Workaround:** `build_interactions_client()` passes `types.HttpRetryOptions(attempts=1, http_status_codes=[408], ...)` — non-empty `[408]` prevents `_gaos` from matching `429`/`503`/`504`, surfacing errors immediately for `TaskRunner` failover with zero sleep.
7. **Turn-scoped Interactions API fields `[feat/task-engine-core]`:**
   - Always re-send `model`, `system_instruction`, `tools`, `generation_config`, and `response_format` (`{"type": "text", "mime_type": "application/json", "schema": Model.model_json_schema()}`) on **every** turn, even when chaining via `previous_interaction_id`.

### 3.3 Windows-Specific Engineering Rules

1. **Zero-token sleep:** `openwakeword`, `watchdog`, and `gestures` run 100% locally (`ASLEEP` consumes 0 API tokens).
2. **Windowless execution:** Pass `creationflags=0x08000000` (`CREATE_NO_WINDOW`) on background `subprocess.Popen`/`subprocess.run` (including `mcp_client._WindowlessPopen`, `icacls` in `secrets_manager.py`, tray/HUD launchers, and `run_shell_command` in `tools_adapter.py`). Keep `use_colors=False` in `uvicorn.Config`, and guard `sys.stdout`/`sys.stderr` when `None` (`pythonw.exe` / frozen windowed exe).
3. **Fastest-tier priority:** Route browser interactions via Tier-0 CDP (`127.0.0.1:9222`, `browser_dom_action` / `smart_click_ui`) — never deep UIA COM tree walks on browser executables.
4. **No hardcoded drive paths or PII:** Resolve everything via `jarvis.core.paths`. Enforced by `tests/test_hygiene.py`.
5. **Windows DPAPI vault:** `CryptProtectData`/`CryptUnprotectData` via stdlib `ctypes` with `CRYPTPROTECT_UI_FORBIDDEN (0x01)`, **never** `CRYPTPROTECT_LOCAL_MACHINE (0x04)`, `pPromptStruct=None`, entropy `b"JarvisAssistant-DPAPI-Vault-v1"`, atomic `.bin.tmp` replace, and `icacls /inheritance:r /grant:r <USER>:(R,W)`.
6. **Two-phase WAL-safe Factory Reset:** Windows throws `WinError 32` if unlinking an open SQLite WAL file. Phase 1 sets `IS_FACTORY_RESETTING=True`, stops workers, runs `PRAGMA wal_checkpoint(TRUNCATE)` + `PRAGMA journal_mode=DELETE`, closes registered connections, writes `factory_reset.pending`, exits/relaunches. Phase 2 runs at top of `main.py` / `tray.py` BEFORE importing SQLite/Vault/Settings/logging/WebView2, deleting targets with 3.0s / 0.2s retry loop and keeping sentinel if any file remains locked.
7. **Process lifetime coupling:** `hud.py` uses a Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) to kill a HUD-spawned backend when the HUD exits. When frozen, `main.py` runs `watch_hud_process()` to gracefully shut down when HUD exits.
8. **PyInstaller hygiene:** `packaging/jarvis.spec` filters out `.env*`, `vault.bin`, `session.token`, `settings.json`, `window_state.json`, `token.json`, `google_oauth.json`, `*.db*`, `*.sqlite*`, `*.log`, `tests/`, and `.git/`.

---

## 4. TaskEngine & Role-Based Routing Spec

### 4.1 Cloud Model Router on `master` (`jarvis/core/model_router.py`)

Active on `master` today for interactive HUD/voice turns:
- **Canonical IDs:** `FAST_MODEL="gemini-3.5-flash-lite"`, `COMPLEX_MODEL="gemini-4-hydrogen"`, `DEEP_MODEL="gemini-4-carbon"`, `LIVE_MODEL="gemini-4-live"`.
- **Modes (`cloud_model_mode` in `settings.json`):** `auto` (default), `fast` (always Flash-Lite), `balanced` (always Hydrogen), `deep` (always Carbon).
- **`auto` mode rules:**
  - `DEEP_MODEL`: matches `_DEEP_REASONING_RE` (architecture, multi-file, heavy debug/refactor, root cause, race condition, deadlock, security audit, etc.), OR `is_coding_task and (len >= 400 or _HEAVY_AGENT_HINT_RE)`, OR `(is_coding_task or has_attachments) and len >= 1200`.
  - `FAST_MODEL`: short (<72 chars) non-coding, no-attachment OS commands matching `_SIMPLE_OS_CMD_RE` (and not coding/analysis).
  - `COMPLEX_MODEL`: `is_coding_task`, `has_attachments`, `_CODING_TASK_RE`, `_COMPLEX_ANALYSIS_RE`, `len >= 280`, or `word_count >= 45`.
  - Fallback default: `FAST_MODEL`.
- **Carbon -> Hydrogen fallback:** On HTTP `402`/`403`/`429` or billing/quota/permission keywords (`_CARBON_FALLBACK_KEYWORDS`), `generate_content_with_routing()` automatically retries on `gemini-4-hydrogen`. Non-billing errors propagate.
- **Deterministic pre-LLM router (`behavioral_router.py`):** Filters noise, greetings/hypotheticals, and missing targets; splits compound commands (`and then` / `then` / verb-leading `and`); maps 16 OS/app/browser/media/memory command families directly to tool calls (0 tokens).

### 4.2 Autonomous TaskEngine Spec **`[feat/task-engine-core — unmerged]`**

> Exists on local branch `feat/task-engine-core` (`ecdc7c5`). **Not yet merged into `master`.**

- **Role-Based Failover Chains (`interactions_client.py`):**
  ```python
  PLANNER_CHAIN = (
      "gemini-4-hydrogen",
      "gemini-3.8-flash",
      "gemini-3.6-flash",
      "gemini-3.5-flash-lite",
      "gemini-3.1-flash-lite",
  )
  EXECUTOR_CHAIN = (
      "gemini-3.6-flash",
      "gemini-3.8-flash",
      "gemini-3.5-flash-lite",
      "gemini-3.1-flash-lite",
      "gemini-4-hydrogen",
  )
  ```
  `DEFAULT_FAILOVER_CHAIN = PLANNER_CHAIN`. Planner chain serves `plan`, `planning`, `initial_plan`, `replan`, `re_plan`, `re-plan`, `recovery`, `recover`; executor chain serves `act`, `verify`, synthesis, and all other phases.
- **Thinking Levels (`select_thinking_level(phase, model)`):**
  - `plan` / `replan` / `recovery` / `tough_reasoning` / `deep_reasoning` / `debug` / `architecture` -> `"high"`.
  - `act` / `action` / routine tool execution -> `"low"`.
  - `verify` / synthesis / review / default -> `"medium"`.
  - Guardrail: NEVER sends `"minimal"` to `gemini-4-hydrogen`, `gemini-4-carbon`, `gemini-3.8-flash`, or `gemini-3.6-flash`.
- **Timeouts & Limits:**
  - `DEFAULT_PLAN_TIMEOUT_S = 120.0` (planning/re-planning/recovery).
  - `DEFAULT_STEP_TIMEOUT_S = 45.0` (ACT/VERIFY).
  - `DEFAULT_INTERACTION_TIMEOUT_S = 120.0` (`120_000` ms client default).
  - `DEFAULT_PLANNING_MIN_OUTPUT_TOKENS = 16384`.
  - `DEFAULT_MAX_REPLANS = 2`, `DEFAULT_MAX_STEP_ATTEMPTS = 2`, `DEFAULT_MAX_TOOL_ROUNDS = 12`, `DEFAULT_MAX_TOTAL_STEPS = 40`.
  - `DEFAULT_SDK_RETRY_ATTEMPTS = 1`, `DEFAULT_SDK_RETRY_STATUS_CODES = (408,)` (disables SDK sleeps on `429`/`503`/`504`).
- **Cooldowns, Timing & Transient Retry (`task_runner.py`, `interactions_client.py`):**
  - **Daily `429` quota:** `is_daily_quota_error()` checks keywords (`requests per day`, `generaterequestsperday`, `per day`, `daily quota`, `daily limit`, etc.). Marks model in both per-runner and process-wide daily cooldown sets, clears `last_interaction_id`, emits `model_cooldown`, and immediately advances to next model in chain.
  - **Transient `503` & timeout cooldown:** `is_transient_503_error()` triggers **exactly 1 retry** after `TRANSIENT_503_RETRY_DELAY_S = 2.5`s (emits `retry_transient`). Client/server timeouts (`408`/`504`/`TimeoutError`/`httpx.TimeoutException`/timeout keywords) and `503`s failing after that single retry place the model on a **`TRANSIENT_COOLDOWN_S = 300.0`s** per-process cooldown (falls back to transiently cooled models soonest-to-expire first if every model in the chain is cooled down; `clear_model_cooldowns()` clears both daily and transient sets).
  - **Accurate tool status & latency:** `InteractionsClient._execute_single_tool()` marks `is_error=True` whenever a tool returns `{"ok": false}` or `status="error"`, and starts `perf_counter()` strictly **after** `PermissionBroker.request_approval_sync()` returns so human approval waits do not inflate tool `latency_ms`.
  - **Expired `previous_interaction_id` (`400`):** Clears persisted interaction ID, builds summary from SQLite checkpoint, replays once (`checkpoint_replay`).
  - **Other failover errors (`429`/`503`/`504`/quota/timeout):** Clears interaction ID and advances chain.
  - **Local Ollama fallback:** When all cloud models fail (and `enable_local_fallback=True`), runs a **`OLLAMA_HEALTH_CHECK_TIMEOUT_S = 2.0`s** `GET /api/tags` pre-check verifying reachability + configured model presence. If unreachable, fails fast (<3s). If reachable, invokes `run_local_agent(..., timeout=OLLAMA_COLD_LOAD_TIMEOUT_S=120.0)`.
- **`Plan -> Act -> Verify -> Re-plan` Loop:**
  1. **Plan:** Emits `planning_started` (printed & flushed immediately as `[PLANNING] model=... thinking=high` in CLI) **before** calling the planner API, then generates structured `PlanOutput` (ordered `PlanStep` list with testable `expected_postcondition`, or raises `MissingToolError` fast if required tools are absent).
  2. **Act:** Executes current step with `EXECUTOR_CHAIN` (`thinking_level="low"`, up to `DEFAULT_MAX_TOOL_ROUNDS=12` manual `function_call` -> `PermissionBroker` -> `function_result` rounds).
  3. **Verify (Strict Auto-Verify Rules — `_should_skip_verify_llm`):**
     - **May skip LLM verify ONLY when ALL hold:**
       - `len(tool_events) == 1` (multi-tool synthesis ALWAYS runs LLM verify),
       - no event is `denied` or `is_error`,
       - no event is in `ALL_MUTATION_TOOLS` (`write_file`, `run_shell_command`, `browser_click`, `browser_type`, `browser_press_key`, `uia_click_control`, `uia_type_text`, `uia_send_keys` ALWAYS run LLM verify at `"medium"`, even when `phase == "verification"`),
       - `_is_ok_tool_result(ev.result)` is true,
       - step phase is `"verification"` OR tool is in `BUILTIN_SAFE_READ_TOOLS` (`list_directory`, `read_file`, `search_files`) OR **`[feat/browser-uia-control]`** `_PHASE2_SAFE_READ_AUTO_VERIFY_TOOLS` (`uia_list_windows`, `uia_inspect_window`, `browser_navigate`, `browser_snapshot`),
       - `_has_nonempty_payload(ev)` is true (e.g., empty `search_files` with `matches=[]`/`count=0`, `node_count=0`, or empty `snapshot`/`output` does NOT auto-verify).
     - Otherwise runs structured `VerificationOutput` check at `thinking_level="medium"`.
  4. **Retry / Re-plan:** Failed steps retry up to `DEFAULT_MAX_STEP_ATTEMPTS=2`; double failure triggers bounded re-plan via `PLANNER_CHAIN` at `"high"` (up to `DEFAULT_MAX_REPLANS=2`).
  5. **Pause / Resume & Cleanup:** Persists status, active model, `last_interaction_id`, `plan_json`, `current_step_index`, and step history after each transition; resume rotates full chain starting at last active model. **`[feat/browser-uia-control]`** `_run_loop()` and CLI `_cli_main()` always call `runner.close()` in a `finally:` block so Playwright-MCP subprocesses are torn down on completion, error, or `KeyboardInterrupt`.

---

## 5. Database & Persistence Schemas

All mutable files live under `DATA_DIR` (`JARVIS_DATA_DIR` env override, else `%LOCALAPPDATA%\Jarvis`). All SQLite connections use `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `check_same_thread=False`, `timeout=10`, and register with `jarvis.core.reset.register_sqlite_connection()`. (`jarvis_memory.db` and `external_ai_memory.db` also enable `PRAGMA foreign_keys=ON`.)

### 5.1 `%LOCALAPPDATA%\Jarvis\jarvis_memory.db` (`jarvis/memory/memory.py`, `procedures.py`, `checkpoint_store.py`)

- **`chat_sessions`:** `id TEXT PRIMARY KEY`, `title TEXT NOT NULL DEFAULT 'New Chat'`, `created_at TEXT NOT NULL`, `updated_at TEXT NOT NULL`, `mode TEXT NOT NULL DEFAULT 'cloud'`. Index: `idx_chat_sessions_updated(updated_at DESC)`.
- **`turns`:** `id INTEGER PRIMARY KEY AUTOINCREMENT`, `session_id TEXT NOT NULL`, `timestamp TEXT NOT NULL`, `user_text TEXT NOT NULL DEFAULT ''`, `jarvis_text TEXT NOT NULL DEFAULT ''`. Indexes: `idx_turns_ts(timestamp)`, `idx_turns_session(session_id)`, `idx_turns_session_id(session_id, id)`.
- **`turns_fts` (FTS5, `tokenize='porter unicode61'`):** `user_text`, `jarvis_text`, `session_id UNINDEXED`, `turn_id UNINDEXED`, `timestamp UNINDEXED`. Kept synced via triggers `turns_ai`, `turns_ad`, `turns_au`.
- **`facts`:** `id INTEGER PRIMARY KEY AUTOINCREMENT`, `key TEXT NOT NULL`, `value TEXT NOT NULL DEFAULT ''`, `source TEXT NOT NULL DEFAULT 'manual'`, `updated_at TEXT NOT NULL`. Unique index: `idx_facts_key(key)`.
- **`facts_fts` (FTS5, `tokenize='porter unicode61'`):** `key`, `value`, `source`, `updated_at UNINDEXED`. Kept synced via triggers `facts_ai`, `facts_ad`, `facts_au`.
- **`reminders`:** `id TEXT PRIMARY KEY`, `title TEXT NOT NULL`, `recurrence TEXT NOT NULL DEFAULT 'once'`, `due_at TEXT NOT NULL DEFAULT ''`, `time_hhmm TEXT NOT NULL DEFAULT ''`, `triggered INTEGER NOT NULL DEFAULT 0`, `last_triggered_date TEXT NOT NULL DEFAULT ''`.
- **`daily_plan`:** `id TEXT PRIMARY KEY`, `time_slot TEXT NOT NULL`, `end_time TEXT NOT NULL DEFAULT ''`, `task TEXT NOT NULL`, `remind INTEGER NOT NULL DEFAULT 1`, `last_triggered_date TEXT NOT NULL DEFAULT ''`.
- **`user_profile`:** `section TEXT NOT NULL`, `key TEXT NOT NULL`, `value TEXT NOT NULL`, `PRIMARY KEY (section, key)`.
- **`chat_summaries`:** `session_id TEXT PRIMARY KEY`, `title TEXT NOT NULL DEFAULT ''`, `summary TEXT NOT NULL DEFAULT ''`, `updated_at TEXT NOT NULL`, `turn_count INTEGER NOT NULL DEFAULT 0`. Index: `idx_chat_summaries_updated(updated_at DESC)`.
- **`procedures` (`jarvis/memory/procedures.py`):** `id TEXT PRIMARY KEY`, `intent_template TEXT NOT NULL`, `regex_pattern TEXT NOT NULL DEFAULT ''`, `params_json TEXT NOT NULL DEFAULT '[]'`, `steps_json TEXT NOT NULL DEFAULT '[]'`, `risk_level TEXT NOT NULL DEFAULT 'safe'`, `status TEXT NOT NULL DEFAULT 'active'`, `success_count INTEGER NOT NULL DEFAULT 0`, `fail_count INTEGER NOT NULL DEFAULT 0`, `last_used TEXT DEFAULT ''`, `created_at TEXT NOT NULL`.
- **`tasks` `[feat/task-engine-core — unmerged]`:** `task_id TEXT PRIMARY KEY`, `goal TEXT NOT NULL`, `status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','paused','completed','failed'))`, `active_model TEXT NOT NULL DEFAULT ''`, `last_interaction_id TEXT DEFAULT NULL`, `plan_json TEXT NOT NULL DEFAULT '[]'`, `current_step_index INTEGER NOT NULL DEFAULT 0`, `created_at TEXT NOT NULL`, `updated_at TEXT NOT NULL`, `error_summary TEXT NOT NULL DEFAULT ''`, `final_output TEXT NOT NULL DEFAULT ''` **`[feat/hud-task-integration]`** (added idempotently via `ALTER TABLE` migration for existing DBs). Index: `idx_tasks_status_updated(status, updated_at DESC)`.
- **`task_steps` `[feat/task-engine-core — unmerged]`:** `id INTEGER PRIMARY KEY AUTOINCREMENT`, `task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE`, `step_index INTEGER NOT NULL`, `description TEXT NOT NULL`, `phase TEXT NOT NULL DEFAULT 'act'`, `tool_name TEXT NOT NULL DEFAULT ''`, `tool_args_json TEXT NOT NULL DEFAULT '{}'`, `expected_postcondition TEXT NOT NULL DEFAULT ''`, `actual_result TEXT NOT NULL DEFAULT ''`, `status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','running','verified','failed','skipped'))`, `attempts INTEGER NOT NULL DEFAULT 0`, `model_used TEXT NOT NULL DEFAULT ''`, `thinking_level TEXT NOT NULL DEFAULT ''`, `latency_ms INTEGER NOT NULL DEFAULT 0`, `created_at TEXT NOT NULL`. Index: `idx_task_steps_task_idx(task_id, step_index)`.

### 5.2 `%LOCALAPPDATA%\Jarvis\external_ai_memory.db` (`jarvis/memory/ai_memory_bridge.py`)

- **`external_threads`:** `id INTEGER PRIMARY KEY AUTOINCREMENT`, `provider TEXT NOT NULL`, `external_thread_id TEXT NOT NULL`, `title TEXT NOT NULL DEFAULT ''`, `url TEXT NOT NULL DEFAULT ''`, `created_at TEXT NOT NULL DEFAULT ''`, `updated_at TEXT NOT NULL DEFAULT ''`, `UNIQUE(provider, external_thread_id)`. Index: `idx_ext_threads_provider(provider, updated_at DESC)`.
- **`external_messages`:** `id INTEGER PRIMARY KEY AUTOINCREMENT`, `thread_id INTEGER NOT NULL REFERENCES external_threads(id) ON DELETE CASCADE`, `role TEXT NOT NULL`, `content TEXT NOT NULL`, `created_at TEXT NOT NULL DEFAULT ''`, `content_hash TEXT UNIQUE`. Index: `idx_ext_msgs_thread(thread_id, id)`.
- **`external_messages_fts` (FTS5, `tokenize='porter unicode61'`):** `content`, `title`, `provider` (manually synced via `rowid = external_messages.id`).
- **`sync_meta`:** `key TEXT PRIMARY KEY`, `value TEXT NOT NULL DEFAULT ''` (stores `last_sync_at` and `file_idx:<rel>` signatures).

### 5.3 ChromaDB & Other Files Under `%LOCALAPPDATA%\Jarvis`

- **`chroma_db/`** (`chroma.sqlite3` + HNSW segments, cosine space, local ONNX `all-MiniLM-L6-v2`): collections `jarvis_memories`, `jarvis_procedures`, `external_ai_memory`.
- **`vault.bin`:** DPAPI-encrypted JSON dict of secrets (`gemini_api_key`, `google_api_key`, `google_oauth_json`, `google_token_json`, `onshape.access_key`, `onshape.secret_key`, `hf_token`, `bridge_token`).
- **`session.token`:** Ephemeral HUD session token written atomically on server start with owner-only ACL, removed on exit (guarded by token match).
- **`settings.json`:** Atomic non-secret preferences (`setup_completed`, `user_name`, `user_context`, `default_mode`, `cloud_model_mode`, `response_style`, `local_model`/`ollama_model`, `offline_stt_model`, `offline_tts_voice`, `microphone_device_name`, `speak_offline_text_replies`, `enable_onshape`, `gestures_enabled`, `gesture_*`, `doc_search_root`/`doc_search_folders`, `auto_open_hud`, `theme_mode`, `accent_color`, `pill_position`, `enabled_plugins`).
- **`mcp_servers.json`:** `{"servers": {...}}` definitions for stdio/Streamable HTTP MCP servers.
- **`window_state.json`:** Persisted HUD mode/geometry clamped to current monitor bounds.
- **`audit_log.jsonl`:** Append-only redacted PermissionBroker decisions.
- **`flight_recorder.jsonl` (+ `.1`..`.3`):** Structured per-`turn_id` diagnostics (rotates at 10 MB).
- **`logs/`** (`jarvis_boot.log`), **`crash.log`**, **`hud_error.log`**, **`chrome_profile/`**, **`memory.json`** (legacy migration source), **`macros.json`**, **`.memory_migrated`**, **`factory_reset.pending`** (ephemeral reset sentinel).

---

## 6. Security & Permission Model

### 6.1 DPAPI Secret Vault & Redaction (`jarvis/security/secrets_manager.py`)

- Strictly current-user Windows DPAPI (`CRYPTPROTECT_UI_FORBIDDEN=0x01`, never `LOCAL_MACHINE`, `pPromptStruct=None`, atomic `.bin.tmp` write, `icacls` user-only R/W ACL).
- `set_secret()` / `delete_secret()` **fail closed** if an existing vault cannot be decrypted/parsed (never overwrites with `{}`).
- `redact_secrets()` masks `AIza...`, `AQ....`, `sk-...`, `hf_...`, `Bearer ...`, auth headers (`X-Jarvis-Bridge-Token`, `X-Jarvis-Session-Token`, `Authorization`), and JSON token fields before logging/error returns.

### 6.2 HTTP & WebSocket Authentication (`jarvis/core/server.py`)

- **HUD Session Token (`X-Jarvis-Session-Token`):** Generated per launch (`secrets.token_urlsafe(32)` or popped from `JARVIS_SESSION_TOKEN` / `JARVIS_HUD_TOKEN`). Compared via `hmac.compare_digest`. Protects all privileged REST routes; missing/invalid returns `401`.
- **WebSocket Auth (`/ws`, `/ws/telemetry`):** Accepts either `X-Jarvis-Session-Token` header or an initial JSON auth frame `{"type":"auth","token":"..."}` within 3.0s; otherwise closes with code `1008`.
- **Browser Extension Bridge Token (`X-Jarvis-Bridge-Token`):** Separate DPAPI-stored token (`bridge_token`) scoped strictly to `POST /api/memory/ingest` and `GET /api/memory/ping`. Cannot access privileged HUD endpoints (privilege separation).
- **Localhost & Browser Defenses:**
  - Server binds strictly to `127.0.0.1` (or `localhost`).
  - `TrustedHostMiddleware`: `["127.0.0.1", "localhost", "testserver"]`.
  - `CORSMiddleware`: `http://127.0.0.1:<port>`, `http://localhost:<port>`, and `^chrome-extension://[a-p]{32}$`; `allow_credentials=False`.
  - Security headers: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, strict CSP (`default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self' ws://127.0.0.1:* http://127.0.0.1:* ws://localhost:*; object-src 'none'; base-uri 'none'; frame-ancestors 'none'`).
  - `/api/memory/bridge-status` and `/api/memory/bridge-token` additionally check `_is_local_request()`.
- **Upload / Archive Guards:** `50 MB` raw upload, `500` ZIP entries max, `50 MB`/entry, `200 MB` total uncompressed, `100:1` max compression ratio, rejects absolute/drive/`..` entry paths, `100` messages/ingest batch, `32 KB`/message.

### 6.3 `PermissionBroker` Risk Tiers (`jarvis/security/permission_broker.py`)

**Fail-closed invariant:** Any unknown or unclassified tool defaults to `HIGH_RISK`. If neither HUD WebSocket nor active voice approval is connected, gated calls deny immediately (`reason="no_hud_connected"`). Pending approvals cancel fail-closed on last-HUD disconnect (unless voice is active).

- **`AUTO_ALLOW` (zero prompting):**
  - Lookups/read-only: `browser_inspect_page`, `inspect_active_app`, `analyze_screen`, `list_open_taskbar_apps`, `read_clipboard`, `search_internet`, `search_external_ai_memory`, `check_recent_notifications`, `read_recent_emails`, `get_current_datetime`, `search_all_memory`, `recall_notes`, `search_past_chats`, `start_new_chat`, `get_jarvis_briefing`, `search_local_documents`, `list_mcp_tools`, `list_onshape_documents`, `list_onshape_parts`, `list_saved_procedures`, `list_cameras`, `ask_local_brain`.
  - Basic launchers/media/cursor/keyboard/gestures: `open_app_or_url`, `launch_jarvis_browser`, `set_system_volume`, `set_screen_brightness`, `go_to_sleep`, `full_mouse_control`, `full_keyboard_control`, `smart_click_ui`, `click_ui_sequence`, `execute_visual_task`, `quick_desktop_action`, `execute_app_shortcut`, `dictate_text`, `control_camera_gestures`, `toggle_hand_gestures`, `set_gesture_mode`.
  - **`[feat/task-engine-core]`:** `list_directory`, `read_file`, `search_files`.
  - **`[feat/browser-uia-control]`:** `browser_navigate`, `browser_snapshot`, `browser_navigate_back`, `browser_wait_for`, `browser_close`, `uia_list_windows`, `uia_inspect_window`.
- **`CONFIRM` (HUD Approve/Deny or voice "approve"/"deny"):**
  - `organize_folder`, `find_and_open_file`, `export_onshape_stl`, `browser_dom_action`, `open_windows_setting`, `teach_macro`, `take_screen_snip`, `write_clipboard`, `send_email`, `handle_incoming_call`, `set_reminder`, `manage_daily_plan` *(escalates to `HIGH_RISK` when `action="delete"`)*, `list_or_delete_reminders` *(escalates to `HIGH_RISK` when `action="delete"`)*, `remember_note`, `update_user_profile`, `call_mcp_tool`, `look_at_camera`, `toggle_live_camera`.
  - **`[feat/task-engine-core]`:** `write_file`.
  - **`[feat/browser-uia-control]`:** `browser_click`, `browser_type`, `browser_press_key`, `uia_click_control`, `uia_type_text`.
- **`HIGH_RISK` (HUD Approve/Deny or explicit voice `"confirm approve"` / `"yes approve"` / `"yes execute"` / `"approve script"` / `"confirm delete"` — bare `"yes"` rejected and re-prompted):**
  - `execute_system_script`, `forget_memory`, `delete_macro`, `delete_procedure`.
  - **`[feat/task-engine-core]`:** `run_shell_command`.
  - **`[feat/browser-uia-control]`:** `uia_send_keys`.
- **Task Grants & Echo Protection:** Approved calls grant `task_id`-scoped permission for 120s idle timeout (`tier_cap` prevents `CONFIRM` grant from elevating to `HIGH_RISK`). Multi-tool batches consolidate into one prompt. Voice approval pauses Gemini Live mic streaming and ignores transcripts during TTS playback + `0.30s` cooldown. Every decision writes to `audit_log.jsonl`.

### 6.4 Workspace Write Boundaries **`[feat/task-engine-core — unmerged]`**

- `tools_adapter._ensure_allowed_write_path()` resolves symlinks/`..` and restricts `write_file` strictly to `allowed_write_roots` (default: `(eff_base, paths.APP_DIR, paths.DATA_DIR)`). Paths outside raise `PermissionError`.
- `CliPermissionBroker(auto_approve_safe, interactive)`: `--auto-approve-safe` auto-approves `CONFIRM` writes only; `HIGH_RISK` (`run_shell_command`) always prompts unless denied by `--non-interactive`.

---

## 7. CLI, HTTP API & Desktop HUD Contracts

### 7.1 CLI Flags & Environment Variables

| Entrypoint | Flags / Args | Purpose |
| --- | --- | --- |
| `main.py` | `--hud` (without `--backend`) | Launches `jarvis.desktop.hud.main()` (used by PyInstaller frozen exe to spawn HUD window). |
| `main.py` | `--backend` | Forces backend server mode (overrides `--hud`). |
| `jarvis/desktop/hud.py` | `--backend` | Passed internally when HUD spawns `main.py` as a managed child. |
| `scripts/dump_last_glitch.py` | `-m/--minutes` (2.0), `-f/--file`, `-t/--turn`, `--all`, `--tail` (0) | Pretty-prints filtered `flight_recorder.jsonl` traces (searches `.1`–`.3` backups too). |
| `scripts/build_exe.ps1` | `-DebugConsole` | Sets `JARVIS_DEBUG_CONSOLE=1` so `Jarvis.exe` opens a console window. |
| `python -m jarvis.engine.task_runner` **`[feat/task-engine-core]`** | Mutually exclusive: `--goal`, `--resume TASK_ID`, `--pause TASK_ID`, `--status TASK_ID`. Optional: `--model`, `--max-replans` (2), `--workspace`, `--auto-approve-safe`, `--non-interactive`, `--enable-browser` **`[feat/browser-uia-control]`**, `--enable-uia` **`[feat/browser-uia-control]`**, `--no-local-fallback` | Runs/manages autonomous tasks from CLI (browser/UIA tool maps default off to keep schemas lean). |

**Environment Variables:** `JARVIS_DATA_DIR` (override `%LOCALAPPDATA%\Jarvis`), `JARVIS_SESSION_TOKEN` / `JARVIS_HUD_TOKEN` (ephemeral session token handoff), `JARVIS_BACKEND_MANAGED` (marks HUD-managed backend), `JARVIS_DEBUG_CONSOLE` (`1` enables console in PyInstaller), `GEMINI_API_KEY` (optional fallback for `feat/task-engine-core` `load_gemini_api_key()`; `conftest.py` deletes it during tests).

### 7.2 HTTP API Routes (`jarvis/core/server.py`)

| Method & Path | Auth | Request / Query | Response Shape |
| --- | --- | --- | --- |
| `GET /`, `GET /hud` | Public | — | Serves `ui/hud.html` (`text/html`). |
| `GET /ui/*` | Public | Static file path | Serves `ui/` assets (`app.css`, `app.js`). |
| `GET /status` | `HUD_TOKEN` | — | `{state, muted, live_active, camera_live, active_session_id, tool_count, tools_loaded, gestures_active}` |
| `POST /wake` | `HUD_TOKEN` | — | `{status: "waking"}` |
| `POST /sleep` | `HUD_TOKEN` | — | `{status: "sleeping"}` |
| `POST /toggle_mute` | `HUD_TOKEN` | — | `{status, muted}` |
| `POST /mute` | `HUD_TOKEN` | `{muted?: bool}` | `{status, muted}` |
| `POST /toggle_gestures` | `HUD_TOKEN` | — | Gesture controller start/stop result or `{error}` |
| `POST /api/gestures/mode` | `HUD_TOKEN` | `{mode: "desktop"\|"media"\|"cad"}` | `{ok, mode, active}` (`400` if `cad` without `enable_onshape` or invalid) |
| `POST /command` | `HUD_TOKEN` | `{text}` | `{status: "queued"\|"ignored", text?, session_id?}` |
| `POST /api/hud/command` | `HUD_TOKEN` | `{text, session_id?}` | Tier-0 / local / cloud dispatch -> `{ok, session_id, title, text, reply?, source?, model_used?, model_label?}` |
| `POST /api/hud/action` | `HUD_TOKEN` | `{action: "toggle_mute"\|"toggle_offline_mode"\|"toggle_gestures"\|"wake_or_sleep"\|"stop_speaking"}` | `{ok, action, ...}` |
| `GET /api/chats` | `HUD_TOKEN` | `?limit=100` | `{ok, active_session_id, sessions: [...]}` |
| `POST /api/chats` | `HUD_TOKEN` | `{title?, mode?, activate?}` | `{ok, id, title, created_at, updated_at, mode, message_count}` |
| `GET /api/chats/{session_id}` | `HUD_TOKEN` | — | `{ok, ...session, messages: [...]}` (`404` if missing) |
| `POST /api/chats/{session_id}/activate` | `HUD_TOKEN` | — | `{ok, active_session_id}` (`404` if missing) |
| `PATCH /api/chats/{session_id}` | `HUD_TOKEN` | `{title}` | `{ok, ...updated}` (`400`/`404`) |
| `DELETE /api/chats/{session_id}` | `HUD_TOKEN` | — | `{ok, deleted_session, deleted_turns}` (`404`) |
| `GET /api/hardware/cameras` | `HUD_TOKEN` | `?refresh=0\|1` | `{ok, cameras, selected, resolved, error?}` (4s timeout) |
| `GET /api/hardware/microphones` | `HUD_TOKEN` | — | `{ok, microphones, selected, error?}` (4s timeout) |
| `GET /api/ollama/models` | `HUD_TOKEN` | — | `{ok, installed, base_url, models, model_names, recommended, selected, error?}` |
| `GET /api/settings` | `HUD_TOKEN` | — | `{settings, needs_setup, installed_models, ollama_installed, ollama_models, offline_voices, has_*_key/oauth/token}` (never returns secret values) |
| `POST /api/settings` | `HUD_TOKEN` | Settings patch + optional secret fields + `clear_secrets[]` | `{ok, restart_required, gesture_error, needs_setup, settings, has_*}` |
| `POST /api/settings/test` | `HUD_TOKEN` | `{target: "gemini"\|"ollama"\|"onshape"\|"offline_voice", ...}` | `{ok, message}` |
| `POST /api/settings/factory_reset`, `POST /api/factory-reset` | `HUD_TOKEN` | — | Triggers Phase 1 reset -> `{ok, status: "reset_scheduled", factory_resetting, sentinel, closed_connections, relaunching, needs_setup, settings}` |
| `GET /api/procedures` | `HUD_TOKEN` | — | `{ok, count, procedures: [...]}` |
| `DELETE /api/procedures/{proc_id}` | `HUD_TOKEN` | — | `{ok, deleted, ids}` (`404`) |
| `GET /api/memory/stats` | `HUD_TOKEN` | — | `{ok, turns, facts, reminders, daily_plan, procedures, vectors, collections, db_size_bytes, external_threads, external_messages, provider_counts, last_sync_at}` |
| `POST /api/memory/ingest` | `BRIDGE_TOKEN` | `{provider, thread_id, title, url, messages[]}` | `{ok, inserted, skipped, thread_id, db_thread_id}` (`401`/`413`/`400`) |
| `GET /api/memory/ping` | `BRIDGE_TOKEN` | — | `{ok: true}` (`401`) |
| `GET /api/memory/bridge-status` | `HUD_TOKEN` + localhost | — | `{ok, has_token, bridge_url, extension_path, total_threads, total_messages, provider_counts, provider_message_counts, last_sync_at}` |
| `POST /api/memory/bridge-token` | `HUD_TOKEN` + localhost | `{rotate?: bool}` | `{ok, token, rotated}` |
| `POST /api/memory/import` | `HUD_TOKEN` | Multipart `file` (<=50 MB) | `{ok, provider, threads_imported, messages_inserted, messages_skipped, ...}` (`413`/`400`) |
| `GET /api/memory/search` | `HUD_TOKEN` | `?q=&provider=&limit=20` | `{ok, count, results}` |
| `GET /api/memory/threads` | `HUD_TOKEN` | `?provider=&limit=30` | `{ok, count, threads}` |
| `DELETE /api/memory/threads/{thread_id}` | `HUD_TOKEN` | — | `{ok, ...}` (`404`) |
| `POST /api/memory/open-extension-folder` | `HUD_TOKEN` | — | Opens Explorer at `browser_extension/` -> `{ok, path}` |
| `POST /api/tasks` **`[feat/hud-task-integration]`** | `HUD_TOKEN` | `{goal, enable_browser?, enable_uia?, model?, no_local_fallback?}` | `{ok, task_id, status, display_status, task}` (`400` on empty goal) |
| `GET /api/tasks` **`[feat/task-engine-core]`** | `HUD_TOKEN` | `?status=&limit=50` | `{ok, count, tasks}` (enriched with `final_output`, `step_counts`, `display_status`, `is_active`, `cancelled`, `has_pending_approval`) |
| `GET /api/tasks/{task_id}` **`[feat/task-engine-core]`** | `HUD_TOKEN` | — | `{ok, task, approval}` (`task` includes redacted `final_output`; `approval` is pending `HudPermissionBroker` object or `null`; `404` if missing) |
| `POST /api/tasks/{task_id}/pause` **`[feat/hud-task-integration]`** | `HUD_TOKEN` | — | Wakes pending approvals (`task_paused`), pauses at checkpoint -> `{ok, task}` (`404`) |
| `POST /api/tasks/{task_id}/resume` **`[feat/hud-task-integration]`** | `HUD_TOKEN` | Optional `{enable_browser?, enable_uia?, model?, no_local_fallback?}` | Non-blocking background worker resume -> `{ok, task_id, status, display_status, task}` (`404`) |
| `POST /api/tasks/{task_id}/cancel` **`[feat/hud-task-integration]`** | `HUD_TOKEN` | — | Denies pending approvals (`task_cancelled`), stops worker, closes browser MCP -> `{ok, task}` (`404`) |
| `POST /api/tasks/{task_id}/approvals/{approval_id}` **`[feat/hud-task-integration]`** | `HUD_TOKEN` | `{decision: "approve"\|"deny", confirm_high_risk?: bool}` | `{ok, approval}` (`400` on invalid decision or `HIGH_RISK` without `confirm_high_risk=true`, `404` if missing) |
| `GET /api/tasks/{task_id}/events` **`[feat/hud-task-integration]`** | `HUD_TOKEN` | `?after_seq=0` or `Last-Event-ID` | SSE stream (`snapshot`, `planning`, `plan`, `act`, `tool`, `verify`, `failover`, `approval_required`, `approval_resolved`, `error`, `done` carrying `final_output`/`error`) with replay + `: ping` keepalive; closes cleanly on `done` (`404`) |

### 7.3 WebSocket Contracts

- **`/ws`:** First frame auth (`{"type":"auth","token":"..."}` or header). Sends `init` (`{type, state, muted, logs}`). Accepts `{"type":"ping"}` -> `{"type":"pong"}` and `{"type":"approval_response","request_id","approved"}`. Broadcasts state/log/`approval_request`/`approval_resolved`/`chat_updated`/`gesture_mode_changed`/`task_event`.
- **`/ws/telemetry`:** Same auth. Sends `logs_init`, then streams `telemetry` snapshots every `1.0s` (`get_telemetry_snapshot()`). Accepts `ping` and `approval_response`. Broadcasts `task_event` (`approval_required`, `approval_resolved`, `plan`, `error`, `done` with `final_output`) plus `cloud_reply` (`source="task_engine"`) and `chat_updated` when a task finishes.

### 7.4 Desktop HUD & Tray Behavior

- **HUD Shell (`jarvis/desktop/hud.py` + `ui/`):** 3 modes via `HudApi.set_hud_mode()` — `pill` (floating ambient bar, `top-center` or `bottom-center`), `drawer` (quick command drawer anchored near pill, includes `/task` slash command), `workspace` (full resizable app with `viewChat` + active task strip, `viewMemory`, `viewProcedures`, `viewTasks` Autonomous Task panel with `#activeTaskResultBox` + **Copy** button, expandable per-step `actual_result` rows, & interactive amber/red approval cards with `HIGH_RISK` checkbox confirmation, `viewSettings`, `onboardingView`, and `approvalCard` modal). Streams `/api/tasks/{id}/events` via header-authenticated `fetch()` + `ReadableStream` (no tokens in URLs). Persists geometry in `window_state.json`. Exposes `get_session_token()` and `clear_webview_data()` to JS via `window.pywebview.api`.
- **Tray & Status Dot Caveat (observed on `master`):** `jarvis/desktop/tray.py` passes `JARVIS_SESSION_TOKEN` in env when spawning `main.py` and `hud.py`, **but** its `_fetch_server_status()` / `_post_endpoint()` helpers (and `status_dot.py`) do not currently attach `X-Jarvis-Session-Token` when calling `/status`, `/wake`, `/sleep`, `/toggle_mute`, `/toggle_gestures` — so those polls receive `401` against auth-enforced `server.py`. Tracked in Section 9.

---

## 8. Test Suite Specification

Shared isolation (`tests/conftest.py`): autouse `isolated_data_dir` redirects `JARVIS_DATA_DIR`, `paths.*`, `settings_store.*`, `secrets_manager.*`, `mcp_client.*`, thread-local SQLite handles, ChromaDB singletons, and `permission_broker` into `tmp_path`, deletes `GEMINI_API_KEY`, and closes all SQLite connections on teardown. Optional flag `--live-llm` enables live behavioral evals.

| Test File | Tests | Key Regression Invariants |
| --- | --- | --- |
| `tests/evals/test_accuracy_evals.py` | 2 | 36 mocked-OS behavioral accuracy scenarios (coverage counts + full eval pass). |
| `tests/test_ai_memory_bridge.py` | 6 | DPAPI bridge token lifecycle, idempotent dedup, ChatGPT/Claude/Gemini/ZIP importers, tool recall, extension manifest, hyphenated FTS5 queries. |
| `tests/test_audio_hotswap_and_memory.py` | 7 | PortAudio disconnect detection, Core Audio watcher debounce/poll/no-op off Windows, speaker hot-swap, sleep/wake chat continuity + resumption handle, cold-restart cross-chat recall. |
| `tests/test_desktop_shell_and_api.py` | 15 | UI asset serving, procedures CRUD, memory stats, `stop_speaking`, window state clamping, Win32 Job Object struct/cleanup, splash worker, `--backend` dispatch, tray token sharing, chat sessions CRUD/migration, local `2048` `num_predict`, appearance settings, `hud.py` modes. |
| `tests/test_factory_reset.py` | 3 | Phase 1 write blocking & WAL close, Phase 2 retry & non-silent `PermissionError` reporting, factory reset API auth + WebView clear + no env key auto-seed. |
| `tests/test_frozen_paths.py` | 4 | `_MEIPASS` resolution when frozen, `--hud` launch cmd switching, token preservation before pop, frozen HUD exit watcher. |
| `tests/test_gestures_and_generalization.py` | 11 | Rotation-invariant classification, camera/mic enum edge cases, `enable_onshape` gating, VRAM scaling, gesture lifecycle, DSHOW cache, One-Euro + 3D metric pinch + monotonic ts, click stability/teleport guard, desktop/media modes, virtual camera MSMF priority, relative trackpad accel/clutch. |
| `tests/test_hygiene.py` | 1 | Blocks Google/API key prefixes, deprecated Gemini 2.5 model IDs, hardcoded Windows drive/user paths, and hardcoded GPU model strings in `.py`/`.html`/`.js`/`default_procedures.json`. |
| `tests/test_memory_forget.py` | 2 | `forget_memory()` purges facts, ChromaDB vectors, and SQLite turns; escapes `LIKE` wildcards. |
| `tests/test_memory_waterfall.py` | 5 | Deterministic 3-tier cascade (never stops early), external file FTS5 sync, pre-turn recall trigger vs. OS cmd skip, injection guard & Tier-3 promotion. |
| `tests/test_model_router.py` | 7 | Canonical model IDs, `auto` routing, manual overrides, Gemini 4 thinking/token/cache guardrails, Carbon->Hydrogen billing fallback, non-billing propagation, `gemini-4-live` `v1beta` config, settings/HUD integration. |
| `tests/test_offline_mode.py` | 6 | All offline tools convert cleanly for Ollama, local agent routing, Ollama-down error, Win32 taskbar list, battery scaling, 2400-char tool truncation & ctx-400 compaction recovery. |
| `tests/test_offline_voice.py` | 3 | `prepare_for_speech()` markdown/URL cleaning, PocketTTS streaming/cache/barge-in, offline voice turn routing. |
| `tests/test_permission_broker.py` | 16 | Exhaustive classification + fail-closed unknown default, exact-target prompts, no-HUD deny & audit, approve/deny/timeout/disconnect, central enforcement (Live/local/procedures), WS roundtrip, voice confirm/deny/ambiguity, `HIGH_RISK` bare-`"yes"` rejection, echo/cooldown window, race safety, Live transcription intercept, strict mic pause/ordering, 120s single task grant, batch consolidation, cursor/mouse/keyboard `AUTO_ALLOW`. |
| `tests/test_procedures.py` | 3 | Parameterization/token sanitization, `SAFE_CACHEABLE_TOOLS` excludes mutating tools, slot replay & stale self-healing. |
| `tests/test_reliability_flight_recorder.py` | 5 | Rotation/redaction/`dump_last_glitch.py` CLI, STT hallucination filter, `audio_gate` TTS/tail suppression, gesture debounce, malformed JSON tool arg guards. |
| `tests/test_security.py` | 9 | HUD token auth, WS auth frame, bridge-token privilege separation, TrustedHost/CORS/CSP/XSS, ZIP-bomb & ingest caps, prompt injection & redaction, PyInstaller sensitive-file blocklist, setup stop boundary. |
| `tests/test_settings.py` | 3 | Fresh defaults/first-run gate, vault write without secret leak, JSON OAuth validation. |
| `tests/test_vault.py` | 3 | DPAPI roundtrip (no plaintext), tamper/wipe, fail-closed preservation of corrupt vault. |
| `tests/test_task_engine.py` **`[feat/task-engine-core]`** | 26 | SDK/thinking guardrails, turn-scoped Interactions fields, PermissionBroker gating, 503 failover, Ollama fallback & <3s unreachable fail-fast, expired interaction ID recovery, pause/resume checkpoints, double-fail replan, `/api/tasks*` auth & resume, real SDK `429 Retry-After: 3600` zero-sleep fail-fast, default CLI tools & missing-tool abort, no runpy warning, daily `429` cooldown, single `503` 2.5s retry, role-based planner/executor chains, empty `search_files` & `write_file` mandatory medium LLM verify, `ok=False` -> `status=ERROR` & post-approval latency timing, 300s transient cooldown on timeouts/503s with expiry & fallback, legacy `tasks.final_output` migration, `extract_final_output()` stripping & `write_file` fallback. |
| `tests/test_phase2_browser_uia.py` **`[feat/browser-uia-control]`** | 15 | PermissionBroker tiers/prompts for all 13 `browser_*`/`uia_*` tools (`HIGH_RISK` `uia_send_keys`), blocked `browser_run_code_unsafe`/`browser_evaluate`/`webmcp_*` & invalid URL scheme rejection before lazy spawn, `--isolated`/`--no-webmcp`/`--headless`/`--output-dir` launch args & `npx.cmd` resolution, `TaskRunner` `finally:` teardown (error + `KeyboardInterrupt`), `--enable-browser`/`--enable-uia` default-off CLI flags, snapshot truncation (`12000` default) & `wait_for` mapping, dynamic `target` vs `ref` schema mapping, UWP defaults (`6`/`200`) & read auto-verify whitelist, UIA depth/node caps, browser-process refusal, timeout/COM error handling, structured `invoke`/escaped `type_keys`, mandatory medium LLM verify on all 6 browser/UIA mutation tools. |
| `tests/test_phase3_hud_tasks.py` **`[feat/hud-task-integration]`** | 8 | All 8 `/api/tasks*` endpoints reject missing/invalid `X-Jarvis-Session-Token` (`401`), `CONFIRM` (`write_file`/`browser_click`) pause + SSE replay/stream + approve/deny + `final_output` check, `HIGH_RISK` (`run_shell_command`/`uia_send_keys`) enforces `confirm_high_risk=True` (`400` keeping pending, WS bypass blocked), pause/resume/cancel + browser teardown + `300s` default / `"hud_timeout"` auto-deny + FastAPI lifespan shutdown cleanup, fast-path chat vs `/task` + natural multi-step intent routing, HUD `viewTasks`/approval/Result box/expandable steps/CSP checks, completed `final_output` delivery across REST/SSE/WS `cloud_reply`/SQLite chat transcript. |

**Total:** 113 collected pytest items on `master` (111 top-level test functions across 19 test files); 135 on `feat/task-engine-core`; 152 on `feat/browser-uia-control`; **162 collected pytest items** on `feat/hud-task-integration` (+26 in `test_task_engine.py`, +15 in `test_phase2_browser_uia.py`, +8 in `test_phase3_hud_tasks.py`).

---

## 9. Roadmap & Changelog

### Completed Phases (`master`)
- **v1.0.0 Desktop Release (`2b4322a`):** Refactored into `jarvis/` package, PyInstaller `--onedir` spec + Inno Setup installer (`JarvisSetup-v1.0.0.exe`).
- **Security & Auth Hardening (`2255682`, `cf9898e`, `6fe412d`):** DPAPI fail-closed vault, `X-Jarvis-Session-Token`, bridge-token isolation, CSP/XSS/ZIP-bomb defenses, `PermissionBroker` with voice approval sync, 120s task grants, `AUTO_ALLOW` cursor control.
- **Gemini 4 Smart Routing & Persistent Chats (`7a20a79`, `4c237c6`):** `gemini-3.5-flash-lite` / `gemini-4-hydrogen` / `gemini-4-carbon` / `gemini-4-live`, SQLite chat sessions CRUD, verbose/concise modes.
- **Audio Hot-Swap & 3-Tier Memory Waterfall (`7998370`):** `AudioDeviceWatcher` (Core Audio + 1.5s poll), sleep/wake resumption handle continuity, `own_memory -> jarvis_chats -> external_ai_chats` FTS5 cascade.
- **Two-Phase WAL-Safe Factory Reset (`59063db`):** Deferred sentinel wipe eliminating Windows `WinError 32` locks.

### In Progress (Unmerged Branch)
- **Phase 1 — TaskEngine Core (`feat/task-engine-core`, `7c5cd81`):** Durable SQLite checkpoints, Interactions API wrapper with `_gaos` `429 Retry-After` bypass, role-based `PLANNER_CHAIN`/`EXECUTOR_CHAIN`, strict auto-verify rules, `/api/tasks*` routes, CLI runner, 22 tests.
- **Phase 2 — Browser & Native UI Automation (`feat/browser-uia-control`, `1154700`):** `jarvis/engine/browser_mcp.py` (`mcp 2.3.0` `Client` + `stdio_client`, `@playwright/mcp@latest --isolated --no-webmcp`, blocked unsafe/webmcp tools, http/https URL validation, snapshot truncation, lazy start + `finally:` teardown), `jarvis/engine/uia_tools.py` (`pywinauto 0.6.9` `backend="uia"`, bounded depth/nodes, timeout guard, browser-walk refusal, structured invoke/escaped typing), `PermissionBroker` tiers/prompts, `--enable-browser`/`--enable-uia` CLI flags, tightened mutation auto-verify (`ALL_MUTATION_TOOLS`), 15 mocked unit tests.
- **Phase 3 — FastAPI Backend & Desktop HUD Integration (`feat/hud-task-integration`, based on `1154700`):** `jarvis/engine/hud_broker.py` (non-blocking thread-safe `HudPermissionBroker` with `300s` `"hud_timeout"` and mandatory `confirm_high_risk=True`), `jarvis/engine/task_manager.py` (background `TaskManager` singleton, SSE ring buffer + replay, clean shutdown teardown, `parse_task_command()` routing), `TaskRunner` / `InteractionsClient` cancel & stop hooks, session-token-protected `/api/tasks*` REST + SSE endpoints, FastAPI lifespan shutdown, `main.py` queued `TEXT_COMMAND` + graceful shutdown hooks, `ui/{hud.html,app.css,app.js}` Autonomous Task panel (`viewTasks`, `#chatActiveTaskBar`, live amber/red approval cards with `HIGH_RISK` checkbox, Pause/Resume/Cancel, SQLite task history), and `tests/test_phase3_hud_tasks.py`. Ready for review & merge.

### Upcoming / Backlog
- **Tray & Status Dot Auth Fix:** Attach `X-Jarvis-Session-Token` (from `tray.py` memory / `session.token`) to `_fetch_server_status()` and `_post_endpoint()` in `jarvis/desktop/tray.py` and `jarvis/desktop/status_dot.py` so polling doesn't hit `401`.
- **Dependency Lockfile Refresh:** Reconcile `requirements-lock.txt` (currently `google-genai==2.33.0`, Python `3.10.11`) with the active `.venv` (`google-genai==2.34.0`, `pywinauto==0.6.9`, Python `3.12.10`) and include optional `[voice]` lock pins.

### Changelog
- **2026-12-18 (Phase 3 output visibility fix):** Added `tasks.final_output TEXT NOT NULL DEFAULT ''` with idempotent `ALTER TABLE` migration in `checkpoint_store.py`; added redacted `extract_final_output()` in `task_runner.py` (strips raw `[tool -> OK|ERROR|DENIED] {...}` log lines, synthesizes concise file-write/tool-only fallbacks); propagated `final_output` through `GET /api/tasks`, `GET /api/tasks/{id}`, SSE/WS `done` events, and persisted/broadcast `cloud_reply` (`source="task_engine"`) back to the originating chat session; added `#activeTaskResultBox` with one-click **Copy** and clickable/keyboard-expandable step output rows in `ui/{hud.html,app.css,app.js}`. Added regression tests in `tests/test_task_engine.py` and `tests/test_phase3_hud_tasks.py` (`162` collected pytest items).
- **2026-12-18 (Phase 3):** Implemented Phase 3 on `feat/hud-task-integration`: added `jarvis/engine/hud_broker.py` (`HudPermissionBroker` with worker-thread `threading.Event` blocking, `300s` `"hud_timeout"`, mandatory `confirm_high_risk=True` for `HIGH_RISK`, immediate wake/deny on pause/cancel/shutdown), `jarvis/engine/task_manager.py` (background `TaskManager` singleton, ring-buffered SSE replay hub, `parse_task_command()` deterministic intent router), cancel/stop hooks in `TaskRunner` and `InteractionsClient.run_with_tools`, FastAPI lifespan shutdown + session-token-protected `/api/tasks*` REST/SSE routes and `/api/hud/command` + `/command` routing in `jarvis/core/server.py`, queued `TEXT_COMMAND` + graceful shutdown hooks in `main.py`, and the Autonomous Task panel (`viewTasks`, `#chatActiveTaskBar`, live amber/red approval cards with `HIGH_RISK` checkbox, Pause/Resume/Cancel, SQLite history) in `ui/{hud.html,app.css,app.js}`. Added `tests/test_phase3_hud_tasks.py` and updated `tests/test_task_engine.py::test_task_api_endpoints_auth_and_resume` for non-blocking background resume (`159` collected pytest items).
- **2026-12-18 (Phase 2 live-test fixes):** Fixed dynamic Playwright-MCP `input_schema["properties"]` mapping (`target` vs `ref`, `element`, `time`/`time_seconds`) + `--output-dir <DATA_DIR>/playwright_tmp` and `.playwright-mcp/` in `.gitignore`; marked `{"ok": false}` / `status="error"` tool payloads as `is_error=True` (`status=ERROR`) and moved tool latency timing after `PermissionBroker` approval; added `TRANSIENT_COOLDOWN_S = 300.0` cooldown on timeouts and post-retry `503`s (with fallback when all models are transiently cooled down); whitelisted non-empty `uia_list_windows`/`uia_inspect_window`/`browser_navigate`/`browser_snapshot` for read auto-verify while keeping mandatory `"medium"` verification on all mutations; raised `uia_inspect_window` defaults to `max_depth=6`, `max_nodes=200`. Added regression tests in `tests/test_phase2_browser_uia.py` and `tests/test_task_engine.py` (`152` collected pytest items passing).
- **2026-12-18 (Phase 2):** Implemented Phase 2 on `feat/browser-uia-control`: installed/pinned `pywinauto==0.6.9` and recorded `mcp==2.3.0` in `requirements.txt` (and `pywinauto>=0.6.9,<1.0.0` in `pyproject.toml`); added `jarvis/engine/browser_mcp.py` (`mcp` v2.3.0 `Client` + `stdio_client`), `jarvis/engine/uia_tools.py` (`pywinauto` UIA), registered 13 `browser_*`/`uia_*` tools in `PermissionBroker`, added `--enable-browser`/`--enable-uia` CLI flags, `finally:` cleanup, `ALL_MUTATION_TOOLS` mandatory medium LLM verification, and `tests/test_phase2_browser_uia.py` (`148` collected pytest items passing).
- **2026-12-18:** Checked out `feat/task-engine-core` (`ecdc7c5`) and verified Phase 1 finalization (role-based `PLANNER_CHAIN`/`EXECUTOR_CHAIN`, pre-call `[PLANNING]` flush, strict auto-verify rules, preserved `_gaos`/cooldown/503/Ollama workarounds). Updated Repository State callout, Section 4.2 pre-call logging detail, and Section 8 total count (`135` collected items on `feat/task-engine-core`).
- **2026-12-17:** Initial living blueprint created from direct codebase inspection (`master` at `59063db`; unmerged `feat/task-engine-core` at `ecdc7c5` documented separately with explicit tags). Added `.agents/rules/blueprint-sync.md` and `.agents/skills/sync-blueprint/SKILL.md`.
