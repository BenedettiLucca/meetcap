"""Shared transcript writer path: aggregate whisper segments into readable spans.

Used by both transcription writer paths in meetcap.py (router JSON and local
faster-whisper) so the `[MM:SS → MM:SS] text` line format and merge policy stay
in one place. Aggregation happens at export time only; the exporter consumes the
.txt as-is.
"""

from collections.abc import Iterable, Mapping
import math
import re

_TS_PART = r"(?:[0-9]+:[0-9]{2}:[0-9]{2}|[0-9]+:[0-9]{2})"
TIMESTAMPED_LINE_RE = re.compile(rf"^\[{_TS_PART} → {_TS_PART}\] .*\S.*$")


def count_timestamped_lines(text: str) -> int:
    """Count raw timestamped lines in the body (after the first '---' separator).

    When text contains no '---' line, all lines are counted so body-only inputs
    such as formatted segment lines still work.
    """
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.strip() == "---":
            lines = lines[idx + 1 :]
            break
    return sum(1 for line in lines if TIMESTAMPED_LINE_RE.match(line))


def _validate_time_field(seg: Mapping, field: str, idx: int) -> float:
    if field not in seg:
        raise ValueError(f"segment[{idx}]: missing key '{field}'")
    value = seg[field]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"segment[{idx}]: '{field}' must be a real number, got {type(value).__name__}"
        )
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"segment[{idx}]: '{field}' must be finite") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"segment[{idx}]: '{field}' must be finite")
    if numeric < 0:
        raise ValueError(f"segment[{idx}]: '{field}' must be >= 0")
    return numeric


def validate_segments(segments) -> list[dict]:
    """Validate raw ASR segments, dropping whitespace-only entries.

    Each element must be a Mapping with finite non-negative real numbers
    (int/float, not bool) for 'start' and 'end' (end >= start), and a str
    'text'. Elements whose stripped text is empty are dropped. Preserves input
    order and returns [{'start': float, 'end': float, 'text': str}].
    """
    if isinstance(segments, (str, bytes, bytearray, Mapping)) or not isinstance(
        segments, Iterable
    ):
        raise ValueError(
            f"segments must be an iterable of mappings, got {type(segments).__name__}"
        )

    validated: list[dict] = []
    for idx, seg in enumerate(segments):
        if not isinstance(seg, Mapping):
            raise ValueError(
                f"segment[{idx}]: expected mapping, got {type(seg).__name__}"
            )
        start = _validate_time_field(seg, "start", idx)
        end = _validate_time_field(seg, "end", idx)
        if end < start:
            raise ValueError(f"segment[{idx}]: 'end' must be >= 'start'")
        if "text" not in seg:
            raise ValueError(f"segment[{idx}]: missing key 'text'")
        text = seg["text"]
        if not isinstance(text, str):
            raise ValueError(
                f"segment[{idx}]: 'text' must be str, got {type(text).__name__}"
            )
        stripped = text.strip()
        if not stripped:
            continue
        validated.append({"start": start, "end": end, "text": stripped})
    return validated


def aggregate_segments(segments: list[dict], gap_s: float = 0.5) -> list[dict]:
    """Merge contiguous whisper segments into sentence/turn-sized spans.

    Merge when next["start"] - prev["end"] < gap_s (overlaps, i.e. negative
    gaps, also merge). Each input: {"start": float, "end": float, "text": str}.
    Output keeps start of first and end of last; text = " ".join(stripped).
    No text may be lost or reordered.
    """
    out: list[dict] = []
    for seg in segments:
        if out and seg["start"] - out[-1]["end"] < gap_s:
            out[-1]["end"] = seg["end"]
            out[-1]["text"] = f"{out[-1]['text']} {seg['text'].strip()}"
        else:
            out.append({"start": seg["start"], "end": seg["end"], "text": seg["text"].strip()})
    return out


def _format_timestamp(seconds: float) -> str:
    """MM:SS under one hour, H:MM:SS at/over one hour (meetcap formatter semantics)."""
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def parse_timestamp(value: str) -> int:
    """Inverse of the formatter: 'MM:SS' (total minutes, any width), 'H:MM:SS' -> seconds.

    Two-part values treat the first field as TOTAL minutes, so '100:07' is
    1h 40m; three-part values are hours:minutes:seconds. Raises ValueError on
    anything that is not 2 or 3 numeric fields.
    """
    parts = value.split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        raise ValueError(f"invalid timestamp: {value!r}")
    total = 0
    for field in parts:
        total = total * 60 + int(field)
    return total


def format_transcript_lines(segments: list[dict], gap_s: float = 0.5) -> list[str]:
    """Aggregate segments and emit the `[start → end] text` transcript lines."""
    return [
        f"[{_format_timestamp(span['start'])} → {_format_timestamp(span['end'])}] {span['text']}"
        for span in aggregate_segments(segments, gap_s=gap_s)
    ]
