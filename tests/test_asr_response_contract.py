"""Writer-level tests for the ASR response and transcript completeness contract.

Tests against the public surface of ``src/meetcap.py`` and
``src/transcript_segments.py`` using synthetic files and mocked responses only.

Naming convention:
- ``test_pin_*`` — behavior already true at base ``eae876d`` (regression guards).
- ``test_*`` (without ``pin``) — behavior introduced by the accepted contract.

New contract symbols are never imported at module level so this file collects
cleanly at the base and every pin test can run independently.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import meetcap  # noqa: E402
import transcript_segments  # noqa: E402

# Capture the real router writer before conftest's autouse fixture replaces it.
ORIGINAL_ROUTER = meetcap.transcribe_via_router

VALID_TXT = (
    "# Meetcap Transcript\n"
    "Date: 2026-01-01 10:00\n"
    "File: meeting-test.wav\n"
    "Model: whisper-turbo (router/cuda/float16)\n"
    "Language: en\n"
    "Duration: 2.0s\n"
    "\n"
    "---\n"
    "\n"
    "[00:00 → 00:02] existing valid transcript\n"
)

HEADER_ONLY_TXT = (
    "# Meetcap Transcript\n"
    "Date: 2026-01-01 10:00\n"
    "File: meeting-test.wav\n"
    "Model: whisper-turbo (router/cuda/float16)\n"
    "Language: en\n"
    "Duration: 2.0s\n"
    "\n"
    "---\n"
    "\n"
)

SILENCE_LINE = "No speech detected: 600.0s of audio, 0.0s of speech after VAD."


class _FakeResponse:
    """Minimal context-manager stand-in for urllib.request.urlopen responses."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _make_wav(tmp_path: Path, name: str = "meeting-test.wav") -> Path:
    wav_path = tmp_path / name
    wav_path.write_bytes(b"\x00" * 100)
    return wav_path


def _install_router(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    monkeypatch.setattr(meetcap, "transcribe_via_router", ORIGINAL_ROUTER)
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=1800: _FakeResponse(body),
    )


def _install_local_model(monkeypatch: pytest.MonkeyPatch, segments, info) -> Mock:
    mock_model = Mock()
    mock_model.transcribe.return_value = (segments, info)
    monkeypatch.setattr("faster_whisper.WhisperModel", lambda *a, **k: mock_model)
    return mock_model


def _assert_no_outputs(wav_path: Path) -> None:
    assert not wav_path.with_suffix(".txt").exists()
    assert list(wav_path.parent.glob("*.tmp")) == []


# ── Pins: router writer behavior already true at base ────────────────


def test_pin_original_router_captured_not_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ORIGINAL_ROUTER.__name__ == "transcribe_via_router"
    assert meetcap.transcribe_via_router is not ORIGINAL_ROUTER
    monkeypatch.setattr(meetcap, "transcribe_via_router", ORIGINAL_ROUTER)
    assert meetcap.transcribe_via_router is ORIGINAL_ROUTER


def test_pin_router_writes_valid_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    payload = {
        "model": "whisper-turbo",
        "language": "en",
        "duration": 12.0,
        "segments": [
            {"start": 0.0, "end": 2.0, "text": "hello"},
            {"start": 10.0, "end": 12.0, "text": "world"},
        ],
    }
    _install_router(monkeypatch, json.dumps(payload).encode("utf-8"))

    out = meetcap.transcribe_via_router(wav_path)
    txt_path = wav_path.with_suffix(".txt")
    assert Path(out) == txt_path
    content = txt_path.read_text(encoding="utf-8")
    assert "# Meetcap Transcript" in content
    assert "\n---\n" in content
    assert "[00:00 → 00:02] hello" in content
    assert "[00:10 → 00:12] world" in content
    assert meetcap._is_transcript_complete(txt_path) is True
    assert list(tmp_path.glob("*.tmp")) == []


def test_pin_router_replaces_header_only_txt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(HEADER_ONLY_TXT, encoding="utf-8")

    payload = {
        "model": "whisper-turbo",
        "language": "en",
        "duration": 2.0,
        "segments": [{"start": 0.0, "end": 2.0, "text": "replaced"}],
    }
    _install_router(monkeypatch, json.dumps(payload).encode("utf-8"))

    out = meetcap.transcribe_via_router(wav_path)
    assert Path(out) == txt_path
    content = txt_path.read_text(encoding="utf-8")
    assert "[00:00 → 00:02] replaced" in content
    assert meetcap._is_transcript_complete(txt_path) is True
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.parametrize(
    ("start", "end", "expected_prefix"),
    [
        (5940.0, 5945.0, "[1:39:00 → 1:39:05]"),
        (43200.0, 43205.0, "[12:00:00 → 12:00:05]"),
    ],
    ids=["99m", "12h"],
)
def test_pin_router_long_recording_formats_hours(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start: float,
    end: float,
    expected_prefix: str,
) -> None:
    wav_path = _make_wav(tmp_path)
    payload = {
        "model": "whisper-turbo",
        "language": "en",
        "duration": end,
        "segments": [{"start": start, "end": end, "text": "late"}],
    }
    _install_router(monkeypatch, json.dumps(payload).encode("utf-8"))

    out = meetcap.transcribe_via_router(wav_path)
    txt_path = Path(out)
    lines = txt_path.read_text(encoding="utf-8").splitlines()
    assert any(line.startswith(expected_prefix) for line in lines)
    assert meetcap._is_transcript_complete(txt_path) is True
    assert list(tmp_path.glob("*.tmp")) == []


def test_pin_router_overlap_merges_without_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    payload = {
        "model": "whisper-turbo",
        "language": "en",
        "duration": 3.0,
        "segments": [
            {"start": 0.0, "end": 2.0, "text": "a"},
            {"start": 1.5, "end": 3.0, "text": "b"},
        ],
    }
    _install_router(monkeypatch, json.dumps(payload).encode("utf-8"))

    out = meetcap.transcribe_via_router(wav_path)
    body_lines = [
        line
        for line in Path(out).read_text(encoding="utf-8").splitlines()
        if line.startswith("[")
    ]
    assert body_lines == ["[00:00 → 00:03] a b"]


# ── Pins: local writer behavior already true at base ─────────────────


def test_pin_local_overlap_merges_without_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    segments = [
        SimpleNamespace(start=0.0, end=2.0, text="a"),
        SimpleNamespace(start=1.5, end=3.0, text="b"),
    ]
    info = SimpleNamespace(language="en", language_probability=0.98, duration=3.0)
    _install_local_model(monkeypatch, segments, info)

    out = meetcap.transcribe(wav_path)
    body_lines = [
        line
        for line in Path(out).read_text(encoding="utf-8").splitlines()
        if line.startswith("[")
    ]
    assert body_lines == ["[00:00 → 00:03] a b"]


def test_pin_local_long_recording_formats_hours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    segments = [Mock(start=6000.5, end=6003.0, text="x")]
    info = SimpleNamespace(language="en", language_probability=0.98, duration=6003.0)
    _install_local_model(monkeypatch, segments, info)

    out = meetcap.transcribe(wav_path)
    lines = Path(out).read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("[1:40:00 → 1:40:03]") for line in lines)


def test_pin_local_atomic_replace_of_partial_txt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text("corrupted partial content", encoding="utf-8")

    segments = [Mock(start=0.0, end=2.0, text="Overwritten cleanly")]
    info = SimpleNamespace(language="pt", language_probability=0.95, duration=2.0)
    _install_local_model(monkeypatch, segments, info)

    out = meetcap.transcribe(wav_path)
    assert Path(out) == txt_path
    content = txt_path.read_text(encoding="utf-8")
    assert "corrupted partial content" not in content
    assert "[00:00 → 00:02] Overwritten cleanly" in content
    assert list(tmp_path.glob("*.tmp")) == []


# ── Pins: completeness matrix behavior already true at base ──────────


def test_pin_complete_with_timestamped_line(tmp_path: Path) -> None:
    txt_path = tmp_path / "ok.txt"
    txt_path.write_text(HEADER_ONLY_TXT + "[00:00 → 00:01] hi\n", encoding="utf-8")
    assert meetcap._is_transcript_complete(txt_path) is True


def test_pin_complete_with_hour_line(tmp_path: Path) -> None:
    txt_path = tmp_path / "hour.txt"
    txt_path.write_text(HEADER_ONLY_TXT + "[1:39:00 → 1:39:05] x\n", encoding="utf-8")
    assert meetcap._is_transcript_complete(txt_path) is True


def test_pin_incomplete_missing_separator(tmp_path: Path) -> None:
    txt_path = tmp_path / "nosep.txt"
    txt_path.write_text("# Meetcap Transcript\n[00:00 → 00:01] hi\n", encoding="utf-8")
    assert meetcap._is_transcript_complete(txt_path) is False


def test_pin_incomplete_empty_file(tmp_path: Path) -> None:
    txt_path = tmp_path / "empty.txt"
    txt_path.write_bytes(b"")
    assert meetcap._is_transcript_complete(txt_path) is False


def test_pin_incomplete_missing_file(tmp_path: Path) -> None:
    assert meetcap._is_transcript_complete(tmp_path / "missing.txt") is False


# ── Contract: router writer rejects degenerate responses (R1–R4) ─────


def test_router_rejects_text_only_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    _install_router(monkeypatch, json.dumps({"text": "hello"}).encode("utf-8"))

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)
    _assert_no_outputs(wav_path)


def test_router_rejects_missing_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    body = json.dumps({"model": "whisper-turbo", "duration": 1.0}).encode("utf-8")
    _install_router(monkeypatch, body)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)
    _assert_no_outputs(wav_path)


def test_router_rejects_empty_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    _install_router(monkeypatch, json.dumps({"segments": []}).encode("utf-8"))

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)
    _assert_no_outputs(wav_path)


def test_router_rejects_whitespace_only_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    body = json.dumps(
        {"segments": [{"start": 0, "end": 1.5, "text": "   "}]}
    ).encode("utf-8")
    _install_router(monkeypatch, body)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)
    _assert_no_outputs(wav_path)


# ── Contract: router writer malformed/partial/non-JSON/sanitization ──


@pytest.mark.parametrize(
    "raw_body",
    [
        pytest.param(
            json.dumps({"segments": [{"end": 1.5, "text": "hi"}]}).encode("utf-8"),
            id="missing_start",
        ),
        pytest.param(
            json.dumps({"segments": [{"start": "abc", "end": 1.5, "text": "hi"}]}).encode("utf-8"),
            id="non_numeric_start",
        ),
        pytest.param(
            b'{"segments": [{"start": NaN, "end": 1.5, "text": "hi"}]}',
            id="nan_start",
        ),
        pytest.param(
            json.dumps({"segments": [{"start": -1.0, "end": 1.5, "text": "hi"}]}).encode("utf-8"),
            id="negative_start",
        ),
        pytest.param(
            json.dumps({"segments": [{"start": 2.0, "end": 1.0, "text": "hi"}]}).encode("utf-8"),
            id="end_before_start",
        ),
        pytest.param(
            json.dumps({"segments": [{"start": True, "end": 1.5, "text": "hi"}]}).encode("utf-8"),
            id="bool_start",
        ),
        pytest.param(
            json.dumps({"segments": [{"start": 0.0, "end": 1.5, "text": 5}]}).encode("utf-8"),
            id="non_string_text",
        ),
        pytest.param(
            json.dumps({"segments": ["x"]}).encode("utf-8"),
            id="non_mapping_segment",
        ),
    ],
)
def test_router_rejects_malformed_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_body: bytes
) -> None:
    wav_path = _make_wav(tmp_path)
    _install_router(monkeypatch, raw_body)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)
    _assert_no_outputs(wav_path)


def test_router_rejects_partial_failure_mixed_valid_and_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    body = json.dumps(
        {
            "segments": [
                {"start": 0.0, "end": 1.0, "text": "first"},
                {"start": 1.5, "end": 2.5, "text": "second"},
                {"start": 4.0, "end": 3.0, "text": "broken"},
            ]
        }
    ).encode("utf-8")
    _install_router(monkeypatch, body)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)
    _assert_no_outputs(wav_path)


def test_router_preserves_prior_valid_txt_on_text_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(VALID_TXT, encoding="utf-8")
    before = txt_path.read_bytes()

    _install_router(monkeypatch, json.dumps({"text": "hello"}).encode("utf-8"))

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)
    assert txt_path.read_bytes() == before
    assert list(tmp_path.glob("*.tmp")) == []


def test_router_preserves_prior_valid_txt_on_malformed_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(VALID_TXT, encoding="utf-8")
    before = txt_path.read_bytes()

    body = json.dumps(
        {"segments": [{"start": 2.0, "end": 1.0, "text": "bad"}]}
    ).encode("utf-8")
    _install_router(monkeypatch, body)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)
    assert txt_path.read_bytes() == before
    assert list(tmp_path.glob("*.tmp")) == []


def test_router_rejects_non_json_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    _install_router(monkeypatch, b"plain text, not json")

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)
    _assert_no_outputs(wav_path)


@pytest.mark.parametrize(
    "body",
    [
        b"[1, 2, 3]",
        b'"just a string"',
        b'["segments"]',  # "segments" in result is True for a list — must still be rejected
        b'"segments"',  # substring match on a str — must still be rejected
        b"null",
        b"42",
    ],
)
def test_router_rejects_non_mapping_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    """Contract §3: a JSON body that is not a mapping raises IncompleteTranscriptError
    (not TypeError) and writes nothing."""
    wav_path = _make_wav(tmp_path)
    _install_router(monkeypatch, body)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)
    _assert_no_outputs(wav_path)


def test_router_error_is_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "SYNTH-SECRET-DO-NOT-LOG-123"
    wav_path = _make_wav(tmp_path)
    _install_router(monkeypatch, json.dumps({"text": secret}).encode("utf-8"))

    with pytest.raises(meetcap.IncompleteTranscriptError) as exc_info:
        meetcap.transcribe_via_router(wav_path)
    msg = str(exc_info.value)
    assert secret not in msg
    assert msg.strip() != ""
    assert any(
        token in msg.lower()
        for token in ("segment", "invalid", "empty", "missing", "0", "no ")
    )
    _assert_no_outputs(wav_path)


# ── Contract: local writer silence/ambiguous/invalid/sanitization ────


def test_local_genuine_silence_writes_silence_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    info = SimpleNamespace(
        language="en",
        language_probability=0.9,
        duration=600.0,
        duration_after_vad=0.0,
    )
    _install_local_model(monkeypatch, [], info)

    out = meetcap.transcribe(wav_path)
    txt_path = wav_path.with_suffix(".txt")
    assert Path(out) == txt_path
    content = txt_path.read_text(encoding="utf-8")
    assert "No speech detected:" in content
    assert "600.0s of audio, 0.0s of speech after VAD." in content
    assert meetcap._is_transcript_complete(txt_path) is False
    assert list(tmp_path.glob("*.tmp")) == []


def test_local_empty_with_speech_raises_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    info = SimpleNamespace(
        language="en",
        language_probability=0.9,
        duration=600.0,
        duration_after_vad=120.0,
    )
    _install_local_model(monkeypatch, [], info)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav_path)
    _assert_no_outputs(wav_path)


def test_local_missing_duration_after_vad_raises_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    info = SimpleNamespace(language="en", language_probability=0.9, duration=600.0)
    _install_local_model(monkeypatch, [], info)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav_path)
    _assert_no_outputs(wav_path)


def test_local_whitespace_only_with_zero_vad_writes_silence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    segments = [SimpleNamespace(start=0.0, end=1.0, text="   ")]
    info = SimpleNamespace(
        language="en",
        language_probability=0.9,
        duration=600.0,
        duration_after_vad=0.0,
    )
    _install_local_model(monkeypatch, segments, info)

    out = meetcap.transcribe(wav_path)
    txt_path = wav_path.with_suffix(".txt")
    assert Path(out) == txt_path
    content = txt_path.read_text(encoding="utf-8")
    assert "No speech detected:" in content
    assert "600.0s of audio, 0.0s of speech after VAD." in content
    assert meetcap._is_transcript_complete(txt_path) is False
    assert list(tmp_path.glob("*.tmp")) == []


def test_local_whitespace_only_with_speech_raises_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    segments = [SimpleNamespace(start=0.0, end=1.0, text="   ")]
    info = SimpleNamespace(
        language="en",
        language_probability=0.9,
        duration=600.0,
        duration_after_vad=120.0,
    )
    _install_local_model(monkeypatch, segments, info)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav_path)
    _assert_no_outputs(wav_path)


def test_local_invalid_segment_raises_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    segments = [Mock(start=2.0, end=1.0, text="x")]
    info = SimpleNamespace(
        language="en",
        language_probability=0.9,
        duration=10.0,
        duration_after_vad=1.0,
    )
    _install_local_model(monkeypatch, segments, info)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav_path)
    _assert_no_outputs(wav_path)


def test_local_preserves_prior_valid_txt_on_ambiguous_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(VALID_TXT, encoding="utf-8")
    before = txt_path.read_bytes()

    info = SimpleNamespace(
        language="en",
        language_probability=0.9,
        duration=600.0,
        duration_after_vad=120.0,
    )
    _install_local_model(monkeypatch, [], info)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav_path)
    assert txt_path.read_bytes() == before
    assert list(tmp_path.glob("*.tmp")) == []


def test_local_ambiguous_error_is_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    info = SimpleNamespace(
        language="en",
        language_probability=0.9,
        duration=600.0,
        duration_after_vad=120.0,
    )
    _install_local_model(monkeypatch, [], info)

    with pytest.raises(meetcap.IncompleteTranscriptError) as exc_info:
        meetcap.transcribe(wav_path)
    msg = str(exc_info.value)
    assert msg.strip() != ""
    assert any(
        token in msg.lower()
        for token in ("segment", "speech", "vad", "empty", "0", "silence")
    )
    _assert_no_outputs(wav_path)


def test_local_invalid_segment_error_is_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "SYNTH-LOCAL-SECRET-999"
    wav_path = _make_wav(tmp_path)
    segments = [SimpleNamespace(start=2.0, end=1.0, text=secret)]
    info = SimpleNamespace(
        language="en",
        language_probability=0.9,
        duration=10.0,
        duration_after_vad=1.0,
    )
    _install_local_model(monkeypatch, segments, info)

    with pytest.raises(meetcap.IncompleteTranscriptError) as exc_info:
        meetcap.transcribe(wav_path)
    msg = str(exc_info.value)
    assert secret not in msg
    assert msg.strip() != ""
    _assert_no_outputs(wav_path)


# ── Contract: completeness matrix ────────────────────────────────────


def test_header_only_is_not_complete(tmp_path: Path) -> None:
    txt_path = tmp_path / "header_only.txt"
    txt_path.write_text(HEADER_ONLY_TXT, encoding="utf-8")
    assert meetcap._is_transcript_complete(txt_path) is False


def test_silence_marker_is_not_complete(tmp_path: Path) -> None:
    txt_path = tmp_path / "silence.txt"
    txt_path.write_text(HEADER_ONLY_TXT + SILENCE_LINE + "\n", encoding="utf-8")
    assert meetcap._is_transcript_complete(txt_path) is False


def test_whitespace_text_line_is_not_complete(tmp_path: Path) -> None:
    txt_path = tmp_path / "ws.txt"
    txt_path.write_text(HEADER_ONLY_TXT + "[00:00 → 00:01] \n", encoding="utf-8")
    assert meetcap._is_transcript_complete(txt_path) is False


def test_separator_after_body_counts_no_body(tmp_path: Path) -> None:
    # Contract §8.1: only lines after the first '---' separator are the body. A
    # timestamped line placed before the separator sits in the header position and
    # never makes a transcript complete (no writer produces this layout).
    txt_path = tmp_path / "sep_after.txt"
    txt_path.write_text("[00:00 → 00:01] hi\n---\n", encoding="utf-8")
    assert meetcap._is_transcript_complete(txt_path) is False
    assert transcript_segments.count_timestamped_lines(txt_path.read_text(encoding="utf-8")) == 0


# ── Contract: formatter ↔ TIMESTAMPED_LINE_RE correspondence ─────────


def test_formatter_output_always_matches_regex() -> None:
    pattern = transcript_segments.TIMESTAMPED_LINE_RE
    segments = [
        {"start": 0.0, "end": 2.0, "text": "a"},
        {"start": 1.5, "end": 3.0, "text": "b"},
        {"start": 3599.0, "end": 3599.5, "text": "just before hour"},
        {"start": 3600.5, "end": 3602.0, "text": "one hour"},
        {"start": 5999.0, "end": 6000.0, "text": "ninety nine fifty nine"},
        {"start": 6002.0, "end": 6005.0, "text": "hundred minutes"},
        {"start": 43200.0, "end": 43205.0, "text": "twelve hours"},
        {"start": 43210.0, "end": 43215.0, "text": "bracket ] arrow → ação"},
    ]
    lines = transcript_segments.format_transcript_lines(segments)
    assert len(lines) == 7
    for line in lines:
        assert pattern.match(line) is not None, f"regex failed to match: {line!r}"
    assert transcript_segments.count_timestamped_lines("\n".join(lines)) == len(lines)


def test_silence_marker_does_not_match_regex() -> None:
    assert transcript_segments.TIMESTAMPED_LINE_RE.match(SILENCE_LINE) is None
    assert transcript_segments.count_timestamped_lines(SILENCE_LINE) == 0


def test_whitespace_line_does_not_match_regex() -> None:
    sample = "[00:00 → 00:01] \n[00:01 → 00:02]    \n"
    assert transcript_segments.TIMESTAMPED_LINE_RE.match("[00:00 → 00:01] ") is None
    assert transcript_segments.TIMESTAMPED_LINE_RE.match("[00:01 → 00:02]    ") is None
    assert transcript_segments.count_timestamped_lines(sample) == 0


# ── Review round (PS12-D findings): propagation, atomicity, silence bounds ──


def test_local_incomplete_error_never_switches_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract §3: an IncompleteTranscriptError propagates immediately — no silent
    model switching, even when the error text carries a CUDA token (here through a
    type name reported by validate_segments)."""
    class CudaLike:  # its __name__ puts a CUDA token into the error message
        pass

    wav_path = _make_wav(tmp_path)
    info = SimpleNamespace(language="en", language_probability=1.0, duration=1.0)
    # Pin the device so the CUDA-retry branch is live regardless of the host's env.
    monkeypatch.setattr(meetcap, "WHISPER_DEVICE", "cuda")
    model = _install_local_model(
        monkeypatch, [Mock(start=CudaLike(), end=1.0, text="x")], info
    )

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav_path)

    assert not wav_path.with_suffix(".txt").exists()
    assert model.transcribe.call_count == 1, (
        "IncompleteTranscriptError must not trigger a fallback model attempt "
        f"(transcribe attempts={model.transcribe.call_count})"
    )


def test_local_negative_duration_after_vad_is_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract §2: genuine silence needs 0.0 <= duration_after_vad <= tolerance; a
    negative value cannot confirm silence, so the result stays ambiguous."""
    wav_path = _make_wav(tmp_path)
    info = SimpleNamespace(
        language="en",
        language_probability=0.9,
        duration=600.0,
        duration_after_vad=-0.05,
    )
    _install_local_model(monkeypatch, [], info)

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav_path)
    _assert_no_outputs(wav_path)


def test_pin_router_write_is_atomic_os_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract §4.8: the router writer keeps the .tmp + os.replace atomic write."""
    wav_path = _make_wav(tmp_path)
    payload = {"segments": [{"start": 0.0, "end": 1.0, "text": "hello"}]}
    _install_router(monkeypatch, json.dumps(payload).encode("utf-8"))
    calls: list[tuple[Path, Path]] = []
    real_replace = meetcap.os.replace

    def spying_replace(src, dst):
        calls.append((Path(src), Path(dst)))
        assert Path(src).exists(), "the .tmp must exist when os.replace is called"
        return real_replace(src, dst)

    monkeypatch.setattr(meetcap.os, "replace", spying_replace)

    out = meetcap.transcribe_via_router(wav_path)

    assert len(calls) == 1
    (src, dst), = calls
    assert Path(src).parent == tmp_path and Path(src).suffix == ".tmp"  # writer's own temp file (§9.2)
    assert Path(dst) == wav_path.with_suffix(".txt")
    assert Path(out) == wav_path.with_suffix(".txt")
    assert list(tmp_path.glob("*.tmp")) == []


def test_standalone_silence_reports_explicit_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract §3 standalone_transcribe_cmd: genuine silence is an explicit outcome
    (notification + silence flag), never reported as a finished transcript."""
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")

    def fake_transcribe(wav: Path) -> str:
        txt_path.write_text(
            "# Meetcap Transcript\nDate: x\n\n---\n\n"
            "No speech detected: 600.0s of audio, 0.0s of speech after VAD.\n",
            encoding="utf-8",
        )
        return str(txt_path)

    notices: list[tuple] = []
    monkeypatch.setattr(meetcap, "transcribe", fake_transcribe)
    monkeypatch.setattr(meetcap, "notify", lambda *a, **k: notices.append(a))

    result = meetcap.standalone_transcribe_cmd(str(wav_path))

    assert result["ok"] is True and result["file"] == str(txt_path)
    assert result.get("silence") is True
    assert any("No speech detected" in str(call) for call in notices)
    assert not any("Transcript done" in str(call) for call in notices)
