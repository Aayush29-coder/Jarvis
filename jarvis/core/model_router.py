"""Centralized Gemini 4 smart model router, API guardrails, and Live config builder."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from google import genai
from google.genai import types

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Canonical Model IDs
# ---------------------------------------------------------------------------
FAST_MODEL = "gemini-3.5-flash-lite"
COMPLEX_MODEL = "gemini-4-hydrogen"
NEON_MODEL = "gemini-4-neon"
DEEP_MODEL = "gemini-4-carbon"
LIVE_MODEL = "gemini-4-live"

LIVE_API_VERSION = "v1beta"
DEFAULT_CLOUD_MODEL_MODE = "auto"
VALID_CLOUD_MODEL_MODES = ("auto", "fast", "balanced", "deep")

GEMINI_4_TEXT_MODELS = frozenset({COMPLEX_MODEL, NEON_MODEL, DEEP_MODEL})
EXPLICIT_CACHE_UNSUPPORTED_MODELS = frozenset({COMPLEX_MODEL})
DEFAULT_COMPLEX_MAX_OUTPUT_TOKENS = 32768

MODEL_DISPLAY_LABELS: Dict[str, str] = {
    FAST_MODEL: "3.5 Flash-Lite",
    COMPLEX_MODEL: "4 Hydrogen",
    NEON_MODEL: "4 Neon",
    DEEP_MODEL: "4 Carbon",
    LIVE_MODEL: "4 Live",
}

_LEGACY_LIVE_MODEL_RE = re.compile(
    r"^gemini-(?:3\.8|2\.[05])[-_].*(?:live|native-audio)",
    re.IGNORECASE,
)

# Deterministic routing patterns (zero LLM tokens)
_SIMPLE_OS_CMD_RE = re.compile(
    r"^(?:please\s+|hey\s+jarvis[,!\s]+|jarvis[,!\s]+)?"
    r"(?:open|launch|start|close|minimize|maximize|mute|unmute|"
    r"set\s+(?:system\s+)?volume|set\s+(?:screen\s+)?brightness|"
    r"take\s+(?:a\s+)?(?:screenshot|screen\s+snip)|"
    r"new\s+tab|close\s+tab|next\s+tab|prev(?:ious)?\s+tab|reopen\s+tab|refresh|"
    r"show\s+desktop|switch\s+window|scroll\s+(?:up|down)|"
    r"remind\s+me|what\s+time\s+is\s+it|what'?s\s+the\s+(?:time|date)|"
    r"list\s+open\s+(?:apps|windows)|what\s+apps\s+are\s+open|"
    r"read\s+(?:my\s+)?clipboard|go\s+to\s+sleep|sleep\s+now)\b",
    re.IGNORECASE,
)

_DEEP_REASONING_RE = re.compile(
    r"\b(?:"
    r"(?:system\s+)?architect(?:ure|ural)|"
    r"multi[\s\-]?file|"
    r"heavy\s+(?:debug|debugging|refactor|refactoring|reasoning)|"
    r"deep\s+(?:debug|debugging|analysis|reasoning|dive|review)|"
    r"root\s+cause|"
    r"race\s+condition|"
    r"deadlock|"
    r"memory\s+leak|"
    r"heisenbug|"
    r"security\s+audit|"
    r"threat\s+model|"
    r"distributed\s+system|"
    r"consensus\s+protocol|"
    r"design\s+doc|"
    r"refactor\s+(?:the\s+|entire\s+|whole\s+)?(?:repo|repository|codebase|architecture|project)|"
    r"cross[\s\-]?(?:module|file|service)\s+(?:bug|debug|refactor|analysis|reasoning)"
    r")\b",
    re.IGNORECASE,
)

_HEAVY_AGENT_HINT_RE = re.compile(
    r"\b(?:multi[\s\-]?file|architect(?:ure|ural)?|entire\s+(?:repo|repository|codebase)|"
    r"whole\s+(?:repo|repository|codebase)|cross[\s\-]?(?:module|file|service)|"
    r"migration|end[\s\-]?to[\s\-]?end|concurrency|race\s+condition|deadlock)\b",
    re.IGNORECASE,
)

_CODING_TASK_RE = re.compile(
    r"(?:```|Traceback\s+\(most\s+recent\s+call\s+last\)|"
    r"\b(?:"
    r"code|coding|python|javascript|typescript|powershell|bash|sql|regex|html|css|rust|java|c\+\+|"
    r"function|class|script|algorithm|endpoint|bug|debug|debugging|error|exception|traceback|stack\s*trace|"
    r"patch|refactor|unit\s*test|pytest|test\s+case|compile|syntax|docker|database|schema|query|"
    r"async|await|thread|implement|api\s+(?:route|client|integration)|"
    r"write\s+(?:a\s+)?(?:script|function|class|program|code|test|sql|regex|module)"
    r")\b)",
    re.IGNORECASE,
)

_COMPLEX_ANALYSIS_RE = re.compile(
    r"\b(?:"
    r"step[\s\-]+by[\s\-]+step|"
    r"multi[\s\-]?step|"
    r"roadmap|"
    r"analyze|analysis|"
    r"compare|comparison|contrast|"
    r"trade[\s\-]?offs?|"
    r"pros\s+and\s+cons|"
    r"explain\s+(?:in\s+detail|how|why)|"
    r"detailed\s+(?:guide|breakdown|explanation|plan)|"
    r"comprehensive|"
    r"walk\s+me\s+through|"
    r"design\s+a\b|"
    r"evaluate|"
    r"strategy|"
    r"plan\s+(?:out|how|a\b)"
    r")\b",
    re.IGNORECASE,
)

_CARBON_FALLBACK_KEYWORDS = (
    "403",
    "429",
    "402",
    "permission_denied",
    "permission denied",
    "billing",
    "quota",
    "resource_exhausted",
    "rate limit",
    "free tier",
    "free_tier",
    "payment required",
    "not enabled",
    "not authorized",
    "unauthorized for model",
    "insufficient",
)


def normalize_cloud_model_mode(mode: Optional[str]) -> str:
    """Normalize a user-configured cloud model mode, defaulting to 'auto'."""
    val = str(mode or DEFAULT_CLOUD_MODEL_MODE).strip().lower()
    return val if val in VALID_CLOUD_MODEL_MODES else DEFAULT_CLOUD_MODEL_MODE


def get_model_badge_label(model_id: Optional[str]) -> str:
    """Return a concise UI badge label for a Gemini model ID."""
    mid = str(model_id or "").strip()
    if mid in MODEL_DISPLAY_LABELS:
        return MODEL_DISPLAY_LABELS[mid]
    low = mid.lower()
    for known_id, label in MODEL_DISPLAY_LABELS.items():
        if low.startswith(known_id):
            return label
    return mid


def is_coding_prompt(prompt: str) -> bool:
    """Lightweight heuristic indicating whether a prompt involves coding or debugging."""
    return bool(_CODING_TASK_RE.search(str(prompt or "")))


def select_cloud_model(
    prompt: str,
    mode: Optional[str] = DEFAULT_CLOUD_MODEL_MODE,
    *,
    is_coding_task: bool = False,
    has_attachments: bool = False,
) -> str:
    """Deterministically select the appropriate Gemini Cloud model ID.

    Modes:
      - auto (default): Flash-Lite for short chat / routine OS commands,
        Hydrogen for coding/debugging/multi-step/long prompts,
        Carbon for explicitly deep/architectural/multi-file tasks.
      - fast: always gemini-3.5-flash-lite
      - balanced: always gemini-4-hydrogen
      - deep: always gemini-4-carbon
    """
    norm_mode = normalize_cloud_model_mode(mode)
    if norm_mode == "fast":
        return FAST_MODEL
    if norm_mode == "balanced":
        return COMPLEX_MODEL
    if norm_mode == "deep":
        return DEEP_MODEL

    text = str(prompt or "").strip()
    text_len = len(text)
    word_count = len(text.split()) if text else 0

    # Deep / architectural / multi-file reasoning or heavy coding-agent tasks -> Carbon
    if _DEEP_REASONING_RE.search(text):
        return DEEP_MODEL
    if is_coding_task and (text_len >= 400 or _HEAVY_AGENT_HINT_RE.search(text)):
        return DEEP_MODEL
    if (is_coding_task or has_attachments) and text_len >= 1200:
        return DEEP_MODEL

    # Fast path for short, straightforward OS commands without coding/deep markers
    if (
        not is_coding_task
        and not has_attachments
        and text_len < 72
        and _SIMPLE_OS_CMD_RE.search(text)
        and not _CODING_TASK_RE.search(text)
        and not _COMPLEX_ANALYSIS_RE.search(text)
    ):
        return FAST_MODEL

    # Coding, debugging, multi-step planning, attachments, or long prompts -> Hydrogen
    if (
        is_coding_task
        or has_attachments
        or _CODING_TASK_RE.search(text)
        or _COMPLEX_ANALYSIS_RE.search(text)
        or text_len >= 280
        or word_count >= 45
    ):
        return COMPLEX_MODEL

    return FAST_MODEL


def is_gemini_4_text_model(model_name: str) -> bool:
    """Return True if `model_name` is a Gemini 4 text model (Hydrogen, Neon, or Carbon)."""
    low = str(model_name or "").strip().lower()
    return any(low == m or low.startswith(f"{m}-") for m in GEMINI_4_TEXT_MODELS)


def supports_explicit_cache(model_name: str) -> bool:
    """Return False for models that do not support explicit caches.create / cachedContents."""
    low = str(model_name or "").strip().lower()
    return not any(low == m or low.startswith(f"{m}-") for m in EXPLICIT_CACHE_UNSUPPORTED_MODELS)


def sanitize_thinking_level(model_name: str, thinking_level: Optional[Any]) -> str:
    """Enforce model-specific thinking_level guardrails.

    - gemini-4-hydrogen / gemini-4-carbon: NEVER 'minimal'; coerce empty or 'minimal' to 'medium'.
    - gemini-3.5-flash-lite (and other fast models): default to 'minimal'.
    """
    raw = ""
    if thinking_level is not None:
        raw = str(getattr(thinking_level, "value", thinking_level)).strip().lower()

    if is_gemini_4_text_model(model_name):
        if not raw or raw == "minimal":
            return "medium"
        if raw in ("low", "medium", "high"):
            return raw
        return "medium"

    if raw in ("minimal", "low", "medium", "high"):
        return raw
    return "minimal"


def create_explicit_cache_if_supported(
    client: Any,
    model_name: str,
    **kwargs: Any,
) -> Optional[Any]:
    """Create an explicit Gemini cache ONLY on models that support cachedContents."""
    if not supports_explicit_cache(model_name):
        logger.info("Skipping explicit caches.create for %s (unsupported on this model).", model_name)
        return None
    return client.caches.create(model=model_name, **kwargs)


def build_gemini_client(api_key: str) -> genai.Client:
    """Initialize a google-genai Client configured for Live/Text v1beta APIs."""
    return genai.Client(
        api_key=api_key,
        http_options={"api_version": LIVE_API_VERSION},
    )


def resolve_live_model(configured: Optional[str]) -> str:
    """Return LIVE_MODEL, upgrading empty or legacy live model IDs to gemini-4-live."""
    raw = str(configured or "").strip()
    if not raw or raw.lower() == "gemini-3.8-live" or _LEGACY_LIVE_MODEL_RE.search(raw):
        return LIVE_MODEL
    return raw


def strip_code_execution_tools(tools: Optional[Sequence[Any]]) -> Optional[List[Any]]:
    """Strip unsupported code_execution tool entries from Live API tool lists."""
    if not tools:
        return None
    cleaned: List[Any] = []
    for tool in tools:
        if tool is None:
            continue
        if isinstance(tool, dict):
            if "code_execution" in tool:
                rest = {k: v for k, v in tool.items() if k != "code_execution"}
                if rest:
                    cleaned.append(rest)
                continue
            cleaned.append(tool)
            continue

        code_exec_val = getattr(tool, "code_execution", None)
        if code_exec_val is not None:
            if hasattr(tool, "model_copy"):
                rebuilt = tool.model_copy(update={"code_execution": None})
                dumped = rebuilt.model_dump(exclude_none=True) if hasattr(rebuilt, "model_dump") else {}
                if dumped:
                    cleaned.append(rebuilt)
            elif getattr(tool, "function_declarations", None):
                cleaned.append(types.Tool(function_declarations=list(tool.function_declarations)))
            continue
        cleaned.append(tool)
    return cleaned if cleaned else None


def _sanitize_live_proactivity(proactivity: Any) -> Optional[Any]:
    """Ensure proactive_audio=False is never sent in Live session config."""
    if proactivity is None:
        return None
    if isinstance(proactivity, dict):
        if proactivity.get("proactive_audio") is False:
            return None
        return proactivity
    if getattr(proactivity, "proactive_audio", None) is False:
        return None
    return proactivity


def build_live_connect_config(
    *,
    system_instruction: Optional[Any] = None,
    tools: Optional[Sequence[Any]] = None,
    speech_config: Optional[Any] = None,
    max_output_tokens: Optional[int] = None,
    include_input_transcription: bool = True,
    session_resumption: Optional[Any] = None,
    session_resumption_handle: Optional[str] = None,
    **extra_kwargs: Any,
) -> types.LiveConnectConfig:
    """Build a gemini-4-live compatible LiveConnectConfig.

    Guarantees:
      - response_modalities=["AUDIO"]
      - output_audio_transcription enabled for HUD chat history
      - session_resumption enabled (reusing handle when provided)
      - fast default mode (thinking_level / thinking_config omitted)
      - proactive_audio=False is NEVER sent
      - unsupported code_execution config/tools are stripped
    """
    cfg_kwargs: Dict[str, Any] = dict(extra_kwargs)

    # Strip unsupported or forbidden Live config keys
    cfg_kwargs.pop("code_execution", None)
    cfg_kwargs.pop("thinking_config", None)
    cfg_kwargs.pop("thinking_level", None)

    if cfg_kwargs.get("proactive_audio") is False:
        cfg_kwargs.pop("proactive_audio", None)
    elif "proactive_audio" in cfg_kwargs:
        # Handle top-level proactive_audio=True only if passed outside proactivity
        cfg_kwargs.pop("proactive_audio", None)

    if "proactivity" in cfg_kwargs:
        sanitized_pro = _sanitize_live_proactivity(cfg_kwargs.pop("proactivity"))
        if sanitized_pro is not None:
            cfg_kwargs["proactivity"] = sanitized_pro

    cfg_kwargs["response_modalities"] = ["AUDIO"]
    cfg_kwargs["output_audio_transcription"] = types.AudioTranscriptionConfig()
    if include_input_transcription:
        cfg_kwargs["input_audio_transcription"] = types.AudioTranscriptionConfig()

    if session_resumption is not None:
        cfg_kwargs["session_resumption"] = session_resumption
    elif "session_resumption" not in cfg_kwargs and hasattr(types, "SessionResumptionConfig"):
        try:
            cfg_kwargs["session_resumption"] = types.SessionResumptionConfig(
                handle=(session_resumption_handle or None)
            )
        except Exception:
            pass

    if speech_config is not None:
        cfg_kwargs["speech_config"] = speech_config
    if max_output_tokens is not None:
        cfg_kwargs["max_output_tokens"] = int(max_output_tokens)
    if system_instruction is not None:
        cfg_kwargs["system_instruction"] = system_instruction

    safe_tools = strip_code_execution_tools(tools)
    if safe_tools:
        cfg_kwargs["tools"] = safe_tools
    else:
        cfg_kwargs.pop("tools", None)

    try:
        return types.LiveConnectConfig(**cfg_kwargs)
    except TypeError:
        fallback = {
            k: v
            for k, v in cfg_kwargs.items()
            if k not in ("input_audio_transcription", "max_output_tokens", "session_resumption")
        }
        return types.LiveConnectConfig(**fallback)


def build_generate_config(
    model_name: str,
    *,
    max_output_tokens: Optional[int] = None,
    thinking_level: Optional[Any] = None,
    temperature: Optional[float] = None,
    response_mime_type: Optional[str] = None,
    system_instruction: Optional[Any] = None,
    tools: Optional[Sequence[Any]] = None,
    cached_content: Optional[str] = None,
    **extra_kwargs: Any,
) -> types.GenerateContentConfig:
    """Build GenerateContentConfig enforcing Gemini 4 text-model guardrails."""
    kwargs: Dict[str, Any] = dict(extra_kwargs)

    if is_gemini_4_text_model(model_name):
        eff_max_tokens = (
            max(DEFAULT_COMPLEX_MAX_OUTPUT_TOKENS, int(max_output_tokens))
            if max_output_tokens is not None
            else DEFAULT_COMPLEX_MAX_OUTPUT_TOKENS
        )
        kwargs["max_output_tokens"] = eff_max_tokens
    elif max_output_tokens is not None:
        kwargs["max_output_tokens"] = int(max_output_tokens)

    eff_thinking = sanitize_thinking_level(model_name, thinking_level)
    if hasattr(types, "ThinkingConfig"):
        try:
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=eff_thinking)
        except Exception:
            pass

    if temperature is not None:
        kwargs["temperature"] = temperature
    if response_mime_type is not None:
        kwargs["response_mime_type"] = response_mime_type
    if system_instruction is not None:
        kwargs["system_instruction"] = system_instruction
    if tools:
        kwargs["tools"] = list(tools)

    # Explicit caching guardrail: NEVER pass cached_content for gemini-4-hydrogen
    if cached_content and supports_explicit_cache(model_name):
        kwargs["cached_content"] = cached_content
    elif cached_content and not supports_explicit_cache(model_name):
        logger.info("Bypassing cached_content for %s (explicit caching unsupported).", model_name)
    elif not supports_explicit_cache(model_name):
        kwargs.pop("cached_content", None)

    try:
        return types.GenerateContentConfig(**kwargs)
    except Exception:
        kwargs.pop("thinking_config", None)
        return types.GenerateContentConfig(**kwargs)


def is_carbon_fallback_error(exc: Exception) -> bool:
    """Return True for billing/quota/permission errors where Carbon should fall back to Hydrogen."""
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (402, 403, 429):
        return True
    msg = str(exc or "").lower()
    return any(k in msg for k in _CARBON_FALLBACK_KEYWORDS)


def generate_content_with_routing(
    client: Any,
    contents: Any,
    *,
    prompt: str = "",
    mode: Optional[str] = DEFAULT_CLOUD_MODEL_MODE,
    is_coding_task: bool = False,
    has_attachments: bool = False,
    model: Optional[str] = None,
    config_kwargs: Optional[Dict[str, Any]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Tuple[Any, str]:
    """Call client.models.generate_content with model routing, guardrails, and Carbon fallback.

    Returns (response, actual_model_used).
    """
    target_model = model or select_cloud_model(
        prompt,
        mode,
        is_coding_task=is_coding_task,
        has_attachments=has_attachments,
    )
    raw_cfg = dict(config_kwargs or {})
    cfg = build_generate_config(target_model, **raw_cfg)

    try:
        resp = client.models.generate_content(
            model=target_model,
            contents=contents,
            config=cfg,
        )
        return resp, target_model
    except Exception as exc:
        if target_model == DEEP_MODEL and is_carbon_fallback_error(exc):
            notice = (
                f"{DEEP_MODEL} unavailable ({exc}); falling back automatically to {COMPLEX_MODEL}."
            )
            logger.warning(notice)
            if callable(log_fn):
                try:
                    log_fn(notice)
                except Exception:
                    pass
            fb_cfg = build_generate_config(COMPLEX_MODEL, **raw_cfg)
            resp = client.models.generate_content(
                model=COMPLEX_MODEL,
                contents=contents,
                config=fb_cfg,
            )
            return resp, COMPLEX_MODEL
        raise


__all__ = [
    "FAST_MODEL",
    "COMPLEX_MODEL",
    "DEEP_MODEL",
    "LIVE_MODEL",
    "LIVE_API_VERSION",
    "DEFAULT_CLOUD_MODEL_MODE",
    "VALID_CLOUD_MODEL_MODES",
    "GEMINI_4_TEXT_MODELS",
    "EXPLICIT_CACHE_UNSUPPORTED_MODELS",
    "DEFAULT_COMPLEX_MAX_OUTPUT_TOKENS",
    "MODEL_DISPLAY_LABELS",
    "normalize_cloud_model_mode",
    "get_model_badge_label",
    "is_coding_prompt",
    "select_cloud_model",
    "is_gemini_4_text_model",
    "supports_explicit_cache",
    "sanitize_thinking_level",
    "create_explicit_cache_if_supported",
    "build_gemini_client",
    "resolve_live_model",
    "strip_code_execution_tools",
    "build_live_connect_config",
    "build_generate_config",
    "is_carbon_fallback_error",
    "generate_content_with_routing",
]
