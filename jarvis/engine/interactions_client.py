"""Interactions API wrapper for Jarvis's General Autonomous Task Engine.

Key guarantees:
  - Uses google-genai >= 2.3.0 ``client.interactions.create(...)``.
  - Loads Gemini API key from Jarvis's DPAPI vault (``secrets_manager``) or
    ``GEMINI_API_KEY`` env var (never hardcoded).
  - Re-sends turn-scoped parameters (``model``, ``system_instruction``, ``tools``,
    ``generation_config``, and ``response_format`` when requested) on EVERY turn,
    even when chaining via ``previous_interaction_id``.
  - Uses Interactions API structured output format:
    ``{"type": "text", "mime_type": "application/json", "schema": Model.model_json_schema()}``.
  - Orchestrates manual function calling (``function_call`` -> PermissionBroker
    gating -> ``function_result`` with matching ``call_id``).
  - Two-speed reasoning router (``select_thinking_level``) that NEVER sends
    ``"minimal"`` to ``gemini-4-hydrogen`` (or ``gemini-4-carbon``).
  - Leaves ``max_output_tokens`` unset by default (and enforces >= 16384 if
    explicitly supplied on planning/recovery turns) to avoid truncated plans.

SDK Retry Notes (google-genai 2.34.0):
  - ``google.genai._gaos.google_genai._DEFAULT_MAX_RETRIES`` is ``2``, which
    ``_translate_retry_config`` turns into ``max_retries = 3`` whenever
    ``http_options.retry_options`` is omitted. Worse, ``attempts=1`` maps to
    ``max_retries=1`` (2 HTTP calls) AND ``if options.http_status_codes:`` treats
    ``[]`` as falsy, falling back to ``['408', '409', '429', '5XX']`` — so a
    ``429`` with ``Retry-After: 3600`` triggers ``time.sleep(3600)``. Note also
    that ``BaseApiClient``'s ``retry_args`` mutates ``attempts=0`` to ``1`` in
    place.
  - To guarantee immediate ``429``/``503``/``504`` failover to ``TaskRunner``,
    ``build_interactions_client`` defaults to
    ``HttpRetryOptions(attempts=1, http_status_codes=[408])`` (``[408]`` is a
    non-empty override so ``429``/``503``/``504`` never match ``_gaos`` retry
    codes and never sleep) plus a finite ``timeout=90_000`` ms (and per-call
    ``timeout=90`` on ``create()``).
"""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import inspect
import json
import logging
import os
import re
import time
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Type,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

import httpx
from google import genai
from google.genai import types
from pydantic import BaseModel

from jarvis.core.model_router import (
    COMPLEX_MODEL,
    DEEP_MODEL,
    FAST_MODEL,
    LIVE_API_VERSION,
    NEON_MODEL,
    is_gemini_4_text_model,
    sanitize_thinking_level,
)
from jarvis.security.permission_broker import (
    AUTO_ALLOW,
    PermissionBroker,
    classify_tool,
    get_permission_broker,
    make_denied_result,
)
from jarvis.security.secrets_manager import get_secret, redact_secrets

logger = logging.getLogger(__name__)

TModel = TypeVar("TModel", bound=BaseModel)

# Tier-aware API routing constants (Free vs Paid vs Paid-Priority)
API_TIERS: Tuple[str, ...] = ("free", "paid", "paid_priority")
DEFAULT_API_TIER = "free"
SERVICE_TIERS: Tuple[str, ...] = ("standard", "priority", "flex")
DEFAULT_MAX_CHAIN_CHARS = 80_000

# Free-tier chains (keep gemini-3.1-flash-lite at tail before local Ollama fallback)
FREE_PLANNER_CHAIN: Tuple[str, ...] = (
    COMPLEX_MODEL,
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    FAST_MODEL,
    "gemini-3.1-flash-lite",
)
FREE_EXECUTOR_CHAIN: Tuple[str, ...] = (
    "gemini-3.6-flash",
    "gemini-3.8-flash",
    FAST_MODEL,
    COMPLEX_MODEL,
    "gemini-3.1-flash-lite",
)

# Paid / Paid-Priority chains
PAID_PLANNER_CHAIN: Tuple[str, ...] = (
    NEON_MODEL,
    COMPLEX_MODEL,
    "gemini-3.8-flash",
)
PAID_PLANNER_DEEP_CHAIN: Tuple[str, ...] = (
    DEEP_MODEL,
    NEON_MODEL,
    COMPLEX_MODEL,
    "gemini-3.8-flash",
)
PAID_EXECUTOR_CHAIN: Tuple[str, ...] = (
    COMPLEX_MODEL,
    "gemini-3.8-flash",
    FAST_MODEL,
)

# Role-based default aliases (Free-Tier safe defaults)
PLANNER_CHAIN: Tuple[str, ...] = FREE_PLANNER_CHAIN
EXECUTOR_CHAIN: Tuple[str, ...] = FREE_EXECUTOR_CHAIN

# Backwards-compatible default alias (planner-first order)
DEFAULT_FAILOVER_CHAIN: Tuple[str, ...] = PLANNER_CHAIN

# Approximate published API pricing per 1M tokens: (input_usd, cached_input_usd, output_usd).
# Used strictly for local observability estimates inside SQLite/HUD.
MODEL_PRICING_PER_1M_USD: Dict[str, Tuple[float, float, float]] = {
    DEEP_MODEL: (2.50, 0.25, 15.00),
    NEON_MODEL: (1.25, 0.125, 7.50),
    COMPLEX_MODEL: (0.75, 0.075, 4.50),
    "gemini-3.8-flash": (0.30, 0.03, 1.80),
    "gemini-3.6-flash": (0.25, 0.025, 1.50),
    FAST_MODEL: (0.10, 0.01, 0.40),
    "gemini-3.1-flash-lite": (0.075, 0.0075, 0.30),
}
_DEFAULT_PRICING_PER_1M_USD: Tuple[float, float, float] = (0.30, 0.03, 1.50)
_SERVICE_TIER_PRICE_MULTIPLIER: Dict[str, float] = {
    "flex": 0.5,
    "standard": 1.0,
    "priority": 1.5,
}
_FREE_RPM_FLASH_PREFIXES: Tuple[str, ...] = (
    "gemini-3.6-flash",
    "gemini-3.8-flash",
    FAST_MODEL,
    "gemini-3.1-flash-lite",
)

# SDK retry cap for google-genai==2.34.0 (prevents Issue #3260 / Retry-After sleeps).
# _gaos._translate_retry_config treats `http_status_codes=[]` as falsy (falling back
# to ['408', '409', '429', '5XX']), and BaseApiClient.retry_args mutates attempts=0
# to 1 in place. Passing attempts=1 with non-empty http_status_codes=[408] keeps
# BaseApiClient at stop_after_attempt(1) and guarantees 429/503/504 surface
# immediately from client.interactions.create() with zero sleep.
DEFAULT_SDK_RETRY_ATTEMPTS = 1
DEFAULT_SDK_RETRY_STATUS_CODES: Tuple[int, ...] = (408,)
DEFAULT_SDK_INITIAL_DELAY_S = 0.5
DEFAULT_SDK_MAX_DELAY_S = 2.0
DEFAULT_PLAN_TIMEOUT_S = 120.0
DEFAULT_STEP_TIMEOUT_S = 45.0
DEFAULT_INTERACTION_TIMEOUT_S = DEFAULT_PLAN_TIMEOUT_S
DEFAULT_INTERACTION_TIMEOUT_MS = int(DEFAULT_PLAN_TIMEOUT_S * 1000)

# Planning / recovery turns should never use low caps like 8192.
DEFAULT_PLANNING_MIN_OUTPUT_TOKENS = 16384
DEFAULT_MAX_TOOL_ROUNDS = 12
MIN_REQUIRED_GENAI_VERSION = (2, 3, 0)

_HIGH_ONLY_PLAN_MODELS = frozenset({COMPLEX_MODEL, NEON_MODEL, DEEP_MODEL})
_NO_MINIMAL_PREFIXES = (
    COMPLEX_MODEL,
    NEON_MODEL,
    DEEP_MODEL,
    "gemini-3.8-flash",
    "gemini-3.6-flash",
)

_INITIAL_PLAN_PHASES = frozenset({
    "plan",
    "planning",
    "initial_plan",
})

_REPLAN_PHASES = frozenset({
    "replan",
    "re_plan",
    "re-plan",
    "recovery",
    "recover",
    "tough_reasoning",
    "deep_reasoning",
    "debug",
    "architecture",
})

_PLANNING_PHASES = _INITIAL_PLAN_PHASES | _REPLAN_PHASES

_ROUTINE_PHASES = frozenset({
    "act",
    "action",
    "execute",
    "execution",
    "tool",
    "tool_call",
    "tool_exec",
    "tool_execution",
    "routine",
})

_VERIFY_PHASES = frozenset({
    "verify",
    "verification",
})

_SYNTHESIS_PHASES = frozenset({
    "synthesize",
    "synthesis",
    "summarize",
    "summary",
    "review",
    "evaluate",
    "default",
})

_DAILY_QUOTA_KEYWORDS = (
    "requests per day",
    "requests_per_day",
    "generaterequestsperday",
    "per day",
    "perday",
    "daily quota",
    "daily limit",
)

_AUTH_ERROR_KEYWORDS = (
    "api key not valid",
    "api_key_invalid",
    "invalid api key",
    "invalid_api_key",
    "unauthenticated",
    "invalid credentials",
    "authentication failed",
    "api key expired",
)

_EXPIRED_INTERACTION_KEYWORDS = (
    "previous interaction id not found",
    "previous_interaction_id",
    "previous interaction not found",
    "interaction not found",
    "interaction id not found",
    "interaction expired",
    "expired interaction",
    "retention",
)

_FAILOVER_STATUS_CODES = frozenset({429, 503, 504})
_FAILOVER_KEYWORDS = (
    "unavailable",
    "resource_exhausted",
    "resource exhausted",
    "rate limit",
    "quota",
    "overloaded",
    "deadline_exceeded",
    "deadline exceeded",
    "timed out",
    "timeout",
    "service unavailable",
    "temporarily unavailable",
)


class ExpiredInteractionError(RuntimeError):
    """Raised when ``previous_interaction_id`` is rejected (400 / not found / expired)."""

    def __init__(self, message: str, interaction_id: Optional[str] = None, cause: Optional[Exception] = None):
        super().__init__(message)
        self.interaction_id = interaction_id
        self.__cause__ = cause


@dataclass
class ToolCallEvent:
    """Record of a single manually executed tool call within an interaction turn."""

    call_id: str
    name: str
    arguments: Dict[str, Any]
    result: Any
    is_error: bool = False
    denied: bool = False
    tier: str = AUTO_ALLOW
    latency_ms: int = 0


@dataclass
class InteractionResult:
    """Aggregated outcome of one logical turn (possibly spanning tool-call rounds)."""

    interaction: Any
    interaction_id: Optional[str]
    model: str
    thinking_level: str
    text: str
    parsed: Any = None
    tool_events: List[ToolCallEvent] = field(default_factory=list)
    latency_ms: int = 0
    rounds: int = 1
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    estimated_cost_usd: float = 0.0
    service_tier: Optional[str] = None


def _parse_version_tuple(version_str: str) -> Tuple[int, ...]:
    parts: List[int] = []
    for chunk in str(version_str or "").strip().split("."):
        m = re.match(r"(\d+)", chunk)
        if not m:
            break
        parts.append(int(m.group(1)))
    return tuple(parts)


def get_sdk_version() -> str:
    """Return installed google-genai version string."""
    return str(getattr(genai, "__version__", "0.0.0") or "0.0.0")


def is_interactions_available() -> bool:
    """Return True when google-genai >= 2.3.0 and ``Client.interactions`` exists."""
    ver = _parse_version_tuple(get_sdk_version())
    return ver >= MIN_REQUIRED_GENAI_VERSION and hasattr(genai.Client, "interactions")


def load_gemini_api_key(*, setup_required: bool = False) -> str:
    """Load Gemini API key from DPAPI vault first, then GEMINI_API_KEY env var."""
    vault_key = str(get_secret("gemini_api_key") or "").strip()
    if vault_key:
        return vault_key
    if setup_required:
        return ""
    return str(os.environ.get("GEMINI_API_KEY", "") or "").strip()


def build_interactions_client(
    api_key: Optional[str] = None,
    *,
    api_version: str = LIVE_API_VERSION,
    retry_attempts: int = DEFAULT_SDK_RETRY_ATTEMPTS,
    retry_status_codes: Optional[Sequence[int]] = None,
    initial_delay_s: float = DEFAULT_SDK_INITIAL_DELAY_S,
    max_delay_s: float = DEFAULT_SDK_MAX_DELAY_S,
    timeout_ms: int = DEFAULT_INTERACTION_TIMEOUT_MS,
    httpx_client: Optional[httpx.Client] = None,
) -> genai.Client:
    """Build a ``google-genai`` client tuned for Interactions API + fast failover.

    On ``google-genai==2.34.0``, passing ``http_status_codes=[]`` is ignored as
    falsy by ``_gaos._translate_retry_config``, causing ``429`` + ``Retry-After``
    sleeps. Passing ``attempts=1`` and a non-empty override (default ``[408]``)
    ensures ``429``/``503``/``504`` raise immediately with zero sleep.
    """
    if not is_interactions_available():
        raise RuntimeError(
            f"google-genai >= 2.3.0 with Client.interactions is required (found {get_sdk_version()})."
        )
    key = str(api_key or load_gemini_api_key() or "").strip()
    if not key:
        raise RuntimeError(
            "Gemini API key not configured. Add it in Jarvis Settings (DPAPI vault) or GEMINI_API_KEY."
        )

    eff_attempts = max(0, int(retry_attempts))
    raw_codes = list(retry_status_codes) if retry_status_codes else list(DEFAULT_SDK_RETRY_STATUS_CODES)
    # Keep a non-empty override (default [408]) so _gaos never falls back to retrying 429/5XX.
    eff_codes = [int(c) for c in raw_codes] or list(DEFAULT_SDK_RETRY_STATUS_CODES)
    eff_timeout_ms = max(1000, int(timeout_ms)) if timeout_ms is not None else DEFAULT_INTERACTION_TIMEOUT_MS

    retry_opts = types.HttpRetryOptions(
        attempts=eff_attempts,
        initial_delay=float(initial_delay_s),
        max_delay=float(max_delay_s),
        exp_base=2.0,
        http_status_codes=eff_codes,
    )
    http_opts = types.HttpOptions(
        api_version=api_version,
        timeout=eff_timeout_ms,
        retry_options=retry_opts,
        httpx_client=httpx_client,
    )
    return genai.Client(api_key=key, http_options=http_opts)


def normalize_api_tier(
    value: Optional[str],
    *,
    default: str = DEFAULT_API_TIER,
    strict_validation: bool = False,
) -> str:
    """Normalize ``api_tier`` to one of ``('free', 'paid', 'paid_priority')``."""
    raw = str(value if value is not None else "").strip().lower().replace("-", "_")
    if not raw:
        return default
    if raw in API_TIERS:
        return raw
    if strict_validation:
        raise ValueError(f"Invalid api_tier '{value}'. Expected one of: {', '.join(API_TIERS)}.")
    return default


def resolve_api_tier(explicit: Optional[str] = None) -> str:
    """Resolve effective ``api_tier``: explicit arg -> ``JARVIS_API_TIER`` env -> settings.json -> ``'free'``."""
    if explicit is not None and str(explicit).strip():
        return normalize_api_tier(explicit, strict_validation=True)
    env_tier = os.environ.get("JARVIS_API_TIER", "").strip()
    if env_tier:
        norm_env = normalize_api_tier(env_tier, default="")
        if norm_env in API_TIERS:
            return norm_env
    try:
        from jarvis.core.settings_store import load_settings

        settings = load_settings()
        return normalize_api_tier(settings.get("api_tier"), default=DEFAULT_API_TIER)
    except Exception:
        return DEFAULT_API_TIER


def normalize_service_tier(
    value: Optional[str],
    *,
    strict_validation: bool = False,
) -> Optional[str]:
    """Normalize optional Interactions API ``service_tier`` (``standard``/``priority``/``flex``)."""
    raw = str(value if value is not None else "").strip().lower()
    if not raw:
        return None
    if raw in SERVICE_TIERS:
        return raw
    if strict_validation:
        raise ValueError(f"Invalid service_tier '{value}'. Expected one of: {', '.join(SERVICE_TIERS)}.")
    return None


def resolve_max_chain_chars(explicit: Optional[int] = None) -> int:
    """Resolve paid-tier ``previous_interaction_id`` compaction char budget (default 80,000)."""
    if explicit is not None and int(explicit) > 0:
        return int(explicit)
    raw = os.environ.get("JARVIS_MAX_CHAIN_CHARS", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return DEFAULT_MAX_CHAIN_CHARS


def get_chains_for_tier(
    api_tier: Optional[str] = None,
    *,
    deep: bool = False,
    is_coding: bool = False,
) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """Return ``(planner_chain, executor_chain)`` for the given ``api_tier`` and task complexity."""
    tier = normalize_api_tier(api_tier, default=DEFAULT_API_TIER)
    if tier in ("paid", "paid_priority"):
        p_chain = PAID_PLANNER_DEEP_CHAIN if (deep or is_coding) else PAID_PLANNER_CHAIN
        return p_chain, PAID_EXECUTOR_CHAIN
    return FREE_PLANNER_CHAIN, FREE_EXECUTOR_CHAIN


def _is_flash_rpm_limited_model(model: Optional[str]) -> bool:
    low = str(model or "").strip().lower()
    return any(low == p or low.startswith(f"{p}-") for p in _FREE_RPM_FLASH_PREFIXES)


def _forbids_minimal_thinking(model: str) -> bool:
    low = str(model or "").strip().lower()
    return is_gemini_4_text_model(low) or any(
        low == p or low.startswith(f"{p}-") for p in _NO_MINIMAL_PREFIXES
    )


def timeout_for_phase(phase: str) -> float:
    """Return per-call timeout: 120s for planning/re-planning, 45s for ACT/VERIFY."""
    norm = re.sub(r"\s+", "_", str(phase or "default").strip().lower())
    if norm in _PLANNING_PHASES or any(tok in norm for tok in ("plan", "replan", "recover")):
        return DEFAULT_PLAN_TIMEOUT_S
    return DEFAULT_STEP_TIMEOUT_S


def timeout_for_phase_and_model(
    phase: str,
    model: Optional[str] = None,
    *,
    api_tier: Optional[str] = DEFAULT_API_TIER,
    deep: bool = False,
    is_coding: bool = False,
) -> float:
    """Tier-aware per-call timeout tuned for Free RPM fail-fast vs Paid quality retention."""
    tier = normalize_api_tier(api_tier, default=DEFAULT_API_TIER)
    norm = re.sub(r"\s+", "_", str(phase or "default").strip().lower())
    is_replan = norm in _REPLAN_PHASES or any(tok in norm for tok in ("replan", "recover"))
    is_plan = is_replan or norm in _INITIAL_PLAN_PHASES or "plan" in norm

    if tier == "free":
        if is_plan:
            return 90.0 if (is_replan or deep or is_coding) else 45.0
        if _is_flash_rpm_limited_model(model):
            return 20.0
        return 45.0

    # Paid / Paid-Priority: generous timeouts so users are never prematurely downgraded
    if is_plan:
        return 90.0 if (is_replan or deep or is_coding) else 60.0
    if is_gemini_4_text_model(str(model or "")):
        return 60.0
    return 45.0


def select_thinking_level(
    phase: str,
    model: str,
    *,
    api_tier: Optional[str] = None,
    deep: bool = False,
    is_coding: bool = False,
) -> str:
    """Role- and tier-based reasoning router enforcing model-specific guardrails.

    When ``api_tier`` is provided:
      - ``free`` / ``paid`` / ``paid_priority`` initial standard plan -> ``"medium"``;
        coding, ``deep=True``, or ``replan``/recovery -> ``"high"``.
    When ``api_tier`` is ``None`` (legacy direct helper calls):
      - Initial ``plan`` and ``replan`` / recovery / tough reasoning -> ``"high"``.
    In all cases:
      - Routine ACT / tool execution -> ``"low"``.
      - Verification / synthesis / review -> ``"medium"``.
      - NEVER returns ``"minimal"`` for Gemini 4 models (``hydrogen``, ``neon``,
        ``carbon``) or ``gemini-3.8-flash`` / ``gemini-3.6-flash``.
    """
    norm_phase = re.sub(r"\s+", "_", str(phase or "default").strip().lower())

    if norm_phase in _REPLAN_PHASES:
        desired = "high"
    elif norm_phase in _INITIAL_PLAN_PHASES:
        if api_tier is None:
            desired = "high"
        else:
            desired = "high" if (deep or is_coding) else "medium"
    elif norm_phase in _ROUTINE_PHASES:
        desired = "low"
    elif norm_phase in _VERIFY_PHASES or norm_phase in _SYNTHESIS_PHASES:
        desired = "medium"
    elif any(tok in norm_phase for tok in ("replan", "recover", "debug", "reason")):
        desired = "high"
    elif "plan" in norm_phase:
        if api_tier is None:
            desired = "high"
        else:
            desired = "high" if (deep or is_coding) else "medium"
    elif any(tok in norm_phase for tok in ("act", "exec", "tool", "routine")):
        desired = "low"
    else:
        desired = "medium"

    if is_gemini_4_text_model(model):
        return sanitize_thinking_level(model, desired)
    if _forbids_minimal_thinking(model) and desired == "minimal":
        return "low"
    return desired


def build_response_format(
    response_schema: Optional[Union[Type[BaseModel], Mapping[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Build Interactions API structured output ``response_format`` dict.

    When a Pydantic model class is passed, produces:
    ``{"type": "text", "mime_type": "application/json", "schema": Model.model_json_schema()}``.
    """
    if response_schema is None:
        return None
    if isinstance(response_schema, type) and issubclass(response_schema, BaseModel):
        return {
            "type": "text",
            "mime_type": "application/json",
            "schema": response_schema.model_json_schema(),
        }
    if isinstance(response_schema, Mapping):
        if "type" in response_schema:
            return dict(response_schema)
        return {
            "type": "text",
            "mime_type": "application/json",
            "schema": dict(response_schema),
        }
    raise TypeError(f"Unsupported response_schema type: {type(response_schema)!r}")


def _py_type_to_json_schema(annotation: Any) -> Dict[str, Any]:
    """Best-effort JSON Schema mapping for Python tool function annotations."""
    if annotation is inspect.Parameter.empty or annotation is Any:
        return {"type": "string"}
    origin = get_origin(annotation)
    args = get_args(annotation)

    if origin is Union:
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _py_type_to_json_schema(non_none[0])
        return {"type": "string"}
    if origin in (list, List, Sequence, tuple, Tuple, set, frozenset):
        item_schema = _py_type_to_json_schema(args[0]) if args else {"type": "string"}
        return {"type": "array", "items": item_schema}
    if origin in (dict, Dict, Mapping):
        return {"type": "object"}
    if annotation is bool:
        return {"type": "boolean"}
    if annotation is int:
        return {"type": "integer"}
    if annotation is float:
        return {"type": "number"}
    if annotation is str:
        return {"type": "string"}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation.model_json_schema()
    return {"type": "string"}


def _callable_to_tool_param(name: str, fn: Callable[..., Any]) -> Dict[str, Any]:
    """Convert a Python callable into an Interactions API Function tool dict."""
    doc = inspect.getdoc(fn) or f"Execute tool '{name}'."
    sig = inspect.signature(fn)
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = {}

    properties: Dict[str, Any] = {}
    required: List[str] = []
    for pname, param in sig.parameters.items():
        if pname in ("self", "cls"):
            continue
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        ann = hints.get(pname, param.annotation)
        properties[pname] = _py_type_to_json_schema(ann)
        if param.default is inspect.Parameter.empty:
            required.append(pname)

    schema: Dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return {
        "type": "function",
        "name": name,
        "description": doc.splitlines()[0].strip() if doc else name,
        "parameters": schema,
    }


def build_tool_declarations(
    tools: Optional[Union[Mapping[str, Callable[..., Any]], Sequence[Any]]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Normalize a tool map or tool declaration list for Interactions API."""
    if not tools:
        return None
    if isinstance(tools, Mapping):
        decls = [
            _callable_to_tool_param(name, fn)
            for name, fn in tools.items()
            if callable(fn)
        ]
        return decls or None

    decls = []
    for item in tools:
        if isinstance(item, Mapping):
            decls.append(dict(item))
        elif callable(item):
            tname = str(getattr(item, "__name__", "") or "").strip()
            if tname:
                decls.append(_callable_to_tool_param(tname, item))
        elif hasattr(item, "model_dump"):
            decls.append(item.model_dump(by_alias=True, exclude_none=True))
    return decls or None


_DATA_URI_RE = re.compile(r"^data:([^;,]+);base64,(.+)$", re.IGNORECASE | re.DOTALL)


def _coerce_image_block(
    image: Any,
    *,
    default_mime_type: str = "image/jpeg",
) -> Dict[str, str]:
    """Convert raw bytes, base64 str, data URI, tuple(data, mime), or dict into an ImageContentParam block."""
    mime_type = str(default_mime_type or "image/jpeg").strip() or "image/jpeg"
    raw_data: Any = image

    if isinstance(image, Mapping):
        raw_data = image.get("data")
        if image.get("mime_type"):
            mime_type = str(image["mime_type"]).strip() or mime_type
    elif isinstance(image, tuple) and len(image) == 2:
        raw_data, maybe_mime = image
        if maybe_mime:
            mime_type = str(maybe_mime).strip() or mime_type

    if isinstance(raw_data, (bytes, bytearray, memoryview)):
        payload_bytes = bytes(raw_data)
        if not payload_bytes:
            raise ValueError("Image payload bytes must not be empty.")
        b64_str = base64.b64encode(payload_bytes).decode("ascii")
    elif isinstance(raw_data, str):
        stripped = raw_data.strip()
        m_uri = _DATA_URI_RE.match(stripped)
        if m_uri:
            mime_type = m_uri.group(1).strip() or mime_type
            b64_str = re.sub(r"\s+", "", m_uri.group(2))
        else:
            b64_str = re.sub(r"\s+", "", stripped)
        if not b64_str:
            raise ValueError("Image base64 payload must not be empty.")
    else:
        raise TypeError(f"Unsupported image input type: {type(raw_data)!r}")

    return {
        "type": "image",
        "data": b64_str,
        "mime_type": mime_type,
    }


def build_multimodal_input(
    text: str,
    images: Sequence[Any],
    *,
    default_mime_type: str = "image/jpeg",
) -> List[Dict[str, str]]:
    """Build an Interactions API multimodal ``input`` list with text ALWAYS before images.

    Output shape:
      ``[{"type": "text", "text": "..."}, {"type": "image", "data": "<b64>", "mime_type": "image/jpeg"}, ...]``
    """
    blocks: List[Dict[str, str]] = [{"type": "text", "text": str(text or "")}]
    for img in images or ():
        blocks.append(_coerce_image_block(img, default_mime_type=default_mime_type))
    return blocks


def normalize_input_payload(
    input_payload: Any,
    *,
    images: Optional[Sequence[Any]] = None,
    default_mime_type: str = "image/jpeg",
) -> Any:
    """Normalize ``input`` ensuring text blocks always precede image blocks.

    - Leaves plain strings and non-multimodal lists (e.g. ``function_result`` items) untouched.
    - When ``images`` is provided, builds ``[{"type": "text", ...}, {"type": "image", ...}]``
      with all text blocks strictly before image blocks.
    - When a list/tuple already contains ``{"type": "image", ...}`` blocks, reorders so
      every ``text`` block precedes every ``image`` block while preserving relative order.
    """
    extra_images = [
        _coerce_image_block(img, default_mime_type=default_mime_type)
        for img in (images or ())
    ]
    if extra_images:
        if isinstance(input_payload, str):
            return [{"type": "text", "text": input_payload}, *extra_images]
        if isinstance(input_payload, (list, tuple)):
            text_blocks: List[Any] = []
            image_blocks: List[Any] = []
            other_blocks: List[Any] = []
            for item in input_payload:
                if isinstance(item, Mapping):
                    itype = str(item.get("type") or "").strip().lower()
                    if itype == "text":
                        text_blocks.append(dict(item))
                    elif itype == "image":
                        image_blocks.append(_coerce_image_block(item, default_mime_type=default_mime_type))
                    else:
                        other_blocks.append(dict(item))
                elif isinstance(item, str):
                    text_blocks.append({"type": "text", "text": item})
                else:
                    other_blocks.append(item)
            return [*text_blocks, *image_blocks, *extra_images, *other_blocks]
        return [{"type": "text", "text": str(input_payload or "")}, *extra_images]

    if isinstance(input_payload, (list, tuple)) and input_payload:
        has_image = any(
            isinstance(item, Mapping) and str(item.get("type") or "").strip().lower() == "image"
            for item in input_payload
        )
        if has_image:
            text_blocks = []
            image_blocks = []
            other_blocks = []
            for item in input_payload:
                if isinstance(item, Mapping):
                    itype = str(item.get("type") or "").strip().lower()
                    if itype == "text":
                        text_blocks.append(dict(item))
                    elif itype == "image":
                        image_blocks.append(_coerce_image_block(item, default_mime_type=default_mime_type))
                    else:
                        other_blocks.append(dict(item))
                elif isinstance(item, str):
                    text_blocks.append({"type": "text", "text": item})
                else:
                    other_blocks.append(item)
            return [*text_blocks, *image_blocks, *other_blocks]
    return input_payload


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def extract_http_status(exc: BaseException) -> Optional[int]:
    """Extract an HTTP status code from structured SDK/httpx exception attributes only."""
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and not isinstance(val, bool) and 100 <= val <= 599:
            return val
    for resp_attr in ("raw_response", "response"):
        resp = getattr(exc, resp_attr, None)
        if resp is not None:
            sc = getattr(resp, "status_code", None)
            if isinstance(sc, int) and not isinstance(sc, bool) and 100 <= sc <= 599:
                return sc
    return None


def is_auth_error(exc: BaseException) -> bool:
    """Return True for invalid API key / authentication failures (401 or auth-specific 403)."""
    if is_expired_interaction_error(exc):
        return False
    status = extract_http_status(exc)
    if status == 401:
        return True
    msg = str(exc or "").lower()
    if any(k in msg for k in _AUTH_ERROR_KEYWORDS):
        return True
    if status == 403 and ("api key" in msg or "api_key" in msg or "unauthenticated" in msg) and "model" not in msg:
        return True
    return False


def is_expired_interaction_error(exc: BaseException) -> bool:
    """Return True for HTTP 400 errors indicating an expired/missing previous interaction ID."""
    if isinstance(exc, ExpiredInteractionError):
        return True
    status = extract_http_status(exc)
    msg = str(exc or "").lower()
    if status == 400 and any(k in msg for k in _EXPIRED_INTERACTION_KEYWORDS):
        return True
    return "previous interaction id not found" in msg or "previous interaction not found" in msg


def is_daily_quota_error(exc: BaseException) -> bool:
    """Return True when a 429/RESOURCE_EXHAUSTED error indicates daily quota exhaustion."""
    if is_expired_interaction_error(exc):
        return False
    status = extract_http_status(exc)
    msg = str(exc or "").lower()
    if status == 429 or "resource_exhausted" in msg or "quota" in msg:
        return any(k in msg for k in _DAILY_QUOTA_KEYWORDS)
    return False


def is_transient_503_error(exc: BaseException) -> bool:
    """Return True for transient 503 service_unavailable errors eligible for 1 short retry."""
    if is_expired_interaction_error(exc):
        return False
    status = extract_http_status(exc)
    if status == 503:
        return True
    msg = str(exc or "").lower()
    return "service_unavailable" in msg or "service unavailable" in msg or "503 unavailable" in msg


def is_model_access_error(exc: BaseException) -> bool:
    """Return True for HTTP 403/404 model access failures (excluding API key / auth errors)."""
    if is_expired_interaction_error(exc) or is_auth_error(exc):
        return False
    status = extract_http_status(exc)
    if status == 404:
        return True
    if status == 403:
        return True
    msg = str(exc or "").lower()
    return (
        ("permission_denied" in msg or "permission denied" in msg or "not enabled" in msg or "not found" in msg)
        and "model" in msg
    )


def is_service_tier_rejected_error(exc: BaseException) -> bool:
    """Return True when a model/SDK rejects the ``service_tier`` parameter."""
    msg = str(exc or "").lower()
    if isinstance(exc, TypeError) and "service_tier" in msg:
        return True
    status = extract_http_status(exc)
    if status in (400, 403, 404, 422) and (
        "service_tier" in msg or "service tier" in msg or "priority tier" in msg or "flex tier" in msg
    ):
        return True
    return False


def _coerce_int(val: Any) -> int:
    try:
        return max(0, int(val or 0))
    except (TypeError, ValueError):
        return 0


def _reconcile_output_and_thought_tokens(
    out_tokens: int,
    thought_tokens: int,
    *,
    input_tokens: int = 0,
    tool_use_tokens: int = 0,
    total_tokens: Optional[int] = None,
    modality_output_sum: Optional[int] = None,
) -> Tuple[int, int]:
    """Return ``(visible_output_tokens, thought_tokens)`` without double-counting.

    If ``total_tokens`` or ``output_tokens_by_modality`` shows that ``out_tokens``
    already includes ``thought_tokens``, subtract ``thought_tokens`` from
    ``out_tokens`` so ``visible_output_tokens + thought_tokens == billable_out``.
    """
    out_val = max(0, int(out_tokens or 0))
    thought_val = max(0, int(thought_tokens or 0))
    if thought_val > 0 and out_val >= thought_val:
        in_val = max(0, int(input_tokens or 0))
        tool_val = max(0, int(tool_use_tokens or 0))
        tot_val = int(total_tokens) if total_tokens is not None else 0
        if (
            tot_val > 0
            and (in_val + tool_val + out_val + thought_val) > tot_val
            and (in_val + tool_val + out_val) <= tot_val
        ):
            return out_val - thought_val, thought_val
        if modality_output_sum is not None and int(modality_output_sum) == (out_val - thought_val):
            return out_val - thought_val, thought_val
    return out_val, thought_val


def extract_usage_metrics(interaction: Any) -> Dict[str, int]:
    """Extract token usage counts from an Interactions API response or dict."""
    usage = _get_field(interaction, "usage", None)
    if usage is None:
        return {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "thought_tokens": 0,
        }
    in_tok = _get_field(usage, "total_input_tokens", None)
    if in_tok is None:
        in_tok = _get_field(usage, "input_tokens", None)
    if in_tok is None:
        in_tok = _get_field(usage, "prompt_token_count", 0)

    cached_tok = _get_field(usage, "total_cached_tokens", None)
    if cached_tok is None:
        cached_tok = _get_field(usage, "cached_input_tokens", None)
    if cached_tok is None:
        cached_tok = _get_field(usage, "cached_content_token_count", 0)

    out_tok = _get_field(usage, "total_output_tokens", None)
    if out_tok is None:
        out_tok = _get_field(usage, "output_tokens", None)
    if out_tok is None:
        out_tok = _get_field(usage, "candidates_token_count", 0)

    thought_tok = _get_field(usage, "total_thought_tokens", None)
    if thought_tok is None:
        thought_tok = _get_field(usage, "thought_tokens", 0)

    tool_use_tok = _get_field(usage, "total_tool_use_tokens", None)
    if tool_use_tok is None:
        tool_use_tok = _get_field(usage, "tool_use_prompt_token_count", 0)

    total_tok_raw = _get_field(usage, "total_tokens", None)
    if total_tok_raw is None:
        total_tok_raw = _get_field(usage, "total_token_count", None)
    total_tok = _coerce_int(total_tok_raw) if total_tok_raw is not None else None

    out_by_mod = _get_field(usage, "output_tokens_by_modality", None)
    modality_out_sum: Optional[int] = None
    if out_by_mod:
        saw_tokens_field = False
        running_sum = 0
        for item in out_by_mod:
            raw_mod_tok = _get_field(item, "tokens", None)
            if raw_mod_tok is not None:
                saw_tokens_field = True
                running_sum += _coerce_int(raw_mod_tok)
        if saw_tokens_field:
            modality_out_sum = running_sum

    in_val = _coerce_int(in_tok)
    cached_val = _coerce_int(cached_tok)
    out_val, thought_val = _reconcile_output_and_thought_tokens(
        _coerce_int(out_tok),
        _coerce_int(thought_tok),
        input_tokens=in_val,
        tool_use_tokens=_coerce_int(tool_use_tok),
        total_tokens=total_tok,
        modality_output_sum=modality_out_sum,
    )
    return {
        "input_tokens": in_val,
        "cached_input_tokens": cached_val,
        "output_tokens": out_val,
        "thought_tokens": thought_val,
    }


def estimate_interaction_cost_usd(
    model: str,
    *,
    input_tokens: int = 0,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    thought_tokens: int = 0,
    tool_use_tokens: int = 0,
    total_tokens: Optional[int] = None,
    service_tier: Optional[str] = None,
) -> float:
    """Estimate USD cost using approximate per-1M-token rates (cached input & tier multipliers)."""
    low = str(model or "").strip().lower()
    in_rate, cached_rate, out_rate = _DEFAULT_PRICING_PER_1M_USD
    for key, rates in MODEL_PRICING_PER_1M_USD.items():
        if low == key or low.startswith(f"{key}-"):
            in_rate, cached_rate, out_rate = rates
            break

    in_tok = max(0, int(input_tokens or 0))
    cached_tok = min(in_tok, max(0, int(cached_input_tokens or 0))) if in_tok > 0 else max(0, int(cached_input_tokens or 0))
    uncached_in = max(0, in_tok - cached_tok)
    eff_out, eff_thought = _reconcile_output_and_thought_tokens(
        output_tokens,
        thought_tokens,
        input_tokens=in_tok,
        tool_use_tokens=tool_use_tokens,
        total_tokens=total_tokens,
    )
    billable_out = eff_out + eff_thought

    raw_cost = (
        (uncached_in * in_rate)
        + (cached_tok * cached_rate)
        + (billable_out * out_rate)
    ) / 1_000_000.0
    mult = _SERVICE_TIER_PRICE_MULTIPLIER.get(str(service_tier or "standard").strip().lower(), 1.0)
    return round(raw_cost * mult, 8)


def is_failover_error(exc: BaseException) -> bool:
    """Return True for transient/quota cloud errors (503, 429, 504, timeouts, network failures)."""
    if is_expired_interaction_error(exc):
        return False
    if isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, TimeoutError, ConnectionError)):
        return True
    status = extract_http_status(exc)
    if status in _FAILOVER_STATUS_CODES:
        return True
    msg = str(exc or "").lower()
    return any(k in msg for k in _FAILOVER_KEYWORDS)


def extract_interaction_text(interaction: Any) -> str:
    """Extract final text from an Interaction object (``output_text`` or ``model_output`` steps)."""
    direct = _get_field(interaction, "output_text", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    chunks: List[str] = []
    steps = _get_field(interaction, "steps", None) or []
    for step in steps:
        stype = str(_get_field(step, "type", "") or "")
        if stype == "model_output":
            content = _get_field(step, "content", None) or []
            for block in content:
                if isinstance(block, str):
                    if block.strip():
                        chunks.append(block)
                else:
                    btype = str(_get_field(block, "type", "") or "")
                    text_val = _get_field(block, "text", None)
                    if (btype == "text" or not btype) and isinstance(text_val, str) and text_val:
                        chunks.append(text_val)
    return "\n".join(c.strip() for c in chunks if c and c.strip()).strip()


def _strip_json_fences(raw: str) -> str:
    s = str(raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def parse_structured_output(interaction: Any, schema_cls: Type[TModel]) -> TModel:
    """Parse an Interaction's JSON text output into the requested Pydantic model."""
    raw = extract_interaction_text(interaction)
    if not raw:
        raise ValueError(f"Interaction returned empty output when expecting {schema_cls.__name__}.")
    cleaned = _strip_json_fences(raw)
    try:
        return schema_cls.model_validate_json(cleaned)
    except Exception:
        data = json.loads(cleaned)
        return schema_cls.model_validate(data)


def _extract_function_calls_with_errors(
    interaction: Any,
) -> List[Tuple[str, str, Dict[str, Any], Optional[str]]]:
    """Return list of ``(call_id, name, arguments, parse_error)`` from ``interaction.steps``."""
    calls: List[Tuple[str, str, Dict[str, Any], Optional[str]]] = []
    steps = _get_field(interaction, "steps", None) or []
    for step in steps:
        if str(_get_field(step, "type", "") or "") != "function_call":
            continue
        call_id = str(_get_field(step, "id", "") or _get_field(step, "call_id", "") or "").strip()
        name = str(_get_field(step, "name", "") or "").strip()
        raw_args = _get_field(step, "arguments", None)
        parse_err: Optional[str] = None
        if isinstance(raw_args, str):
            stripped = raw_args.strip()
            if not stripped:
                args: Dict[str, Any] = {}
            else:
                try:
                    loaded = json.loads(stripped)
                    if not isinstance(loaded, Mapping):
                        args = {}
                        parse_err = f"Expected JSON object for '{name}' arguments, got {type(loaded).__name__}."
                    else:
                        args = dict(loaded)
                except Exception as exc:
                    args = {}
                    parse_err = f"Invalid JSON for '{name}' arguments: {exc}"
        elif isinstance(raw_args, Mapping):
            args = dict(raw_args)
        elif raw_args is None:
            args = {}
        else:
            args = {}
            parse_err = f"Unsupported arguments type for '{name}': {type(raw_args).__name__}"
        if name:
            calls.append((call_id, name, args, parse_err))
    return calls


def _extract_function_calls(interaction: Any) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Return list of ``(call_id, name, arguments)`` from ``interaction.steps``."""
    return [(cid, name, args) for cid, name, args, _err in _extract_function_calls_with_errors(interaction)]


def _invoke_callable_sync(fn: Callable[..., Any], arguments: Dict[str, Any]) -> Any:
    """Invoke a sync or async tool callable safely from sync orchestration."""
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


def _normalize_tool_result(value: Any) -> Union[str, Dict[str, Any]]:
    """Coerce tool output to a JSON-safe ``str`` or ``dict`` for FunctionResultStep."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        try:
            return json.loads(redact_secrets(json.dumps(value, ensure_ascii=False, default=str)))
        except Exception:
            return {"output": redact_secrets(str(value))}
    if isinstance(value, (int, float, bool)) or value is None:
        return {"output": value}
    try:
        serialized = json.dumps(value, ensure_ascii=False, default=str)
        return redact_secrets(serialized)
    except Exception:
        return redact_secrets(str(value))


def _is_tool_result_error(value: Any) -> bool:
    """Return True when a normalized tool payload explicitly signals failure (ok=False / status=error)."""
    if isinstance(value, Mapping):
        if value.get("ok") is False:
            return True
        if str(value.get("status") or "").strip().lower() == "error":
            return True
        return False
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except Exception:
                return False
            if isinstance(parsed, Mapping):
                return parsed.get("ok") is False or str(parsed.get("status") or "").strip().lower() == "error"
    return False


class InteractionsClient:
    """Explicit turn-scoped wrapper around ``client.interactions.create(...)``."""

    def __init__(
        self,
        client: Optional[Any] = None,
        *,
        api_key: Optional[str] = None,
        permission_broker: Optional[PermissionBroker] = None,
        default_model: str = COMPLEX_MODEL,
        retry_attempts: int = DEFAULT_SDK_RETRY_ATTEMPTS,
        default_timeout: float = DEFAULT_INTERACTION_TIMEOUT_S,
    ) -> None:
        self._client = client
        self._api_key = api_key
        self._permission_broker = permission_broker
        self.default_model = default_model
        self.retry_attempts = max(0, int(retry_attempts))
        self.default_timeout = max(1.0, float(default_timeout))

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = build_interactions_client(
                api_key=self._api_key,
                retry_attempts=self.retry_attempts,
                timeout_ms=int(self.default_timeout * 1000),
            )
        return self._client

    def _get_broker(self) -> PermissionBroker:
        if self._permission_broker is not None:
            return self._permission_broker
        return get_permission_broker()

    def build_generation_config(
        self,
        *,
        model: str,
        phase: str,
        thinking_level: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build turn-scoped ``generation_config`` dict with thinking & token guardrails."""
        cfg: Dict[str, Any] = dict(extra) if extra else {}
        if thinking_level is not None:
            eff_thinking = str(thinking_level).strip().lower()
            if is_gemini_4_text_model(model):
                eff_thinking = sanitize_thinking_level(model, eff_thinking)
            elif _forbids_minimal_thinking(model) and eff_thinking == "minimal":
                eff_thinking = "low"
        else:
            eff_thinking = select_thinking_level(phase, model)
        if _forbids_minimal_thinking(model) and eff_thinking == "minimal":
            eff_thinking = "low"
        cfg["thinking_level"] = eff_thinking

        # Leave max_output_tokens unset by default so outputs are not truncated.
        # If explicitly supplied on a planning/recovery turn, enforce >= 16384.
        if max_output_tokens is not None:
            val = int(max_output_tokens)
            if eff_thinking == "high" and val < DEFAULT_PLANNING_MIN_OUTPUT_TOKENS:
                val = DEFAULT_PLANNING_MIN_OUTPUT_TOKENS
            cfg["max_output_tokens"] = val

        if temperature is not None and not is_gemini_4_text_model(model):
            cfg["temperature"] = float(temperature)
        elif is_gemini_4_text_model(model):
            cfg.pop("temperature", None)
        return cfg

    def _create_turn_with_service_tier(
        self,
        *,
        input_payload: Any,
        images: Optional[Sequence[Any]] = None,
        model: Optional[str] = None,
        phase: str = "default",
        system_instruction: str = "",
        tools: Optional[Sequence[Dict[str, Any]]] = None,
        thinking_level: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        response_schema: Optional[Union[Type[BaseModel], Mapping[str, Any]]] = None,
        previous_interaction_id: Optional[str] = None,
        generation_config_extra: Optional[Mapping[str, Any]] = None,
        service_tier: Optional[str] = None,
        store: Optional[bool] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[Any, str, int, Optional[str]]:
        """Execute a single turn and return ``(interaction, thinking_level, latency_ms, used_service_tier)``."""
        eff_model = str(model or self.default_model).strip()
        gen_cfg = self.build_generation_config(
            model=eff_model,
            phase=phase,
            thinking_level=thinking_level,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            extra=generation_config_extra,
        )
        eff_thinking = str(gen_cfg["thinking_level"])
        resp_fmt = build_response_format(response_schema)
        eff_input = normalize_input_payload(input_payload, images=images)
        norm_tier = normalize_service_tier(service_tier)

        kwargs: Dict[str, Any] = {
            "model": eff_model,
            "input": eff_input,
            "system_instruction": system_instruction or "",
            "generation_config": gen_cfg,
        }
        if tools:
            kwargs["tools"] = list(tools)
        if resp_fmt is not None:
            kwargs["response_format"] = resp_fmt
        if previous_interaction_id:
            kwargs["previous_interaction_id"] = str(previous_interaction_id)
        if norm_tier in ("priority", "flex"):
            kwargs["service_tier"] = norm_tier
        if store is not None:
            kwargs["store"] = bool(store)
        eff_timeout = float(timeout) if timeout is not None else timeout_for_phase(phase)
        kwargs["timeout"] = max(1.0, eff_timeout)

        def _maybe_raise_expired(err: Exception) -> None:
            if previous_interaction_id and is_expired_interaction_error(err):
                raise ExpiredInteractionError(
                    redact_secrets(
                        f"Previous interaction '{previous_interaction_id}' expired or was not found: {err}"
                    ),
                    interaction_id=previous_interaction_id,
                    cause=err,
                ) from err

        t0 = time.perf_counter()
        sent_service_tier: Optional[str] = norm_tier
        try:
            interaction = self.client.interactions.create(**kwargs)
        except Exception as exc:
            if "service_tier" in kwargs and is_service_tier_rejected_error(exc):
                rejected_tier = kwargs["service_tier"]
                if rejected_tier == "flex":
                    err_msg = (
                        f"Model '{eff_model}' rejected service_tier='flex' "
                        f"({redact_secrets(str(exc))}); refusing silent downgrade to 'standard' (2x cost)."
                    )
                    logger.warning(err_msg)
                    raise RuntimeError(err_msg) from exc
                logger.warning(
                    "Model '%s' rejected service_tier='%s' (%s); retrying without service_tier (falling back to 'standard').",
                    eff_model,
                    rejected_tier,
                    redact_secrets(str(exc)),
                )
                kwargs.pop("service_tier", None)
                sent_service_tier = "standard"
                try:
                    interaction = self.client.interactions.create(**kwargs)
                except Exception as retry_exc:
                    _maybe_raise_expired(retry_exc)
                    raise
            else:
                _maybe_raise_expired(exc)
                raise
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        response_tier = normalize_service_tier(_get_field(interaction, "service_tier", None))
        used_service_tier = response_tier or sent_service_tier
        return interaction, eff_thinking, latency_ms, used_service_tier

    def create_turn(
        self,
        *,
        input_payload: Any,
        images: Optional[Sequence[Any]] = None,
        model: Optional[str] = None,
        phase: str = "default",
        system_instruction: str = "",
        tools: Optional[Sequence[Dict[str, Any]]] = None,
        thinking_level: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        response_schema: Optional[Union[Type[BaseModel], Mapping[str, Any]]] = None,
        previous_interaction_id: Optional[str] = None,
        generation_config_extra: Optional[Mapping[str, Any]] = None,
        service_tier: Optional[str] = None,
        store: Optional[bool] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[Any, str, int]:
        """Execute a single ``client.interactions.create(...)`` call.

        Always sends ``model``, ``system_instruction``, ``tools`` (when present),
        ``generation_config``, and ``response_format`` (when requested) on every
        turn, including chained ``previous_interaction_id`` turns.
        When multimodal blocks or ``images`` are provided, text blocks are
        guaranteed to precede image blocks.
        When ``service_tier`` is ``"priority"`` or ``"flex"``, passes it through
        and falls back once without ``service_tier`` if rejected by the model/tier.

        Returns ``(interaction, thinking_level_used, latency_ms)``.
        """
        interaction, eff_thinking, latency_ms, _used_tier = self._create_turn_with_service_tier(
            input_payload=input_payload,
            images=images,
            model=model,
            phase=phase,
            system_instruction=system_instruction,
            tools=tools,
            thinking_level=thinking_level,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            response_schema=response_schema,
            previous_interaction_id=previous_interaction_id,
            generation_config_extra=generation_config_extra,
            service_tier=service_tier,
            store=store,
            timeout=timeout,
        )
        return interaction, eff_thinking, latency_ms

    def _execute_single_tool(
        self,
        *,
        call_id: str,
        name: str,
        arguments: Dict[str, Any],
        tool_map: Mapping[str, Callable[..., Any]],
        task_id: Optional[str] = None,
    ) -> ToolCallEvent:
        tier = classify_tool(name, arguments)

        fn = tool_map.get(name)
        if fn is None or not callable(fn):
            return ToolCallEvent(
                call_id=call_id,
                name=name,
                arguments=arguments,
                result={"status": "error", "error": f"Unknown tool: {name}"},
                is_error=True,
                denied=False,
                tier=tier,
                latency_ms=0,
            )

        broker = self._get_broker()
        if tier != AUTO_ALLOW:
            decision = broker.request_approval_sync(name, arguments, task_id=task_id)
            if not decision.approved:
                denied_payload = make_denied_result(name, decision)
                return ToolCallEvent(
                    call_id=call_id,
                    name=name,
                    arguments=arguments,
                    result=denied_payload,
                    is_error=True,
                    denied=True,
                    tier=tier,
                    latency_ms=0,
                )

        # Start timing strictly AFTER PermissionBroker approval completes so human prompt wait
        # does not inflate reported tool execution latency.
        t0 = time.perf_counter()
        try:
            raw_out = _invoke_callable_sync(fn, arguments)
            norm_out = _normalize_tool_result(raw_out)
            return ToolCallEvent(
                call_id=call_id,
                name=name,
                arguments=arguments,
                result=norm_out,
                is_error=_is_tool_result_error(norm_out),
                denied=False,
                tier=tier,
                latency_ms=int(round((time.perf_counter() - t0) * 1000)),
            )
        except Exception as exc:
            err_msg = redact_secrets(str(exc))
            logger.warning("Task engine tool '%s' raised: %s", name, err_msg)
            return ToolCallEvent(
                call_id=call_id,
                name=name,
                arguments=arguments,
                result={"status": "error", "tool": name, "error": err_msg},
                is_error=True,
                denied=False,
                tier=tier,
                latency_ms=int(round((time.perf_counter() - t0) * 1000)),
            )

    def run_with_tools(
        self,
        *,
        input_payload: Any,
        images: Optional[Sequence[Any]] = None,
        model: Optional[str] = None,
        phase: str = "act",
        system_instruction: str = "",
        tool_map: Optional[Mapping[str, Callable[..., Any]]] = None,
        tool_declarations: Optional[Sequence[Dict[str, Any]]] = None,
        thinking_level: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        response_schema: Optional[Union[Type[BaseModel], Mapping[str, Any]]] = None,
        previous_interaction_id: Optional[str] = None,
        task_id: Optional[str] = None,
        max_tool_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
        on_turn: Optional[Callable[[Any, str, str, List[ToolCallEvent], int], None]] = None,
        service_tier: Optional[str] = None,
        timeout: Optional[float] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> InteractionResult:
        """Run one logical turn, manually orchestrating ``function_call`` -> ``function_result``."""
        eff_model = str(model or self.default_model).strip()
        active_tools = dict(tool_map or {})
        decls = (
            list(tool_declarations)
            if tool_declarations is not None
            else build_tool_declarations(active_tools)
        )

        cur_input = normalize_input_payload(input_payload, images=images)
        cur_prev_id = previous_interaction_id
        total_latency_ms = 0
        total_in_tokens = 0
        total_cached_tokens = 0
        total_out_tokens = 0
        total_thought_tokens = 0
        total_cost_usd = 0.0
        cur_service_tier = normalize_service_tier(service_tier)
        last_service_tier: Optional[str] = cur_service_tier
        all_tool_events: List[ToolCallEvent] = []
        rounds_executed = 0
        last_interaction: Any = None
        last_thinking = thinking_level or select_thinking_level(phase, eff_model)

        max_rounds = max(1, int(max_tool_rounds))
        for round_idx in range(max_rounds):
            if callable(should_stop) and should_stop():
                break
            rounds_executed = round_idx + 1
            interaction, used_thinking, call_ms, used_tier = self._create_turn_with_service_tier(
                input_payload=cur_input,
                model=eff_model,
                phase=phase,
                system_instruction=system_instruction,
                tools=decls,
                thinking_level=thinking_level,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                response_schema=response_schema,
                previous_interaction_id=cur_prev_id,
                service_tier=cur_service_tier,
                timeout=timeout,
            )
            last_interaction = interaction
            last_thinking = used_thinking
            last_service_tier = used_tier
            if cur_service_tier in ("priority", "flex") and used_tier == "standard":
                cur_service_tier = "standard"
            total_latency_ms += call_ms
            usage = extract_usage_metrics(interaction)
            total_in_tokens += usage["input_tokens"]
            total_cached_tokens += usage["cached_input_tokens"]
            total_out_tokens += usage["output_tokens"]
            total_thought_tokens += usage["thought_tokens"]
            total_cost_usd += estimate_interaction_cost_usd(
                eff_model,
                input_tokens=usage["input_tokens"],
                cached_input_tokens=usage["cached_input_tokens"],
                output_tokens=usage["output_tokens"],
                thought_tokens=usage["thought_tokens"],
                service_tier=used_tier,
            )
            inter_id = _get_field(interaction, "id", None)
            if inter_id:
                cur_prev_id = str(inter_id)

            fn_calls = _extract_function_calls_with_errors(interaction)
            if not fn_calls:
                if callable(on_turn):
                    on_turn(interaction, eff_model, used_thinking, [], call_ms)
                break

            round_events: List[ToolCallEvent] = []
            result_items: List[Dict[str, Any]] = []
            stopped_mid_round = False
            for call_id, name, args, parse_err in fn_calls:
                if callable(should_stop) and should_stop():
                    stopped_mid_round = True
                    break
                if parse_err is not None:
                    evt = ToolCallEvent(
                        call_id=call_id,
                        name=name,
                        arguments={},
                        result={
                            "ok": False,
                            "status": "error",
                            "tool": name,
                            "error": f"Malformed tool call arguments: {parse_err}",
                        },
                        is_error=True,
                        denied=False,
                        tier=classify_tool(name, {}),
                        latency_ms=0,
                    )
                else:
                    evt = self._execute_single_tool(
                        call_id=call_id,
                        name=name,
                        arguments=args,
                        tool_map=active_tools,
                        task_id=task_id,
                    )
                round_events.append(evt)
                all_tool_events.append(evt)
                item: Dict[str, Any] = {
                    "type": "function_result",
                    "name": evt.name,
                    "call_id": evt.call_id,
                    "result": evt.result,
                }
                if evt.is_error:
                    item["is_error"] = True
                result_items.append(item)
                if callable(should_stop) and should_stop():
                    stopped_mid_round = True
                    break

            if callable(on_turn):
                on_turn(interaction, eff_model, used_thinking, round_events, call_ms)

            if stopped_mid_round or (callable(should_stop) and should_stop()):
                break

            # Submit all function results on next turn chained by previous_interaction_id
            # (create_turn re-sends model, system_instruction, tools, generation_config, response_format).
            cur_input = result_items
        else:
            logger.warning(
                "InteractionsClient.run_with_tools reached max_tool_rounds=%d on model=%s",
                max_rounds,
                eff_model,
            )

        text_out = extract_interaction_text(last_interaction)
        parsed_out = None
        if isinstance(response_schema, type) and issubclass(response_schema, BaseModel) and text_out:
            try:
                parsed_out = parse_structured_output(last_interaction, response_schema)
            except Exception as exc:
                logger.warning("Structured output parse failed for %s: %s", response_schema.__name__, exc)

        final_id = _get_field(last_interaction, "id", None)
        return InteractionResult(
            interaction=last_interaction,
            interaction_id=str(final_id) if final_id else (str(cur_prev_id) if cur_prev_id else None),
            model=eff_model,
            thinking_level=last_thinking,
            text=text_out,
            parsed=parsed_out,
            tool_events=all_tool_events,
            latency_ms=total_latency_ms,
            rounds=rounds_executed,
            input_tokens=total_in_tokens,
            cached_input_tokens=total_cached_tokens,
            output_tokens=total_out_tokens,
            thought_tokens=total_thought_tokens,
            estimated_cost_usd=round(total_cost_usd, 8),
            service_tier=last_service_tier,
        )


__all__ = [
    "API_TIERS",
    "DEFAULT_API_TIER",
    "DEFAULT_MAX_CHAIN_CHARS",
    "SERVICE_TIERS",
    "FREE_PLANNER_CHAIN",
    "FREE_EXECUTOR_CHAIN",
    "PAID_PLANNER_CHAIN",
    "PAID_PLANNER_DEEP_CHAIN",
    "PAID_EXECUTOR_CHAIN",
    "MODEL_PRICING_PER_1M_USD",
    "PLANNER_CHAIN",
    "EXECUTOR_CHAIN",
    "DEFAULT_FAILOVER_CHAIN",
    "DEFAULT_PLANNING_MIN_OUTPUT_TOKENS",
    "DEFAULT_SDK_RETRY_ATTEMPTS",
    "DEFAULT_SDK_RETRY_STATUS_CODES",
    "DEFAULT_INTERACTION_TIMEOUT_S",
    "DEFAULT_INTERACTION_TIMEOUT_MS",
    "DEFAULT_PLAN_TIMEOUT_S",
    "DEFAULT_STEP_TIMEOUT_S",
    "DEFAULT_MAX_TOOL_ROUNDS",
    "ExpiredInteractionError",
    "InteractionResult",
    "InteractionsClient",
    "ToolCallEvent",
    "build_interactions_client",
    "build_multimodal_input",
    "build_response_format",
    "build_tool_declarations",
    "estimate_interaction_cost_usd",
    "extract_http_status",
    "extract_interaction_text",
    "extract_usage_metrics",
    "get_chains_for_tier",
    "get_sdk_version",
    "is_auth_error",
    "is_daily_quota_error",
    "is_expired_interaction_error",
    "is_failover_error",
    "is_interactions_available",
    "is_model_access_error",
    "is_service_tier_rejected_error",
    "is_transient_503_error",
    "load_gemini_api_key",
    "normalize_api_tier",
    "normalize_input_payload",
    "normalize_service_tier",
    "parse_structured_output",
    "resolve_api_tier",
    "resolve_max_chain_chars",
    "select_thinking_level",
    "timeout_for_phase",
    "timeout_for_phase_and_model",
]
