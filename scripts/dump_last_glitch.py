"""CLI utility to dump the last 2 minutes of Jarvis's Flight Recorder trace.

Usage:
    python scripts/dump_last_glitch.py
    python scripts/dump_last_glitch.py --minutes 5
    python scripts/dump_last_glitch.py --turn turn_a1b2c3d4e5
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from jarvis.core import paths


def _default_flight_path() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR", "").strip()
    if override:
        return Path(override) / "flight_recorder.jsonl"
    return paths.DATA_DIR / "flight_recorder.jsonl"


def _parse_epoch(entry: Dict[str, Any]) -> Optional[float]:
    ep = entry.get("epoch")
    if isinstance(ep, (int, float)):
        return float(ep)
    raw_ts = str(entry.get("ts") or "").strip()
    if not raw_ts:
        return None
    try:
        return datetime.fromisoformat(raw_ts).timestamp()
    except ValueError:
        return None


def load_recent_events(
    log_path: Path,
    *,
    minutes: float = 2.0,
    now_epoch: Optional[float] = None,
    turn_id: str = "",
    include_all: bool = False,
) -> List[Dict[str, Any]]:
    """Read and filter recent JSONL entries from `log_path` and any rotated backups."""
    files: List[Path] = []
    backups: List[Tuple[int, Path]] = []
    for cand in log_path.parent.glob(f"{log_path.name}.*"):
        suffix = cand.name[len(log_path.name) + 1 :]
        if suffix.isdigit():
            backups.append((int(suffix), cand))
    backups.sort(key=lambda item: item[0], reverse=True)
    for _, bpath in backups:
        files.append(bpath)
    if log_path.exists():
        files.append(log_path)
    if not files:
        return []

    cutoff = 0.0 if include_all else ((time.time() if now_epoch is None else float(now_epoch)) - max(0.0, float(minutes)) * 60.0)
    want_turn = str(turn_id or "").strip()

    events: List[Dict[str, Any]] = []
    for fpath in files:
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            if want_turn and str(rec.get("turn_id") or "") != want_turn:
                continue
            if not include_all:
                ep = _parse_epoch(rec)
                if ep is not None and ep < cutoff:
                    continue
            events.append(rec)
    return events


def format_event_line(rec: Dict[str, Any]) -> str:
    """Format one Flight Recorder JSONL record as a compact readable trace line."""
    raw_ts = str(rec.get("ts") or "")
    short_ts = raw_ts[11:23] if len(raw_ts) >= 23 else (raw_ts or "??:??:??")
    tid = str(rec.get("turn_id") or "turn_unscoped")
    ev = str(rec.get("event") or "unknown")

    if ev == "stt_transcript":
        raw_t = repr(rec.get("raw_text", ""))
        rms = rec.get("audio_rms")
        conf = rec.get("confidence")
        drop = rec.get("dropped_reason")
        src = rec.get("source") or "stt"
        meta = []
        if rms is not None:
            meta.append(f"rms={rms}")
        if conf is not None:
            meta.append(f"conf={conf}")
        state = f"DROPPED({drop})" if drop else "ACCEPTED"
        meta_s = (" " + " ".join(meta)) if meta else ""
        return f"[{short_ts}] [{tid}] STT({src}) {state}{meta_s} raw={raw_t}"

    if ev == "gesture_event":
        gest = rec.get("gesture", "")
        conf = rec.get("confidence")
        status = "ACCEPTED" if rec.get("accepted") else f"DEBOUNCED({rec.get('reason') or 'unstable'})"
        act = rec.get("action") or ""
        mode = rec.get("mode") or ""
        parts = [f"gesture={gest}", status]
        if conf is not None:
            parts.append(f"conf={conf}")
        if mode:
            parts.append(f"mode={mode}")
        if act:
            parts.append(f"action={act!r}")
        return f"[{short_ts}] [{tid}] GESTURE " + " ".join(parts)

    if ev == "llm_tool_call":
        tool = rec.get("tool", "")
        args = json.dumps(rec.get("args") or {}, ensure_ascii=False)
        src = rec.get("source") or "llm"
        return f"[{short_ts}] [{tid}] TOOL_CALL({src}) {tool}({args})"

    if ev == "permission_decision":
        tool = rec.get("tool", "")
        tier = rec.get("tier", "")
        dec = "APPROVED" if rec.get("approved") else "DENIED"
        src = rec.get("source", "")
        rsn = rec.get("reason", "")
        return f"[{short_ts}] [{tid}] PERMISSION {dec} tool={tool} tier={tier} source={src} reason={rsn}"

    if ev == "tool_result":
        tool = rec.get("tool", "")
        st = rec.get("status", "")
        ms = rec.get("duration_ms", 0)
        err = rec.get("error")
        err_part = f" error={err!r}" if err else ""
        return f"[{short_ts}] [{tid}] TOOL_RESULT {tool} status={st} duration={ms}ms{err_part}"

    if ev == "tts_output":
        eng = rec.get("engine") or "tts"
        txt = repr(rec.get("text", ""))
        return f"[{short_ts}] [{tid}] TTS({eng}) {txt}"

    rest = {k: v for k, v in rec.items() if k not in ("ts", "epoch", "turn_id", "event")}
    return f"[{short_ts}] [{tid}] {ev.upper()} {json.dumps(rest, ensure_ascii=False)}"


def format_glitch_report(
    events: List[Dict[str, Any]],
    *,
    log_path: Path,
    minutes: float,
    include_all: bool = False,
) -> str:
    window_desc = "all recorded events" if include_all else f"last {minutes:g} minute(s)"
    header = [
        f"=== JARVIS FLIGHT RECORDER ({window_desc}) ===",
        f"Source: {log_path}",
        f"Events: {len(events)}",
    ]
    if not events:
        header.append("(No flight recorder events found in this time window.)")
        return "\n".join(header)
    lines = header + ["-" * 60] + [format_event_line(ev) for ev in events]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Dump the last 2 minutes of Jarvis Flight Recorder traces in readable format."
    )
    parser.add_argument(
        "-m",
        "--minutes",
        type=float,
        default=2.0,
        help="Lookback window in minutes (default: 2.0).",
    )
    parser.add_argument(
        "-f",
        "--file",
        type=str,
        default="",
        help="Explicit path to flight_recorder.jsonl (defaults to JARVIS_DATA_DIR/flight_recorder.jsonl).",
    )
    parser.add_argument(
        "-t",
        "--turn",
        type=str,
        default="",
        help="Filter to a single turn_id.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Print all entries in the flight recorder instead of filtering by time.",
    )
    parser.add_argument(
        "--tail",
        type=int,
        default=0,
        help="Limit output to the last N matching events.",
    )

    args = parser.parse_args(argv)
    log_path = Path(args.file).expanduser() if args.file.strip() else _default_flight_path()
    events = load_recent_events(
        log_path,
        minutes=args.minutes,
        turn_id=args.turn,
        include_all=args.all,
    )
    if args.tail and args.tail > 0:
        events = events[-args.tail :]
    print(format_glitch_report(events, log_path=log_path, minutes=args.minutes, include_all=args.all))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
