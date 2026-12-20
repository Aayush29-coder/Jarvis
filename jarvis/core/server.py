import asyncio
from contextlib import asynccontextmanager
import hmac
import json
import os
import secrets
import sqlite3
from typing import Any, Dict, Optional

from fastapi import Body, Depends, FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from jarvis.core.types import MISSING_GEMINI_KEY_ERROR, Priority
from jarvis import __version__ as APP_VERSION
from jarvis.core import paths
from jarvis.engine.task_manager import parse_task_command


HUD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>JARVIS v1.1.0 // DESKTOP</title>
<style>
  :root {
    --bg: #070b12;
    --panel: #0f172a;
    --border: #1e293b;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; height: 100vh; background: var(--bg); color: var(--text);
    font-family: 'Segoe UI', system-ui, sans-serif;
    display: flex; flex-direction: column; overflow: hidden;
  }
  header {
    padding: 14px 16px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between;
    background: #0b1120;
  }
  .brand { font-weight: 700; letter-spacing: 1.5px; font-size: 0.95rem; }
  .badge {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 4px 10px; border-radius: 999px; font-size: 0.78rem;
    font-weight: 600; background: #1e293b; border: 1px solid #334155;
  }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: #64748b; }
  .orb-wrap {
    padding: 20px 16px 12px; display: flex; flex-direction: column; align-items: center; gap: 12px;
  }
  .orb {
    width: 78px; height: 78px; border-radius: 50%;
    background: radial-gradient(circle at 35% 35%, #94a3b8, #334155);
    box-shadow: 0 0 24px rgba(100,116,139,0.45);
    transition: all 0.25s ease;
  }
  .controls { display: flex; gap: 8px; width: 100%; padding: 0 16px 10px; }
  button {
    flex: 1; padding: 9px 10px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--panel); color: var(--text); font-weight: 600; cursor: pointer;
    font-size: 0.82rem; transition: background 0.15s;
  }
  button:hover { background: #1e293b; }
  button.wake { border-color: #22c55e66; color: #4ade80; }
  button.sleep { border-color: #64748b66; color: #cbd5e1; }
  button.mute-on { border-color: #ef4444aa; background: #450a0a; color: #fca5a5; }
  .cmd-bar { display: flex; gap: 8px; padding: 0 16px 12px; }
  .cmd-bar input {
    flex: 1; padding: 9px 11px; border-radius: 8px; border: 1px solid var(--border);
    background: #0b1120; color: var(--text); font-size: 0.85rem; outline: none;
  }
  .cmd-bar input:focus { border-color: var(--accent); }
  .cmd-bar button { flex: 0 0 74px; border-color: #38bdf866; color: #38bdf8; }
  .log-box {
    flex: 1; margin: 0 16px 14px; padding: 10px 12px;
    background: #04070d; border: 1px solid var(--border); border-radius: 10px;
    font-family: 'Cascadia Code', Consolas, monospace; font-size: 0.77rem;
    line-height: 1.45; overflow-y: auto; white-space: pre-wrap; word-break: break-word;
  }
  .log-line { margin-bottom: 4px; color: #cbd5e1; }
</style>
</head>
<body>
  <header>
    <div class="brand">JARVIS v1.1.0 // DESKTOP</div>
    <div class="badge"><span id="dot" class="dot"></span><span id="state">ASLEEP</span></div>
  </header>

  <div class="orb-wrap">
    <div id="orb" class="orb"></div>
  </div>

  <div class="controls">
    <button class="wake" onclick="post('/wake')">Wake</button>
    <button class="sleep" onclick="post('/sleep')">Sleep</button>
    <button id="muteBtn" onclick="post('/toggle_mute')">Mute Mic</button>
    <button onclick="clearLogs()">Clear</button>
  </div>

  <div class="cmd-bar">
    <input id="cmdInput" type="text" placeholder="Type a command for Jarvis..." onkeydown="if(event.key==='Enter') sendCmd()" />
    <button onclick="sendCmd()">Send</button>
  </div>

  <div id="logs" class="log-box"></div>

  <script>
    const STATE_STYLES = {
      ASLEEP:     { color: '#64748b', grad: 'radial-gradient(circle at 35% 35%, #94a3b8, #334155)' },
      CONNECTING: { color: '#a855f7', grad: 'radial-gradient(circle at 35% 35%, #d8b4fe, #6b21a8)' },
      LISTENING:  { color: '#22c55e', grad: 'radial-gradient(circle at 35% 35%, #86efac, #15803d)' },
      SPEAKING:   { color: '#38bdf8', grad: 'radial-gradient(circle at 35% 35%, #7dd3fc, #0369a1)' },
      EXECUTING:  { color: '#f59e0b', grad: 'radial-gradient(circle at 35% 35%, #fde68a, #b45309)' },
      MUTED:      { color: '#ef4444', grad: 'radial-gradient(circle at 35% 35%, #fca5a5, #991b1b)' }
    };

    function applyState(st, muted) {
      const s = (st || 'ASLEEP').toUpperCase();
      const isMuted = Boolean(muted);
      const label = isMuted ? (s + ' // MUTED') : s;
      document.getElementById('state').textContent = label;

      const cfg = isMuted ? STATE_STYLES.MUTED : (STATE_STYLES[s] || STATE_STYLES.ASLEEP);
      document.getElementById('dot').style.background = cfg.color;
      const orb = document.getElementById('orb');
      orb.style.background = cfg.grad;
      orb.style.boxShadow = '0 0 28px ' + cfg.color + '88';

      const mBtn = document.getElementById('muteBtn');
      if (isMuted) {
        mBtn.textContent = 'Unmute';
        mBtn.classList.add('mute-on');
      } else {
        mBtn.textContent = 'Mute Mic';
        mBtn.classList.remove('mute-on');
      }
    }

    function appendLog(line) {
      const box = document.getElementById('logs');
      const div = document.createElement('div');
      div.className = 'log-line';
      div.textContent = line;
      box.appendChild(div);
      box.scrollTop = box.scrollHeight;
    }

    function clearLogs() {
      document.getElementById('logs').innerHTML = '';
    }

    async function post(url) {
      try { await fetch(url, { method: 'POST' }); } catch (e) {}
    }

    async function sendCmd() {
      const inp = document.getElementById('cmdInput');
      const txt = inp.value.trim();
      if (!txt) return;
      inp.value = '';
      try {
        await fetch('/command', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: txt })
        });
      } catch (e) {}
    }

    function connectWS() {
      const ws = new WebSocket('ws://' + location.host + '/ws');
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === 'state') applyState(msg.state, msg.muted);
          else if (msg.type === 'log') appendLog(msg.line);
          else if (msg.type === 'init') {
            applyState(msg.state, msg.muted);
            (msg.logs || []).forEach(appendLog);
          }
        } catch (e) {}
      };
      ws.onclose = () => setTimeout(connectWS, 1500);
    }
    connectWS();
  </script>
</body>
</html>
"""


class CommandPayload(BaseModel):
    text: str


class MutePayload(BaseModel):
    muted: Optional[bool] = None


def create_app(jarvis) -> FastAPI:
    from jarvis.core.telemetry import get_telemetry_snapshot

    if not getattr(jarvis, "hud_session_token", ""):
        jarvis.hud_session_token = secrets.token_urlsafe(32)

    srv_cfg = jarvis.config.get("server", {}) if isinstance(getattr(jarvis, "config", None), dict) else {}
    port = int(srv_cfg.get("port", 8000))

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        try:
            yield
        finally:
            mgr = getattr(jarvis, "task_manager", None)
            if mgr is not None and callable(getattr(mgr, "shutdown", None)):
                try:
                    await asyncio.to_thread(mgr.shutdown, 3.0)
                except Exception:
                    pass

    app = FastAPI(title="Jarvis Local HUD Server", version=APP_VERSION, lifespan=_lifespan)

    def _broadcast_task_event(payload: Dict[str, Any]) -> None:
        ev = payload.get("event") if isinstance(payload, dict) else None
        extra_ws_payloads: list[Dict[str, Any]] = []
        if isinstance(ev, dict) and ev.get("type") == "done":
            tid = str(ev.get("task_id") or "").strip()
            st = str(ev.get("status") or "").strip().lower()
            chat_sid = str(ev.get("chat_session_id") or "").strip()
            final_out = str(ev.get("final_output") or "").strip()
            err_txt = str(ev.get("error") or ev.get("reason") or "").strip()
            reply_text = ""
            is_err = False
            if st == "completed" and final_out:
                reply_text = final_out
            elif st == "failed" and err_txt:
                reply_text = f"Task `{tid}` failed: {err_txt}" if tid else err_txt
                is_err = True
            if reply_text:
                if hasattr(jarvis, "log_and_broadcast"):
                    try:
                        jarvis.log_and_broadcast("TaskEngine", reply_text[:400])
                    except Exception:
                        pass
                if chat_sid:
                    try:
                        from jarvis.memory.memory import append_session_turn

                        mode = "local" if getattr(jarvis, "offline_mode", False) else "cloud"
                        append_session_turn(paths.MEMORY_JSON, chat_sid, "", reply_text, mode=mode)
                        extra_ws_payloads.append({"type": "chat_updated", "session_id": chat_sid})
                    except Exception:
                        pass
                extra_ws_payloads.append(
                    {
                        "type": "cloud_reply",
                        "text": reply_text,
                        "is_error": is_err,
                        "source": "task_engine",
                        "task_id": tid,
                        "session_id": chat_sid or None,
                        "model_used": str(ev.get("active_model") or ""),
                        "model_label": "TaskEngine",
                    }
                )

        t_clients = getattr(jarvis, "telemetry_ws_clients", None) or ()
        w_clients = getattr(jarvis, "ws_clients", None) or ()
        if not t_clients and not w_clients:
            return

        target_loop = getattr(jarvis, "loop", None)
        if target_loop is None or not target_loop.is_running():
            for ws in list(t_clients) + list(w_clients):
                ws_loop = getattr(ws, "_jarvis_loop", None)
                if ws_loop is not None and ws_loop.is_running():
                    target_loop = ws_loop
                    break
        if target_loop is None or not target_loop.is_running():
            return

        all_payloads = [payload, *extra_ws_payloads]

        async def _send_all() -> None:
            for item in all_payloads:
                for client_set in (t_clients, w_clients):
                    if not client_set:
                        continue
                    dead = []
                    for ws in list(client_set):
                        try:
                            lock = getattr(ws, "_jarvis_send_lock", None)
                            if lock is not None:
                                async with lock:
                                    await ws.send_json(item)
                            else:
                                await ws.send_json(item)
                        except Exception:
                            dead.append(ws)
                    for ws in dead:
                        try:
                            client_set.discard(ws)
                        except Exception:
                            pass

        try:
            asyncio.run_coroutine_threadsafe(_send_all(), target_loop)
        except Exception:
            pass

    def _get_task_manager():
        from jarvis.engine.task_manager import TaskManager

        mgr = getattr(jarvis, "task_manager", None)
        if mgr is None:
            mgr = TaskManager(
                default_runner=getattr(jarvis, "task_runner", None),
                runner_factory=getattr(jarvis, "task_runner_factory", None),
                event_broadcast_fn=_broadcast_task_event,
            )
            jarvis.task_manager = mgr
        else:
            ext_runner = getattr(jarvis, "task_runner", None)
            if ext_runner is not None and getattr(mgr, "_default_runner", None) is None:
                mgr.attach_default_runner(ext_runner)
            if getattr(mgr, "_event_broadcast_fn", None) is None:
                mgr.set_event_broadcast_fn(_broadcast_task_event)
        return mgr

    _CSP_POLICY = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "connect-src 'self' ws://127.0.0.1:* http://127.0.0.1:* ws://localhost:*; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'"
    )

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = _CSP_POLICY
        return response

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[f"http://127.0.0.1:{port}", f"http://localhost:{port}"],
        allow_origin_regex=r"^chrome-extension://[a-p]{32}$",
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-Jarvis-Session-Token", "X-Jarvis-Bridge-Token"],
        allow_credentials=False,
    )
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "testserver"],
    )

    def verify_hud_session(request: Request) -> None:
        cand = str(request.headers.get("x-jarvis-session-token") or "").strip()
        expected = str(getattr(jarvis, "hud_session_token", "") or "").strip()
        if not cand or not expected or not hmac.compare_digest(cand.encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(status_code=401, detail="Invalid or missing HUD session token.")

    async def _authenticate_ws(ws: WebSocket) -> bool:
        expected = str(getattr(jarvis, "hud_session_token", "") or "").strip()
        if not expected:
            return False
        hdr_tok = str(ws.headers.get("x-jarvis-session-token") or "").strip()
        if hdr_tok and hmac.compare_digest(hdr_tok.encode("utf-8"), expected.encode("utf-8")):
            return True
        try:
            raw = await asyncio.wait_for(ws.receive_text(), timeout=3.0)
            msg = json.loads(raw)
            if isinstance(msg, dict) and msg.get("type") == "auth":
                cand = str(msg.get("token") or "").strip()
                return bool(cand and hmac.compare_digest(cand.encode("utf-8"), expected.encode("utf-8")))
        except Exception:
            pass
        return False

    _UI_DIR = paths.resolve_ui_dir(paths.APP_DIR)
    _HUD_HTML_PATH = _UI_DIR / "hud.html"
    if _UI_DIR.exists():
        app.mount("/ui", StaticFiles(directory=str(_UI_DIR)), name="ui")

    @app.get("/hud")
    async def serve_hud():
        return FileResponse(str(_HUD_HTML_PATH), media_type="text/html")

    @app.get("/")
    async def index():
        return FileResponse(str(_HUD_HTML_PATH), media_type="text/html")

    @app.get("/status", dependencies=[Depends(verify_hud_session)])
    async def status() -> Dict[str, Any]:
        return {
            "version": APP_VERSION,
            "state": jarvis.state,
            "muted": jarvis.muted,
            "live_active": jarvis.live_active,
            "camera_live": jarvis.camera_live_enabled,
            "active_session_id": jarvis.get_active_chat_id() if hasattr(jarvis, "get_active_chat_id") else getattr(jarvis, "active_chat_session_id", None),
            "tool_count": len(jarvis.tool_registry),
            "tools_loaded": sorted(jarvis.tool_registry.keys()),
            "gestures_active": bool(getattr(jarvis, "gesture_controller", None) and jarvis.gesture_controller.active),
        }

    @app.post("/wake", dependencies=[Depends(verify_hud_session)])
    async def wake():
        await jarvis.emit(Priority.USER_WAKE, "MANUAL_WAKE", {})
        return {"status": "waking"}

    @app.post("/sleep", dependencies=[Depends(verify_hud_session)])
    async def sleep():
        jarvis.request_sleep()
        return {"status": "sleeping"}

    @app.post("/toggle_mute", dependencies=[Depends(verify_hud_session)])
    async def toggle_mute():
        new_val = jarvis.toggle_muted()
        return {"status": "muted" if new_val else "unmuted", "muted": new_val}
    
    @app.post("/toggle_gestures", dependencies=[Depends(verify_hud_session)])
    async def toggle_gestures():
      gc = getattr(jarvis, "gesture_controller", None)
      if gc is None:
        return {"error": "Gesture module not loaded"}
      if gc.active:
        return gc.stop()
      return gc.start()

    class GestureModePayload(BaseModel):
        mode: str

    @app.post("/api/gestures/mode", dependencies=[Depends(verify_hud_session)])
    async def set_gesture_mode_route(payload: GestureModePayload):
        from fastapi.responses import JSONResponse
        from jarvis.core.settings_store import load_settings, save_settings

        req_mode = str(payload.mode or "").strip().lower()
        settings = load_settings()
        onshape_ok = bool(settings.get("enable_onshape", False))
        if req_mode == "cad" and not onshape_ok:
            return JSONResponse(
                {"ok": False, "error": "CAD gesture mode requires Onshape integration enabled in Settings."},
                status_code=400,
            )
        if req_mode not in ("desktop", "media", "cad"):
            return JSONResponse(
                {"ok": False, "error": f"Invalid gesture mode '{req_mode}'. Use 'desktop' or 'media'."},
                status_code=400,
            )

        saved = save_settings({"gesture_mode": req_mode})
        if isinstance(getattr(jarvis, "settings", None), dict):
            jarvis.settings.update(saved)

        gc = getattr(jarvis, "gesture_controller", None)
        active = False
        if gc is not None:
            if hasattr(gc, "set_mode"):
                gc.set_mode(req_mode, persist=False, broadcast=True)
            else:
                gc.mode = req_mode
            active = bool(getattr(gc, "active", False))
        elif hasattr(jarvis, "_broadcast_async"):
            jarvis._broadcast_async({"type": "gesture_mode_changed", "mode": req_mode})

        if hasattr(jarvis, "_broadcast_async"):
            try:
                snap = await asyncio.to_thread(get_telemetry_snapshot, jarvis)
                jarvis._broadcast_async({"type": "telemetry", "data": snap})
            except Exception:
                pass
        return {"ok": True, "mode": req_mode, "active": active}

    @app.post("/mute", dependencies=[Depends(verify_hud_session)])
    async def set_mute(payload: Optional[MutePayload] = None):
        if payload is None or payload.muted is None:
            new_val = jarvis.toggle_muted()
        else:
            new_val = jarvis.set_muted(payload.muted)
        return {"status": "muted" if new_val else "unmuted", "muted": new_val}

    @app.post("/command", dependencies=[Depends(verify_hud_session)])
    async def command(payload: CommandPayload):
        txt = payload.text.strip()
        if not txt:
            return {"status": "ignored"}
        jarvis.log_and_broadcast("UserText", txt)
        sid = jarvis.get_active_chat_id() if hasattr(jarvis, "get_active_chat_id") else None
        task_intent = parse_task_command(txt)
        if task_intent is not None:
            if not task_intent["goal"]:
                return {"status": "ignored", "error": "Usage: /task [--browser] [--uia] [--vision] [--mode strict|balanced|autonomous] [--model <id>] <goal>"}
            mgr = _get_task_manager()
            started = await asyncio.to_thread(
                mgr.start_task,
                task_intent["goal"],
                enable_browser=bool(task_intent["enable_browser"]),
                enable_uia=bool(task_intent["enable_uia"]),
                enable_vision=bool(task_intent.get("enable_vision", False)),
                autonomy_mode=task_intent.get("autonomy_mode"),
                api_tier=task_intent.get("api_tier"),
                service_tier=task_intent.get("service_tier"),
                deep=bool(task_intent.get("deep", False)),
                model=task_intent["model"],
                no_local_fallback=bool(task_intent["no_local_fallback"]),
                chat_session_id=sid,
            )
            return {
                "status": "task_started",
                "task_id": started["task_id"],
                "task_status": started["status"],
                "display_status": started["display_status"],
                "enable_browser": bool(task_intent["enable_browser"]),
                "enable_uia": bool(task_intent["enable_uia"]),
                "enable_vision": bool(task_intent.get("enable_vision", False)),
                "autonomy_mode": started["task"].get("autonomy_mode"),
                "text": txt,
                "session_id": sid,
            }
        await jarvis.emit(Priority.USER_WAKE, "TEXT_COMMAND", {"prompt": txt, "session_id": sid})
        return {"status": "queued", "text": txt, "session_id": sid}

    def _handle_ws_incoming(raw_msg: str) -> Optional[Dict[str, Any]]:
        try:
            parsed = json.loads(raw_msg)
        except Exception:
            return None
        if not isinstance(parsed, dict):
            return None
        mtype = parsed.get("type")
        if mtype == "ping":
            return {"type": "pong"}
        if mtype == "approval_response":
            req_id = str(parsed.get("request_id") or "").strip()
            approved = parsed.get("approved") is True
            broker = getattr(jarvis, "permission_broker", None)
            if broker is not None and req_id:
                broker.resolve_approval(
                    req_id,
                    approved=approved,
                    reason="user_approved" if approved else "user_denied",
                    source="hud",
                )
        return None

    def _cleanup_ws_client(ws: WebSocket, client_set: set) -> None:
        client_set.discard(ws)
        t_clients = getattr(jarvis, "telemetry_ws_clients", None) or ()
        w_clients = getattr(jarvis, "ws_clients", None) or ()
        if len(t_clients) == 0 and len(w_clients) == 0:
            broker = getattr(jarvis, "permission_broker", None)
            if broker is not None and not broker.is_voice_active():
                broker.cancel_pending_on_disconnect(reason="hud_disconnected")

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket):
        await ws.accept()
        if not await _authenticate_ws(ws):
            await ws.close(code=1008)
            return
        try:
            setattr(ws, "_jarvis_loop", asyncio.get_running_loop())
        except Exception:
            pass
        jarvis.ws_clients.add(ws)
        try:
            await ws.send_json(
                {
                    "type": "init",
                    "state": jarvis.state,
                    "muted": jarvis.muted,
                    "logs": list(jarvis.recent_logs),
                }
            )
            while True:
                raw_msg = await ws.receive_text()
                reply = _handle_ws_incoming(raw_msg)
                if reply is not None:
                    await ws.send_json(reply)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            _cleanup_ws_client(ws, jarvis.ws_clients)

    class HudActionPayload(BaseModel):
        action: str

    class HudCommandPayload(BaseModel):
        text: str
        session_id: Optional[str] = None

    class CreateChatPayload(BaseModel):
        title: Optional[str] = None
        mode: Optional[str] = None
        activate: Optional[bool] = False

    class RenameChatPayload(BaseModel):
        title: str

    @app.get("/api/chats", dependencies=[Depends(verify_hud_session)])
    async def api_list_chats(limit: int = 100):
        from jarvis.memory.memory import list_chat_sessions

        sessions = await asyncio.to_thread(list_chat_sessions, limit)
        active_sid = jarvis.get_active_chat_id() if hasattr(jarvis, "get_active_chat_id") else getattr(jarvis, "active_chat_session_id", None)
        return {"ok": True, "active_session_id": active_sid, "sessions": sessions}

    @app.post("/api/chats", dependencies=[Depends(verify_hud_session)])
    async def api_create_chat(payload: Optional[CreateChatPayload] = Body(default=None)):
        from jarvis.memory.memory import create_chat_session

        title = (payload.title if payload and payload.title else "New Chat").strip() or "New Chat"
        default_mode = "local" if getattr(jarvis, "offline_mode", False) else "cloud"
        mode = (payload.mode if payload and payload.mode else default_mode).strip().lower()
        activate = bool(payload and payload.activate)
        if activate and hasattr(jarvis, "start_new_chat_session"):
            sess = await asyncio.to_thread(jarvis.start_new_chat_session, title=title, mode=mode)
        else:
            sess = await asyncio.to_thread(create_chat_session, title=title, mode=mode)
            if activate and hasattr(jarvis, "set_active_chat_session"):
                jarvis.set_active_chat_session(sess["id"])
        return {"ok": True, **sess}

    @app.post("/api/chats/{session_id}/activate", dependencies=[Depends(verify_hud_session)])
    async def api_activate_chat(session_id: str):
        from jarvis.memory.memory import get_chat_session_messages

        data = await asyncio.to_thread(get_chat_session_messages, session_id)
        if data is None:
            return JSONResponse({"ok": False, "error": "Chat session not found."}, status_code=404)
        if hasattr(jarvis, "set_active_chat_session"):
            active_sid = jarvis.set_active_chat_session(session_id)
        else:
            active_sid = session_id
            jarvis.active_chat_session_id = session_id
        return {"ok": True, "active_session_id": active_sid}

    @app.get("/api/chats/{session_id}", dependencies=[Depends(verify_hud_session)])
    async def api_get_chat(session_id: str):
        from jarvis.memory.memory import get_chat_session_messages

        data = await asyncio.to_thread(get_chat_session_messages, session_id)
        if data is None:
            return JSONResponse({"ok": False, "error": "Chat session not found."}, status_code=404)
        return {"ok": True, **data}

    @app.patch("/api/chats/{session_id}", dependencies=[Depends(verify_hud_session)])
    async def api_rename_chat(session_id: str, payload: RenameChatPayload):
        from jarvis.memory.memory import rename_chat_session

        clean_title = (payload.title or "").strip()
        if not clean_title:
            return JSONResponse({"ok": False, "error": "Chat title cannot be empty."}, status_code=400)
        updated = await asyncio.to_thread(rename_chat_session, session_id, clean_title)
        if updated is None:
            return JSONResponse({"ok": False, "error": "Chat session not found."}, status_code=404)
        return {"ok": True, **updated}

    @app.delete("/api/chats/{session_id}", dependencies=[Depends(verify_hud_session)])
    async def api_delete_chat(session_id: str):
        from jarvis.memory.memory import delete_chat_session

        res = await asyncio.to_thread(delete_chat_session, session_id)
        if not res.get("ok"):
            return JSONResponse(res, status_code=404)
        if getattr(jarvis, "active_chat_session_id", None) == session_id:
            if hasattr(jarvis, "_generate_chat_session_id"):
                jarvis.active_chat_session_id = jarvis._generate_chat_session_id()
            else:
                jarvis.active_chat_session_id = None
            jarvis.live_resumption_handle = None
            jarvis.live_resumption_chat_id = None
            jarvis.live_resumption_handle_ts = 0.0
        return res

    @app.post("/api/hud/command", dependencies=[Depends(verify_hud_session)])
    async def hud_command(payload: HudCommandPayload):
        from jarvis.memory.memory import (
            append_session_turn,
            ensure_chat_session,
            get_recent_session_history,
        )

        txt = (payload.text or "").strip()
        if not txt:
            return {"ok": False, "error": "Empty command"}
        req_sid = (payload.session_id or "").strip() or (
            jarvis.get_active_chat_id() if hasattr(jarvis, "get_active_chat_id") else None
        )
        is_offline = bool(getattr(jarvis, "offline_mode", False))
        mode = "local" if is_offline else "cloud"

        jarvis.log_and_broadcast("UserText", txt)
        task_intent = parse_task_command(txt)
        if task_intent is not None:
            if not task_intent["goal"]:
                return {
                    "ok": False,
                    "error": "Usage: /task [--browser] [--uia] [--vision] [--mode strict|balanced|autonomous] [--model <id>] <goal>",
                }
            mgr = _get_task_manager()
            sess = await asyncio.to_thread(ensure_chat_session, req_sid, mode=mode, first_user_text=txt)
            sid = sess["id"]
            started = await asyncio.to_thread(
                mgr.start_task,
                task_intent["goal"],
                enable_browser=bool(task_intent["enable_browser"]),
                enable_uia=bool(task_intent["enable_uia"]),
                enable_vision=bool(task_intent.get("enable_vision", False)),
                autonomy_mode=task_intent.get("autonomy_mode"),
                api_tier=task_intent.get("api_tier"),
                service_tier=task_intent.get("service_tier"),
                deep=bool(task_intent.get("deep", False)),
                model=task_intent["model"],
                no_local_fallback=bool(task_intent["no_local_fallback"]),
                chat_session_id=sid,
            )
            reply_txt = (
                f"Started autonomous task `{started['task_id']}`: {task_intent['goal']}"
            )
            await asyncio.to_thread(
                append_session_turn,
                paths.MEMORY_JSON,
                sid,
                txt,
                reply_txt,
                mode=mode,
            )
            if hasattr(jarvis, "_broadcast_async"):
                jarvis._broadcast_async({"type": "chat_updated", "session_id": sid})
            return {
                "ok": True,
                "session_id": sid,
                "title": sess["title"],
                "text": txt,
                "reply": reply_txt,
                "source": "task_engine",
                "task_id": started["task_id"],
                "status": started["status"],
                "display_status": started["display_status"],
                "enable_browser": bool(task_intent["enable_browser"]),
                "enable_uia": bool(task_intent["enable_uia"]),
                "enable_vision": bool(task_intent.get("enable_vision", False)),
                "autonomy_mode": started["task"].get("autonomy_mode"),
                "task": started["task"],
            }
        if hasattr(jarvis, "_try_tier0_procedure"):
            t0_res = await jarvis._try_tier0_procedure(txt)
            if t0_res is not None:
                sess = await asyncio.to_thread(ensure_chat_session, req_sid, mode=mode, first_user_text=txt)
                sid = sess["id"]
                await asyncio.to_thread(
                    append_session_turn,
                    paths.MEMORY_JSON,
                    sid,
                    txt,
                    str(t0_res.get("reply") or ""),
                    mode=mode,
                )
                if hasattr(jarvis, "_broadcast_async"):
                    jarvis._broadcast_async({"type": "chat_updated", "session_id": sid})
                return {"ok": True, "session_id": sid, "title": sess["title"], "text": txt, **t0_res}
        if is_offline:
            sess = await asyncio.to_thread(ensure_chat_session, req_sid, mode="local", first_user_text=txt)
            sid = sess["id"]
            history = await asyncio.to_thread(get_recent_session_history, sid, 10)
            if hasattr(jarvis, "stop_speaking"):
                jarvis.stop_speaking()
            try:
                reply = await jarvis._run_local_fallback(
                    txt,
                    reason="Offline Mode",
                    session_id=sid,
                    history=history,
                )
            except TypeError:
                reply = await jarvis._run_local_fallback(txt, reason="Offline Mode")
            reply_str = reply or ""
            await asyncio.to_thread(
                append_session_turn,
                paths.MEMORY_JSON,
                sid,
                txt,
                reply_str,
                mode="local",
            )
            if hasattr(jarvis, "_broadcast_async"):
                jarvis._broadcast_async({"type": "chat_updated", "session_id": sid})
            return {
                "ok": True,
                "session_id": sid,
                "title": sess["title"],
                "text": txt,
                "reply": reply_str,
                "source": "local_llm",
            }
        if not getattr(jarvis, "api_key_ready", False) or getattr(jarvis, "client", None) is None:
            jarvis.log_and_broadcast("LiveLoop", MISSING_GEMINI_KEY_ERROR)
            return {"ok": False, "error": MISSING_GEMINI_KEY_ERROR}
        from jarvis.core.model_router import (
            LIVE_MODEL,
            get_model_badge_label,
            select_cloud_model,
        )
        from jarvis.core.settings_store import load_settings

        settings_map = getattr(jarvis, "settings", None)
        if not isinstance(settings_map, dict):
            settings_map = load_settings()
        cloud_mode = str(settings_map.get("cloud_model_mode") or "auto")
        selected_model = (
            LIVE_MODEL
            if getattr(jarvis, "live_active", False)
            else select_cloud_model(txt, cloud_mode)
        )

        sess = await asyncio.to_thread(ensure_chat_session, req_sid, mode="cloud", first_user_text=txt)
        sid = sess["id"]
        await jarvis.emit(Priority.USER_WAKE, "TEXT_COMMAND", {"prompt": txt, "session_id": sid})
        if hasattr(jarvis, "_broadcast_async"):
            jarvis._broadcast_async({"type": "chat_updated", "session_id": sid})
        return {
            "ok": True,
            "session_id": sid,
            "title": sess["title"],
            "text": txt,
            "model_used": selected_model,
            "model_label": get_model_badge_label(selected_model),
        }

    @app.post("/api/hud/action", dependencies=[Depends(verify_hud_session)])
    async def hud_action(payload: HudActionPayload):
        act = (payload.action or "").strip().lower()
        if act == "toggle_mute":
            muted = jarvis.toggle_muted()
            return {"ok": True, "action": act, "muted": muted}
        if act == "toggle_offline_mode":
            jarvis.offline_mode = not jarvis.offline_mode
            try:
                from jarvis.core.settings_store import save_settings
                saved = save_settings({"default_mode": "local" if jarvis.offline_mode else "cloud"})
                if hasattr(jarvis, "settings") and isinstance(jarvis.settings, dict):
                    jarvis.settings["default_mode"] = saved["default_mode"]
            except Exception:
                pass
            jarvis.log_and_broadcast(
                "HUD",
                "Local Ollama Offline Mode ON (0 tokens)." if jarvis.offline_mode
                else "Local Offline Mode OFF (Cloud + Fallback).",
            )
            return {"ok": True, "action": act, "offline_mode": jarvis.offline_mode}
        if act == "toggle_gestures":
            gc = getattr(jarvis, "gesture_controller", None)
            if gc is None:
                from jarvis.core.settings_store import load_settings
                if not load_settings().get("gestures_enabled", False):
                    return {"ok": False, "error": "Hand Gestures are off. Enable them in Settings -> Gestures & Camera."}
                return {"ok": False, "error": "Gesture module not loaded"}
            if gc.active:
                res = gc.stop()
            else:
                res = await asyncio.to_thread(gc.start)
                if isinstance(res, dict) and (res.get("error") or res.get("status") == "disabled"):
                    from jarvis.core.settings_store import save_settings
                    save_settings({"gestures_enabled": False})
                    if isinstance(getattr(jarvis, "settings", None), dict):
                        jarvis.settings["gestures_enabled"] = False
                    if hasattr(jarvis, "_broadcast_async"):
                        try:
                            snap = await asyncio.to_thread(get_telemetry_snapshot, jarvis)
                            jarvis._broadcast_async({"type": "telemetry", "data": snap})
                        except Exception:
                            pass
                    return {
                        "ok": False,
                        "action": act,
                        "error": str(res.get("error") or res.get("message") or "Could not start camera."),
                        "result": res,
                    }
            return {"ok": True, "action": act, "result": res}
        if act == "wake_or_sleep":
            if getattr(jarvis, "offline_mode", False):
                if getattr(jarvis, "state", "ASLEEP") == "SPEAKING" and hasattr(jarvis, "stop_speaking"):
                    jarvis.stop_speaking()
                    return {"ok": True, "action": act, "state": "ASLEEP"}
                await jarvis.emit(Priority.USER_WAKE, "MANUAL_WAKE", {})
                return {"ok": True, "action": act, "state": "LISTENING_LOCAL"}
            if jarvis.live_active or jarvis.state != "ASLEEP":
                jarvis.request_sleep()
                return {"ok": True, "action": act, "state": "ASLEEP"}
            await jarvis.emit(Priority.USER_WAKE, "MANUAL_WAKE", {})
            return {"ok": True, "action": act, "state": "WAKING"}
        if act == "stop_speaking":
            if hasattr(jarvis, "stop_speaking"):
                jarvis.stop_speaking()
            if not getattr(jarvis, "live_active", False):
                jarvis.set_state("SETUP_REQUIRED" if getattr(jarvis, "setup_required", False) else "ASLEEP")
            return {"ok": True, "action": act, "state": jarvis.state}
        return {"ok": False, "error": f"Unknown HUD action: {act}"}

    @app.get("/api/hardware/cameras", dependencies=[Depends(verify_hud_session)])
    async def api_hardware_cameras(refresh: int = 0):
        from jarvis.vision.gestures import list_available_cameras, resolve_gesture_camera
        from jarvis.core.settings_store import load_settings

        settings = load_settings()
        force = bool(refresh)

        def _query():
            cams = list_available_cameras(force_refresh=force)
            resolved = resolve_gesture_camera(settings=settings, cameras=cams)
            return cams, resolved

        try:
            cams, resolved = await asyncio.wait_for(asyncio.to_thread(_query), timeout=4.0)
            return {
                "ok": True,
                "cameras": cams,
                "selected": {
                    "name": settings.get("gesture_camera_name", ""),
                    "index": settings.get("gesture_camera_index"),
                    "backend": settings.get("gesture_camera_backend"),
                },
                "resolved": resolved,
            }
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "cameras": [],
                "selected": {
                    "name": settings.get("gesture_camera_name", ""),
                    "index": settings.get("gesture_camera_index"),
                    "backend": settings.get("gesture_camera_backend"),
                },
                "resolved": None,
                "error": "Camera enumeration timed out after 4s.",
            }
        except Exception as exc:
            return {
                "ok": False,
                "cameras": [],
                "selected": {},
                "resolved": None,
                "error": str(exc),
            }

    @app.get("/api/hardware/microphones", dependencies=[Depends(verify_hud_session)])
    async def api_hardware_microphones():
        from jarvis.core.settings_store import load_settings
        from jarvis.voice.voice_offline import list_input_microphones

        settings = load_settings()
        try:
            mics = await asyncio.wait_for(asyncio.to_thread(list_input_microphones), timeout=4.0)
            return {
                "ok": True,
                "microphones": mics,
                "selected": settings.get("microphone_device_name", ""),
            }
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "microphones": [],
                "selected": settings.get("microphone_device_name", ""),
                "error": "Microphone enumeration timed out after 4s.",
            }
        except Exception as exc:
            return {
                "ok": False,
                "microphones": [],
                "selected": settings.get("microphone_device_name", ""),
                "error": str(exc),
            }

    @app.get("/api/ollama/models", dependencies=[Depends(verify_hud_session)])
    async def api_ollama_models():
        from jarvis.core.local_llm import list_ollama_models
        from jarvis.core.settings_store import load_settings

        settings = load_settings()
        try:
            res = await asyncio.wait_for(
                asyncio.to_thread(list_ollama_models, timeout=2.0, config=getattr(jarvis, "config", None)),
                timeout=4.0,
            )
        except asyncio.TimeoutError:
            res = {"ok": False, "installed": False, "models": [], "model_names": [], "error": "Ollama check timed out."}
        except Exception as exc:
            res = {"ok": False, "installed": False, "models": [], "model_names": [], "error": str(exc)}
        return {
            **res,
            "selected": settings.get("local_model") or settings.get("ollama_model") or "qwen3.5:4b",
        }

    @app.get("/api/settings", dependencies=[Depends(verify_hud_session)])
    async def get_settings():
        from jarvis.core.local_llm import list_ollama_models
        from jarvis.security.secrets_manager import has_secret
        from jarvis.core.settings_store import load_settings, needs_first_run_setup

        settings = load_settings()
        try:
            ollama_info = await asyncio.wait_for(
                asyncio.to_thread(list_ollama_models, timeout=0.8, config=getattr(jarvis, "config", None)),
                timeout=2.5,
            )
        except Exception:
            ollama_info = {"installed": False, "models": [], "model_names": []}
        installed_models = list(ollama_info.get("model_names") or [])

        offline_voices = ["alba", "marius", "javert", "jean", "fantine", "cosette", "eponine", "azelma"]
        try:
            from jarvis.voice.voice_offline import list_available_voices
            offline_voices = list_available_voices()
        except Exception:
            pass

        return {
            "settings": settings,
            "needs_setup": needs_first_run_setup(),
            "installed_models": installed_models,
            "ollama_installed": bool(ollama_info.get("installed")),
            "ollama_models": ollama_info.get("models") or [],
            "offline_voices": offline_voices,
            "has_gemini_key": has_secret("gemini_api_key"),
            "has_google_api_key": has_secret("google_api_key"),
            "has_google_oauth": has_secret("google_oauth_json"),
            "has_onshape_keys": has_secret("onshape.access_key") and has_secret("onshape.secret_key"),
            "has_hf_token": has_secret("hf_token"),
        }

    @app.post("/api/settings", dependencies=[Depends(verify_hud_session)])
    async def update_settings(payload: Dict[str, Any]):
        import traceback
        from fastapi.responses import JSONResponse
        from jarvis.core.paths import DATA_DIR
        from jarvis.security.secrets_manager import delete_secret, has_secret, set_json_secret, set_secret
        from jarvis.core.settings_store import load_settings, needs_first_run_setup, save_settings

        try:
            prev = load_settings()
            clear_list = payload.get("clear_secrets") or []
            if isinstance(clear_list, list):
                for sname in clear_list:
                    if isinstance(sname, str) and sname.strip():
                        delete_secret(sname.strip())

            secret_map = {
                "gemini_api_key": "gemini_api_key",
                "google_api_key": "google_api_key",
                "onshape_access_key": "onshape.access_key",
                "onshape_secret_key": "onshape.secret_key",
                "hf_token": "hf_token",
            }
            for field, key_name in secret_map.items():
                val = payload.get(field)
                if isinstance(val, str) and val.strip():
                    set_secret(key_name, val.strip())

            oauth_raw = payload.get("google_oauth_json")
            if isinstance(oauth_raw, str) and oauth_raw.strip():
                stripped_oauth = oauth_raw.strip()
                if stripped_oauth.startswith("{"):
                    try:
                        set_json_secret("google_oauth_json", stripped_oauth)
                    except Exception as exc:
                        return JSONResponse(
                            {"ok": False, "error": f"Invalid Google OAuth JSON: {exc}"},
                            status_code=400,
                        )
                else:
                    # Plain string (e.g. Google API key or App Password) -> store cleanly
                    set_secret("google_api_key", stripped_oauth)
            elif isinstance(oauth_raw, dict) and oauth_raw:
                set_json_secret("google_oauth_json", oauth_raw)

            token_raw = payload.get("google_token_json")
            if isinstance(token_raw, (str, dict)) and token_raw:
                try:
                    set_json_secret("google_token_json", token_raw)
                except Exception:
                    pass

            patch: Dict[str, Any] = {"setup_completed": True}
            for k in (
                "user_name",
                "user_context",
                "default_mode",
                "cloud_model_mode",
                "response_style",
                "local_model",
                "ollama_model",
                "offline_stt_model",
                "offline_tts_voice",
                "microphone_device_name",
                "speak_offline_text_replies",
                "enable_onshape",
                "gestures_enabled",
                "gesture_camera_name",
                "gesture_camera_index",
                "gesture_camera_backend",
                "gesture_sensitivity",
                "gesture_mode",
                "gesture_cursor_mode",
                "gesture_media_seek_style",
                "doc_search_root",
                "doc_search_folders",
                "auto_open_hud",
                "theme_mode",
                "accent_color",
                "pill_position",
                "autonomy_mode",
                "notifications_enabled",
                "api_tier",
                "browser_profile_mode",
                "enabled_plugins",
            ):
                if k in payload:
                    patch[k] = payload[k]

            saved = save_settings(patch)
            if saved.get("browser_profile_mode") != prev.get("browser_profile_mode"):
                mgr_bp = getattr(jarvis, "task_manager", None)
                if mgr_bp is not None and callable(getattr(mgr_bp, "close_warm_browser", None)):
                    try:
                        await asyncio.to_thread(mgr_bp.close_warm_browser)
                    except Exception:
                        pass
            restart_required = (
                saved.get("enabled_plugins") != prev.get("enabled_plugins")
                or saved.get("doc_search_root") != prev.get("doc_search_root")
                or saved.get("doc_search_folders") != prev.get("doc_search_folders")
            )
            gesture_error = None
            if hasattr(jarvis, "reload_runtime_settings"):
                await asyncio.to_thread(jarvis.reload_runtime_settings)
                saved = load_settings()
                gesture_error = getattr(jarvis, "last_gesture_error", None)

            return {
                "ok": True,
                "restart_required": restart_required,
                "gesture_error": gesture_error,
                "needs_setup": needs_first_run_setup(),
                "settings": saved,
                "has_gemini_key": has_secret("gemini_api_key"),
                "has_google_api_key": has_secret("google_api_key"),
                "has_google_oauth": has_secret("google_oauth_json"),
                "has_onshape_keys": has_secret("onshape.access_key") and has_secret("onshape.secret_key"),
                "has_hf_token": has_secret("hf_token"),
            }
        except Exception as exc:
            from jarvis.security.secrets_manager import redact_secrets

            safe_err = redact_secrets(str(exc))
            try:
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                safe_tb = redact_secrets(traceback.format_exc())
                with open(DATA_DIR / "hud_error.log", "a", encoding="utf-8") as f:
                    f.write(f"\n[POST /api/settings] {safe_err}\n{safe_tb}")
            except Exception:
                pass
            return JSONResponse({"ok": False, "error": safe_err}, status_code=500)

    async def _execute_factory_reset() -> Dict[str, Any]:
        from jarvis.core.reset import trigger_factory_reset
        from jarvis.core.settings_store import default_settings

        is_live = bool(getattr(jarvis, "_is_live_server", False))
        # When launched directly via tray/main, relaunch cleanly after exit so Windows releases all locks
        res = await asyncio.to_thread(
            trigger_factory_reset,
            jarvis=jarvis,
            server=getattr(jarvis, "_uvicorn_server", None),
            relaunch=is_live,
            exit_process=is_live,
        )
        return {
            **res,
            "needs_setup": True,
            "settings": default_settings(),
        }

    @app.post("/api/settings/factory_reset", dependencies=[Depends(verify_hud_session)])
    async def factory_reset():
        return await _execute_factory_reset()

    @app.post("/api/factory-reset", dependencies=[Depends(verify_hud_session)])
    async def factory_reset_v2():
        return await _execute_factory_reset()

    @app.post("/api/settings/test", dependencies=[Depends(verify_hud_session)])
    async def test_settings_connection(payload: Dict[str, Any]):
        target = str(payload.get("target") or "").strip().lower()
        from jarvis.security.secrets_manager import get_secret

        if target == "gemini":
            cand_key = str(payload.get("gemini_api_key") or "").strip() or get_secret("gemini_api_key").strip()
            if not cand_key:
                return {"ok": False, "message": "No Gemini API key provided or saved."}
            try:
                from jarvis.core.model_router import FAST_MODEL, build_gemini_client
                def _check():
                    c = build_gemini_client(cand_key)
                    c.models.get(model=FAST_MODEL)
                await asyncio.to_thread(_check)
                return {"ok": True, "message": "Gemini Cloud key verified."}
            except Exception as exc:
                msg = str(exc).lower()
                if any(k in msg for k in ("400", "401", "403", "api_key_invalid", "invalid api key")):
                    return {"ok": False, "message": "Invalid Gemini API key."}
                if any(k in msg for k in ("429", "resource_exhausted", "quota", "rate limit")):
                    return {"ok": False, "message": "Rate limit reached — wait 60 seconds and try again."}
                if any(k in msg for k in ("getaddrinfo", "connect", "timeout", "network", "dns", "unreachable")):
                    return {"ok": False, "message": "Could not reach Google API (check internet connection)."}
                return {"ok": False, "message": "Gemini key verification failed."}

        if target == "ollama":
            model_name = str(payload.get("ollama_model") or "").strip()
            try:
                import ollama
                from jarvis.core.local_llm import _load_ollama_settings, is_ollama_available
                cfg_s = _load_ollama_settings(getattr(jarvis, "config", None))
                host = cfg_s["host"]
                target_model = model_name or cfg_s["model"]
                avail = await asyncio.to_thread(is_ollama_available, host=host, timeout=0.6)
                if not avail:
                    return {"ok": False, "message": f"Ollama not reachable at {host}."}
                resp = await asyncio.to_thread(lambda: ollama.Client(host=host, timeout=1.5).list())
                models = [str(getattr(m, "model", "")).strip() for m in (getattr(resp, "models", None) or [])]
                if target_model in models:
                    return {"ok": True, "message": f"Ollama online — '{target_model}' ready."}
                return {"ok": False, "message": f"Ollama online, but '{target_model}' is not pulled ({len(models)} installed)."}
            except Exception as exc:
                return {"ok": False, "message": f"Ollama test failed: {exc}"}

        if target == "onshape":
            ak = str(payload.get("onshape_access_key") or "").strip() or get_secret("onshape.access_key").strip()
            sk = str(payload.get("onshape_secret_key") or "").strip() or get_secret("onshape.secret_key").strip()
            if not ak or not sk:
                return {"ok": False, "message": "Onshape access key and secret key are required."}
            try:
                import requests
                from requests.auth import HTTPBasicAuth
                def _check_onshape():
                    r = requests.get(
                        "https://cad.onshape.com/api/v10/documents",
                        params={"limit": 1},
                        auth=HTTPBasicAuth(ak, sk),
                        timeout=8.0,
                    )
                    r.raise_for_status()
                await asyncio.to_thread(_check_onshape)
                return {"ok": True, "message": "Onshape API credentials verified."}
            except Exception as exc:
                return {"ok": False, "message": f"Onshape test failed: {exc}"}

        if target == "offline_voice":
            import time
            voice = str(payload.get("offline_tts_voice") or "").strip()
            if not voice:
                from jarvis.core.settings_store import load_settings
                voice = str(load_settings().get("offline_tts_voice") or "alba")
            try:
                t0 = time.perf_counter()
                tts = jarvis._get_offline_tts() if hasattr(jarvis, "_get_offline_tts") else None
                if tts is None:
                    from jarvis.voice.voice_offline import OfflineTTS
                    tts = OfflineTTS()
                await asyncio.to_thread(tts.speak, "Hi there, I'm Jarvis. My offline voice is ready.", voice)
                dt_ms = int((time.perf_counter() - t0) * 1000)
                return {"ok": True, "message": f"Played '{voice}' in {dt_ms}ms."}
            except Exception as exc:
                return {"ok": False, "message": f"Offline voice test failed: {exc}"}

        return {"ok": False, "message": f"Unknown test target: {target}"}

    @app.get("/api/procedures", dependencies=[Depends(verify_hud_session)])
    async def api_list_procedures():
        from jarvis.memory.procedures import list_saved_procedures
        res = await asyncio.to_thread(list_saved_procedures)
        return {"ok": True, **res}

    @app.delete("/api/procedures/{proc_id}", dependencies=[Depends(verify_hud_session)])
    async def api_delete_procedure(proc_id: str):
        from fastapi.responses import JSONResponse
        from jarvis.memory.procedures import delete_procedure
        res = await asyncio.to_thread(delete_procedure, proc_id, True)
        if not res.get("ok"):
            return JSONResponse(res, status_code=404)
        return res

    def _collect_memory_stats_sync() -> Dict[str, Any]:
        counts = {
            "turns": 0,
            "facts": 0,
            "reminders": 0,
            "daily_plan": 0,
            "procedures": 0,
        }
        db_path = paths.DB_PATH
        db_size_bytes = 0
        if db_path.exists():
            try:
                db_size_bytes = int(db_path.stat().st_size)
                conn = sqlite3.connect(str(db_path), timeout=1.5)
                try:
                    existing = {
                        r[0]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    for tbl in list(counts.keys()):
                        if tbl in existing:
                            row = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                            counts[tbl] = int(row[0]) if row else 0
                finally:
                    conn.close()
            except Exception:
                pass

        vectors = 0
        collections: Dict[str, int] = {}
        chroma_sqlite = paths.CHROMA_DIR / "chroma.sqlite3"
        if chroma_sqlite.exists():
            try:
                c_conn = sqlite3.connect(str(chroma_sqlite), timeout=1.5)
                try:
                    rows = c_conn.execute(
                        "SELECT c.name, COUNT(DISTINCT e.embedding_id) "
                        "FROM collections c "
                        "LEFT JOIN segments s ON s.collection = c.id "
                        "LEFT JOIN embeddings e ON e.segment_id = s.id "
                        "GROUP BY c.id, c.name"
                    ).fetchall()
                    for cname, cnt in rows:
                        n = int(cnt or 0)
                        collections[str(cname)] = n
                        vectors += n
                finally:
                    c_conn.close()
            except Exception:
                pass

        return {
            "ok": True,
            **counts,
            "vectors": vectors,
            "collections": collections,
            "db_size_bytes": db_size_bytes,
        }

    @app.get("/api/memory/stats", dependencies=[Depends(verify_hud_session)])
    async def api_memory_stats():
        stats = await asyncio.to_thread(_collect_memory_stats_sync)
        try:
            from jarvis.memory.ai_memory_bridge import get_bridge_stats

            ext_stats = await asyncio.to_thread(get_bridge_stats)
            stats["external_threads"] = ext_stats["total_threads"]
            stats["external_messages"] = ext_stats["total_messages"]
            stats["provider_counts"] = ext_stats["provider_counts"]
            stats["last_sync_at"] = ext_stats["last_sync_at"]
        except Exception:
            stats.setdefault("external_threads", 0)
            stats.setdefault("external_messages", 0)
            stats.setdefault("provider_counts", {})
            stats.setdefault("last_sync_at", "")
        return stats

    def _is_local_request(request: Request) -> bool:
        host = (request.client.host if request.client else "") or ""
        return host in ("127.0.0.1", "::1", "localhost", "testclient", "")

    @app.post("/api/memory/ingest")
    async def api_memory_ingest(request: Request, payload: Dict[str, Any] = Body(...)):
        from jarvis.memory.ai_memory_bridge import PayloadTooLargeError, ingest_messages, verify_bridge_token
        from jarvis.security.secrets_manager import redact_secrets

        token = request.headers.get("x-jarvis-bridge-token", "")
        if not verify_bridge_token(token):
            return JSONResponse({"ok": False, "error": "Invalid or missing bridge token."}, status_code=401)

        try:
            res = await asyncio.to_thread(
                ingest_messages,
                provider=str(payload.get("provider") or ""),
                thread_id=str(payload.get("thread_id") or ""),
                title=str(payload.get("title") or ""),
                url=str(payload.get("url") or ""),
                messages=payload.get("messages") if isinstance(payload.get("messages"), list) else [],
            )
            if res.get("inserted", 0) > 0:
                jarvis.log_and_broadcast(
                    "MemoryBridge",
                    f"Synced {res['inserted']} message(s) from {payload.get('provider', 'external')}.",
                )
            try:
                from jarvis.memory.waterfall import sync_external_file_logs_to_fts
                await asyncio.to_thread(sync_external_file_logs_to_fts)
            except Exception:
                pass
            return {"ok": True, **res}
        except PayloadTooLargeError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=413)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=500)

    @app.get("/api/health")
    async def api_health():
        return {"ok": True, "app": "jarvis", "version": APP_VERSION}

    @app.get("/api/memory/ping")
    async def api_memory_ping(request: Request):
        from jarvis.memory.ai_memory_bridge import verify_bridge_token

        token = request.headers.get("x-jarvis-bridge-token", "")
        if not verify_bridge_token(token):
            return JSONResponse({"ok": False, "error": "Invalid or missing bridge token."}, status_code=401)
        return {"ok": True}

    @app.get("/api/memory/bridge-status", dependencies=[Depends(verify_hud_session)])
    async def api_memory_bridge_status(request: Request):
        if not _is_local_request(request):
            return JSONResponse({"ok": False, "error": "Localhost access only."}, status_code=403)
        from jarvis.memory.ai_memory_bridge import get_bridge_stats, get_or_create_bridge_token

        tok = await asyncio.to_thread(get_or_create_bridge_token)
        stats = await asyncio.to_thread(get_bridge_stats)
        return {
            "ok": True,
            "has_token": bool(tok),
            "bridge_url": f"http://127.0.0.1:{getattr(app.state, 'server_port', port)}",
            "extension_path": str(paths.APP_DIR / "browser_extension"),
            "total_threads": stats["total_threads"],
            "total_messages": stats["total_messages"],
            "provider_counts": stats["provider_counts"],
            "provider_message_counts": stats["provider_message_counts"],
            "last_sync_at": stats["last_sync_at"],
        }

    @app.post("/api/memory/bridge-token", dependencies=[Depends(verify_hud_session)])
    async def api_memory_bridge_token(request: Request, payload: Optional[Dict[str, Any]] = Body(default=None)):
        if not _is_local_request(request):
            return JSONResponse({"ok": False, "error": "Localhost access only."}, status_code=403)
        from jarvis.memory.ai_memory_bridge import get_or_create_bridge_token, rotate_bridge_token

        rotate = bool(isinstance(payload, dict) and payload.get("rotate"))
        token = await asyncio.to_thread(rotate_bridge_token if rotate else get_or_create_bridge_token)
        return {"ok": True, "token": token, "rotated": rotate}

    @app.post("/api/memory/import", dependencies=[Depends(verify_hud_session)])
    async def api_memory_import(file: UploadFile = File(...)):
        from jarvis.memory.ai_memory_bridge import MAX_UPLOAD_BYTES, PayloadTooLargeError, import_export_file
        from jarvis.security.secrets_manager import redact_secrets

        try:
            raw_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
            if len(raw_bytes) > MAX_UPLOAD_BYTES:
                return JSONResponse({"ok": False, "error": "Uploaded file exceeds 50 MB limit."}, status_code=413)
            res = await asyncio.to_thread(import_export_file, file.filename or "export.json", raw_bytes)
            jarvis.log_and_broadcast(
                "MemoryBridge",
                f"Imported {res['threads_imported']} {res['provider']} thread(s) "
                f"({res['messages_inserted']} added, {res['messages_skipped']} skipped).",
            )
            try:
                from jarvis.memory.waterfall import sync_external_file_logs_to_fts
                await asyncio.to_thread(sync_external_file_logs_to_fts)
            except Exception:
                pass
            return {"ok": True, **res}
        except PayloadTooLargeError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=413)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": redact_secrets(f"Import failed: {exc}")}, status_code=500)

    @app.get("/api/memory/search", dependencies=[Depends(verify_hud_session)])
    async def api_memory_search(q: str = "", provider: str = "", limit: int = 20):
        from jarvis.memory.ai_memory_bridge import search_external_memory

        try:
            results = await asyncio.to_thread(
                search_external_memory,
                query=q,
                provider=provider,
                limit=limit,
                max_total_chars=8000,
            )
            return {"ok": True, "count": len(results), "results": results}
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.get("/api/memory/threads", dependencies=[Depends(verify_hud_session)])
    async def api_memory_threads(provider: str = "", limit: int = 30):
        from jarvis.memory.ai_memory_bridge import list_external_threads

        try:
            threads = await asyncio.to_thread(list_external_threads, provider=provider, limit=limit)
            return {"ok": True, "count": len(threads), "threads": threads}
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.delete("/api/memory/threads/{thread_id}", dependencies=[Depends(verify_hud_session)])
    async def api_memory_delete_thread(thread_id: int):
        from jarvis.memory.ai_memory_bridge import delete_external_thread

        res = await asyncio.to_thread(delete_external_thread, thread_id)
        if not res.get("ok"):
            return JSONResponse(res, status_code=404)
        return res

    @app.post("/api/memory/open-extension-folder", dependencies=[Depends(verify_hud_session)])
    async def api_memory_open_extension_folder():
        import subprocess
        import sys

        ext_dir = paths.APP_DIR / "browser_extension"
        if not ext_dir.exists():
            return JSONResponse(
                {
                    "ok": False,
                    "path": str(ext_dir),
                    "error": "Extension folder not found at browser_extension yet.",
                },
                status_code=404,
            )
        if sys.platform == "win32":
            subprocess.Popen(["explorer", str(ext_dir)], creationflags=0x08000000)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(ext_dir)])
        else:
            subprocess.Popen(["xdg-open", str(ext_dir)])
        return {"ok": True, "path": str(ext_dir)}

    class AutonomySettingsPayload(BaseModel):
        autonomy_mode: Optional[str] = None
        notifications_enabled: Optional[bool] = None

    @app.get("/api/settings/autonomy", dependencies=[Depends(verify_hud_session)])
    async def api_get_autonomy_settings():
        from jarvis.core.settings_store import load_settings
        from jarvis.security.permission_broker import AUTONOMY_MODES, DEFAULT_AUTONOMY_MODE, normalize_autonomy_mode

        settings = load_settings()
        return {
            "ok": True,
            "autonomy_mode": normalize_autonomy_mode(settings.get("autonomy_mode"), default=DEFAULT_AUTONOMY_MODE),
            "notifications_enabled": bool(settings.get("notifications_enabled", True)),
            "modes": list(AUTONOMY_MODES),
        }

    @app.put("/api/settings/autonomy", dependencies=[Depends(verify_hud_session)])
    async def api_update_autonomy_settings(payload: AutonomySettingsPayload):
        from jarvis.core.settings_store import load_settings, save_settings
        from jarvis.security.permission_broker import AUTONOMY_MODES, DEFAULT_AUTONOMY_MODE, normalize_autonomy_mode

        patch: Dict[str, Any] = {}
        if payload.autonomy_mode is not None:
            try:
                patch["autonomy_mode"] = normalize_autonomy_mode(
                    payload.autonomy_mode,
                    strict_validation=True,
                )
            except ValueError as exc:
                return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        if payload.notifications_enabled is not None:
            patch["notifications_enabled"] = bool(payload.notifications_enabled)

        saved = save_settings(patch) if patch else load_settings()
        if isinstance(getattr(jarvis, "settings", None), dict):
            jarvis.settings.update(saved)

        eff_mode = normalize_autonomy_mode(saved.get("autonomy_mode"), default=DEFAULT_AUTONOMY_MODE)
        mgr = getattr(jarvis, "task_manager", None)
        if mgr is not None and getattr(mgr, "broker", None) is not None:
            try:
                mgr.broker.set_default_autonomy_mode(eff_mode)
            except Exception:
                pass
        return {
            "ok": True,
            "autonomy_mode": eff_mode,
            "notifications_enabled": bool(saved.get("notifications_enabled", True)),
            "modes": list(AUTONOMY_MODES),
        }

    class ApiTierSettingsPayload(BaseModel):
        api_tier: str

    @app.get("/api/settings/api-tier", dependencies=[Depends(verify_hud_session)])
    async def api_get_api_tier_settings():
        from jarvis.core.settings_store import load_settings
        from jarvis.engine.interactions_client import API_TIERS, DEFAULT_API_TIER, normalize_api_tier, resolve_api_tier

        settings = load_settings()
        env_raw = os.environ.get("JARVIS_API_TIER", "").strip()
        return {
            "ok": True,
            "api_tier": resolve_api_tier(),
            "persisted_api_tier": normalize_api_tier(settings.get("api_tier"), default=DEFAULT_API_TIER),
            "env_override": bool(env_raw),
            "tiers": list(API_TIERS),
        }

    @app.put("/api/settings/api-tier", dependencies=[Depends(verify_hud_session)])
    async def api_update_api_tier_settings(payload: ApiTierSettingsPayload):
        from jarvis.core.settings_store import save_settings
        from jarvis.engine.interactions_client import API_TIERS, normalize_api_tier, resolve_api_tier

        try:
            clean_tier = normalize_api_tier(payload.api_tier, strict_validation=True)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        saved = save_settings({"api_tier": clean_tier})
        if isinstance(getattr(jarvis, "settings", None), dict):
            jarvis.settings.update(saved)
        env_raw = os.environ.get("JARVIS_API_TIER", "").strip()
        return {
            "ok": True,
            "api_tier": resolve_api_tier(),
            "persisted_api_tier": saved.get("api_tier", clean_tier),
            "env_override": bool(env_raw),
            "tiers": list(API_TIERS),
        }

    class BrowserProfileSettingsPayload(BaseModel):
        browser_profile_mode: str

    class OpenSigninBrowserPayload(BaseModel):
        url: Optional[str] = None

    @app.get("/api/settings/browser-profile", dependencies=[Depends(verify_hud_session)])
    async def api_get_browser_profile_settings():
        from jarvis.engine.browser_mcp import (
            BROWSER_PROFILE_MODES,
            resolve_browser_profile_dir,
            resolve_browser_profile_mode,
        )

        mgr = getattr(jarvis, "task_manager", None)
        warm_info = mgr.get_warm_browser_status() if (mgr is not None and callable(getattr(mgr, "get_warm_browser_status", None))) else {}
        return {
            "ok": True,
            "browser_profile_mode": resolve_browser_profile_mode(),
            "profile_dir": str(resolve_browser_profile_dir()),
            "modes": list(BROWSER_PROFILE_MODES),
            "warm_browser": warm_info,
        }

    @app.put("/api/settings/browser-profile", dependencies=[Depends(verify_hud_session)])
    async def api_update_browser_profile_settings(payload: BrowserProfileSettingsPayload):
        from jarvis.core.settings_store import load_settings, save_settings
        from jarvis.engine.browser_mcp import (
            BROWSER_PROFILE_MODES,
            normalize_browser_profile_mode,
            resolve_browser_profile_dir,
        )

        try:
            clean_mode = normalize_browser_profile_mode(payload.browser_profile_mode, strict_validation=True)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        prev = load_settings()
        saved = save_settings({"browser_profile_mode": clean_mode})
        if isinstance(getattr(jarvis, "settings", None), dict):
            jarvis.settings.update(saved)
        if prev.get("browser_profile_mode") != clean_mode:
            mgr = getattr(jarvis, "task_manager", None)
            if mgr is not None and callable(getattr(mgr, "close_warm_browser", None)):
                try:
                    await asyncio.to_thread(mgr.close_warm_browser)
                except Exception:
                    pass
        return {
            "ok": True,
            "browser_profile_mode": clean_mode,
            "profile_dir": str(resolve_browser_profile_dir()),
            "modes": list(BROWSER_PROFILE_MODES),
        }

    @app.post("/api/browser/open-signin", dependencies=[Depends(verify_hud_session)])
    async def api_open_signin_browser(payload: Optional[OpenSigninBrowserPayload] = Body(default=None)):
        from jarvis.engine.browser_mcp import DEFAULT_SIGNIN_URL, launch_signin_browser

        mgr = getattr(jarvis, "task_manager", None)
        if mgr is not None and callable(getattr(mgr, "close_warm_browser", None)):
            try:
                await asyncio.to_thread(mgr.close_warm_browser)
            except Exception:
                pass
        target_url = (payload.url if payload and payload.url else DEFAULT_SIGNIN_URL)
        res = await asyncio.to_thread(launch_signin_browser, target_url)
        if not res.get("ok"):
            return JSONResponse(res, status_code=400)
        return res

    class CreateTaskPayload(BaseModel):
        goal: str
        enable_browser: bool = False
        enable_uia: bool = False
        enable_vision: bool = False
        autonomy_mode: Optional[str] = None
        api_tier: Optional[str] = None
        service_tier: Optional[str] = None
        deep: bool = False
        browser_profile_mode: Optional[str] = None
        model: Optional[str] = None
        no_local_fallback: bool = False

    class ResumeTaskPayload(BaseModel):
        enable_browser: Optional[bool] = None
        enable_uia: Optional[bool] = None
        enable_vision: Optional[bool] = None
        autonomy_mode: Optional[str] = None
        api_tier: Optional[str] = None
        service_tier: Optional[str] = None
        deep: Optional[bool] = None
        browser_profile_mode: Optional[str] = None
        model: Optional[str] = None
        no_local_fallback: Optional[bool] = None

    class TaskApprovalPayload(BaseModel):
        decision: str
        confirm_high_risk: bool = False
        allow_similar_for_task: bool = False

    @app.post("/api/tasks", dependencies=[Depends(verify_hud_session)])
    async def api_tasks_create(payload: CreateTaskPayload):
        from jarvis.security.secrets_manager import redact_secrets

        mgr = _get_task_manager()
        try:
            started = await asyncio.to_thread(
                mgr.start_task,
                payload.goal,
                enable_browser=bool(payload.enable_browser),
                enable_uia=bool(payload.enable_uia),
                enable_vision=bool(payload.enable_vision),
                autonomy_mode=payload.autonomy_mode,
                api_tier=payload.api_tier,
                service_tier=payload.service_tier,
                deep=bool(payload.deep),
                browser_profile_mode=payload.browser_profile_mode,
                model=payload.model,
                no_local_fallback=bool(payload.no_local_fallback),
            )
            return started
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=500)

    @app.get("/api/tasks", dependencies=[Depends(verify_hud_session)])
    async def api_tasks_list(status: str = "", limit: int = 50):
        mgr = _get_task_manager()
        try:
            tasks = await asyncio.to_thread(
                mgr.list_tasks,
                status=(status.strip() or None),
                limit=limit,
            )
            return {"ok": True, "count": len(tasks), "tasks": tasks}
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    @app.get("/api/tasks/{task_id}", dependencies=[Depends(verify_hud_session)])
    async def api_tasks_get(task_id: str):
        mgr = _get_task_manager()
        detail = await asyncio.to_thread(mgr.get_task_detail, task_id)
        if detail is None:
            return JSONResponse({"ok": False, "error": f"Task not found: {task_id}"}, status_code=404)
        return {"ok": True, **detail}

    @app.post("/api/tasks/{task_id}/pause", dependencies=[Depends(verify_hud_session)])
    async def api_tasks_pause(task_id: str):
        from jarvis.security.secrets_manager import redact_secrets

        mgr = _get_task_manager()
        try:
            updated = await asyncio.to_thread(mgr.pause_task, task_id)
            return {"ok": True, "task": updated}
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Task not found: {task_id}"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=500)

    @app.post("/api/tasks/{task_id}/resume", dependencies=[Depends(verify_hud_session)])
    async def api_tasks_resume(
        task_id: str,
        payload: Optional[ResumeTaskPayload] = Body(default=None),
    ):
        from jarvis.security.secrets_manager import redact_secrets

        mgr = _get_task_manager()
        try:
            res = await asyncio.to_thread(
                mgr.resume_task,
                task_id,
                enable_browser=(payload.enable_browser if payload else None),
                enable_uia=(payload.enable_uia if payload else None),
                enable_vision=(payload.enable_vision if payload else None),
                autonomy_mode=(payload.autonomy_mode if payload else None),
                api_tier=(payload.api_tier if payload else None),
                service_tier=(payload.service_tier if payload else None),
                deep=(payload.deep if payload else None),
                browser_profile_mode=(payload.browser_profile_mode if payload else None),
                model=(payload.model if payload else None),
                no_local_fallback=(payload.no_local_fallback if payload else None),
            )
            return res
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Task not found: {task_id}"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=500)

    @app.post("/api/tasks/{task_id}/cancel", dependencies=[Depends(verify_hud_session)])
    async def api_tasks_cancel(task_id: str):
        from jarvis.security.secrets_manager import redact_secrets

        mgr = _get_task_manager()
        try:
            updated = await asyncio.to_thread(mgr.cancel_task, task_id)
            return {"ok": True, "task": updated}
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Task not found: {task_id}"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=500)

    @app.post("/api/tasks/{task_id}/approvals/{approval_id}", dependencies=[Depends(verify_hud_session)])
    async def api_tasks_resolve_approval(
        task_id: str,
        approval_id: str,
        payload: TaskApprovalPayload,
    ):
        from jarvis.engine.hud_broker import HighRiskConfirmationError
        from jarvis.security.secrets_manager import redact_secrets

        mgr = _get_task_manager()
        try:
            resolved = await asyncio.to_thread(
                mgr.resolve_approval,
                task_id,
                approval_id,
                payload.decision,
                confirm_high_risk=bool(payload.confirm_high_risk),
                allow_similar_for_task=bool(payload.allow_similar_for_task),
            )
            if resolved is None:
                return JSONResponse(
                    {"ok": False, "error": f"Pending approval not found: {approval_id}"},
                    status_code=404,
                )
            return {"ok": True, "approval": resolved}
        except HighRiskConfirmationError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Task not found: {task_id}"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": redact_secrets(str(exc))}, status_code=500)

    @app.get("/api/tasks/{task_id}/events", dependencies=[Depends(verify_hud_session)])
    async def api_tasks_events(request: Request, task_id: str, after_seq: int = 0):
        mgr = _get_task_manager()
        raw_last_id = request.headers.get("last-event-id")
        eff_after = max(0, int(after_seq or 0))
        if raw_last_id:
            try:
                eff_after = max(eff_after, int(str(raw_last_id).strip()))
            except ValueError:
                pass

        loop = asyncio.get_running_loop()
        queue, replay = mgr.subscribe(task_id, loop, after_seq=eff_after)
        detail = await asyncio.to_thread(mgr.get_task_detail, task_id)
        if detail is None:
            mgr.unsubscribe(task_id, loop, queue)
            return JSONResponse({"ok": False, "error": f"Task not found: {task_id}"}, status_code=404)

        def _format_sse(event_type: str, data: Dict[str, Any], event_id: Optional[int] = None) -> str:
            lines = []
            if event_id is not None:
                lines.append(f"id: {event_id}")
            lines.append(f"event: {event_type}")
            lines.append(f"data: {json.dumps(data, ensure_ascii=False, default=str)}")
            return "\n".join(lines) + "\n\n"

        async def _stream():
            try:
                snap = {"type": "snapshot", "task_id": task_id, **detail}
                yield _format_sse("snapshot", snap)

                last_seq = eff_after
                saw_done = False
                for ev in replay:
                    seq = int(ev.get("seq", 0))
                    if seq <= last_seq:
                        continue
                    last_seq = seq
                    ev_type = str(ev.get("type") or "event")
                    yield _format_sse(ev_type, ev, event_id=seq)
                    if ev_type == "done":
                        saw_done = True

                task_status = str(detail["task"].get("status") or "")
                is_running = mgr.is_task_running(task_id)
                if not is_running and task_status in ("completed", "failed", "paused"):
                    if not saw_done and not mgr.has_terminal_event(task_id):
                        yield _format_sse(
                            "done",
                            {
                                "type": "done",
                                "task_id": task_id,
                                "status": task_status,
                                "cancelled": bool(detail["task"].get("cancelled", False)),
                                "error": str(detail["task"].get("error_summary") or ""),
                                "final_output": str(detail["task"].get("final_output") or ""),
                            },
                        )
                    return

                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    seq = int(ev.get("seq", 0))
                    if seq and seq <= last_seq:
                        continue
                    last_seq = max(last_seq, seq)
                    ev_type = str(ev.get("type") or "event")
                    yield _format_sse(ev_type, ev, event_id=seq or None)
                    if ev_type == "done":
                        break
            finally:
                mgr.unsubscribe(task_id, loop, queue)

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.websocket("/ws/telemetry")
    async def ws_telemetry(ws: WebSocket):
        await ws.accept()
        if not await _authenticate_ws(ws):
            await ws.close(code=1008)
            return
        send_lock = asyncio.Lock()
        try:
            setattr(ws, "_jarvis_send_lock", send_lock)
            setattr(ws, "_jarvis_loop", asyncio.get_running_loop())
        except Exception:
            pass

        async def _safe_send(payload: Dict[str, Any]) -> None:
            async with send_lock:
                await ws.send_json(payload)

        jarvis.telemetry_ws_clients.add(ws)
        send_task = None
        recv_task = None
        try:
            await _safe_send({"type": "logs_init", "logs": list(jarvis.recent_logs)})

            async def _telemetry_sender() -> None:
                try:
                    # Short yield so instant-disconnect clients don't stall on threadpool snapshot
                    await asyncio.sleep(0.02)
                    while True:
                        try:
                            snap = await asyncio.wait_for(
                                asyncio.to_thread(get_telemetry_snapshot, jarvis),
                                timeout=2.5,
                            )
                            await _safe_send({"type": "telemetry", "data": snap})
                        except asyncio.TimeoutError:
                            pass
                        await asyncio.sleep(1.0)
                except (asyncio.CancelledError, WebSocketDisconnect):
                    return

            async def _ws_reader() -> None:
                try:
                    while True:
                        raw_msg = await ws.receive_text()
                        reply = _handle_ws_incoming(raw_msg)
                        if reply is not None:
                            await _safe_send(reply)
                except (asyncio.CancelledError, WebSocketDisconnect):
                    return

            def _consume_task_exc(task: asyncio.Task) -> None:
                if not task.cancelled():
                    try:
                        task.exception()
                    except Exception:
                        pass

            send_task = asyncio.create_task(_telemetry_sender())
            recv_task = asyncio.create_task(_ws_reader())
            send_task.add_done_callback(_consume_task_exc)
            recv_task.add_done_callback(_consume_task_exc)

            done, pending = await asyncio.wait(
                [send_task, recv_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            # Yield briefly so pure-async tasks finalize without blocking on a background to_thread snapshot
            if pending:
                await asyncio.wait(pending, timeout=0.05)
            for t in done:
                exc = t.exception() if not t.cancelled() else None
                if exc is not None and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    raise exc
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            for t in (send_task, recv_task):
                if t is not None and not t.done():
                    t.cancel()
            _cleanup_ws_client(ws, jarvis.telemetry_ws_clients)

    return app