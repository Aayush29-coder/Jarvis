"""Built-in local filesystem/shell tools and optional Phase 2 browser/UIA adapters for TaskRunner.

Risk tiers (registered in ``jarvis.security.permission_broker.TOOL_RISK_TIERS``):
  - AUTO_ALLOW: ``list_directory``, ``read_file``, ``search_files``,
                ``browser_navigate``, ``browser_snapshot``, ``browser_navigate_back``,
                ``browser_wait_for``, ``browser_close``,
                ``uia_list_windows``, ``uia_inspect_window``,
                ``screen_capture``, ``screen_analyze``
  - CONFIRM:    ``write_file`` (strictly restricted to allowed workspace/data roots),
                ``browser_click``, ``browser_type``, ``browser_press_key``,
                ``uia_click_control``, ``uia_type_text``, ``screen_click_point``
  - HIGH_RISK:  ``run_shell_command`` (windowless on Windows via CREATE_NO_WINDOW),
                ``uia_send_keys``
"""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path
import secrets
import subprocess
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from jarvis.core import paths
from jarvis.security.permission_broker import (
    AUTO_ALLOW,
    CONFIRM,
    HIGH_RISK,
    ApprovalDecision,
    PermissionBroker,
    classify_tool,
    evaluate_effective_tier,
    extract_target,
    format_confirmation_prompt,
    normalize_autonomy_mode,
)
from jarvis.security.secrets_manager import redact_secrets

BUILTIN_SAFE_READ_TOOLS: Tuple[str, ...] = (
    "list_directory",
    "read_file",
    "search_files",
)
BUILTIN_GATED_WRITE_TOOLS: Tuple[str, ...] = (
    "write_file",
    "run_shell_command",
)
BUILTIN_TOOL_NAMES: Tuple[str, ...] = BUILTIN_SAFE_READ_TOOLS + BUILTIN_GATED_WRITE_TOOLS
BROWSER_MUTATION_TOOLS: Tuple[str, ...] = (
    "browser_click",
    "browser_type",
    "browser_press_key",
)
UIA_MUTATION_TOOLS: Tuple[str, ...] = (
    "uia_click_control",
    "uia_type_text",
    "uia_send_keys",
)
VISION_SAFE_READ_TOOLS: Tuple[str, ...] = (
    "screen_capture",
    "screen_analyze",
)
VISION_MUTATION_TOOLS: Tuple[str, ...] = (
    "screen_click_point",
)
ALL_MUTATION_TOOLS: frozenset[str] = frozenset(
    BUILTIN_GATED_WRITE_TOOLS + BROWSER_MUTATION_TOOLS + UIA_MUTATION_TOOLS + VISION_MUTATION_TOOLS
)

_CREATE_NO_WINDOW = 0x08000000
_SKIP_SEARCH_DIRS = frozenset({
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
})
_MAX_LIST_ENTRIES = 200
_MAX_SEARCH_MATCHES = 100
_MAX_READ_CHARS_LIMIT = 200_000
_MAX_SHELL_OUTPUT_CHARS = 8000


def _resolve_path(raw_path: str, base_dir: Path) -> Path:
    candidate = Path(str(raw_path or ".").strip() or ".").expanduser()
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    return candidate.resolve(strict=False)


def _ensure_allowed_write_path(target: Path, allowed_roots: Sequence[Path]) -> Path:
    resolved = target.resolve(strict=False)
    for root in allowed_roots:
        try:
            root_res = Path(root).expanduser().resolve(strict=False)
            if resolved.is_relative_to(root_res):
                return resolved
        except Exception:
            continue
    allowed_str = ", ".join(str(Path(r).resolve(strict=False)) for r in allowed_roots)
    raise PermissionError(
        f"write_file denied: '{resolved}' is outside allowed directories ({allowed_str})."
    )


def build_default_tool_map(
    *,
    base_dir: Optional[Path] = None,
    allowed_write_roots: Optional[Sequence[Path]] = None,
    jarvis_tool_registry: Optional[Mapping[str, Callable[..., Any]]] = None,
    enable_browser: bool = False,
    enable_uia: bool = False,
    enable_vision: bool = False,
    browser_headless: bool = False,
    browser_profile_mode: Optional[str] = None,
    browser_manager: Optional[Any] = None,
    uia_desktop_factory: Optional[Callable[[], Any]] = None,
    vision_manager: Optional[Any] = None,
    vision_interactions_client: Optional[Any] = None,
    vision_sct_factory: Optional[Callable[[], Any]] = None,
    vision_window_finder: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
    vision_foreground_checker: Optional[Callable[[Mapping[str, Any]], bool]] = None,
    vision_click_fn: Optional[Callable[[int, int, str, bool], None]] = None,
) -> Dict[str, Callable[..., Any]]:
    """Build the default TaskRunner tool registry with optional browser, UIA & vision adapters."""
    eff_base = Path(base_dir).expanduser().resolve() if base_dir is not None else Path.cwd().resolve()
    if allowed_write_roots is not None:
        eff_roots: Tuple[Path, ...] = tuple(Path(r).expanduser().resolve() for r in allowed_write_roots)
    else:
        eff_roots = (eff_base, paths.APP_DIR.resolve(), paths.DATA_DIR.resolve())

    def list_directory(path: str = ".") -> Dict[str, Any]:
        """List files and subdirectories inside the given directory path."""
        target = _resolve_path(path, eff_base)
        if not target.exists():
            return {"ok": False, "path": str(target), "error": "Directory does not exist."}
        if not target.is_dir():
            return {"ok": False, "path": str(target), "error": "Path is not a directory."}

        entries: List[Dict[str, Any]] = []
        children = sorted(
            target.iterdir(),
            key=lambda p: (0 if p.is_dir() else 1, p.name.lower()),
        )
        truncated = len(children) > _MAX_LIST_ENTRIES
        for child in children[:_MAX_LIST_ENTRIES]:
            info: Dict[str, Any] = {
                "name": child.name,
                "type": "dir" if child.is_dir() else "file",
            }
            if child.is_file():
                try:
                    info["size"] = child.stat().st_size
                except OSError:
                    info["size"] = -1
            entries.append(info)
        return {
            "ok": True,
            "path": str(target),
            "count": len(entries),
            "entries": entries,
            "truncated": truncated,
        }

    def read_file(path: str, max_chars: int = 20000) -> Dict[str, Any]:
        """Read UTF-8 text from a file path, truncated to max_chars."""
        target = _resolve_path(path, eff_base)
        if not target.exists():
            return {"ok": False, "path": str(target), "error": "File does not exist."}
        if not target.is_file():
            return {"ok": False, "path": str(target), "error": "Path is not a file."}

        limit = max(1, min(int(max_chars or 20000), _MAX_READ_CHARS_LIMIT))
        text = target.read_text(encoding="utf-8", errors="replace")
        truncated = len(text) > limit
        return {
            "ok": True,
            "path": str(target),
            "content": text[:limit],
            "truncated": truncated,
            "total_chars": len(text),
        }

    def search_files(root: str = ".", pattern: str = "*") -> Dict[str, Any]:
        """Recursively search files under root matching a glob pattern."""
        root_path = _resolve_path(root, eff_base)
        if not root_path.exists():
            return {"ok": False, "root": str(root_path), "pattern": pattern, "error": "Root directory does not exist."}
        if not root_path.is_dir():
            return {"ok": False, "root": str(root_path), "pattern": pattern, "error": "Root path is not a directory."}

        pat = str(pattern or "*").strip() or "*"
        norm_pat = pat.replace("\\", "/")
        use_rel_match = "/" in norm_pat or "**" in norm_pat
        matches: List[str] = []
        truncated = False

        for dirpath, dirnames, filenames in os.walk(root_path):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_SEARCH_DIRS)
            cur_dir = Path(dirpath)
            for fname in sorted(filenames):
                full = cur_dir / fname
                try:
                    rel = full.relative_to(root_path).as_posix()
                except ValueError:
                    rel = full.as_posix()
                matched = fnmatch.fnmatch(rel, norm_pat) if use_rel_match else fnmatch.fnmatch(fname, pat)
                if not matched:
                    continue
                matches.append(str(full))
                if len(matches) >= _MAX_SEARCH_MATCHES:
                    truncated = True
                    break
            if truncated:
                break

        return {
            "ok": True,
            "root": str(root_path),
            "pattern": pat,
            "count": len(matches),
            "matches": matches,
            "truncated": truncated,
        }

    def write_file(path: str, content: str) -> Dict[str, Any]:
        """Write UTF-8 text content to a file inside allowed workspace/data directories."""
        raw_target = _resolve_path(path, eff_base)
        target = _ensure_allowed_write_path(raw_target, eff_roots)
        target.parent.mkdir(parents=True, exist_ok=True)
        text = str(content if content is not None else "")
        encoded = text.encode("utf-8")
        tmp_path = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
        tmp_path.write_bytes(encoded)
        os.replace(tmp_path, target)
        return {
            "ok": True,
            "path": str(target),
            "bytes_written": len(encoded),
        }

    def run_shell_command(command: str, timeout: int = 30) -> Dict[str, Any]:
        """Execute a shell command (PowerShell on Windows) with a bounded timeout."""
        cmd_text = str(command or "").strip()
        if not cmd_text:
            return {"ok": False, "returncode": -1, "stdout": "", "stderr": "Empty command."}
        eff_timeout = max(1, min(int(timeout or 30), 120))
        try:
            if sys.platform == "win32":
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", cmd_text],
                    cwd=str(eff_base),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=eff_timeout,
                    creationflags=_CREATE_NO_WINDOW,
                )
            else:
                proc = subprocess.run(
                    cmd_text,
                    shell=True,
                    cwd=str(eff_base),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=eff_timeout,
                )
            stdout = redact_secrets(proc.stdout or "")
            stderr = redact_secrets(proc.stderr or "")
            return {
                "ok": proc.returncode == 0,
                "returncode": int(proc.returncode),
                "stdout": stdout[:_MAX_SHELL_OUTPUT_CHARS],
                "stderr": stderr[:_MAX_SHELL_OUTPUT_CHARS],
            }
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "returncode": -1,
                "stdout": "",
                "stderr": f"Command timed out after {eff_timeout}s.",
            }

    tool_map: Dict[str, Callable[..., Any]] = {
        "list_directory": list_directory,
        "read_file": read_file,
        "search_files": search_files,
        "write_file": write_file,
        "run_shell_command": run_shell_command,
    }
    if enable_browser:
        from jarvis.engine.browser_mcp import PlaywrightMCPManager, build_browser_tool_map

        mgr = (
            browser_manager
            if browser_manager is not None
            else PlaywrightMCPManager(headless=browser_headless, profile_mode=browser_profile_mode)
        )
        tool_map.update(build_browser_tool_map(mgr))
    if enable_uia:
        from jarvis.engine.uia_tools import build_uia_tool_map

        tool_map.update(build_uia_tool_map(desktop_factory=uia_desktop_factory))
    if enable_vision:
        from jarvis.engine.vision_tools import build_vision_tool_map

        tool_map.update(
            build_vision_tool_map(
                manager=vision_manager,
                interactions_client=vision_interactions_client,
                sct_factory=vision_sct_factory,
                window_finder=vision_window_finder,
                foreground_checker=vision_foreground_checker,
                click_fn=vision_click_fn,
            )
        )
    if jarvis_tool_registry:
        for name, fn in jarvis_tool_registry.items():
            if name not in tool_map and callable(fn):
                tool_map[name] = fn
    return tool_map


class CliPermissionBroker(PermissionBroker):
    """CLI-safe PermissionBroker that never hangs waiting for a closed HUD.

    - ``AUTO_ALLOW`` tools always run immediately.
    - ``CONFIRM`` tools (such as workspace-restricted ``write_file``) are approved
      automatically when ``auto_approve_safe=True``, otherwise prompted on TTY stdin
      (or denied fail-closed when non-interactive).
    - ``HIGH_RISK`` tools (such as ``run_shell_command``) are NEVER auto-approved by
      ``--auto-approve-safe``; they require explicit interactive confirmation or
      fail closed when non-interactive.
    """

    def __init__(
        self,
        *,
        auto_approve_safe: bool = False,
        autonomy_mode: Optional[str] = None,
        interactive: Optional[bool] = None,
        input_fn: Optional[Callable[[str], str]] = None,
        output_fn: Optional[Callable[[str], None]] = None,
        audit_log_path: Optional[Path] = None,
    ) -> None:
        super().__init__(
            audit_log_path=audit_log_path,
            hud_connected_fn=lambda: False,
            voice_active_fn=lambda: False,
        )
        self.auto_approve_safe = bool(auto_approve_safe)
        self.autonomy_mode: Optional[str] = (
            normalize_autonomy_mode(autonomy_mode, strict_validation=True)
            if autonomy_mode is not None
            else None
        )
        self._interactive = (
            bool(sys.stdin is not None and sys.stdin.isatty())
            if interactive is None
            else bool(interactive)
        )
        self._input_fn = input_fn or input
        self._output_fn = output_fn or (
            lambda msg: print(msg, file=sys.stderr, flush=True) if sys.stderr is not None else None
        )

    def _decide(self, tool_name: str, args: Optional[Dict[str, Any]], task_id: Optional[str]) -> ApprovalDecision:
        name = str(tool_name or "").strip()
        arg_map = dict(args) if isinstance(args, dict) else {}
        base_tier = classify_tool(name, arg_map)
        target = extract_target(name, arg_map)
        question = format_confirmation_prompt(name, arg_map)
        eff_task_id = self._effective_task_id(task_id)

        if self.autonomy_mode is not None:
            tier, eff_reason = evaluate_effective_tier(name, arg_map, autonomy_mode=self.autonomy_mode)
            if tier == AUTO_ALLOW:
                req_id = ""
                src = "auto"
                if base_tier != AUTO_ALLOW:
                    req_id = f"cli_{secrets.token_urlsafe(8)}"
                    src = eff_reason
                    self._write_audit_entry(
                        tool_name=name,
                        tier=base_tier,
                        target=target,
                        approved=True,
                        reason=eff_reason,
                        request_id=req_id,
                        source=src,
                        task_id=eff_task_id,
                    )
                return ApprovalDecision(
                    approved=True,
                    tier=base_tier,
                    tool_name=name,
                    target=target,
                    question=question,
                    request_id=req_id,
                    reason=eff_reason,
                    source=src,
                )
        else:
            tier = base_tier

        if tier == AUTO_ALLOW:
            return ApprovalDecision(
                approved=True,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id="",
                reason="auto_allow",
                source="auto",
            )

        if tier == CONFIRM and self.auto_approve_safe:
            req_id = f"cli_{secrets.token_urlsafe(8)}"
            self._write_audit_entry(
                tool_name=name,
                tier=tier,
                target=target,
                approved=True,
                reason="auto_approve_safe",
                request_id=req_id,
                source="cli_auto_approve_safe",
                task_id=eff_task_id,
            )
            return ApprovalDecision(
                approved=True,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=req_id,
                reason="auto_approve_safe",
                source="cli_auto_approve_safe",
            )

        if not self._interactive:
            req_id = f"cli_{secrets.token_urlsafe(8)}"
            self._write_audit_entry(
                tool_name=name,
                tier=tier,
                target=target,
                approved=False,
                reason="no_interactive_cli",
                request_id=req_id,
                source="cli_non_interactive",
                task_id=eff_task_id,
            )
            return ApprovalDecision(
                approved=False,
                tier=tier,
                tool_name=name,
                target=target,
                question=question,
                request_id=req_id,
                reason="no_interactive_cli",
                source="cli_non_interactive",
            )

        prompt_hint = " [type 'approve' to run / Enter to deny]: " if tier == HIGH_RISK else " [y/N]: "
        try:
            self._output_fn(f"[APPROVAL REQUIRED ({tier})] {question}")
            reply = str(self._input_fn(prompt_hint) or "").strip().lower()
        except (EOFError, KeyboardInterrupt):
            reply = ""

        approved = reply == "approve" if tier == HIGH_RISK else reply in ("y", "yes", "approve")
        reason = "cli_approved" if approved else "cli_denied"
        req_id = f"cli_{secrets.token_urlsafe(8)}"
        self._write_audit_entry(
            tool_name=name,
            tier=tier,
            target=target,
            approved=approved,
            reason=reason,
            request_id=req_id,
            source="cli_prompt",
            task_id=eff_task_id,
        )
        return ApprovalDecision(
            approved=approved,
            tier=tier,
            tool_name=name,
            target=target,
            question=question,
            request_id=req_id,
            reason=reason,
            source="cli_prompt",
        )

    def request_approval_sync(
        self,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        task_id: Optional[str] = None,
    ) -> ApprovalDecision:
        return self._decide(tool_name, args, task_id)

    async def request_approval(
        self,
        tool_name: str,
        args: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        task_id: Optional[str] = None,
    ) -> ApprovalDecision:
        return self._decide(tool_name, args, task_id)


__all__ = [
    "BUILTIN_SAFE_READ_TOOLS",
    "BUILTIN_GATED_WRITE_TOOLS",
    "BUILTIN_TOOL_NAMES",
    "BROWSER_MUTATION_TOOLS",
    "UIA_MUTATION_TOOLS",
    "VISION_SAFE_READ_TOOLS",
    "VISION_MUTATION_TOOLS",
    "ALL_MUTATION_TOOLS",
    "CliPermissionBroker",
    "build_default_tool_map",
]
