"""Test suite for the retranscription guard (§7 of the transcript completeness contract).

Tests the public surface of ``src/meetcap.py`` using synthetic files and mocked
responses only. No real router, model, or vault is used.

Naming convention:
- ``test_pin_*`` — already true at base; regression guards that PASS at base.
- ``test_*`` (without ``pin``) — behavior introduced by §7; must FAIL inside the
  body at base (RED-on-base evidence).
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

SILENCE_TXT = HEADER_ONLY_TXT + "\nNo speech detected: 600.0s of audio, 0.0s of speech after VAD.\n"

CANARY_PRIOR_7391 = "CANARY-PRIOR-7391"


def _reset_state():
    """Copy of the _reset_state helper from tests/test_transcription_jobs.py L25-31."""
    meetcap.state.is_recording = False
    meetcap.state.recording_proc = None
    meetcap.state.recording_file = None
    meetcap.state.recording_since = None
    meetcap.state.is_transcribing = False
    meetcap.state.last_error = None


def make_recording(directory, stem, age_days, txt_content=None):
    """Write <stem>.wav (1024 zero bytes, backdated mtime) and optionally <stem>.txt."""
    wav = directory / f"{stem}.wav"
    wav.write_bytes(b"\x00" * 1024)
    mtime = time.time() - (age_days * 86400.0)
    os.utime(wav, (mtime, mtime))
    txt = None
    if txt_content is not None:
        txt = directory / f"{stem}.txt"
        txt.write_text(txt_content, encoding="utf-8")
        os.utime(txt, (mtime, mtime))
    return wav, txt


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


def _install_router(monkeypatch, body: bytes):
    """Restore the real router writer and fake the network response."""
    monkeypatch.setattr(meetcap, "transcribe_via_router", ORIGINAL_ROUTER)
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=1800: _FakeResponse(body),
    )


def _patch_retry_env(tmp_path, monkeypatch):
    """Common patch stack for do_transcribe_last tests; returns (jobs_path, mock_notify)."""
    jobs_path = tmp_path / "jobs.json"
    monkeypatch.setattr(meetcap, "RECORDINGS_DIR", tmp_path)
    monkeypatch.setattr(meetcap, "export_jobs_path", lambda: jobs_path)
    monkeypatch.setattr(meetcap, "save_state", Mock())
    mock_notify = Mock()
    monkeypatch.setattr(meetcap, "notify", mock_notify)
    return jobs_path, mock_notify


# ── Writer level: local path ───────────────────────────────────────────────


@pytest.mark.parametrize("vad", [0.0, 0.5, 1.0])
def test_complete_prior_survives_falsely_silent_retranscription(
    tmp_path, monkeypatch, vad
):
    """Prior VALID_TXT + falsely silent retranscription → IncompleteTranscriptError,
    .txt bytes identical, WAV exists, no *.tmp, CANARY absent from message,
    message names the WAV file and 'preserved'."""
    wav_path, _ = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt_path = wav_path.with_suffix(".txt")
    prior_bytes = txt_path.read_bytes()

    _install_local_model(
        monkeypatch,
        segments=[],
        info=_make_info(vad),
    )

    raised = None
    try:
        meetcap.transcribe(wav_path)
    except meetcap.IncompleteTranscriptError as e:
        raised = e
    assert raised is not None, (
        "falsely silent retranscription over a complete prior must raise "
        "IncompleteTranscriptError, not overwrite the prior transcript"
    )
    assert txt_path.read_bytes() == prior_bytes, "prior .txt must be byte-identical"
    assert wav_path.exists(), "WAV must still exist"
    assert list(tmp_path.glob("*.tmp")) == [], "no .tmp must be left behind"
    assert CANARY_PRIOR_7391 not in str(raised), "canary must not appear in error"
    assert wav_path.name in str(raised), "error must name the WAV file"
    assert "preserved" in str(raised), "error must mention 'preserved'"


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


def test_pin_complete_prior_survives_ambiguous_empty(tmp_path, monkeypatch):
    """Prior VALID_TXT + duration_after_vad=120.0 → raise, bytes identical (already true)."""
    wav_path, _ = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt_path = wav_path.with_suffix(".txt")
    prior_bytes = txt_path.read_bytes()

    _install_local_model(
        monkeypatch,
        segments=[],
        info=_make_info(120.0),
    )

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav_path)

    assert txt_path.read_bytes() == prior_bytes
    assert wav_path.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_pin_complete_prior_survives_invalid_segment(tmp_path, monkeypatch):
    """Prior VALID_TXT + invalid segment (start > end) → raise, bytes identical."""
    wav_path, _ = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt_path = wav_path.with_suffix(".txt")
    prior_bytes = txt_path.read_bytes()

    _install_local_model(
        monkeypatch,
        segments=[Mock(start=2.0, end=1.0, text="x")],
        info=_make_info(0.0),
    )

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav_path)

    assert txt_path.read_bytes() == prior_bytes
    assert wav_path.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_complete_prior_survives_replace_oserror(tmp_path, monkeypatch):
    """Prior VALID_TXT + os.replace OSError → OSError propagates, bytes identical,
    no .tmp left behind (RED at base: .tmp left behind)."""
    wav_path, _ = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt_path = wav_path.with_suffix(".txt")
    prior_bytes = txt_path.read_bytes()

    def _raise_oserror(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(meetcap.os, "replace", _raise_oserror)
    _install_local_model(
        monkeypatch,
        segments=[Mock(start=0.0, end=1.0, text="nova")],
        info=_make_info(0.0),
    )

    with pytest.raises(OSError):
        meetcap.transcribe(wav_path)

    assert txt_path.read_bytes() == prior_bytes, "prior .txt must be byte-identical"
    assert wav_path.exists(), "WAV must still exist"
    assert list(tmp_path.glob("*.tmp")) == [], "no .tmp must be left behind"


def test_complete_prior_survives_write_oserror(tmp_path, monkeypatch):
    """Prior VALID_TXT + write OSError on the writer's temp file → OSError propagates, bytes
    identical, no .tmp left behind (RED at base: .tmp left behind)."""
    wav_path, _ = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt_path = wav_path.with_suffix(".txt")
    prior_bytes = txt_path.read_bytes()

    def _write_oserror(tmp_file):
        raise OSError("disk full")

    _hook_tmp_file_write(monkeypatch, _write_oserror)
    _install_local_model(
        monkeypatch,
        segments=[Mock(start=0.0, end=1.0, text="nova")],
        info=_make_info(0.0),
    )

    with pytest.raises(OSError):
        meetcap.transcribe(wav_path)

    assert txt_path.read_bytes() == prior_bytes, "prior .txt must be byte-identical"
    assert wav_path.exists(), "WAV must still exist"
    assert list(tmp_path.glob("*.tmp")) == [], "no .tmp must be left behind"


def test_pin_new_recording_silence_is_written(tmp_path, monkeypatch):
    """No prior + 0.0 → silence transcript written, contains No speech detected,
    _is_transcript_complete False."""
    wav_path, _ = make_recording(tmp_path, "test", 1.0, None)

    _install_local_model(
        monkeypatch,
        segments=[],
        info=_make_info(0.0),
    )

    result = meetcap.transcribe(wav_path)
    txt_path = Path(result)

    content = txt_path.read_text(encoding="utf-8")
    assert "No speech detected" in content
    assert not meetcap._is_transcript_complete(txt_path), "silence transcript is not complete"
    assert wav_path.exists()


def test_pin_header_only_prior_is_replaced_by_silence(tmp_path, monkeypatch):
    """Prior HEADER_ONLY + 0.0 → silence transcript written (prior was not complete)."""
    wav_path, _ = make_recording(tmp_path, "test", 1.0, HEADER_ONLY_TXT)

    _install_local_model(
        monkeypatch,
        segments=[],
        info=_make_info(0.0),
    )

    result = meetcap.transcribe(wav_path)
    txt_path = Path(result)

    content = txt_path.read_text(encoding="utf-8")
    assert "No speech detected" in content


def test_pin_complete_prior_is_replaced_by_complete_retranscription(
    tmp_path, monkeypatch
):
    """Prior VALID_TXT + valid segments → new content has [00:00 → 00:01] nova;
    os.replace spy called once with a .tmp source and the .txt target."""
    wav_path, _ = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt_path = wav_path.with_suffix(".txt")
    prior_bytes = txt_path.read_bytes()

    real_replace = os.replace
    replace_calls = []

    def _spy_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(meetcap.os, "replace", _spy_replace)
    _install_local_model(
        monkeypatch,
        segments=[Mock(start=0.0, end=1.0, text="nova")],
        info=_make_info(0.0),
    )

    result = meetcap.transcribe(wav_path)

    assert result == str(txt_path)
    content = txt_path.read_text(encoding="utf-8")
    assert "[00:00 → 00:01] nova" in content
    assert txt_path.read_bytes() != prior_bytes
    assert len(replace_calls) == 1
    assert replace_calls[0][0].suffix == ".tmp"
    assert replace_calls[0][1] == txt_path


# ── Writer level: router path ──────────────────────────────────────────────


def test_pin_complete_prior_survives_degenerate_router_response(tmp_path, monkeypatch):
    """Prior VALID_TXT + router body {"text": "x"} → IncompleteTranscriptError, bytes identical."""
    wav_path, _ = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt_path = wav_path.with_suffix(".txt")
    prior_bytes = txt_path.read_bytes()

    _install_router(monkeypatch, json.dumps({"text": "x"}).encode())

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe_via_router(wav_path)

    assert txt_path.read_bytes() == prior_bytes
    assert wav_path.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_pin_complete_prior_is_replaced_by_valid_router_response(
    tmp_path, monkeypatch
):
    """Prior VALID_TXT + valid router response → replaced atomically."""
    wav_path, _ = make_recording(tmp_path, "test", 1.0, VALID_TXT)
    txt_path = wav_path.with_suffix(".txt")
    prior_bytes = txt_path.read_bytes()

    body = json.dumps(
        {
            "segments": [
                {"start": 0.0, "end": 1.0, "text": "nova"},
            ],
            "language": "en",
            "duration": 2.0,
        }
    ).encode()

    _install_router(monkeypatch, body)

    result = meetcap.transcribe_via_router(wav_path)

    assert result == str(txt_path)
    content = txt_path.read_text(encoding="utf-8")
    assert "[00:00 → 00:01] nova" in content
    assert txt_path.read_bytes() != prior_bytes


# ── Lifecycle ──────────────────────────────────────────────────────────────


def test_do_transcribe_last_reports_preserved_transcript_on_false_silence(
    tmp_path, monkeypatch
):
    """Recording a.wav + VALID_TXT; falsely silent retranscription (the base local
    writer writes SILENCE_TXT over the prior and returns it); expect ok False,
    "preserved" in result["error"], .txt bytes identical, WAV exists,
    load_export_jobs == [], no notification body contains the canary
    (RED at base: ok True, silence True, prior overwritten)."""
    _reset_state()
    wav_path, _ = make_recording(tmp_path, "a", 1.0, VALID_TXT)
    txt_path = wav_path.with_suffix(".txt")
    prior_bytes = txt_path.read_bytes()

    jobs_path, mock_notify = _patch_retry_env(tmp_path, monkeypatch)

    # The base local writer today, given a complete prior and a falsely silent
    # model result, writes the silence transcript over the prior and returns it.
    _install_local_model(
        monkeypatch,
        segments=[],
        info=_make_info(0.0),
    )

    result = meetcap.do_transcribe_last()

    assert result["ok"] is False, "a preserved prior must surface as a failure"
    assert "preserved" in result["error"]
    assert wav_path.exists(), "WAV must still exist"
    assert txt_path.read_bytes() == prior_bytes, "prior .txt must be byte-identical"
    assert meetcap.load_export_jobs(jobs_path) == [], "no export job on failure"
    # No notification body should contain the canary
    for call in mock_notify.call_args_list:
        args = call[0]
        body = " ".join(str(a) for a in args)
        assert CANARY_PRIOR_7391 not in body, "notifications must not leak transcript text"
    _reset_state()


def test_standalone_reports_preserved_transcript_on_false_silence(
    tmp_path, monkeypatch
):
    """standalone_transcribe_cmd with the same falsely silent retranscription:
    ok False, bytes identical (RED at base: ok True, silence True, prior overwritten)."""
    _reset_state()
    wav_path, _ = make_recording(tmp_path, "b", 1.0, VALID_TXT)
    txt_path = wav_path.with_suffix(".txt")
    prior_bytes = txt_path.read_bytes()

    mock_notify = Mock()
    monkeypatch.setattr(meetcap, "notify", mock_notify)

    _install_local_model(
        monkeypatch,
        segments=[],
        info=_make_info(0.0),
    )

    result = meetcap.standalone_transcribe_cmd(str(wav_path))

    assert result["ok"] is False, "a preserved prior must surface as a failure"
    assert "preserved" in result["error"]
    assert wav_path.exists(), "WAV must still exist"
    assert txt_path.read_bytes() == prior_bytes, "prior .txt must be byte-identical"
    assert CANARY_PRIOR_7391 not in result["error"], "error must not leak transcript text"
    _reset_state()


def test_pin_no_automatic_deletion_in_transcription_paths(tmp_path, monkeypatch):
    """After the preserving flow with MEETCAP_RETENTION_DAYS=7 and a 10-day-old WAV +
    VALID_TXT, purge_old_recordings(recordings_dir=tmp_path, retention_days=7) behaves
    exactly per §3: the complete one is purged only when expired and retention is on;
    with retention 0 nothing is deleted. Pins "no new automatic removal"."""
    _reset_state()
    wav_path, txt_path = make_recording(tmp_path, "c", 10.0, VALID_TXT)
    prior_bytes = txt_path.read_bytes()

    jobs_path, _ = _patch_retry_env(tmp_path, monkeypatch)
    monkeypatch.setenv("MEETCAP_RETENTION_DAYS", "7")

    # Preserving flow: the writer raises and the prior transcript is preserved.
    def _fail(w):
        raise meetcap.IncompleteTranscriptError(
            "previous complete transcript preserved; retranscription yielded no speech"
        )

    monkeypatch.setattr(meetcap, "transcribe", _fail)

    result = meetcap.do_transcribe_last()
    assert result["ok"] is False
    assert "preserved" in result["error"]
    assert wav_path.exists(), "WAV must still exist after the preserving flow"
    assert txt_path.read_bytes() == prior_bytes, "prior .txt must be byte-identical"
    assert meetcap.load_export_jobs(jobs_path) == [], "no export job on failure"

    # Expired + complete transcript + retention on → WAV purged, .txt preserved.
    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)
    assert wav_path in purged
    assert txt_path.exists(), ".txt must be preserved (not deleted)"
    assert txt_path.read_bytes() == prior_bytes

    # Retention 0 (disabled) → nothing is deleted, even expired + complete.
    wav2, txt2 = make_recording(tmp_path, "d", 10.0, VALID_TXT)
    purged2 = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=0)
    assert purged2 == []
    assert wav2.exists(), "retention disabled must never delete"
    assert txt2.exists()
    _reset_state()
