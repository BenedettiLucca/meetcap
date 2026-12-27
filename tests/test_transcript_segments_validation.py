"""Unit tests for transcript segment validation and completeness contracts."""
import math
import sys
import unittest
from pathlib import Path
from types import MappingProxyType

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import transcript_segments
import meetcap


class TimestampedLineRegexTests(unittest.TestCase):
    """TIMESTAMPED_LINE_RE matches format_transcript_lines output and rejects non-speech lines."""

    def test_correspondence_with_format_transcript_lines(self):
        cases = [
            # 0 s
            [{"start": 0.0, "end": 1.0, "text": "start"}],
            # 59:59 -> 60:00
            [{"start": 3599.0, "end": 3600.0, "text": "at the hour"}],
            # 60:00 (1 h)
            [{"start": 3600.0, "end": 3605.0, "text": "one hour"}],
            # 99:59 -> 100:00
            [{"start": 5999.0, "end": 6000.0, "text": "crossing 100 min"}],
            # 100:00
            [{"start": 6000.0, "end": 6007.0, "text": "past 100 min"}],
            # 12 h
            [{"start": 43200.0, "end": 43210.0, "text": "twelve hours"}],
            # multi-digit hours (100 h)
            [{"start": 360000.0, "end": 360005.0, "text": "hundred hours"}],
            # overlapping segments (merged by formatter)
            [
                {"start": 10.0, "end": 15.0, "text": "first"},
                {"start": 12.0, "end": 18.0, "text": "overlap"},
            ],
            # text with ], →, and non-ASCII
            [{"start": 5.0, "end": 9.0, "text": "café [nota] → ação 日本語"}],
        ]
        for segs in cases:
            lines = transcript_segments.format_transcript_lines(segs)
            self.assertGreaterEqual(len(lines), 1)
            for line in lines:
                with self.subTest(line=line):
                    self.assertIsNotNone(
                        transcript_segments.TIMESTAMPED_LINE_RE.match(line),
                        f"Expected TIMESTAMPED_LINE_RE to match {line!r}",
                    )

    def test_accepts_legacy_and_single_digit_minute_timestamps(self):
        for line in [
            "[0:00 → 0:05] single-digit minute",
            "[59:59 → 60:00] total minutes boundary",
            "[99:59 → 100:00] legacy 100 min",
            "[100:00 → 100:07] legacy wide minutes",
            "[1:39:00 → 1:39:05] hour form",
            "[12:00:00 → 12:00:05] two-digit hours",
            "[123:45:59 → 123:46:00] three-digit hours",
            "[00:00 → 00:01] text with ] and → and café",
        ]:
            with self.subTest(line=line):
                self.assertIsNotNone(transcript_segments.TIMESTAMPED_LINE_RE.match(line))

    def test_rejects_whitespace_only_silence_marker_and_malformed_lines(self):
        for line in [
            "[00:00 → 00:01] ",
            "[00:00 → 00:01]    ",
            "[00:00 → 00:01] \t  ",
            "[00:00 → 00:01]",
            "[00:00 → 00:01]nospace",
            " [00:00 → 00:01] leading space",
            "\t[00:00 → 00:01] leading tab",
            "No speech detected: 12.0s of audio, 0.0s of speech after VAD.",
            "---",
            "# Meetcap Transcript",
            "Hello world",
            "[00:00 -> 00:01] ascii arrow",
            "[00:5 → 00:10] one-digit seconds",
            "[1:5:00 → 1:06:00] one-digit hour-minutes",
            "[aa:bb → cc:dd] non-digits",
            "",
        ]:
            with self.subTest(line=line):
                self.assertIsNone(
                    transcript_segments.TIMESTAMPED_LINE_RE.match(line),
                    f"Expected TIMESTAMPED_LINE_RE NOT to match {line!r}",
                )


class CountTimestampedLinesTests(unittest.TestCase):
    """count_timestamped_lines counts raw matching lines without stripping."""

    def test_counts_only_raw_matching_lines(self):
        text = "\n".join([
            "# Meetcap Transcript",
            "Date: 2026-09-01 10:00",
            "---",
            "",
            "[00:00 → 00:02] First line",
            " [00:02 → 00:04] Indented should not count",
            "[00:04 → 00:06]    ",
            "[1:00:00 → 1:00:05] Second line",
            "No speech detected: 60.0s of audio, 0.0s of speech after VAD.",
        ])
        self.assertEqual(transcript_segments.count_timestamped_lines(text), 2)

    def test_returns_zero_for_empty_header_only_and_silence(self):
        self.assertEqual(transcript_segments.count_timestamped_lines(""), 0)
        self.assertEqual(
            transcript_segments.count_timestamped_lines("# Meetcap Transcript\n---\n\n"),
            0,
        )
        self.assertEqual(
            transcript_segments.count_timestamped_lines(
                "# Meetcap Transcript\n---\n\n"
                "No speech detected: 10.0s of audio, 0.0s of speech after VAD.\n"
            ),
            0,
        )


class ValidateSegmentsTests(unittest.TestCase):
    """validate_segments enforces segment schema, drops whitespace text, preserves order."""

    def test_accepts_valid_segments_normalizes_floats_and_strips_text(self):
        raw = [
            MappingProxyType({"start": 0, "end": 2, "text": "  hello world  "}),
            {"start": 1.5, "end": 3.5, "text": "overlap [x] → café"},
            {"start": 4.0, "end": 4.0, "text": "zero duration"},
        ]
        result = transcript_segments.validate_segments(raw)
        self.assertEqual(
            result,
            [
                {"start": 0.0, "end": 2.0, "text": "hello world"},
                {"start": 1.5, "end": 3.5, "text": "overlap [x] → café"},
                {"start": 4.0, "end": 4.0, "text": "zero duration"},
            ],
        )
        self.assertIs(type(result[0]["start"]), float)
        self.assertIs(type(result[0]["end"]), float)

    def test_drops_whitespace_only_segments_and_preserves_order(self):
        raw = [
            {"start": 0.0, "end": 1.0, "text": "   "},
            {"start": 1.0, "end": 2.0, "text": "first"},
            {"start": 2.0, "end": 3.0, "text": "\t\n"},
            {"start": 3.0, "end": 4.0, "text": "second"},
            {"start": 4.0, "end": 5.0, "text": ""},
        ]
        self.assertEqual(
            transcript_segments.validate_segments(raw),
            [
                {"start": 1.0, "end": 2.0, "text": "first"},
                {"start": 3.0, "end": 4.0, "text": "second"},
            ],
        )

    def test_empty_and_all_whitespace_return_empty_list(self):
        self.assertEqual(transcript_segments.validate_segments([]), [])
        self.assertEqual(
            transcript_segments.validate_segments([{"start": 0.0, "end": 1.0, "text": "  "}]),
            [],
        )

    def test_rejects_non_iterable_or_invalid_container(self):
        for bad in (None, 123, "not-a-list", b"bytes", {"start": 0.0, "end": 1.0, "text": "x"}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    transcript_segments.validate_segments(bad)

    def test_rejects_each_invalid_segment_shape_naming_first_index(self):
        secret = "CONFIDENTIAL_MEETING_TEXT"
        valid = {"start": 0.0, "end": 1.0, "text": secret}
        invalid_cases = [
            ("non_mapping", "not a mapping"),
            ("non_mapping_none", None),
            ("missing_start", {"end": 1.0, "text": secret}),
            ("missing_end", {"start": 0.0, "text": secret}),
            ("missing_text", {"start": 0.0, "end": 1.0}),
            ("non_numeric_start", {"start": "0.0", "end": 1.0, "text": secret}),
            ("non_numeric_end", {"start": 0.0, "end": None, "text": secret}),
            ("nan_start", {"start": math.nan, "end": 1.0, "text": secret}),
            ("nan_end", {"start": 0.0, "end": math.nan, "text": secret}),
            ("inf_start", {"start": math.inf, "end": math.inf, "text": secret}),
            ("neg_inf_end", {"start": 0.0, "end": -math.inf, "text": secret}),
            ("negative_start", {"start": -0.1, "end": 1.0, "text": secret}),
            ("negative_end", {"start": 0.0, "end": -1.0, "text": secret}),
            ("end_before_start", {"start": 2.0, "end": 1.5, "text": secret}),
            ("bool_start", {"start": False, "end": 1.0, "text": secret}),
            ("bool_end", {"start": 0.0, "end": True, "text": secret}),
            ("non_string_text_none", {"start": 0.0, "end": 1.0, "text": None}),
            ("non_string_text_int", {"start": 0.0, "end": 1.0, "text": 42}),
            ("invalid_time_with_empty_text", {"start": -1.0, "end": 1.0, "text": "   "}),
        ]
        for label, bad_seg in invalid_cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError) as ctx:
                    transcript_segments.validate_segments([valid, bad_seg])
                msg = str(ctx.exception)
                self.assertIn("1", msg, f"Expected failing index 1 in {msg!r}")
                self.assertNotIn(secret, msg, "Error message must not leak transcript text")


class TranscriptionContractConstantsTests(unittest.TestCase):
    """Contract §3 exports on meetcap: IncompleteTranscriptError and SILENCE_SPEECH_TOLERANCE_S."""

    def test_incomplete_transcript_error_is_runtime_error_subclass(self):
        self.assertTrue(issubclass(meetcap.IncompleteTranscriptError, RuntimeError))
        err = meetcap.IncompleteTranscriptError("0 valid segments")
        self.assertIsInstance(err, RuntimeError)

    def test_silence_speech_tolerance_constant(self):
        self.assertEqual(meetcap.SILENCE_SPEECH_TOLERANCE_S, 1.0)


if __name__ == "__main__":
    unittest.main()
