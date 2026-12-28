"""Unit tests for guard hardening (contract §8).

Uses synthetic files and mocked ASR responses only.
"""

from __future__ import annotations

import json
import os
import subprocess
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

CANARY = "CANARY-HARDEN-9412"

COMPLETE_PRIOR_TXT = (
    "# Meetcap Transcript\n"
    "Date: 2026-01-01 10:00\n"
    "File: meeting-test.wav\n"
    "Model: medium (cpu/int8)\n"
    "Language: en (100.0%)\n"
    "Duration: 600.0s\n"
    "\n"
    "---\n"
    "\n"
    f"[00:00 → 00:05] {CANARY}\n"
)

OTHER_WRITER_TXT = (
    "# Meetcap Transcript\n"
    "Date: 2026-01-01 10:05\n"
    "File: meeting-test.wav\n"
    "Model: medium (cpu/int8)\n"
    "Language: en (100.0%)\n"
    "Duration: 600.0s\n"
    "\n"
    "---\n"
    "\n"
    "[00:00 → 00:05] written by another writer\n"
)


class _FakeResponse:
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


def _install_local_model(monkeypatch: pytest.MonkeyPatch, segments, info) -> Mock:
    mock_model = Mock()
    mock_model.transcribe.return_value = (segments, info)
    monkeypatch.setattr("faster_whisper.WhisperModel", lambda *a, **k: mock_model)
    return mock_model


def _install_router(monkeypatch: pytest.MonkeyPatch, payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    monkeypatch.setattr(meetcap, "transcribe_via_router", ORIGINAL_ROUTER)
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=1800: _FakeResponse(body),
    )


def _silence_info(duration_after_vad: float = 0.0) -> SimpleNamespace:
    return SimpleNamespace(
        language="en",
        language_probability=1.0,
        duration=600.0,
        duration_after_vad=duration_after_vad,
    )


def _valid_segments() -> list[SimpleNamespace]:
    return [SimpleNamespace(start=0.0, end=3.0, text="fresh local transcript")]


def _valid_router_payload() -> dict:
    return {
        "model": "whisper-turbo",
        "language": "en",
        "duration": 3.0,
        "segments": [{"start": 0.0, "end": 3.0, "text": "fresh router transcript"}],
    }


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


# ── Step 2: unified write path (contract §8.2-8.6) ───────────────────


def test_newline_filename_silence_preserves_complete_prior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path, "x\n[00:00 → 00:01] y.wav")
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    _install_local_model(monkeypatch, [], _silence_info(0.0))

    with pytest.raises(meetcap.IncompleteTranscriptError) as exc_info:
        meetcap.transcribe(wav_path)

    assert "previous complete transcript preserved" in str(exc_info.value)
    assert CANARY not in str(exc_info.value)
    assert txt_path.read_bytes() == prior_bytes
    assert list(tmp_path.glob("*.tmp")) == []


def test_newline_filename_silence_without_prior_is_not_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path, "x\n[00:00 → 00:01] y.wav")
    txt_path = wav_path.with_suffix(".txt")

    _install_local_model(monkeypatch, [], _silence_info(0.0))

    out = meetcap.transcribe(wav_path)
    assert Path(out) == txt_path
    assert "No speech detected:" in txt_path.read_text(encoding="utf-8")
    assert meetcap._is_transcript_complete(txt_path) is False
    assert list(tmp_path.glob("*.tmp")) == []


def test_unreadable_prior_preserved_on_local_silence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.geteuid() == 0:
        pytest.skip("chmod 0o000 is still readable as root")
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    _install_local_model(monkeypatch, [], _silence_info(0.0))

    txt_path.chmod(0o000)
    try:
        with pytest.raises(meetcap.IncompleteTranscriptError) as exc_info:
            meetcap.transcribe(wav_path)
    finally:
        txt_path.chmod(0o644)

    msg = str(exc_info.value)
    assert "unreadable" in msg
    assert wav_path.name in msg
    assert CANARY not in msg
    assert txt_path.read_bytes() == prior_bytes
    assert wav_path.is_file()
    assert list(tmp_path.glob("*.tmp")) == []


def test_race_txt_created_during_write_preserves_other_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")

    _install_local_model(monkeypatch, _valid_segments(), _silence_info(3.0))

    real_fdopen = meetcap.os.fdopen
    injected = False

    def _racy_fdopen(fd: int, *args, **kwargs):
        nonlocal injected
        if not injected:
            injected = True
            txt_path.write_text(OTHER_WRITER_TXT, encoding="utf-8")
        return real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(meetcap.os, "fdopen", _racy_fdopen)

    with pytest.raises(meetcap.IncompleteTranscriptError, match="changed during transcription"):
        meetcap.transcribe(wav_path)

    assert injected is True
    assert txt_path.read_text(encoding="utf-8") == OTHER_WRITER_TXT
    assert list(tmp_path.glob("*.tmp")) == []


def test_preexisting_readonly_tmp_is_not_deleted_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.geteuid() == 0:
        pytest.skip("chmod 0o444 is still writable as root")
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    tmp_file = wav_path.with_suffix(".tmp")
    preexisting_bytes = b"pre-existing sentinel tmp content\n"
    tmp_file.write_bytes(preexisting_bytes)
    tmp_file.chmod(0o444)

    _install_local_model(monkeypatch, _valid_segments(), _silence_info(3.0))

    try:
        meetcap.transcribe(wav_path)
        assert tmp_file.exists()
        assert tmp_file.read_bytes() == preexisting_bytes
        assert meetcap._is_transcript_complete(txt_path) is True

        txt_path.unlink()
        monkeypatch.setattr(
            meetcap.os,
            "replace",
            lambda src, dst: (_ for _ in ()).throw(OSError("disk full")),
        )
        with pytest.raises(OSError, match="disk full"):
            meetcap.transcribe(wav_path)
        assert tmp_file.exists()
        assert tmp_file.read_bytes() == preexisting_bytes
        assert sorted(p.name for p in tmp_path.glob("*.tmp")) == [tmp_file.name]
    finally:
        if tmp_file.exists():
            tmp_file.chmod(0o644)


class _FailingFdWriter:
    def __init__(self, real_file, exc: BaseException) -> None:
        self._real = real_file
        self._exc = exc

    def write(self, data: str) -> int:
        self._real.write(data[:7])
        self._real.flush()
        raise self._exc

    def __enter__(self) -> _FailingFdWriter:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._real.close()
        return False


def test_unicode_encode_error_cleans_own_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    _install_local_model(monkeypatch, _valid_segments(), _silence_info(3.0))

    real_fdopen = meetcap.os.fdopen
    exc = UnicodeEncodeError("ascii", "\u2192", 0, 1, "ordinal not in range(128)")
    monkeypatch.setattr(
        meetcap.os,
        "fdopen",
        lambda fd, *a, **k: _FailingFdWriter(real_fdopen(fd, *a, **k), exc),
    )

    with pytest.raises(UnicodeEncodeError):
        meetcap.transcribe(wav_path)

    assert list(tmp_path.glob("*.tmp")) == []
    assert txt_path.read_bytes() == prior_bytes


def test_router_unicode_encode_error_cleans_own_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    _install_router(monkeypatch, _valid_router_payload())

    real_fdopen = meetcap.os.fdopen
    exc = UnicodeEncodeError("ascii", "\u2192", 0, 1, "ordinal not in range(128)")
    monkeypatch.setattr(
        meetcap.os,
        "fdopen",
        lambda fd, *a, **k: _FailingFdWriter(real_fdopen(fd, *a, **k), exc),
    )

    with pytest.raises(UnicodeEncodeError):
        meetcap.transcribe_via_router(wav_path)

    assert list(tmp_path.glob("*.tmp")) == []
    assert txt_path.read_bytes() == prior_bytes


def test_pin_cleanup_unlink_error_does_not_mask_original_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    _install_local_model(monkeypatch, _valid_segments(), _silence_info(3.0))

    unlink_calls: list[str] = []

    def _disk_full(src, dst) -> None:
        raise OSError("disk full")

    def _unlink_fail(path) -> None:
        unlink_calls.append(str(path))
        raise OSError("unlink denied")

    monkeypatch.setattr(meetcap.os, "replace", _disk_full)
    monkeypatch.setattr(meetcap.os, "unlink", _unlink_fail)

    with pytest.raises(OSError, match="disk full"):
        meetcap.transcribe(wav_path)

    assert len(unlink_calls) == 1
    assert unlink_calls[0].endswith(".tmp")
    assert txt_path.read_bytes() == prior_bytes


# ── Step 1 (§9.1): single-line header fields ─────────────────────────


@pytest.mark.parametrize(
    "filename",
    [
        "x\n---\n[00:00 → 00:01] y.wav",
        "x\n  ---  \n[00:00 → 00:01] y.wav",
    ],
)
def test_header_injection_filename_preserves_priors_and_stays_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    wav_path = _make_wav(tmp_path, filename)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    _install_local_model(monkeypatch, [], _silence_info(0.0))

    with pytest.raises(meetcap.IncompleteTranscriptError) as exc_info:
        meetcap.transcribe(wav_path)
    assert "previous complete transcript preserved" in str(exc_info.value)
    assert CANARY not in str(exc_info.value)
    assert txt_path.read_bytes() == prior_bytes
    assert list(tmp_path.glob("*.tmp")) == []

    if os.geteuid() != 0:
        txt_path.chmod(0o000)
        try:
            with pytest.raises(meetcap.IncompleteTranscriptError) as exc_info:
                meetcap.transcribe(wav_path)
        finally:
            txt_path.chmod(0o644)
        assert "unreadable" in str(exc_info.value)
        assert txt_path.read_bytes() == prior_bytes

    txt_path.unlink()
    jobs_path = tmp_path / "jobs.json"
    monkeypatch.setattr(meetcap, "RECORDINGS_DIR", tmp_path)
    monkeypatch.setattr(meetcap, "export_jobs_path", lambda: jobs_path)
    monkeypatch.setattr(
        meetcap,
        "transcribe_via_router",
        lambda w: (_ for _ in ()).throw(RuntimeError("router down")),
    )
    monkeypatch.setattr(meetcap, "notify", lambda *a, **k: None)
    monkeypatch.setattr(meetcap, "save_state", lambda *a, **k: None)
    meetcap.state.is_transcribing = False
    meetcap.state.last_error = None

    result = meetcap.do_transcribe_last()
    assert result["ok"] is True
    assert result["silence"] is True

    body = txt_path.read_text(encoding="utf-8")
    lines = body.splitlines()
    file_idx = next(i for i, line in enumerate(lines) if line.startswith("File:"))
    assert lines[file_idx + 1].startswith("Model:")
    assert sum(1 for line in lines if line == "---") == 1
    assert meetcap._is_transcript_complete(txt_path) is False
    assert not jobs_path.exists() or meetcap.load_export_jobs(jobs_path) == []

    old_ts = 100 * 86400
    os.utime(wav_path, (old_ts, old_ts))
    purged = meetcap.purge_old_recordings(recordings_dir=tmp_path, retention_days=7)
    assert wav_path not in purged
    assert wav_path.exists()


def test_router_header_injection_sanitizes_model_and_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path, "router-inject.wav")
    payload = {
        "model": "m\n---\n[00:00 → 00:01] fake\r\x85x",
        "language": "en\r\n---\n[00:00 → 00:02] fake\x00y",
        "duration": 2.0,
        "segments": [{"start": 0.0, "end": 1.0, "text": "real line"}],
    }
    _install_router(monkeypatch, payload)

    out = Path(meetcap.transcribe_via_router(wav_path))
    body = out.read_text(encoding="utf-8")
    lines = body.splitlines()

    assert sum(1 for line in lines if line == "---") == 1
    file_idx = next(i for i, line in enumerate(lines) if line.startswith("File:"))
    assert lines[file_idx + 1].startswith("Model:")
    assert lines[file_idx + 2].startswith("Language:")
    assert lines[file_idx + 3].startswith("Duration:")
    assert "\x00" not in lines[file_idx + 2]
    assert "\x85" not in lines[file_idx + 1]
    assert meetcap.transcript_segments.count_timestamped_lines(body) == 1


# ── Step 2 (§9.5): exact separator line ──────────────────────────────


def test_padded_separator_is_not_treated_as_separator(tmp_path: Path) -> None:
    assert (
        transcript_segments.count_timestamped_lines("a\n  ---  \nno speech\n") == 0
    )
    # Padded "---" is content, not a separator; per §8.1 a text with no exact
    # separator counts all timestamped lines as body-only input.
    assert (
        transcript_segments.count_timestamped_lines(
            "[00:00 → 00:01] hdr\n  ---  \nno speech\n"
        )
        == 1
    )
    assert (
        transcript_segments.count_timestamped_lines(
            "# h\nFile: x\n\n---\n\n[00:00 → 00:01] ok\n"
        )
        == 1
    )

    padded_txt = tmp_path / "padded.txt"
    padded_txt.write_text(
        "# Meetcap Transcript\nFile: p.wav\n\n  ---  \n\n[00:00 → 00:01] ok\n",
        encoding="utf-8",
    )
    assert meetcap._is_transcript_complete(padded_txt) is False
    state, _ = meetcap._classify_prior_transcript(padded_txt)
    assert state == "incomplete"

    crlf_txt = tmp_path / "crlf.txt"
    crlf_txt.write_bytes(b"# H\r\n---\r\n[00:00 \xe2\x86\x92 00:01] hi\r\n")
    assert meetcap._is_transcript_complete(crlf_txt) is True
    assert meetcap._classify_prior_transcript(crlf_txt)[0] == "complete"


# ── Step 3 (§9.2 & §9.4): unique temp file and explicit UTF-8 ────────


def test_stale_writable_tmp_untouched_after_success_and_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path, "stale.wav")
    txt_path = wav_path.with_suffix(".txt")
    stale_tmp = wav_path.with_suffix(".tmp")
    stale_tmp.write_bytes(b"STALE-WRITABLE-TMP")

    _install_local_model(monkeypatch, _valid_segments(), _silence_info(3.0))

    meetcap.transcribe(wav_path)
    assert stale_tmp.exists()
    assert stale_tmp.read_bytes() == b"STALE-WRITABLE-TMP"
    assert meetcap._is_transcript_complete(txt_path) is True
    assert sorted(p.name for p in tmp_path.glob("*.tmp")) == [stale_tmp.name]

    txt_path.unlink()
    monkeypatch.setattr(
        meetcap.os,
        "replace",
        lambda src, dst: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(OSError, match="disk full"):
        meetcap.transcribe(wav_path)

    assert stale_tmp.exists()
    assert stale_tmp.read_bytes() == b"STALE-WRITABLE-TMP"
    assert sorted(p.name for p in tmp_path.glob("*.tmp")) == [stale_tmp.name]


def test_input_named_rec_tmp_transcribed_without_touching_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = tmp_path / "rec.tmp"
    rec.write_bytes(b"RIFF-SYNTH-AUDIO")
    _install_local_model(monkeypatch, _valid_segments(), _silence_info(3.0))
    monkeypatch.setattr(meetcap, "notify", lambda *a, **k: None)
    monkeypatch.setattr(meetcap, "save_state", lambda *a, **k: None)

    result = meetcap.standalone_transcribe_cmd(str(rec))
    out = Path(result["file"])
    assert result["ok"] is True
    assert out.name == "rec.txt"
    assert "[00:00 → 00:03] fresh local transcript" in out.read_text(encoding="utf-8")
    assert rec.exists()
    assert rec.read_bytes() == b"RIFF-SYNTH-AUDIO"
    assert sorted(p.name for p in tmp_path.glob("*.tmp")) == ["rec.tmp"]


def test_broken_symlink_and_loop_at_tmp_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_local_model(monkeypatch, _valid_segments(), _silence_info(3.0))

    wav_broken = _make_wav(tmp_path, "broken.wav")
    broken_tmp = wav_broken.with_suffix(".tmp")
    broken_tmp.symlink_to(tmp_path / "nowhere")
    meetcap.transcribe(wav_broken)
    assert broken_tmp.is_symlink()
    assert sorted(p.name for p in tmp_path.glob("*.tmp")) == [broken_tmp.name]

    wav_loop = _make_wav(tmp_path, "loop.wav")
    loop_tmp = wav_loop.with_suffix(".tmp")
    loop_tmp.symlink_to(loop_tmp.name)
    meetcap.transcribe(wav_loop)
    assert loop_tmp.is_symlink()
    assert sorted(p.name for p in tmp_path.glob("*.tmp")) == sorted(
        [broken_tmp.name, loop_tmp.name]
    )


def test_fdopen_called_with_utf8_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path, "enc.wav")
    _install_local_model(monkeypatch, _valid_segments(), _silence_info(3.0))

    real_fdopen = meetcap.os.fdopen
    seen: list[str | None] = []

    def _spy_fdopen(fd: int, *args, **kwargs):
        seen.append(kwargs.get("encoding"))
        return real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(meetcap.os, "fdopen", _spy_fdopen)
    meetcap.transcribe(wav_path)
    assert seen == ["utf-8"]


def test_write_transcript_under_lc_all_c_subprocess(tmp_path: Path) -> None:
    wav_path = tmp_path / "locale.wav"
    wav_path.write_bytes(b"\x00" * 64)
    code = (
        "import json, sys; from pathlib import Path; from types import SimpleNamespace; "
        "from unittest.mock import Mock; "
        f"sys.path.insert(0, {SRC_DIR!r}); "
        "import faster_whisper, meetcap; "
        "m = Mock(); "
        "m.transcribe.return_value = ("
        "[SimpleNamespace(start=0.0, end=1.0, text='oi')], "
        "SimpleNamespace(language='en', language_probability=1.0, duration=1.0, duration_after_vad=1.0)); "
        "faster_whisper.WhisperModel = lambda *a, **k: m; "
        "meetcap.notify = lambda *a, **k: None; meetcap.save_state = lambda *a, **k: None; "
        f"out = Path(meetcap.transcribe(Path({str(wav_path)!r}))); "
        "print(json.dumps({'complete': meetcap._is_transcript_complete(out)}))"
    )
    env = {
        **os.environ,
        "TMPDIR": "/tmp",
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
    }
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"complete": True}


# ── Step 4 (§9.3): stat-only classification and re-check ─────────────


def test_symlink_loop_prior_classified_unreadable_and_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path, "eloop.wav")
    loop_txt = wav_path.with_suffix(".txt")
    loop_txt.symlink_to(loop_txt.name)

    assert meetcap._classify_prior_transcript(loop_txt) == ("unreadable", None)

    _install_local_model(monkeypatch, [], _silence_info(0.0))
    with pytest.raises(meetcap.IncompleteTranscriptError, match="unreadable"):
        meetcap.transcribe(wav_path)

    assert loop_txt.is_symlink()
    assert list(tmp_path.glob("*.tmp")) == []


def test_symlink_loop_appearing_during_write_raises_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path, "eloop-race.wav")
    txt_path = wav_path.with_suffix(".txt")

    _install_local_model(monkeypatch, _valid_segments(), _silence_info(3.0))

    real_fdopen = meetcap.os.fdopen

    def _inject_loop(fd: int, *args, **kwargs):
        if not txt_path.is_symlink():
            txt_path.symlink_to(txt_path.name)
        return real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(meetcap.os, "fdopen", _inject_loop)

    with pytest.raises(meetcap.IncompleteTranscriptError, match="unreadable") as exc_info:
        meetcap.transcribe(wav_path)

    assert wav_path.name in str(exc_info.value)
    assert txt_path.is_symlink()
    assert list(tmp_path.glob("*.tmp")) == []


def test_same_length_utime_replacement_during_write_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path, "utime-race.wav")
    txt_path = wav_path.with_suffix(".txt")

    other_complete = f"# Meetcap Transcript\n---\n[00:00 → 00:02] {CANARY}\n"
    prefix = "# Meetcap Transcript\n---\n"
    prior_incomplete = prefix + (" " * (len(other_complete.encode("utf-8")) - len(prefix.encode("utf-8"))))
    assert len(prior_incomplete.encode("utf-8")) == len(other_complete.encode("utf-8"))

    txt_path.write_text(prior_incomplete, encoding="utf-8")
    st_before = txt_path.stat()

    _install_local_model(monkeypatch, [], _silence_info(0.0))

    real_fdopen = meetcap.os.fdopen
    injected = False

    def _replace_same_len(fd: int, *args, **kwargs):
        nonlocal injected
        if not injected:
            injected = True
            other_tmp = tmp_path / "other.staging"
            other_tmp.write_text(other_complete, encoding="utf-8")
            os.utime(other_tmp, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
            os.replace(other_tmp, txt_path)
        return real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(meetcap.os, "fdopen", _replace_same_len)

    with pytest.raises(meetcap.IncompleteTranscriptError, match="changed during transcription"):
        meetcap.transcribe(wav_path)

    assert injected is True
    assert CANARY in txt_path.read_text(encoding="utf-8")
    assert list(tmp_path.glob("*.tmp")) == []
