"""Unit tests for guard hardening (contract §8).

Uses synthetic files and mocked ASR responses only.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import transcript_segments  # noqa: E402


# ── Step 1: body-only count_timestamped_lines (contract §8.1) ────────


def test_count_timestamped_lines_ignores_header_before_separator() -> None:
    text = (
        "# Meetcap Transcript\n"
        "Date: 2026-01-01 10:00\n"
        "File: x\n"
        "[00:00 → 00:01] y.wav\n"
        "Model: medium (cpu/int8)\n"
        "Language: en (100.0%)\n"
        "Duration: 600.0s\n"
        "\n"
        "---\n"
        "\n"
        "No speech detected: 600.0s of audio, 0.0s of speech after VAD.\n"
    )
    assert transcript_segments.count_timestamped_lines(text) == 0


def test_count_timestamped_lines_ignores_header_but_counts_body() -> None:
    text = (
        "# Meetcap Transcript\n"
        "File: x\n"
        "[00:00 → 00:01] y.wav\n"
        "---\n"
        "[00:00 → 00:02] real line one\n"
        "---\n"
        "[00:02 → 00:04] real line two\n"
    )
    assert transcript_segments.count_timestamped_lines(text) == 2


def test_pin_count_timestamped_lines_no_separator_counts_all() -> None:
    text = (
        "[00:00 → 00:02] first\n"
        "not a timestamp\n"
        "[1:02:03 → 1:02:05] second\n"
    )
    assert transcript_segments.count_timestamped_lines(text) == 2
