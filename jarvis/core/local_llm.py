"""
local_llm.py — Offline local Ollama brain for Jarvis.

Connects to the local Ollama server (default http://127.0.0.1:11434, model
qwen3.5:4b) with zero cloud API token usage, automatic VRAM unload
(keep_alive="5m"), fast availability checks, and intent classification.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import re
import time
from typing import Any, Callable, Dict, List, Optional, Union

import ollama
import requests

from jarvis.core.paths import APP_DIR

DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
DEFAULT_LOCAL_MODEL = "qwen3.5:4b"
DEFAULT_KEEP_ALIVE = "5m"

_VALID_INTENTS = ("open app", "set reminder", "search local notes", "cloud_gemini")

_OPEN_APP_RE = re.compile(
    r"^\s*(?:please\s+)?(?:open|launch|start|run)\s+(?!http|www\.)[\w\s.\-]{1,40}$",
    re.IGNORECASE,
)
_REMINDER_RE = re.compile(
    r"\b(?:set\s+(?:a\s+)?reminder|remind\s+me|add\s+reminder)\b",
    re.IGNORECASE,
)
_NOTES_RE = re.compile(
    r"\b(?:search\s+(?:local\s+|my\s+)?notes|find\s+in\s+(?:my\s+)?notes|recall\s+notes|local\s+notes)\b",
    re.IGNORECASE,
)


def _load_ollama_settings(config: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Resolve Ollama host, model, and keep_alive from settings_store or config.json."""
    cfg: Dict[str, Any] = config if isinstance(config, dict) else {}
    if not cfg:
        cfg_path = APP_DIR / "config.json"
        if cfg_path.exists():
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    cfg = loaded
            except Exception:
                cfg = {}

    settings_model = ""
    try:
        from jarvis.core.settings_store import load_settings
        st = load_settings()
        settings_model = str(st.get("local_model") or st.get("ollama_model") or "").strip()
    except Exception:
        pass

    ollama_cfg = cfg.get("ollama", {}) if isinstance(cfg.get("ollama"), dict) else {}
    models_cfg = cfg.get("models", {}) if isinstance(cfg.get("models"), dict) else {}

    host = str(
        ollama_cfg.get("host")
        or models_cfg.get("ollama_host")
        or DEFAULT_OLLAMA_HOST
    ).strip()
    model = str(
        settings_model
        or ollama_cfg.get("model")
        or models_cfg.get("local")
        or DEFAULT_LOCAL_MODEL
    ).strip()
    keep_alive = str(ollama_cfg.get("keep_alive") or DEFAULT_KEEP_ALIVE).strip()

    return {
        "host": host or DEFAULT_OLLAMA_HOST,
        "model": model or DEFAULT_LOCAL_MODEL,
        "keep_alive": keep_alive or DEFAULT_KEEP_ALIVE,
    }


def list_ollama_models(
    base_url: Optional[str] = None,
    timeout: float = 2.0,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Query Ollama /api/tags and return installed model names and sizes (2s default timeout)."""
    settings = _load_ollama_settings(config)
    target_host = (base_url or settings["host"] or DEFAULT_OLLAMA_HOST).strip().rstrip("/")
    try:
        resp = requests.get(f"{target_host}/api/tags", timeout=float(timeout))
        resp.raise_for_status()
        payload = resp.json() if resp.content else {}
        raw_models = payload.get("models", []) if isinstance(payload, dict) else []
        parsed: List[Dict[str, Any]] = []
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("model") or "").strip()
            if not name:
                continue
            size_bytes = int(item.get("size") or 0)
            details = item.get("details") if isinstance(item.get("details"), dict) else {}
            parsed.append(
                {
                    "name": name,
                    "size_bytes": size_bytes,
                    "size_gb": round(size_bytes / (1024 ** 3), 2) if size_bytes > 0 else 0.0,
                    "parameter_size": str(details.get("parameter_size") or ""),
                    "family": str(details.get("family") or ""),
                }
            )
        return {
            "ok": True,
            "installed": True,
            "base_url": target_host,
            "models": parsed,
            "model_names": [m["name"] for m in parsed],
            "recommended": DEFAULT_LOCAL_MODEL,
            "error": "",
        }
    except Exception as exc:
        return {
            "ok": False,
            "installed": False,
            "base_url": target_host,
            "models": [],
            "model_names": [],
            "recommended": DEFAULT_LOCAL_MODEL,
            "error": str(exc),
        }


def is_ollama_available(
    host: Optional[str] = None,
    timeout: float = 0.5,
    config: Optional[Dict[str, Any]] = None,
) -> bool:
    """Return True if local Ollama responds within `timeout` seconds (default 0.5s)."""
    settings = _load_ollama_settings(config)
    target_host = host or settings["host"]
    try:
        client = ollama.Client(host=target_host, timeout=timeout)
        client.list()
        return True
    except Exception:
        return False


def local_chat(
    prompt: str,
    system: str = "",
    tools: Optional[List[Any]] = None,
    model: Optional[str] = None,
    host: Optional[str] = None,
    keep_alive: Optional[str] = None,
    timeout: float = 60.0,
    think: bool = False,
    config: Optional[Dict[str, Any]] = None,
) -> Union[str, Dict[str, Any]]:
    """Send a chat request to local Ollama with keep_alive='5m'.

    Returns the response text, or a dict with 'content' and 'tool_calls' when
    the model invokes tools.
    """
    settings = _load_ollama_settings(config)
    target_host = host or settings["host"]
    target_model = model or settings["model"] or DEFAULT_LOCAL_MODEL
    target_keep_alive = keep_alive or settings["keep_alive"]

    if not is_ollama_available(host=target_host, timeout=2.0, config=config):
        raise RuntimeError("Ollama service is offline. Start Ollama to use Local Mode.")

    messages: List[Dict[str, str]] = []
    if system and system.strip():
        messages.append({"role": "system", "content": system.strip()})
    messages.append({"role": "user", "content": prompt})

    client = ollama.Client(host=target_host, timeout=timeout)
    kwargs: Dict[str, Any] = {
        "model": target_model,
        "messages": messages,
        "keep_alive": target_keep_alive,
        "think": think,
    }
    if tools:
        kwargs["tools"] = tools

    try:
        response = client.chat(**kwargs)
    except TypeError:
        # Fallback for older ollama client versions without `think` kwarg
        kwargs.pop("think", None)
        response = client.chat(**kwargs)

    msg = getattr(response, "message", None)
    content = (getattr(msg, "content", None) or "").strip() if msg else ""
    raw_tool_calls = getattr(msg, "tool_calls", None) if msg else None

    if raw_tool_calls:
        parsed_calls = []
        for tc in raw_tool_calls:
            fn = getattr(tc, "function", None)
            if fn is not None:
                parsed_calls.append(
                    {
                        "name": getattr(fn, "name", ""),
                        "arguments": dict(getattr(fn, "arguments", None) or {}),
                    }
                )
        return {"content": content, "tool_calls": parsed_calls}

    return content


def local_vision_chat(
    prompt: str,
    image_bytes: bytes,
    model: Optional[str] = None,
    host: Optional[str] = None,
    keep_alive: Optional[str] = None,
    num_ctx: Optional[int] = None,
    num_predict: Optional[int] = None,
    timeout: float = 60.0,
    config: Optional[Dict[str, Any]] = None,
) -> str:
    """Send raw image bytes to local Ollama multimodal model (qwen3.5:4b) with 0 cloud tokens."""
    settings = _load_ollama_settings(config)
    target_host = host or settings["host"]
    target_model = model or settings["model"] or DEFAULT_LOCAL_MODEL

    profile = {"num_ctx": 4096, "vision_num_predict": 220, "keep_alive": settings["keep_alive"]}
    try:
        from jarvis.core.telemetry import get_local_power_profile
        profile = get_local_power_profile()
    except Exception:
        pass

    target_keep_alive = keep_alive or str(profile.get("keep_alive") or settings["keep_alive"])
    eff_ctx = int(num_ctx if num_ctx is not None else profile.get("num_ctx", 4096))
    eff_predict = int(num_predict if num_predict is not None else profile.get("vision_num_predict", 220))

    if not is_ollama_available(host=target_host, timeout=2.0, config=config):
        raise RuntimeError("Ollama service is offline. Start Ollama to use Local Mode.")

    client = ollama.Client(host=target_host, timeout=timeout)
    full_prompt = f"{prompt.strip()} Reply concisely in plain text without markdown asterisks."
    kwargs: Dict[str, Any] = {
        "model": target_model,
        "messages": [{"role": "user", "content": full_prompt, "images": [image_bytes]}],
        "think": False,
        "options": {"num_ctx": eff_ctx, "num_predict": eff_predict, "temperature": 0.1},
        "keep_alive": target_keep_alive,
    }
    try:
        response = client.chat(**kwargs)
    except TypeError:
        kwargs.pop("think", None)
        response = client.chat(**kwargs)

    msg = getattr(response, "message", None)
    return (getattr(msg, "content", None) or "").strip() if msg else ""


def classify_intent(
    user_text: str,
    config: Optional[Dict[str, Any]] = None,
) -> str:
    """Route simple local OS commands vs. complex cloud tasks.

    Returns one of: "open app", "set reminder", "search local notes", "cloud_gemini".
    """
    text = (user_text or "").strip()
    if not text:
        return "cloud_gemini"

    if _REMINDER_RE.search(text):
        return "set reminder"
    if _NOTES_RE.search(text):
        return "search local notes"
    if _OPEN_APP_RE.match(text):
        return "open app"

    if not is_ollama_available(config=config):
        return "cloud_gemini"

    system_prompt = (
        "Classify the user request into EXACTLY ONE of these 4 labels:\n"
        "- open app\n"
        "- set reminder\n"
        "- search local notes\n"
        "- cloud_gemini\n"
        "Reply with only the exact label and nothing else."
    )
    try:
        raw = local_chat(
            prompt=text,
            system=system_prompt,
            timeout=10.0,
            think=False,
            config=config,
        )
        label = str(raw).strip().lower().strip("\"'`.")
        for valid in _VALID_INTENTS:
            if label == valid or valid in label:
                return valid
    except Exception:
        pass

    return "cloud_gemini"


def _invoke_tool_callable(fn: Callable[..., Any], arguments: Dict[str, Any]) -> Any:
    """Invoke a sync or async Python tool callable safely."""
    if inspect.iscoroutinefunction(fn):
        try:
            asyncio.get_running_loop()
            with ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, fn(**arguments)).result(timeout=60.0)
        except RuntimeError:
            return asyncio.run(fn(**arguments))

    res = fn(**arguments)
    if inspect.isawaitable(res):
        try:
            asyncio.get_running_loop()
            with ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, res).result(timeout=60.0)
        except RuntimeError:
            return asyncio.run(res)
    return res


DIRECT_RETURN_TOOLS = frozenset({
    "analyze_screen",
    "list_open_taskbar_apps",
    "search_local_documents",
    "recall_notes",
    "control_camera_gestures",
})

MAX_TOOL_RESULT_CHARS = 2400
_MAX_RECENT_MESSAGES = 6


def _truncate_tool_result(result: Any, max_chars: int = MAX_TOOL_RESULT_CHARS) -> str:
    """Truncate oversized tool output cleanly so local Ollama never overflows num_ctx."""
    raw = str(result if result is not None else "")
    limit = max(200, int(max_chars))
    if len(raw) <= limit:
        return raw
    suffix = "\n...[truncated]"
    cut = max(0, limit - len(suffix))
    return raw[:cut].rstrip() + suffix


def _msg_role(m: Any) -> str:
    if isinstance(m, dict):
        return str(m.get("role") or "")
    return str(getattr(m, "role", "") or "")


def _compact_messages_for_context(
    messages: List[Any],
    max_tail: int = _MAX_RECENT_MESSAGES,
    older_tool_chars: int = 1200,
) -> List[Any]:
    """Keep system prompt + recent tail (~6 messages) and trim verbose tool outputs."""
    if not messages:
        return []
    sys_msgs = [messages[0]] if _msg_role(messages[0]) == "system" else []
    body = messages[1:] if sys_msgs else list(messages)

    tail = list(body[-max_tail:]) if max_tail > 0 else []
    while tail and _msg_role(tail[0]) == "tool":
        tail.pop(0)

    compacted: List[Any] = []
    tail_len = len(tail)
    for idx, m in enumerate(tail):
        is_older = idx < max(0, tail_len - 2)
        if isinstance(m, dict) and m.get("role") == "tool" and is_older:
            trimmed = dict(m)
            trimmed["content"] = _truncate_tool_result(trimmed.get("content", ""), max_chars=older_tool_chars)
            compacted.append(trimmed)
        else:
            compacted.append(m)
    return sys_msgs + compacted


def _is_context_length_error(exc: Exception) -> bool:
    low = str(exc).lower()
    if "context length" in low or "prompt too long" in low or "too many tokens" in low:
        return True
    return "400" in low and ("context" in low or "token" in low)


def run_local_agent(
    user_text: str,
    system_prompt: str = "",
    tool_map: Optional[Dict[str, Callable[..., Any]]] = None,
    max_steps: int = 5,
    model: Optional[str] = None,
    host: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    on_tool_event: Optional[Callable[[str, str, int], None]] = None,
    voice_mode: bool = False,
    permission_broker: Optional[Any] = None,
    task_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Run a multi-turn tool-calling agent loop on local Ollama (qwen3.5:4b)."""
    settings = _load_ollama_settings(config)
    target_host = host or settings["host"]
    target_model = model or settings["model"] or DEFAULT_LOCAL_MODEL
    target_keep_alive = settings["keep_alive"]

    if not is_ollama_available(host=target_host, timeout=2.0, config=config):
        raise RuntimeError("Ollama service is offline. Start Ollama to use Local Mode.")

    active_tools = dict(tool_map or {})
    validated_tools: List[Callable[..., Any]] = []
    try:
        from ollama._utils import convert_function_to_tool as _convert_tool
    except Exception:
        _convert_tool = None

    for tname, tfn in list(active_tools.items()):
        if not callable(tfn):
            continue
        if _convert_tool is not None:
            try:
                _convert_tool(tfn)
            except Exception as exc:
                print(f"[LocalLLM] Skipping malformed tool '{tname}': {exc}")
                active_tools.pop(tname, None)
                continue
        validated_tools.append(tfn)

    tools_list = validated_tools if validated_tools else None

    messages: List[Any] = []
    effective_sys = (system_prompt or "").strip()
    if voice_mode:
        voice_hint = (
            "Respond like a warm, natural human speaking aloud: use 1 to 3 concise "
            "conversational sentences, natural contractions, and zero markdown, symbols, or numbered lists."
        )
        effective_sys = f"{effective_sys} {voice_hint}".strip()
    if effective_sys:
        messages.append({"role": "system", "content": effective_sys})
    messages.append({"role": "user", "content": user_text})

    client = ollama.Client(host=target_host, timeout=60.0)
    executed_tools: List[Dict[str, Any]] = []
    last_reply = ""

    for _ in range(max(1, int(max_steps))):
        profile = {"num_ctx": 8192, "agent_num_predict": 320, "keep_alive": target_keep_alive}
        try:
            from jarvis.core.telemetry import get_local_power_profile
            profile = get_local_power_profile()
        except Exception:
            pass
        options = {
            "num_ctx": int(profile.get("num_ctx", 8192)),
            "num_predict": int(profile.get("agent_num_predict", 320)),
            "temperature": 0.2,
            "presence_penalty": 0.0,
        }
        turn_keep_alive = str(profile.get("keep_alive") or target_keep_alive)
        bounded_messages = _compact_messages_for_context(messages, max_tail=_MAX_RECENT_MESSAGES)
        kwargs: Dict[str, Any] = {
            "model": target_model,
            "messages": bounded_messages,
            "think": False,
            "options": options,
            "keep_alive": turn_keep_alive,
        }
        if tools_list:
            kwargs["tools"] = tools_list

        def _invoke_chat(chat_kwargs: Dict[str, Any]):
            try:
                return client.chat(**chat_kwargs)
            except TypeError:
                chat_kwargs.pop("think", None)
                return client.chat(**chat_kwargs)

        try:
            response = _invoke_chat(kwargs)
        except Exception as chat_exc:
            if not _is_context_length_error(chat_exc):
                raise
            # Graceful recovery: drop older history turns & compact tool outputs to 1200 chars, retry once
            retry_msgs = _compact_messages_for_context(messages, max_tail=3, older_tool_chars=1200)
            for idx, rm in enumerate(retry_msgs):
                if isinstance(rm, dict) and rm.get("role") == "tool":
                    rm_copy = dict(rm)
                    rm_copy["content"] = _truncate_tool_result(rm_copy.get("content", ""), max_chars=1200)
                    retry_msgs[idx] = rm_copy
            kwargs["messages"] = retry_msgs
            response = _invoke_chat(kwargs)

        msg = response.message
        messages.append(msg)
        last_reply = (getattr(msg, "content", None) or "").strip()
        tool_calls = getattr(msg, "tool_calls", None) or []

        if not tool_calls:
            return {"reply": last_reply, "tools_used": executed_tools}

        parsed_calls = []
        for call in tool_calls:
            fn_meta = getattr(call, "function", None)
            fname = getattr(fn_meta, "name", "") if fn_meta else ""
            raw_args = getattr(fn_meta, "arguments", None) if fn_meta else {}
            if isinstance(raw_args, str):
                try:
                    fargs = json.loads(raw_args)
                except Exception:
                    fargs = {}
            elif isinstance(raw_args, dict):
                fargs = dict(raw_args)
            else:
                fargs = {}
            parsed_calls.append((fname, fargs))

        from jarvis.security.permission_broker import get_permission_broker, make_denied_result

        broker = permission_broker if permission_broker is not None else get_permission_broker()
        if hasattr(broker, "request_batch_approval_sync"):
            batch_decisions = broker.request_batch_approval_sync(parsed_calls, task_id=task_id)
        else:
            batch_decisions = [broker.request_approval_sync(fn, fa) for fn, fa in parsed_calls]

        for (fname, fargs), decision in zip(parsed_calls, batch_decisions):
            target_fn = active_tools.get(fname)
            if on_tool_event is not None:
                try:
                    on_tool_event(fname, "running", 0)
                except Exception:
                    pass

            t0 = time.perf_counter()
            if not decision.approved:
                result = make_denied_result(fname, decision)
                status = "denied"
            elif target_fn is None:
                result = {"error": f"Unknown offline tool: {fname}"}
                status = "error"
            else:
                try:
                    result = _invoke_tool_callable(target_fn, fargs)
                    status = "error" if (isinstance(result, dict) and "error" in result) else "ok"
                except Exception as exc:
                    result = {"error": str(exc)}
                    status = "error"
            dt_ms = int((time.perf_counter() - t0) * 1000)

            executed_tools.append({"name": fname, "args": fargs, "status": status, "duration_ms": dt_ms, "output": result})
            if on_tool_event is not None:
                try:
                    on_tool_event(fname, status, dt_ms)
                except Exception:
                    pass

            if status == "ok" and fname in DIRECT_RETURN_TOOLS:
                try:
                    from jarvis.memory.procedures import format_tool_reply
                    direct_reply = format_tool_reply(fname, result)
                except Exception:
                    direct_reply = str(result)
                return {"reply": direct_reply, "tools_used": executed_tools}

            if isinstance(result, dict):
                payload_obj = dict(result)
                payload_obj.setdefault(
                    "execution_status",
                    "denied" if status == "denied" else ("failed" if status == "error" else "completed"),
                )
                tool_payload = json.dumps(payload_obj, ensure_ascii=False)
            else:
                tool_payload = result
            messages.append(
                {
                    "role": "tool",
                    "tool_name": fname,
                    "content": _truncate_tool_result(tool_payload, max_chars=MAX_TOOL_RESULT_CHARS),
                }
            )

    return {"reply": last_reply, "tools_used": executed_tools}


def register_tools(core: Any) -> List[Any]:
    """Register local Ollama tools on JarvisCore."""

    def ask_local_brain(prompt: str) -> Dict[str, Any]:
        """Offload private or offline text processing to the local Ollama model (0 cloud tokens)."""
        if not is_ollama_available(config=getattr(core, "config", None)):
            return {
                "ok": False,
                "error": "Local Ollama server is not reachable at 127.0.0.1:11434.",
            }
        try:
            reply = local_chat(
                prompt=prompt,
                system="You are Jarvis's local offline assistant. Be concise, direct, and practical.",
                config=getattr(core, "config", None),
            )
            if isinstance(reply, dict):
                return {"ok": True, **reply}
            return {"ok": True, "response": reply}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    return [ask_local_brain]
