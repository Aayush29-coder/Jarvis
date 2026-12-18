"""Deterministic STT transcript and audio-energy hallucination filter for Jarvis.

Filters out silence hallucinations (e.g., 'Thank you.', 'you', 'MBC', '...'),
bracketed Whisper tags, single stray noise/filler words, ultra-short fragments,
and low-energy / low-confidence audio BEFORE reaching Tier-0 or any LLM.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Optional

import numpy as np

MIN_PEAK_FRAME_RMS = 0.008
MIN_WHOLE_AUDIO_RMS = 0.003

_TAG_ONLY_RE = re.compile(r"^\s*(?:\[[^\]]{1,60}\]|\([^)]{1,60}\)|\*[^*]{1,40}\*)\s*$")
_NON_ENGLISH_SCRIPT_RE = re.compile(
    r"[\u1100-\u11FF\u3130-\u318F\uAC00-\uD7AF"  # Hangul
    r"\u3040-\u30FF\u4E00-\u9FFF"                 # CJK / Kana
    r"\u0400-\u04FF"                              # Cyrillic
    r"\u0600-\u06FF]"                             # Arabic
)
_SUBTITLE_PREFIX_RE = re.compile(
    r"^(?:subtitles?\s+by|captioned\s+by|translated\s+by|transcribed\s+by|amara\.org)\b",
    re.IGNORECASE,
)

# Full-utterance Whisper/YouTube silence hallucinations (normalized lowercase, stripped punctuation)
_EXACT_HALLUCINATIONS = frozenset({
    "thank you",
    "thank you very much",
    "thank you so much",
    "thanks",
    "thanks a lot",
    "thanks for watching",
    "thank you for watching",
    "thank you for watching this video",
    "thanks for listening",
    "thank you for listening",
    "please subscribe",
    "like and subscribe",
    "see you next time",
    "see you in the next video",
    "subtitles by",
    "captioned by",
    "amara org",
    "amara",
    "mbc",
    "mbc news",
    "kbs",
    "sbs",
    "you",
    "bye",
    "bye bye",
    "good bye",
    "music",
    "applause",
    "silence",
    "blank audio",
    "inaudible",
})

# Single-word noise/filler/article hallucinations when spoken/emitted completely alone
_SINGLE_STRAY_WORDS = frozenset({
    "uh",
    "uhh",
    "uhhh",
    "um",
    "umm",
    "ummm",
    "hmm",
    "hm",
    "hmmm",
    "mm",
    "mmm",
    "mhm",
    "ah",
    "ahh",
    "eh",
    "oh",
    "ooh",
    "er",
    "erm",
    "huh",
    "ha",
    "hah",
    "shh",
    "tsk",
    "la",
    "the",
    "a",
    "an",
    "it",
    "is",
    "to",
    "of",
    "in",
    "on",
    "at",
    "so",
    "and",
    "or",
    "but",
    "my",
    "i",
    "me",
    "we",
    "he",
    "she",
    "they",
    "uh-huh",
    "mm-hmm",
})

# Valid short control / approval / greeting words that MUST NOT be dropped
_ALLOWED_SHORT_WORDS = frozenset({
    "yes",
    "yeah",
    "yep",
    "no",
    "nope",
    "deny",
    "reject",
    "cancel",
    "stop",
    "approve",
    "approved",
    "confirm",
    "wake",
    "sleep",
    "mute",
    "unmute",
    "pause",
    "resume",
    "hi",
    "hey",
    "hello",
    "help",
    "status",
    "goodbye",
})


@dataclass(frozen=True)
class STTFilterResult:
    text: str
    raw_text: str
    dropped_reason: Optional[str] = None

    @property
    def accepted(self) -> bool:
        return bool(self.text) and self.dropped_reason is None


def compute_audio_energy_metrics(audio: np.ndarray, sample_rate: int = 16000) -> tuple[float, float]:
    """Return (overall_rms, peak_frame_rms) for a 1D float32 audio array."""
    if audio is None:
        return 0.0, 0.0
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return 0.0, 0.0
    overall_rms = float(np.sqrt(np.mean(arr * arr)))
    frame_len = max(160, int(sample_rate * 0.1))  # 100ms frames
    if arr.size <= frame_len:
        return overall_rms, overall_rms
    usable = (arr.size // frame_len) * frame_len
    frames = arr[:usable].reshape(-1, frame_len)
    frame_rms = np.sqrt(np.mean(frames * frames, axis=1))
    peak_frame_rms = float(np.max(frame_rms)) if frame_rms.size else overall_rms
    return overall_rms, peak_frame_rms


def _normalize_for_hallucination_check(text: str) -> str:
    s = str(text or "").strip().lower().replace("\u2019", "'").replace("`", "'")
    s = re.sub(r"[^a-z0-9'\-\s]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def filter_stt_transcript(
    raw_text: str,
    *,
    audio_rms: Optional[float] = None,
    peak_rms: Optional[float] = None,
    no_speech_prob: Optional[float] = None,
    avg_logprob: Optional[float] = None,
    compression_ratio: Optional[float] = None,
    language: str = "en",
    min_peak_rms: float = MIN_PEAK_FRAME_RMS,
) -> STTFilterResult:
    """Validate an STT transcript and drop hallucinations, noise, or low-energy audio."""
    raw = str(raw_text or "")
    stripped = raw.strip()

    if not stripped:
        return STTFilterResult(text="", raw_text=raw, dropped_reason="blank")

    if peak_rms is not None and float(peak_rms) < min_peak_rms:
        return STTFilterResult(text="", raw_text=raw, dropped_reason="low_energy")

    if audio_rms is not None and peak_rms is None and float(audio_rms) < MIN_WHOLE_AUDIO_RMS:
        return STTFilterResult(text="", raw_text=raw, dropped_reason="low_energy")

    if compression_ratio is not None and float(compression_ratio) > 2.6:
        return STTFilterResult(text="", raw_text=raw, dropped_reason="low_confidence_compression")

    if (
        no_speech_prob is not None
        and float(no_speech_prob) > 0.75
        and (avg_logprob is None or float(avg_logprob) < -1.0)
    ):
        return STTFilterResult(text="", raw_text=raw, dropped_reason="low_confidence_no_speech")

    if _TAG_ONLY_RE.match(stripped):
        return STTFilterResult(text="", raw_text=raw, dropped_reason="non_speech_tag")

    if language.lower().startswith("en") and _NON_ENGLISH_SCRIPT_RE.search(stripped):
        # Drop non-Latin hallucination scripts (e.g. "MBC 뉴스", CJK YouTube outros) on .en STT
        ascii_alnum = re.sub(r"[^A-Za-z0-9]", "", stripped)
        if len(ascii_alnum) < 4:
            return STTFilterResult(text="", raw_text=raw, dropped_reason="non_english_hallucination")

    alnum_only = re.sub(r"[^A-Za-z0-9]", "", stripped)
    if not alnum_only:
        return STTFilterResult(text="", raw_text=raw, dropped_reason="punctuation_only")

    norm = _normalize_for_hallucination_check(stripped)
    if not norm:
        return STTFilterResult(text="", raw_text=raw, dropped_reason="punctuation_only")

    if norm in _ALLOWED_SHORT_WORDS:
        return STTFilterResult(text=stripped, raw_text=raw, dropped_reason=None)

    if len(alnum_only) <= 1:
        return STTFilterResult(text="", raw_text=raw, dropped_reason="ultra_short")

    if _SUBTITLE_PREFIX_RE.match(norm):
        return STTFilterResult(text="", raw_text=raw, dropped_reason="whisper_hallucination")

    if norm in _EXACT_HALLUCINATIONS:
        return STTFilterResult(text="", raw_text=raw, dropped_reason="whisper_hallucination")

    words = norm.split()
    if len(words) == 1 and words[0] in _SINGLE_STRAY_WORDS:
        return STTFilterResult(text="", raw_text=raw, dropped_reason="single_noise_word")

    # Repeated single-word or hallucination loops ("you you you", "thank you thank you", "the the")
    if len(words) >= 2 and len(set(words)) == 1:
        w = words[0]
        if w in _SINGLE_STRAY_WORDS or w in _EXACT_HALLUCINATIONS or len(w) <= 3:
            return STTFilterResult(text="", raw_text=raw, dropped_reason="repeated_hallucination")

    if len(words) >= 4 and len(words) % 2 == 0:
        half = " ".join(words[:2])
        if norm == " ".join([half] * (len(words) // 2)) and half in _EXACT_HALLUCINATIONS:
            return STTFilterResult(text="", raw_text=raw, dropped_reason="repeated_hallucination")

    # Collapse repeated non-speech characters like "aaaaaaa" / "mmmmmm"
    if len(words) == 1 and len(set(words[0])) == 1 and len(words[0]) >= 2:
        return STTFilterResult(text="", raw_text=raw, dropped_reason="single_noise_word")

    return STTFilterResult(text=stripped, raw_text=raw, dropped_reason=None)


__all__ = [
    "MIN_PEAK_FRAME_RMS",
    "MIN_WHOLE_AUDIO_RMS",
    "STTFilterResult",
    "compute_audio_energy_metrics",
    "filter_stt_transcript",
]
