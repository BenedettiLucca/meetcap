"""Contract tests for the retranscription-guard hardening (§8 of the contract).

Black-box tests against ``src/meetcap.py`` and ``src/transcript_segments.py``
using synthetic files and mocked model/router responses only. No real router,
model, daemon, or vault is used.

Naming convention:
- ``test_pin_*`` — already true at base; regression guards that PASS at base
  and must stay true after the hardening.
- ``test_*`` (without ``pin``) — §8 behavior that must FAIL inside the body
  at base (RED-on-base evidence) and pass once the hardening lands.
"""

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import meetcap  # noqa: E402

# Capture the real router writer before conftest's autouse fixture replaces it.
ORIGINAL_ROUTER = meetcap.transcribe_via_router

# Contract fixture bodies (synthetic only — no real transcript material)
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
    "[00:00 → 00:02] existing valid transcript CANARY-PRIOR-7391\n"
    "[00:01 → 00:03] beleza\n"
)

OLD_TMP_CONTENT = "OLD-TMP-2260"

# JSON (dict) segments for the router response body.
VALID_SEGMENTS = [{"start": 0.0, "end": 2.0, "text": "synthetic speech"}]

VALID_ROUTER_BODY = json.dumps(
    {
        "model": "whisper-turbo",
        "language": "en",
        "duration": 2.0,
        "segments": VALID_SEGMENTS,
    }
).encode("utf-8")

# The local model returns attribute objects (whisper Segment-like), not dicts.
VALID_MODEL_SEGMENTS = [SimpleNamespace(start=0.0, end=2.0, text="synthetic speech")]

# A recording name that mimics a timestamped line in the transcript header
# once the "File:" line is split on the embedded newline (§8.1 finding).
NEWLINE_WAV_STEM = "x\n[00:00 → 00:01] y"


def make_recording(directory, stem, age_days, txt_content=None):
    """Write <stem>.wav (1024 zero bytes, backdated mtime) and optionally <stem>.txt."""
    wav = directory / f"{stem}.wav"
    wav.write_bytes(b"\x00" * 1024)
    mtime = time.time() - (age_days * 86400.0)
    os.utime(wav, (mtime, mtime))
    if txt_content is not None:
        txt = directory / f"{stem}.txt"
        txt.write_text(txt_content, encoding="utf-8")
        os.utime(txt, (mtime, mtime))
    return wav


def _install_local_model(monkeypatch, segments, info):
    """Mock the Whisper model to return specific transcription results."""
    mock_model = Mock()
    mock_model.transcribe.return_value = (segments, info)
    monkeypatch.setattr("faster_whisper.WhisperModel", lambda *a, **k: mock_model)
    return mock_model


def _make_info(duration_after_vad, duration=600.0, language="en", prob=1.0):
    return SimpleNamespace(
        language=language,
        language_probability=prob,
        duration=duration,
        duration_after_vad=duration_after_vad,
    )


class _FakeResponse:
    """Minimal context-manager stand-in for urllib.request.urlopen responses."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _reset_state():
    """Reset in-proc daemon state so do_transcribe_last can run (local copy)."""
    meetcap.state.is_recording = False
    meetcap.state.recording_proc = None
    meetcap.state.recording_file = None
    meetcap.state.recording_since = None
    meetcap.state.is_transcribing = False
    meetcap.state.last_error = None


def _patch_retry_env(tmp_path, monkeypatch):
    """Common patch stack for do_transcribe_last tests (local copy)."""
    jobs_path = tmp_path / "jobs.json"
    monkeypatch.setattr(meetcap, "RECORDINGS_DIR", tmp_path)
    monkeypatch.setattr(meetcap, "export_jobs_path", lambda: jobs_path)
    monkeypatch.setattr(meetcap, "save_state", Mock())
    monkeypatch.setattr(meetcap, "notify", Mock())
    return jobs_path


# ── §8.1 Completeness counts the body only ─────────────────────────────────


def test_count_ignores_header_timestamp_lines():
    """A timestamp-looking line inside the header must never count (§8.1)."""
    text = (
        "# Meetcap Transcript\n"
        "File: x\n"
        "[00:00 → 00:01] y.wav\n"
        "\n"
        "---\n"
        "\n"
        "No speech detected: 1.0s of audio, 0.0s of speech after VAD.\n"
    )
    assert meetcap.transcript_segments.count_timestamped_lines(text) == 0


def test_newline_filename_silence_does_not_count_as_complete(tmp_path, monkeypatch):
    """Silence transcript of a newline-named recording is not complete (§8.1)."""
    wav = make_recording(tmp_path, NEWLINE_WAV_STEM, 1.0)
    txt = wav.with_suffix(".txt")
    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))
    written = meetcap.transcribe(wav)
    assert written == str(txt)
    assert txt.exists()
    assert meetcap._is_transcript_complete(txt) is False


def test_newline_filename_silence_preserves_complete_prior(tmp_path, monkeypatch):
    """Silence over a complete prior must still raise for a newline name (§8.1)."""
    wav = make_recording(tmp_path, NEWLINE_WAV_STEM, 1.0, VALID_TXT)
    txt = wav.with_suffix(".txt")
    prior = txt.read_bytes()
    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))
    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav)
    assert txt.read_bytes() == prior


# ── §8.2 Fail-closed on an unreadable prior ────────────────────────────────


@pytest.mark.parametrize("entry", ["transcribe", "do_transcribe_last", "standalone"])
def test_unreadable_prior_is_preserved(tmp_path, monkeypatch, entry):
    """An unreadable prior is never treated as incomplete (§8.2, all entry points)."""
    assert os.geteuid() != 0, "chmod 0o000 only makes the prior unreadable for non-root"
    wav = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt = wav.with_suffix(".txt")
    prior = txt.read_bytes()
    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))
    os.chmod(txt, 0o000)
    try:
        if entry == "transcribe":
            with pytest.raises(meetcap.IncompleteTranscriptError) as excinfo:
                meetcap.transcribe(wav)
            assert "unreadable" in str(excinfo.value)
        elif entry == "do_transcribe_last":
            _reset_state()
            _patch_retry_env(tmp_path, monkeypatch)
            result = meetcap.do_transcribe_last()
            assert result["ok"] is False, result
            assert "unreadable" in result["error"]
        else:
            monkeypatch.setattr(meetcap, "notify", Mock())
            result = meetcap.standalone_transcribe_cmd(str(wav))
            assert result["ok"] is False, result
            assert "unreadable" in result["error"]
        assert wav.exists(), "WAV must still exist"
        assert list(tmp_path.glob("*.tmp")) == [], "no .tmp may be left behind"
    finally:
        os.chmod(txt, 0o644)
    assert txt.read_bytes() == prior, "prior .txt must be byte-identical"


def _hook_tmp_file_write(monkeypatch, on_write):
    """Run on_write(file_object) when the transcript writer writes its own temp file.

    Since contract §9.2 the writer creates a unique temp file via mkstemp and writes through
    os.fdopen, so a Path.write_text hook no longer intercepts it. The temp file is recognised
    by its name (resolved through /proc) ending in '.tmp'."""
    import os as _os

    real_fdopen = _os.fdopen

    def _name(fd):
        try:
            return _os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            return ""

    class _Wrapped:
        def __init__(self, inner, armed):
            self._inner, self._armed = inner, armed

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

        def write(self, data):
            if self._armed:
                self._armed = False
                on_write(self._inner)
            return self._inner.write(data)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def _fdopen(fd, *args, **kwargs):
        return _Wrapped(real_fdopen(fd, *args, **kwargs), _name(fd).endswith(".tmp"))

    monkeypatch.setattr(_os, "fdopen", _fdopen)

# ── §8.3 Re-check immediately before the replace ───────────────────────────


def test_transcript_written_between_guard_and_write_is_preserved(tmp_path, monkeypatch):
    """A transcript that appears between the guard and the write wins (§8.3)."""
    wav = make_recording(tmp_path, "test", 1.0)
    txt = wav.with_suffix(".txt")
    def other_writer(_tmp_file):
        # Simulate a second writer producing a transcript in the meantime.
        txt.write_text(VALID_TXT, encoding="utf-8")

    _hook_tmp_file_write(monkeypatch, other_writer)
    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))
    with pytest.raises(
        meetcap.IncompleteTranscriptError, match="changed during transcription"
    ):
        meetcap.transcribe(wav)
    assert txt.read_text(encoding="utf-8") == VALID_TXT
    assert list(tmp_path.glob("*.tmp")) == []


# ── §8.4 Only the writer's own .tmp is removed ─────────────────────────────


def test_preexisting_tmp_file_is_not_deleted_on_write_failure(tmp_path, monkeypatch):
    """A pre-existing file at the legacy .tmp path must survive a write failure (§8.4, §9.2)."""
    wav = make_recording(tmp_path, "test", 1.0)
    old_tmp = wav.with_suffix(".tmp")
    old_tmp.write_text(OLD_TMP_CONTENT, encoding="utf-8")
    prior_bytes = old_tmp.read_bytes()

    def failing_write(_tmp_file):
        raise OSError("disk full")

    _hook_tmp_file_write(monkeypatch, failing_write)
    _install_local_model(monkeypatch, segments=VALID_MODEL_SEGMENTS, info=_make_info(0.5))
    with pytest.raises(OSError, match="disk full"):
        meetcap.transcribe(wav)
    assert old_tmp.exists(), "pre-existing .tmp must not be deleted by a failure"
    assert old_tmp.read_bytes() == prior_bytes
    assert list(tmp_path.glob("*.tmp")) == [old_tmp], "only the pre-existing .tmp remains"


# ── §8.5 Cleanup on any exception, never masking it ───────────────────────


def test_unicode_encode_error_leaves_no_tmp(tmp_path, monkeypatch):
    """Non-OSError write failures must still clean up the .tmp (§8.5)."""
    wav = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt = wav.with_suffix(".txt")
    prior = txt.read_bytes()
    def failing_write(tmp_file):
        raise UnicodeEncodeError("ascii", "x", 0, 1, "ordinal not in range")

    _hook_tmp_file_write(monkeypatch, failing_write)
    _install_local_model(monkeypatch, segments=VALID_MODEL_SEGMENTS, info=_make_info(0.5))
    with pytest.raises(UnicodeEncodeError):
        meetcap.transcribe(wav)
    assert list(tmp_path.glob("*.tmp")) == [], "no .tmp may be left behind"
    assert txt.read_bytes() == prior, "prior .txt must be byte-identical"


# ── Pins: behavior that already holds at base ─────────────────────────────


def test_pin_count_without_separator_counts_all_lines():
    """§8.1 pin: with no '---' separator, every matching line counts."""
    pin_segments = [
        {"start": 0.0, "end": 2.0, "text": "alpha"},
        {"start": 3.0, "end": 5.0, "text": "beta"},
    ]
    formatted_lines = meetcap.transcript_segments.format_transcript_lines(pin_segments)
    text = "\n".join(formatted_lines)
    assert meetcap.transcript_segments.count_timestamped_lines(text) == len(formatted_lines)


def test_pin_cleanup_failure_does_not_mask_original_error(tmp_path, monkeypatch):
    """§8.5 pin: a failing unlink never replaces the original write failure."""
    wav = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt = wav.with_suffix(".txt")
    prior = txt.read_bytes()

    def failing_replace(_src, _dst):
        raise OSError("disk full")

    def failing_unlink(*args, **kwargs):
        raise OSError("cleanup denied")

    monkeypatch.setattr(os, "replace", failing_replace)
    monkeypatch.setattr(os, "unlink", failing_unlink)  # the writer removes its temp file via os.unlink (§9.2)
    _install_local_model(monkeypatch, segments=VALID_MODEL_SEGMENTS, info=_make_info(0.5))
    with pytest.raises(OSError) as excinfo:
        meetcap.transcribe(wav)
    message = str(excinfo.value)
    assert "disk full" in message, "the original error must propagate"
    assert "cleanup denied" not in message, "the cleanup failure must not mask it"
    assert txt.read_bytes() == prior, "prior .txt must be byte-identical"


def test_pin_router_write_failure_leaves_no_tmp(tmp_path, monkeypatch):
    """§7/§8 pin (router path): a write failure leaves no .tmp, prior intact."""

    def fake_urlopen(req, timeout=1800):
        return _FakeResponse(VALID_ROUTER_BODY)

    def failing_replace(_src, _dst):
        raise OSError("disk full")

    wav = make_recording(tmp_path, "router-test", 1.0, VALID_TXT)
    txt = wav.with_suffix(".txt")
    prior = txt.read_bytes()
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(OSError):
        ORIGINAL_ROUTER(wav)
    assert txt.read_bytes() == prior, "prior .txt must be byte-identical"
    assert list(tmp_path.glob("*.tmp")) == [], "no .tmp may be left behind"


def test_pin_complete_prior_silence_still_preserved(tmp_path, monkeypatch):
    """§7 pin: silence over a complete prior still raises, bytes identical."""
    wav = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt = wav.with_suffix(".txt")
    prior = txt.read_bytes()
    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))
    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav)
    assert txt.read_bytes() == prior, "prior .txt must be byte-identical"
