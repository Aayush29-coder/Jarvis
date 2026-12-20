# Jarvis macOS Client Guide

This directory holds the macOS-native client shell, UI assets, packaging configs, and build scripts for Jarvis. The cross-platform Python backend (`main.py` + `jarvis/`) runs as a localhost HTTP/SSE/WebSocket sidecar on `127.0.0.1:8000` (configurable via `JARVIS_SERVER_PORT`).

Any macOS UI — SwiftUI (`AppKit` menu bar + window), Tauri, or Electron — can connect directly using the contract below.

---

## 1. Booting the Python Sidecar on macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Windows-only packages (`pywin32`, `pywinauto`, `uiautomation`, `pycaw`, `comtypes`, `screen-brightness-control`, `windows-toasts`) are gated with `; sys_platform == "win32"` markers in `requirements.txt` and `pyproject.toml`, so they are skipped automatically on macOS.

### Launch as a managed sidecar

Generate a fresh ephemeral session token in your macOS shell app and pass it via `JARVIS_SESSION_TOKEN`:

```bash
export JARVIS_SESSION_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export JARVIS_SERVER_PORT=8000   # optional; defaults to 8000
python3 -u main.py --backend
```

Runtime data is stored automatically in:

```text
~/Library/Application Support/Jarvis/
```

(Override with `JARVIS_DATA_DIR=/path/to/dir` if needed.)

### Health check

Poll until `GET http://127.0.0.1:8000/api/health` returns `200 OK` (no auth required).

---

## 2. Authentication Token Handshake

Every privileged HTTP route, SSE stream, and WebSocket requires the ephemeral session token generated for the active backend process.

- **Env handoff (preferred for managed sidecars):** pass `JARVIS_SESSION_TOKEN=<token>` when spawning `main.py --backend`.
- **Fallback token file:** if launching `main.py` standalone, the backend writes the active token (mode `0600`) to:
  ```text
  ~/Library/Application Support/Jarvis/session.token
  ```
- **HTTP & SSE requests:** send the header:
  ```http
  X-Jarvis-Session-Token: <token>
  ```
  Missing or invalid tokens return `401 Unauthorized`.
- **WebSocket connections (`/ws/telemetry`, `/ws`):** authenticate using **either**:
  1. HTTP upgrade header `X-Jarvis-Session-Token: <token>`, **or**
  2. First JSON text frame sent within 3 seconds of connect:
     ```json
     {"type": "auth", "token": "<token>"}
     ```
  Unauthenticated sockets are closed with code `1008`.

> Keep `Host` as `127.0.0.1` or `localhost` (`TrustedHostMiddleware` rejects arbitrary hosts).

---

## 3. Core API Contract

Base URL: `http://127.0.0.1:8000` (replace port if `JARVIS_SERVER_PORT` is customized).

### Health & Lifecycle
| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/health` | Public | Sidecar liveness probe |
| `GET` | `/status` | Token | Runtime version, voice state, mute, active session, tool count |
| `POST` | `/wake` | Token | Transition assistant to active listening |
| `POST` | `/sleep` | Token | Return assistant to zero-token sleep state |
| `POST` | `/toggle_mute` | Token | Toggle microphone mute |
| `POST` | `/toggle_gestures` | Token | Toggle webcam hand-gesture controller |

### Autonomous Tasks & Approvals (`/api/tasks`)
| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/api/tasks` | Token | Start a new autonomous task |
| `GET` | `/api/tasks` | Token | List recent tasks |
| `GET` | `/api/tasks/{task_id}` | Token | Get full task detail, steps, and pending approval |
| `POST` | `/api/tasks/{task_id}/pause` | Token | Pause a running task |
| `POST` | `/api/tasks/{task_id}/resume` | Token | Resume a paused task |
| `POST` | `/api/tasks/{task_id}/cancel` | Token | Cancel a task |
| `POST` | `/api/tasks/{task_id}/approvals/{approval_id}` | Token | Resolve a pending `CONFIRM` / `HIGH_RISK` approval |
| `GET` | `/api/tasks/{task_id}/events` | Token | Server-Sent Events (SSE) stream for live task progress |

**`POST /api/tasks` JSON body:**
```json
{
  "goal": "Summarize the latest PDF in Downloads",
  "enable_browser": false,
  "enable_uia": false,
  "enable_vision": false,
  "autonomy_mode": "balanced",
  "api_tier": null,
  "service_tier": null,
  "deep": false,
  "browser_profile_mode": null,
  "model": null,
  "no_local_fallback": false
}
```

**`POST /api/tasks/{task_id}/approvals/{approval_id}` JSON body:**
```json
{
  "decision": "approve",
  "confirm_high_risk": false,
  "allow_similar_for_task": false
}
```
- `decision`: `"approve"` or `"deny"`.
- For `HIGH_RISK` actions, `confirm_high_risk` must be explicitly `true` (otherwise HTTP `400`).
- `allow_similar_for_task` only applies to eligible `CONFIRM` actions and never bypasses `HIGH_RISK` or sensitive-action escalation.

**`GET /api/tasks/{task_id}/events` (SSE):**
- Supports resume via `?after_seq=<n>` or `Last-Event-ID: <n>` header.
- Emits `event: snapshot` immediately on connect, followed by sequenced task events (`id: <seq>`, `event: <type>`, `data: <json>`).
- Sends `: ping` keep-alive comments every 15 seconds.
- Terminates after `event: done`.

### Settings (`/api/settings`)
| Method | Path | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/settings` | Token | Read non-secret settings and boolean flags for configured secrets |
| `POST` | `/api/settings` | Token | Update settings and write secrets to the OS vault |
| `POST` | `/api/settings/test` | Token | Test configured provider credentials |
| `GET` / `PUT` | `/api/settings/autonomy` | Token | Read or update `autonomy_mode` (`strict`/`balanced`/`autonomous`) and `notifications_enabled` |
| `GET` / `PUT` | `/api/settings/api-tier` | Token | Read or update Gemini API tier / routing preferences |
| `GET` / `PUT` | `/api/settings/browser-profile` | Token | Read or update persistent vs isolated browser profile mode |

### Commands, Chats & Hardware
| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/api/hud/command` | Token | Send text/slash command (including `/task ...`) |
| `POST` | `/api/hud/action` | Token | Trigger UI/runtime actions (`stop_speaking`, etc.) |
| `GET` / `POST` | `/api/chats` | Token | List or create chat sessions |
| `GET` / `PATCH` / `DELETE` | `/api/chats/{session_id}` | Token | Read, rename, or delete a chat session |
| `POST` | `/api/chats/{session_id}/activate` | Token | Switch active chat session |

### WebSockets
- **`ws://127.0.0.1:8000/ws/telemetry`**: sends `{"type": "logs_init", "logs": [...]}` on connect, then `{"type": "telemetry", "data": {...}}` every ~1s, plus live task/approval events.
- **`ws://127.0.0.1:8000/ws`**: general assistant event stream.

---

## 4. Implementing Native macOS Adapters

macOS contributors can implement native OS hooks behind the typed stubs in `jarvis/platform/macos/`:

| Stub File | Protocol (`jarvis/platform/base.py`) | Suggested macOS Backend |
|---|---|---|
| `jarvis/platform/macos/vault_keychain.py` | `VaultAdapter` | `Security.framework` Keychain / `keyring` |
| `jarvis/platform/macos/accessibility.py` | `UIAutomationAdapter` | `AXUIElement` / ApplicationServices |
| `jarvis/platform/macos/notifier.py` | `NotifierAdapter` | `UNUserNotificationCenter` |
| `jarvis/platform/macos/system.py` | `ShellAdapter`, `SystemControlsAdapter`, `BrowserPathsAdapter` | `NSWorkspace`, `open`, CoreAudio, DisplayServices |

Keep native imports lazy inside methods/properties so headless/CI imports stay fast and side-effect free.

---

## 5. Running Tests on macOS

```bash
pytest -q
```

Windows-specific tests are decorated with `@pytest.mark.windows` and auto-skip on non-`win32` platforms via `tests/conftest.py`.
