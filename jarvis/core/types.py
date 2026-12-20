"""Shared core types and constants extracted from main.py to prevent circular/double imports."""

from __future__ import annotations

from enum import IntEnum


class Priority(IntEnum):
    CRITICAL_INTERRUPT = 1
    USER_WAKE = 2
    PROACTIVE_ALERT = 3
    BACKGROUND = 4


MISSING_GEMINI_KEY_ERROR = (
    "Gemini API key is missing. Add your Gemini API key in Settings to use "
    "Cloud · Gemini mode, or switch to Local · Ollama."
)

__all__ = ["Priority", "MISSING_GEMINI_KEY_ERROR"]
