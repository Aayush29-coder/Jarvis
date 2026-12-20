"""Jarvis General Autonomous Task Engine (Phase 1).

Uses lazy module-level ``__getattr__`` re-exports so running
``python -m jarvis.engine.task_runner`` does not trigger a ``runpy``
``RuntimeWarning`` from eagerly importing ``task_runner`` during package init.
"""

from __future__ import annotations

import importlib
from typing import Any, Dict, Tuple

_EXPORTS: Dict[str, Tuple[str, str]] = {
    # checkpoint_store
    "CheckpointStore": ("jarvis.engine.checkpoint_store", "CheckpointStore"),
    "TASK_STATUSES": ("jarvis.engine.checkpoint_store", "TASK_STATUSES"),
    "STEP_STATUSES": ("jarvis.engine.checkpoint_store", "STEP_STATUSES"),
    "get_checkpoint_store": ("jarvis.engine.checkpoint_store", "get_checkpoint_store"),
    # interactions_client
    "PLANNER_CHAIN": ("jarvis.engine.interactions_client", "PLANNER_CHAIN"),
    "EXECUTOR_CHAIN": ("jarvis.engine.interactions_client", "EXECUTOR_CHAIN"),
    "DEFAULT_FAILOVER_CHAIN": ("jarvis.engine.interactions_client", "DEFAULT_FAILOVER_CHAIN"),
    "DEFAULT_PLANNING_MIN_OUTPUT_TOKENS": ("jarvis.engine.interactions_client", "DEFAULT_PLANNING_MIN_OUTPUT_TOKENS"),
    "DEFAULT_SDK_RETRY_ATTEMPTS": ("jarvis.engine.interactions_client", "DEFAULT_SDK_RETRY_ATTEMPTS"),
    "DEFAULT_SDK_RETRY_STATUS_CODES": ("jarvis.engine.interactions_client", "DEFAULT_SDK_RETRY_STATUS_CODES"),
    "DEFAULT_INTERACTION_TIMEOUT_S": ("jarvis.engine.interactions_client", "DEFAULT_INTERACTION_TIMEOUT_S"),
    "DEFAULT_INTERACTION_TIMEOUT_MS": ("jarvis.engine.interactions_client", "DEFAULT_INTERACTION_TIMEOUT_MS"),
    "DEFAULT_PLAN_TIMEOUT_S": ("jarvis.engine.interactions_client", "DEFAULT_PLAN_TIMEOUT_S"),
    "DEFAULT_STEP_TIMEOUT_S": ("jarvis.engine.interactions_client", "DEFAULT_STEP_TIMEOUT_S"),
    "ExpiredInteractionError": ("jarvis.engine.interactions_client", "ExpiredInteractionError"),
    "InteractionResult": ("jarvis.engine.interactions_client", "InteractionResult"),
    "InteractionsClient": ("jarvis.engine.interactions_client", "InteractionsClient"),
    "ToolCallEvent": ("jarvis.engine.interactions_client", "ToolCallEvent"),
    "build_interactions_client": ("jarvis.engine.interactions_client", "build_interactions_client"),
    "build_multimodal_input": ("jarvis.engine.interactions_client", "build_multimodal_input"),
    "build_response_format": ("jarvis.engine.interactions_client", "build_response_format"),
    "build_tool_declarations": ("jarvis.engine.interactions_client", "build_tool_declarations"),
    "extract_http_status": ("jarvis.engine.interactions_client", "extract_http_status"),
    "extract_interaction_text": ("jarvis.engine.interactions_client", "extract_interaction_text"),
    "get_sdk_version": ("jarvis.engine.interactions_client", "get_sdk_version"),
    "is_daily_quota_error": ("jarvis.engine.interactions_client", "is_daily_quota_error"),
    "is_expired_interaction_error": ("jarvis.engine.interactions_client", "is_expired_interaction_error"),
    "is_failover_error": ("jarvis.engine.interactions_client", "is_failover_error"),
    "is_interactions_available": ("jarvis.engine.interactions_client", "is_interactions_available"),
    "is_transient_503_error": ("jarvis.engine.interactions_client", "is_transient_503_error"),
    "load_gemini_api_key": ("jarvis.engine.interactions_client", "load_gemini_api_key"),
    "normalize_input_payload": ("jarvis.engine.interactions_client", "normalize_input_payload"),
    "parse_structured_output": ("jarvis.engine.interactions_client", "parse_structured_output"),
    "select_thinking_level": ("jarvis.engine.interactions_client", "select_thinking_level"),
    "timeout_for_phase": ("jarvis.engine.interactions_client", "timeout_for_phase"),
    # tools_adapter
    "BUILTIN_SAFE_READ_TOOLS": ("jarvis.engine.tools_adapter", "BUILTIN_SAFE_READ_TOOLS"),
    "BUILTIN_GATED_WRITE_TOOLS": ("jarvis.engine.tools_adapter", "BUILTIN_GATED_WRITE_TOOLS"),
    "BUILTIN_TOOL_NAMES": ("jarvis.engine.tools_adapter", "BUILTIN_TOOL_NAMES"),
    "BROWSER_MUTATION_TOOLS": ("jarvis.engine.tools_adapter", "BROWSER_MUTATION_TOOLS"),
    "UIA_MUTATION_TOOLS": ("jarvis.engine.tools_adapter", "UIA_MUTATION_TOOLS"),
    "VISION_SAFE_READ_TOOLS": ("jarvis.engine.tools_adapter", "VISION_SAFE_READ_TOOLS"),
    "VISION_MUTATION_TOOLS": ("jarvis.engine.tools_adapter", "VISION_MUTATION_TOOLS"),
    "ALL_MUTATION_TOOLS": ("jarvis.engine.tools_adapter", "ALL_MUTATION_TOOLS"),
    "CliPermissionBroker": ("jarvis.engine.tools_adapter", "CliPermissionBroker"),
    "build_default_tool_map": ("jarvis.engine.tools_adapter", "build_default_tool_map"),
    # browser_mcp (Phase 2)
    "PlaywrightMCPManager": ("jarvis.engine.browser_mcp", "PlaywrightMCPManager"),
    "BROWSER_SAFE_READ_TOOLS": ("jarvis.engine.browser_mcp", "BROWSER_SAFE_READ_TOOLS"),
    "BROWSER_TOOL_NAMES": ("jarvis.engine.browser_mcp", "BROWSER_TOOL_NAMES"),
    "BLOCKED_BROWSER_TOOL_NAMES": ("jarvis.engine.browser_mcp", "BLOCKED_BROWSER_TOOL_NAMES"),
    "build_browser_tool_map": ("jarvis.engine.browser_mcp", "build_browser_tool_map"),
    "build_playwright_mcp_args": ("jarvis.engine.browser_mcp", "build_playwright_mcp_args"),
    "is_blocked_browser_tool": ("jarvis.engine.browser_mcp", "is_blocked_browser_tool"),
    "validate_navigation_url": ("jarvis.engine.browser_mcp", "validate_navigation_url"),
    # uia (Phase 2 — Windows UI Automation adapter)
    "UIA_SAFE_READ_TOOLS": ("jarvis.platform.windows.uia", "UIA_SAFE_READ_TOOLS"),
    "UIA_TOOL_NAMES": ("jarvis.platform.windows.uia", "UIA_TOOL_NAMES"),
    "build_uia_tool_map": ("jarvis.platform.windows.uia", "build_uia_tool_map"),
    # task_runner
    "DEFAULT_MAX_REPLANS": ("jarvis.engine.task_runner", "DEFAULT_MAX_REPLANS"),
    "PlanOutput": ("jarvis.engine.task_runner", "PlanOutput"),
    "PlanStep": ("jarvis.engine.task_runner", "PlanStep"),
    "TaskRunner": ("jarvis.engine.task_runner", "TaskRunner"),
    "VerificationOutput": ("jarvis.engine.task_runner", "VerificationOutput"),
    "clear_model_cooldowns": ("jarvis.engine.task_runner", "clear_model_cooldowns"),
    "extract_final_output": ("jarvis.engine.task_runner", "extract_final_output"),
    "get_task_status": ("jarvis.engine.task_runner", "get_task_status"),
    "pause_task": ("jarvis.engine.task_runner", "pause_task"),
    "resume_task": ("jarvis.engine.task_runner", "resume_task"),
    "start_task": ("jarvis.engine.task_runner", "start_task"),
    # hud_broker & task_manager (Phase 3)
    "DEFAULT_HUD_APPROVAL_TIMEOUT_S": ("jarvis.engine.hud_broker", "DEFAULT_HUD_APPROVAL_TIMEOUT_S"),
    "HighRiskConfirmationError": ("jarvis.engine.hud_broker", "HighRiskConfirmationError"),
    "HudPermissionBroker": ("jarvis.engine.hud_broker", "HudPermissionBroker"),
    "TaskManager": ("jarvis.engine.task_manager", "TaskManager"),
    "compute_step_counts": ("jarvis.engine.task_manager", "compute_step_counts"),
    "get_task_manager": ("jarvis.engine.task_manager", "get_task_manager"),
    "parse_task_command": ("jarvis.engine.task_manager", "parse_task_command"),
    "peek_task_manager": ("jarvis.engine.task_manager", "peek_task_manager"),
    "reset_task_manager": ("jarvis.engine.task_manager", "reset_task_manager"),
    "set_task_manager": ("jarvis.engine.task_manager", "set_task_manager"),
    # vision_tools (Phase 4)
    "VISION_TOOL_NAMES": ("jarvis.engine.vision_tools", "VISION_TOOL_NAMES"),
    "ScreenAnalysisOutput": ("jarvis.engine.vision_tools", "ScreenAnalysisOutput"),
    "VisionToolsManager": ("jarvis.engine.vision_tools", "VisionToolsManager"),
    "build_vision_tool_map": ("jarvis.engine.vision_tools", "build_vision_tool_map"),
    "cleanup_vision_tmp": ("jarvis.engine.vision_tools", "cleanup_vision_tmp"),
    "get_vision_tmp_dir": ("jarvis.engine.vision_tools", "get_vision_tmp_dir"),
    "strip_base64_blobs": ("jarvis.engine.checkpoint_store", "strip_base64_blobs"),
}

__all__ = list(_EXPORTS.keys())


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val
