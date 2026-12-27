"""Retention / restart / retry lifecycle tests for the transcript completeness contract.

Lane ps12-tests-lifecycle. Tests the lifecycle functions of
src/meetcap.py against the accepted contract (.scratch/contract.md §3 public
surface, §4 invariants 3, 5, 6, 7, 8) using fakes in temporary directories only.

Naming convention (mechanical RED/GREEN bookkeeping):
- test_pin_*  — already true at base eae876d; regression guards that PASS at base.
- test_*      — behavior the contract introduces; must FAIL inside the body at base.

All I/O stays under pytest tmp_path: no real recordings directory, no router HTTP
call, no model load, no daemon process.
"""
import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import meetcap

# The autouse fixture in tests/conftest.py replaces meetcap.transcribe_via_router
# with a raising stub per test. Capturing the real writer at module import time
# (before any test runs) lets the log-hygiene test run the real writer against a
# mocked urllib.request.urlopen.
_REAL_ROUTER_WRITER = meetcap.transcribe_via_router


# ── Contract fixture bodies (synthetic only — no real transcript material) ──
HEADER_ONLY = "# Meetcap Transcript\nDate: 2026-12-01\nFile: x.wav\n\n---\n"  # the defect: complete at the base, must not be under the contract
SILENCE_TXT = HEADER_ONLY + "\nNo speech detected: 600.0s of audio, 0.0s of speech after VAD.\n"
WS_LINE_TXT = HEADER_ONLY + "\n[00:00 → 00:01] \n"  # timestamp but no text
VALID_TXT = HEADER_ONLY + "\n[00:00 → 00:01] tudo bem\n[00:01 → 00:03] beleza\n"
LONG_TXT = HEADER_ONLY + "\n[1:39:00 → 1:39:05] texto\n[12:00:00 → 12:00:03] fim\n"  # >99 min and multi-digit hours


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


# ── Retention: purge_old_recordings with explicit recordings_dir ──────────


def test_pin_retention_default_off_never_deletes(tmp_path, monkeypatch):
    """No env var + module default 0.0 → retention disabled → nothing is purged."""
    monkeypatch.delenv("MEETCAP_RETENTION_DAYS", raising=False)
    monkeypatch.setattr(meetcap, "MEETCAP_RETENTION_DAYS", 0.0)
    wav, _ = make_recording(tmp_path, "expired-valid", 30, VALID_TXT)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=None)

    assert purged == []
    assert wav.exists()


def test_pin_retention_zero_never_deletes(tmp_path):
    """retention_days=0 is the disabled sentinel: an expired WAV with a complete transcript survives."""
    wav, _ = make_recording(tmp_path, "expired-zero", 30, VALID_TXT)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=0)

    assert purged == []
    assert wav.exists()


def test_pin_expired_wav_with_valid_transcript_is_purged_and_txt_kept(tmp_path):
    """Documented policy (README L246/L430): expired WAV + complete transcript → WAV purged, .txt preserved."""
    wav, txt = make_recording(tmp_path, "expired-valid", 10, VALID_TXT)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)

    assert purged == [wav]
    assert not wav.exists(), "WAV must be purged"
    assert txt.exists(), "Transcript .txt must be preserved"


def test_pin_expired_wav_with_long_recording_transcript_is_purged(tmp_path):
    """Invariant 8: >99-min lines with multi-digit hours ([1:39:00 →], [12:00:00 →]) stay complete."""
    wav, _ = make_recording(tmp_path, "expired-long", 10, LONG_TXT)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)

    assert purged == [wav]
    assert not wav.exists()


def test_pin_recent_wav_with_valid_transcript_kept(tmp_path):
    """WAV newer than the retention window is kept even with a complete transcript."""
    wav, _ = make_recording(tmp_path, "recent-valid", 3, VALID_TXT)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)

    assert purged == []
    assert wav.exists()


def test_pin_expired_wav_without_txt_kept(tmp_path):
    """Invariant 3: an expired WAV without a .txt is NEVER deleted."""
    wav, _ = make_recording(tmp_path, "no-txt", 10, None)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)

    assert purged == []
    assert wav.exists()


def test_pin_expired_wav_with_empty_txt_kept(tmp_path):
    """Invariant 3: an expired WAV with a 0-byte .txt is NEVER deleted."""
    wav, _ = make_recording(tmp_path, "empty-txt", 10, "")

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)

    assert purged == []
    assert wav.exists()


def test_opt_in_preserves_header_only_transcript_wav(tmp_path):
    """Invariant 1: a header-only .txt is not complete → its expired WAV must survive opt-in retention."""
    wav, txt = make_recording(tmp_path, "header-only", 10, HEADER_ONLY)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)

    assert purged == []
    assert wav.exists()
    assert txt.exists()


def test_opt_in_preserves_silence_transcript_wav(tmp_path):
    """Invariant 3: a silence transcript is an explicit outcome, not grounds for deletion."""
    wav, _ = make_recording(tmp_path, "silence", 10, SILENCE_TXT)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)

    assert purged == []
    assert wav.exists()


def test_opt_in_preserves_whitespace_line_transcript_wav(tmp_path):
    """Invariant 3: a timestamp line with whitespace-only text is not a completed segment."""
    wav, _ = make_recording(tmp_path, "ws-line", 10, WS_LINE_TXT)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)

    assert purged == []
    assert wav.exists()


def test_mixed_dir_purges_only_the_complete_one(tmp_path):
    """Among four expired WAVs, only the one with a complete transcript is purged (invariant 3)."""
    h_wav, _ = make_recording(tmp_path, "mixed-h", 10, HEADER_ONLY)
    s_wav, _ = make_recording(tmp_path, "mixed-s", 10, SILENCE_TXT)
    v_wav, _ = make_recording(tmp_path, "mixed-v", 10, VALID_TXT)
    n_wav, _ = make_recording(tmp_path, "mixed-n", 10, None)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)

    assert purged == [v_wav]
    assert h_wav.exists()
    assert s_wav.exists()
    assert n_wav.exists()


def test_pin_purge_disabled_keeps_header_only_too(tmp_path):
    """Disabled retention (0) keeps everything, header-only transcripts included."""
    wav, _ = make_recording(tmp_path, "disabled-header", 10, HEADER_ONLY)

    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=0)

    assert purged == []
    assert wav.exists()


# ── Restart / hooks: real purge_old_recordings through the real call sites ─


def test_startup_purge_preserves_header_only_wav(tmp_path):
    """Invariant 3 at the daemon-startup call site: real run_server() → real purge_old_recordings()."""
    _reset_state()
    header_wav, _ = make_recording(tmp_path, "startup-header", 10, HEADER_ONLY)
    valid_wav, _ = make_recording(tmp_path, "startup-valid", 10, VALID_TXT)

    mock_pid = Mock()
    mock_pid.parent = tmp_path
    mock_sock = Mock()
    mock_sock.parent = tmp_path
    mock_server = MagicMock()
    mock_server.accept.side_effect = OSError("break loop")

    with patch("meetcap.acquire_single_instance", return_value=True), \
         patch("meetcap.PID_FILE", mock_pid), \
         patch("meetcap.SOCKET_PATH", mock_sock), \
         patch("meetcap.socket.socket", return_value=mock_server), \
         patch("meetcap.reconcile_export_jobs"), \
         patch("meetcap.start_export_worker"), \
         patch("meetcap.runtime_paths.ensure_runtime_dir"), \
         patch("meetcap.STATE_FILE", tmp_path / "state.json"), \
         patch("meetcap.RECORDINGS_DIR", tmp_path), \
         patch.dict(os.environ, {"MEETCAP_RETENTION_DAYS": "7"}), \
         patch("builtins.print"):
        try:
            meetcap.run_server()
        except OSError:
            pass
    _reset_state()

    assert header_wav.exists(), "header-only transcript never qualifies its WAV for deletion (invariant 3)"
    assert not valid_wav.exists(), "expired WAV with a complete transcript is purged on startup"


def test_post_stop_purge_preserves_header_only_wav(tmp_path):
    """Invariant 3 after stop_recording: the post-stop purge keeps header-only, removes complete."""
    _reset_state()
    header_wav, _ = make_recording(tmp_path, "stop-header", 10, HEADER_ONLY)
    valid_wav, _ = make_recording(tmp_path, "stop-valid", 10, VALID_TXT)

    proc = Mock()
    proc.poll.return_value = None
    proc.communicate.return_value = (b"", b"")
    meetcap.state.recording_proc = proc
    meetcap.state.recording_file = header_wav  # real 1024-byte WAV, > 44
    meetcap.state.is_recording = True

    with patch("meetcap.save_state"), \
         patch("meetcap.notify"), \
         patch("meetcap.RECORDINGS_DIR", tmp_path), \
         patch.dict(os.environ, {"MEETCAP_RETENTION_DAYS": "7"}), \
         patch("builtins.print"):
        res = meetcap.stop_recording()
    _reset_state()

    assert res["ok"] is True
    assert header_wav.exists(), "header-only transcript never qualifies its WAV for deletion (invariant 3)"
    assert not valid_wav.exists(), "expired WAV with a complete transcript is purged after stop"
