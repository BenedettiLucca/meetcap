"""Unit tests for transcript segment validation and completeness contracts."""
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import transcript_segments
import meetcap

_REAL_TRANSCRIBE_VIA_ROUTER = meetcap.transcribe_via_router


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
        for bad in (None, 123, "not-a-list", b"bytes", bytearray(b"ab"), bytearray(),
                    {"start": 0.0, "end": 1.0, "text": "x"}):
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


def _mock_urlopen_bytes(payload: bytes):
    resp = MagicMock()
    resp.read.return_value = payload
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class TranscribeViaRouterValidationTests(unittest.TestCase):
    """Step 3: transcribe_via_router validates before writing and preserves prior .txt."""

    def _call_router(self, wav_path: Path, payload: bytes):
        with patch("urllib.request.urlopen", return_value=_mock_urlopen_bytes(payload)):
            return _REAL_TRANSCRIBE_VIA_ROUTER(wav_path)

    def test_rejects_invalid_or_empty_responses_without_writing_or_clobbering(self):
        secret = "TOP_SECRET_ROUTER_TRANSCRIPT"
        prior_bytes = b"# Meetcap Transcript\n---\n\n[00:00 \xe2\x86\x92 00:05] prior valid\n"
        bad_payloads = [
            ("non_json", f"not json {secret}".encode()),
            ("non_mapping_list", json.dumps([{"start": 0, "end": 1, "text": secret}]).encode()),
            ("non_mapping_string", json.dumps(secret).encode()),
            ("text_only_missing_segments", json.dumps({"text": secret}).encode()),
            ("empty_segments", json.dumps({"text": secret, "segments": []}).encode()),
            (
                "whitespace_only_segments",
                json.dumps({"segments": [{"start": 0.0, "end": 1.0, "text": "   "}]}).encode(),
            ),
            (
                "malformed_segment_end_before_start",
                json.dumps(
                    {
                        "segments": [
                            {"start": 0.0, "end": 1.0, "text": secret},
                            {"start": 2.0, "end": 1.0, "text": secret},
                        ]
                    }
                ).encode(),
            ),
        ]
        for label, payload in bad_payloads:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    wav = Path(tmp) / "meeting.wav"
                    wav.write_bytes(b"\x00" * 64)
                    txt = wav.with_suffix(".txt")
                    tmp_file = wav.with_suffix(".tmp")

                    with self.assertRaises(meetcap.IncompleteTranscriptError) as ctx:
                        self._call_router(wav, payload)
                    self.assertNotIn(secret, str(ctx.exception))
                    self.assertFalse(txt.exists())
                    self.assertFalse(tmp_file.exists())

                    # Existing valid .txt must stay byte-identical
                    txt.write_bytes(prior_bytes)
                    with self.assertRaises(meetcap.IncompleteTranscriptError):
                        self._call_router(wav, payload)
                    self.assertEqual(txt.read_bytes(), prior_bytes)
                    self.assertFalse(tmp_file.exists())

    def test_wraps_validate_segments_value_error_as_cause(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "meeting.wav"
            wav.write_bytes(b"\x00" * 64)
            payload = json.dumps({"segments": [{"start": -1.0, "end": 1.0, "text": "hi"}]}).encode()
            with self.assertRaises(meetcap.IncompleteTranscriptError) as ctx:
                self._call_router(wav, payload)
            self.assertIsInstance(ctx.exception.__cause__, ValueError)

    def test_valid_response_writes_expected_transcript_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "meeting.wav"
            wav.write_bytes(b"\x00" * 64)
            payload = json.dumps(
                {
                    "model": "whisper-turbo",
                    "language": "pt",
                    "duration": 12.5,
                    "segments": [
                        {"start": 0.0, "end": 1.0, "text": "   "},
                        {"start": 1.0, "end": 3.0, "text": " olá mundo "},
                    ],
                }
            ).encode()
            out = self._call_router(wav, payload)
            txt = Path(out)
            self.assertEqual(txt, wav.with_suffix(".txt"))
            self.assertFalse(wav.with_suffix(".tmp").exists())
            content = txt.read_text(encoding="utf-8")
            self.assertIn("# Meetcap Transcript", content)
            self.assertIn("Model: whisper-turbo (router/cuda/float16)", content)
            self.assertIn("Language: pt", content)
            self.assertIn("Duration: 12.5s", content)
            self.assertIn("[00:01 → 00:03] olá mundo", content)


class TranscribeLocalValidationTests(unittest.TestCase):
    """Step 4: local transcribe() validates segments, distinguishes silence, and never retries."""

    def test_genuine_silence_writes_silence_transcript(self):
        for segs, speech in [
            ([], 0.0),
            ([SimpleNamespace(start=0.0, end=1.0, text="   ")], 1.0),
        ]:
            with self.subTest(segs=len(segs), speech=speech):
                with tempfile.TemporaryDirectory() as tmp:
                    wav = Path(tmp) / "silent.wav"
                    wav.write_bytes(b"\x00" * 64)
                    info = SimpleNamespace(
                        language="en",
                        language_probability=0.9,
                        duration=15.0,
                        duration_after_vad=speech,
                    )
                    mock_model = Mock()
                    mock_model.transcribe.return_value = (segs, info)
                    with patch("faster_whisper.WhisperModel", return_value=mock_model) as cls_mock:
                        out = meetcap.transcribe(wav)

                    cls_mock.assert_called_once()
                    txt = Path(out)
                    self.assertEqual(txt, wav.with_suffix(".txt"))
                    self.assertFalse(wav.with_suffix(".tmp").exists())
                    content = txt.read_text(encoding="utf-8")
                    self.assertIn("---", content)
                    self.assertIn(
                        f"No speech detected: 15.0s of audio, {speech:.1f}s of speech after VAD.",
                        content,
                    )
                    self.assertEqual(transcript_segments.count_timestamped_lines(content), 0)

    def test_ambiguous_empty_raises_without_writing_or_switching_models(self):
        prior_bytes = b"# Meetcap Transcript\n---\n\n[00:00 \xe2\x86\x92 00:02] existing\n"
        ambiguous_infos = [
            ("speech_above_tolerance", SimpleNamespace(language="en", language_probability=0.9, duration=30.0, duration_after_vad=2.5)),
            ("missing_duration_after_vad", SimpleNamespace(language="en", language_probability=0.9, duration=30.0)),
            ("none_duration_after_vad", SimpleNamespace(language="en", language_probability=0.9, duration=30.0, duration_after_vad=None)),
            ("mock_info_object", Mock(language="en", language_probability=0.9, duration=30.0)),
            ("bool_false", SimpleNamespace(language="en", language_probability=0.9, duration=30.0, duration_after_vad=False)),
            ("nan", SimpleNamespace(language="en", language_probability=0.9, duration=30.0, duration_after_vad=math.nan)),
            ("inf", SimpleNamespace(language="en", language_probability=0.9, duration=30.0, duration_after_vad=math.inf)),
            ("negative", SimpleNamespace(language="en", language_probability=0.9, duration=30.0, duration_after_vad=-0.5)),
            ("string", SimpleNamespace(language="en", language_probability=0.9, duration=30.0, duration_after_vad="0.0")),
        ]
        for label, info in ambiguous_infos:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    wav = Path(tmp) / "ambiguous.wav"
                    wav.write_bytes(b"\x00" * 64)
                    txt = wav.with_suffix(".txt")
                    tmp_file = wav.with_suffix(".tmp")

                    mock_model = Mock()
                    mock_model.transcribe.return_value = ([], info)
                    with patch("faster_whisper.WhisperModel", return_value=mock_model) as cls_mock:
                        with self.assertRaises(meetcap.IncompleteTranscriptError):
                            meetcap.transcribe(wav)
                    cls_mock.assert_called_once()
                    self.assertFalse(txt.exists())
                    self.assertFalse(tmp_file.exists())

                    txt.write_bytes(prior_bytes)
                    with patch("faster_whisper.WhisperModel", return_value=mock_model) as cls_mock:
                        with self.assertRaises(meetcap.IncompleteTranscriptError):
                            meetcap.transcribe(wav)
                    cls_mock.assert_called_once()
                    self.assertEqual(txt.read_bytes(), prior_bytes)
                    self.assertFalse(tmp_file.exists())

    def test_invalid_local_segment_wraps_value_error_and_does_not_leak_text(self):
        secret = "LOCAL_SECRET_SPEECH"
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "bad.wav"
            wav.write_bytes(b"\x00" * 64)
            mock_model = Mock()
            mock_model.transcribe.return_value = (
                [SimpleNamespace(start=5.0, end=2.0, text=secret)],
                SimpleNamespace(language="pt", language_probability=0.9, duration=10.0),
            )
            with patch("faster_whisper.WhisperModel", return_value=mock_model) as cls_mock:
                with self.assertRaises(meetcap.IncompleteTranscriptError) as ctx:
                    meetcap.transcribe(wav)
            cls_mock.assert_called_once()
            self.assertIsInstance(ctx.exception.__cause__, ValueError)
            self.assertNotIn(secret, str(ctx.exception))
            self.assertFalse(wav.with_suffix(".txt").exists())
            self.assertFalse(wav.with_suffix(".tmp").exists())

    def test_non_empty_local_segments_do_not_consult_duration_after_vad(self):
        class _StrictInfo:
            language = "en"
            language_probability = 0.99
            duration = 5.0

            @property
            def duration_after_vad(self):
                raise AssertionError("duration_after_vad must not be consulted for non-empty segments")

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "speech.wav"
            wav.write_bytes(b"\x00" * 64)
            mock_model = Mock()
            mock_model.transcribe.return_value = (
                [SimpleNamespace(start=0.0, end=2.0, text="hello")],
                _StrictInfo(),
            )
            with patch("faster_whisper.WhisperModel", return_value=mock_model):
                out = meetcap.transcribe(wav)
            self.assertIn("[00:00 → 00:02] hello", Path(out).read_text(encoding="utf-8"))


class TranscriptCompletenessTests(unittest.TestCase):
    """Step 5: _is_transcript_complete requires '---' AND >= 1 timestamped line."""

    def test_header_only_plain_body_and_silence_are_incomplete(self):
        cases = [
            ("header_only", "# Meetcap Transcript\nDate: 2026-09-01\n---\n\n"),
            ("plain_body", "# Meetcap Transcript\n---\nHello world\n"),
            ("whitespace_timestamp", "# Meetcap Transcript\n---\n[00:00 → 00:01]   \n"),
            (
                "silence_transcript",
                "# Meetcap Transcript\n---\n\nNo speech detected: 12.0s of audio, 0.0s of speech after VAD.\n",
            ),
            ("timestamp_without_separator", "[00:00 → 00:01] missing header separator\n"),
        ]
        for label, content in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    txt = Path(tmp) / "meeting.txt"
                    txt.write_text(content, encoding="utf-8")
                    self.assertFalse(meetcap._is_transcript_complete(txt))

    def test_separator_plus_timestamped_line_is_complete(self):
        for line in [
            "[00:00 → 00:01] hi",
            "[1:39:00 → 1:39:05] over 99 minutes",
            "[12:00:00 → 12:00:05] multi-digit hours",
            "[100:00 → 100:05] legacy wide minutes",
        ]:
            with self.subTest(line=line):
                with tempfile.TemporaryDirectory() as tmp:
                    txt = Path(tmp) / "meeting.txt"
                    txt.write_text(f"# Meetcap Transcript\n---\n\n{line}\n", encoding="utf-8")
                    self.assertTrue(meetcap._is_transcript_complete(txt))


class DoTranscribeLastSilenceAndRetryTests(unittest.TestCase):
    """Step 6: do_transcribe_last skips export on silence and preserves success/failure paths."""

    def setUp(self):
        meetcap.state.is_transcribing = False
        meetcap.state.last_error = None

    def test_silence_transcript_skips_export_and_notifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "meeting-silent.wav"
            wav.write_bytes(b"\x00" * 64)
            txt = wav.with_suffix(".txt")

            def write_silence(path):
                p = path.with_suffix(".txt")
                p.write_text(
                    "# Meetcap Transcript\n---\n\n"
                    "No speech detected: 10.0s of audio, 0.0s of speech after VAD.\n",
                    encoding="utf-8",
                )
                return str(p)

            with patch("meetcap.RECORDINGS_DIR", Path(tmp)), \
                 patch("meetcap.transcribe", side_effect=write_silence), \
                 patch("meetcap.enqueue_export_job") as mock_enqueue, \
                 patch("meetcap.notify") as mock_notify, \
                 patch("meetcap.save_state"):
                res = meetcap.do_transcribe_last()

            self.assertEqual(res, {"ok": True, "file": str(txt), "silence": True})
            mock_enqueue.assert_not_called()
            mock_notify.assert_any_call("Meetcap", "🤫 No speech detected", txt.name)

    def test_complete_transcript_enqueues_export_and_returns_standard_dict(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "meeting-ok.wav"
            wav.write_bytes(b"\x00" * 64)
            txt = wav.with_suffix(".txt")

            def write_complete(path):
                p = path.with_suffix(".txt")
                p.write_text(
                    "# Meetcap Transcript\n---\n\n[00:00 → 00:02] hello\n",
                    encoding="utf-8",
                )
                return str(p)

            with patch("meetcap.RECORDINGS_DIR", Path(tmp)), \
                 patch("meetcap.transcribe", side_effect=write_complete), \
                 patch("meetcap.enqueue_export_job") as mock_enqueue, \
                 patch("meetcap.notify") as mock_notify, \
                 patch("meetcap.save_state"):
                res = meetcap.do_transcribe_last()

            self.assertEqual(res, {"ok": True, "file": str(txt)})
            mock_enqueue.assert_called_once_with(str(txt))
            mock_notify.assert_any_call("Meetcap", "✅ Transcript done", txt.name)

    def test_both_writers_failing_keeps_wav_retryable_and_skips_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "meeting-fail.wav"
            wav.write_bytes(b"\x00" * 64)

            with patch("meetcap.RECORDINGS_DIR", Path(tmp)), \
                 patch(
                     "meetcap.transcribe",
                     side_effect=meetcap.IncompleteTranscriptError("0 valid segments"),
                 ) as mock_local, \
                 patch("meetcap.enqueue_export_job") as mock_enqueue, \
                 patch("meetcap.notify"), \
                 patch("meetcap.save_state"):
                res1 = meetcap.do_transcribe_last()
                res2 = meetcap.do_transcribe_last()

            self.assertFalse(res1["ok"])
            self.assertIn("0 valid segments", res1["error"])
            self.assertFalse(res2["ok"])
            self.assertEqual(mock_local.call_count, 2)
            mock_enqueue.assert_not_called()


if __name__ == "__main__":
    unittest.main()
