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

# Role-Based Routing chains (Free-Tier friendly + preserves planning depth)
PLANNER_CHAIN: Tuple[str, ...] = (
    COMPLEX_MODEL,
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    FAST_MODEL,
    "gemini-3.1-flash-lite",
)

EXECUTOR_CHAIN: Tuple[str, ...] = (
    "gemini-3.6-flash",
    "gemini-3.8-flash",
    FAST_MODEL,
    "gemini-3.1-flash-lite",
    COMPLEX_MODEL,
)

# Backwards-compatible default alias (planner-first order)
DEFAULT_FAILOVER_CHAIN: Tuple[str, ...] = PLANNER_CHAIN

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

_HIGH_ONLY_PLAN_MODELS = frozenset({COMPLEX_MODEL, DEEP_MODEL})
_NO_MINIMAL_PREFIXES = (
    COMPLEX_MODEL,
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

_STATUS_CODE_RE = re.compile(r"\b(400|401|403|404|408|429|500|502|503|504)\b")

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


def select_thinking_level(phase: str, model: str) -> str:
    """Role-based reasoning router enforcing model-specific guardrails.

    Rules:
      - Initial ``plan`` and ``replan`` / recovery / tough reasoning -> ``"high"``.
      - Routine ACT / tool execution -> ``"low"``.
      - Verification / synthesis / review -> ``"medium"``.
      - NEVER returns ``"minimal"`` for ``gemini-4-hydrogen``, ``gemini-4-carbon``,
        ``gemini-3.8-flash``, or ``gemini-3.6-flash``.
    """
    norm_phase = re.sub(r"\s+", "_", str(phase or "default").strip().lower())

    if norm_phase in _PLANNING_PHASES:
        desired = "high"
    elif norm_phase in _ROUTINE_PHASES:
        desired = "low"
    elif norm_phase in _VERIFY_PHASES or norm_phase in _SYNTHESIS_PHASES:
        desired = "medium"
    elif any(tok in norm_phase for tok in ("plan", "replan", "recover", "debug", "reason")):
        desired = "high"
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


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def extract_http_status(exc: BaseException) -> Optional[int]:
    """Extract an HTTP status code from google-genai / httpx / generic exceptions."""
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 100 <= val <= 599:
            return val
    for resp_attr in ("raw_response", "response"):
        resp = getattr(exc, resp_attr, None)
        if resp is not None:
            sc = getattr(resp, "status_code", None)
            if isinstance(sc, int) and 100 <= sc <= 599:
                return sc
    m = _STATUS_CODE_RE.search(str(exc or ""))
    if m:
        return int(m.group(1))
    return None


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


def _extract_function_calls(interaction: Any) -> List[Tuple[str, str, Dict[str, Any]]]:
    """Return list of ``(call_id, name, arguments)`` from ``interaction.steps``."""
    calls: List[Tuple[str, str, Dict[str, Any]]] = []
    steps = _get_field(interaction, "steps", None) or []
    for step in steps:
        if str(_get_field(step, "type", "") or "") != "function_call":
            continue
        call_id = str(_get_field(step, "id", "") or _get_field(step, "call_id", "") or "").strip()
        name = str(_get_field(step, "name", "") or "").strip()
        raw_args = _get_field(step, "arguments", None)
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args) if raw_args.strip() else {}
            except Exception:
                args = {}
        elif isinstance(raw_args, Mapping):
            args = dict(raw_args)
        else:
            args = {}
        if name:
            calls.append((call_id, name, args))
    return calls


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
        eff_thinking = (
            sanitize_thinking_level(model, thinking_level)
            if (thinking_level is not None and is_gemini_4_text_model(model))
            else (thinking_level or select_thinking_level(phase, model))
        )
        cfg["thinking_level"] = eff_thinking

        # Leave max_output_tokens unset by default so outputs are not truncated.
        # If explicitly supplied on a planning/recovery turn, enforce >= 16384.
        if max_output_tokens is not None:
            val = int(max_output_tokens)
            if eff_thinking == "high" and val < DEFAULT_PLANNING_MIN_OUTPUT_TOKENS:
                val = DEFAULT_PLANNING_MIN_OUTPUT_TOKENS
            cfg["max_output_tokens"] = val

        if temperature is not None:
            cfg["temperature"] = float(temperature)
        return cfg

    def create_turn(
        self,
        *,
        input_payload: Any,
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
        store: Optional[bool] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[Any, str, int]:
        """Execute a single ``client.interactions.create(...)`` call.

        Always sends ``model``, ``system_instruction``, ``tools`` (when present),
        ``generation_config``, and ``response_format`` (when requested) on every
        turn, including chained ``previous_interaction_id`` turns.

        Returns ``(interaction, thinking_level_used, latency_ms)``.
        """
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

        kwargs: Dict[str, Any] = {
            "model": eff_model,
            "input": input_payload,
            "system_instruction": system_instruction or "",
            "generation_config": gen_cfg,
        }
        if tools:
            kwargs["tools"] = list(tools)
        if resp_fmt is not None:
            kwargs["response_format"] = resp_fmt
        if previous_interaction_id:
            kwargs["previous_interaction_id"] = str(previous_interaction_id)
        if store is not None:
            kwargs["store"] = bool(store)
        eff_timeout = float(timeout) if timeout is not None else timeout_for_phase(phase)
        kwargs["timeout"] = max(1.0, eff_timeout)

        t0 = time.perf_counter()
        try:
            interaction = self.client.interactions.create(**kwargs)
        except Exception as exc:
            if previous_interaction_id and is_expired_interaction_error(exc):
                raise ExpiredInteractionError(
                    redact_secrets(
                        f"Previous interaction '{previous_interaction_id}' expired or was not found: {exc}"
                    ),
                    interaction_id=previous_interaction_id,
                    cause=exc,
                ) from exc
            raise
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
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

        cur_input = input_payload
        cur_prev_id = previous_interaction_id
        total_latency_ms = 0
        all_tool_events: List[ToolCallEvent] = []
        rounds_executed = 0
        last_interaction: Any = None
        last_thinking = select_thinking_level(phase, eff_model)

        max_rounds = max(1, int(max_tool_rounds))
        for round_idx in range(max_rounds):
            if callable(should_stop) and should_stop():
                break
            rounds_executed = round_idx + 1
            interaction, used_thinking, call_ms = self.create_turn(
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
                timeout=timeout,
            )
            last_interaction = interaction
            last_thinking = used_thinking
            total_latency_ms += call_ms
            inter_id = _get_field(interaction, "id", None)
            if inter_id:
                cur_prev_id = str(inter_id)

            fn_calls = _extract_function_calls(interaction)
            if not fn_calls:
                if callable(on_turn):
                    on_turn(interaction, eff_model, used_thinking, [], call_ms)
                break

            round_events: List[ToolCallEvent] = []
            result_items: List[Dict[str, Any]] = []
            stopped_mid_round = False
            for call_id, name, args in fn_calls:
                if callable(should_stop) and should_stop():
                    stopped_mid_round = True
                    break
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
        )


__all__ = [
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
    "build_response_format",
    "build_tool_declarations",
    "extract_http_status",
    "extract_interaction_text",
    "get_sdk_version",
    "is_daily_quota_error",
    "is_expired_interaction_error",
    "is_failover_error",
    "is_interactions_available",
    "is_transient_503_error",
    "load_gemini_api_key",
    "parse_structured_output",
    "select_thinking_level",
    "timeout_for_phase",
]
