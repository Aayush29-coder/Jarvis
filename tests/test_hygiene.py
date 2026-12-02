"""Deploy-readiness hygiene guard against secrets, PII, deprecated models, and hardcoded paths."""

from pathlib import Path
import re

ROOT_DIR = Path(__file__).resolve().parent.parent

_FORBIDDEN_PATTERNS = [
    ("google_aiza_key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("google_aq_key", re.compile(r"AQ\.[A-Za-z0-9._-]{20,}")),
    ("deprecated_gemini_2_5", re.compile(r"gemini-2\.5-(?:flash-lite|flash|pro)")),
    ("hardcoded_drive_path", re.compile(r"(?i)(?:D:\\\\Jarvis|D:/Jarvis|C:\\\\Users\\\\)")),
    ("hardcoded_gpu_spec", re.compile(r"(?i)\bRTX\s*3050\b")),
]

_SKIP_DIRS = {"tests", ".venv", "venv", ".git", "__pycache__", "chroma_db", "chrome_profile", "models", ".agents", "scratch", "build", "dist"}
_SKIP_FILES = {"config.json", "memory.json", "macros.json", "settings.json", "mcp_servers.json"}


def test_no_secrets_pii_deprecated_models_or_hardcoded_paths() -> None:
    hits = []
    for p in sorted(ROOT_DIR.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT_DIR)
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if p.name in _SKIP_FILES:
            continue
        if p.suffix.lower() not in {".py", ".html", ".js"} and p.name != "default_procedures.json":
            continue

        for ln, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for label, pat in _FORBIDDEN_PATTERNS:
                if pat.search(line):
                    hits.append(f"{rel}:{ln} [{label}]")

    assert not hits, f"Hygiene violations found: {hits}"
