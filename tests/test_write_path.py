"""Contract tests for write-path final hardening (§9 of the transcript
completeness contract, `.scratch/contract.md`).

Black-box tests against ``src/meetcap.py`` using synthetic files and mocked
model/router responses only. No real router, model, daemon, or vault is used.

Naming convention:
- ``test_pin_*`` — already true at base; regression guards that PASS at base.
- ``test_*`` (without ``pin``) — §9 behavior that must FAIL inside the body at
  base (RED-on-base evidence) and pass once §9 lands.

The brief listed ``test_pin_broken_symlink_at_tmp_untouched`` as a pin, but at
base the fixed ``<stem>.tmp`` path is exactly what the writer touches (the
symlink's target is created in place, or the link is deleted by cleanup), so it
fails at base: it is misclassified and is kept here as the contract test
``test_broken_symlink_at_tmp_untouched``.
"""

import json
import os
import subprocess
import tempfile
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

# ── Contract fixture bodies (synthetic only — no real transcript material) ──

# Exactly one timestamped body line, so the exact-separator pin holds.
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
)

# A complete transcript a competing writer installs mid-write (§9 race test).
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
    "[00:02 → 00:04] written by another writer\n"
)

# Recording names that fake a `---` separator in the transcript header once the
# "File:" line is split on the embedded newline (§9 finding 3b(a)/(f)).
EMBEDDED_SEP_STEM = "x\n---\n[00:00 → 00:01] y"
PADDED_SEP_STEM = "x\n  ---  \n[00:00 → 00:01] y"

# Valid local-model segments (whisper Segment-like attribute objects).
VALID_MODEL_SEGMENTS = [SimpleNamespace(start=0.0, end=2.0, text="synthetic speech")]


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
    """Common patch stack for do_transcribe_last tests; returns jobs_path."""
    jobs_path = tmp_path / "jobs.json"
    monkeypatch.setattr(meetcap, "RECORDINGS_DIR", tmp_path)
    monkeypatch.setattr(meetcap, "export_jobs_path", lambda: jobs_path)
    monkeypatch.setattr(meetcap, "save_state", Mock())
    monkeypatch.setattr(meetcap, "notify", Mock())
    return jobs_path


# ── §9.6 Recording names that fake the `---` separator ─────────────────────


def test_embedded_separator_name_preserves_complete_prior(tmp_path, monkeypatch):
    """Embedded `---` in the wav name must not make a silence transcript count
    complete: retranscription over a complete prior raises, prior byte-identical,
    no *.tmp left behind."""
    wav = make_recording(tmp_path, EMBEDDED_SEP_STEM, 1.0, VALID_TXT)
    txt = wav.with_suffix(".txt")
    prior_bytes = txt.read_bytes()

    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav)

    assert txt.read_bytes() == prior_bytes
    assert wav.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_padded_embedded_separator_name_preserves_complete_prior(tmp_path, monkeypatch):
    """A whitespace-padded `---` line in the wav name (accepted by the base's
    strip-comparison) must not count as a separator: same outcome as the
    embedded-separator case."""
    wav = make_recording(tmp_path, PADDED_SEP_STEM, 1.0, VALID_TXT)
    txt = wav.with_suffix(".txt")
    prior_bytes = txt.read_bytes()

    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))

    with pytest.raises(meetcap.IncompleteTranscriptError):
        meetcap.transcribe(wav)

    assert txt.read_bytes() == prior_bytes
    assert wav.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_embedded_separator_name_preserves_unreadable_prior(tmp_path, monkeypatch):
    """Unreadable (0o000) prior + silence over an embedded-separator name →
    raise with `unreadable`, prior byte-identical, no *.tmp."""
    assert os.geteuid() != 0, "must not run as root: chmod 0o000 would not be unreadable"
    wav = make_recording(tmp_path, EMBEDDED_SEP_STEM, 1.0, VALID_TXT)
    txt = wav.with_suffix(".txt")
    prior_bytes = txt.read_bytes()

    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))

    os.chmod(txt, 0o000)
    try:
        with pytest.raises(meetcap.IncompleteTranscriptError) as excinfo:
            meetcap.transcribe(wav)
    finally:
        os.chmod(txt, 0o644)

    assert "unreadable" in str(excinfo.value)
    assert txt.read_bytes() == prior_bytes
    assert wav.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_embedded_separator_name_silence_is_not_complete(tmp_path, monkeypatch):
    """No prior + embedded-separator name + silence → transcript written, but
    `_is_transcript_complete` is False and `File:` is followed by `Model:` (no
    line break inside the header value)."""
    wav = make_recording(tmp_path, EMBEDDED_SEP_STEM, 1.0)
    txt = wav.with_suffix(".txt")

    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))

    result = meetcap.transcribe(wav)

    assert result == str(txt)
    assert meetcap._is_transcript_complete(txt) is False
    lines = txt.read_text(encoding="utf-8").splitlines()
    idx = next(i for i, line in enumerate(lines) if line.startswith("File:"))
    assert lines[idx + 1].startswith("Model:")


def test_embedded_separator_name_no_export_and_no_purge(tmp_path, monkeypatch):
    """Lifecycle: silence over an embedded-separator name → explicit silence
    outcome with no export job; an expired WAV with that transcript is not
    purged."""
    wav = make_recording(tmp_path, EMBEDDED_SEP_STEM, 1.0)
    txt = wav.with_suffix(".txt")

    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))
    _reset_state()
    jobs_path = _patch_retry_env(tmp_path, monkeypatch)

    result = meetcap.do_transcribe_last()

    assert result["ok"] is True, result
    assert result.get("silence") is True, result
    assert result["file"] == str(txt)
    assert meetcap.load_export_jobs(jobs_path) == []

    now = time.time()
    os.utime(wav, (now - 100 * 86400.0, now - 100 * 86400.0))
    meetcap.purge_old_recordings(tmp_path, 7)

    assert wav.exists(), "WAV with a non-complete transcript must never be purged"
    assert txt.exists()


# ── §9.1 Header fields are single-line (router path) ────────────────────────


def test_router_model_language_newlines_do_not_inject_separator(tmp_path, monkeypatch):
    """Router `model`/`language` values carrying `\\n---\\n[ts] x` must not
    inject separator or timestamped lines: the written transcript has the
    separator exactly once, one `Model:` line and one `Language:` line."""
    wav = make_recording(tmp_path, "router-nl", 1.0)
    txt = wav.with_suffix(".txt")

    body = json.dumps(
        {
            "segments": [{"start": 0.0, "end": 1.0, "text": "oi"}],
            "model": "m\n---\n[00:00 → 00:01] z",
            "language": "en\n---\n[00:00 → 00:02] w",
        }
    ).encode("utf-8")
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=1800: _FakeResponse(body),
    )

    result = ORIGINAL_ROUTER(wav)

    assert result == str(txt)
    lines = txt.read_text(encoding="utf-8").splitlines()
    assert sum(1 for line in lines if line == "---") == 1
    assert sum(1 for line in lines if line.startswith("Model:")) == 1
    assert sum(1 for line in lines if line.startswith("Language:")) == 1



@pytest.mark.parametrize("sep_char", ["\u2028", "\u2029"], ids=["line-separator", "paragraph-separator"])
def test_unicode_line_separators_in_name_do_not_inject_separator(tmp_path, monkeypatch, sep_char):
    """str.splitlines() also breaks on U+2028/U+2029 (categories Zl/Zp); the header sanitizer must
    replace them too, or a recording name can still plant a `---` line in the header (§9.1)."""
    wav = make_recording(tmp_path, f"x{sep_char}---{sep_char}[00:00 → 00:01] y", 1.0)
    txt = wav.with_suffix(".txt")
    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))

    meetcap.transcribe(wav)

    lines = txt.read_text(encoding="utf-8").splitlines()
    assert lines.count("---") == 1, lines
    assert meetcap._is_transcript_complete(txt) is False
    assert sep_char not in next(line for line in lines if line.startswith("File:"))


def test_non_utf8_byte_in_name_still_transcribes(tmp_path, monkeypatch):
    """A recording name with a byte that is not valid UTF-8 (surrogate-escaped by the OS)
    must not crash the UTF-8 header write: the name is sanitized like any other
    unprintable character (§9.1)."""
    raw_name = b"reun" + bytes([0xE9]) + b"one.wav"
    wav = tmp_path / os.fsdecode(raw_name)
    wav.write_bytes(b"\x00" * 1024)
    txt = wav.with_suffix(".txt")
    _install_local_model(monkeypatch, segments=VALID_MODEL_SEGMENTS, info=_make_info(0.5))

    result = meetcap.transcribe(wav)

    assert Path(result) == txt
    file_line = next(line for line in txt.read_text(encoding="utf-8").splitlines() if line.startswith("File:"))
    assert not any(0xD800 <= ord(ch) <= 0xDFFF for ch in file_line), "surrogate survived in the header"
    assert "reun" in file_line and file_line.endswith("one.wav")


# ── §9.1 Non-UTF-8 bytes in recording names: every entry point, under a strict UTF-8 stdout ──
# pytest's capture replaces sys.stdout with a buffer that does not enforce errors="strict", so a
# print() of a surrogate-escaped path only fails in a real UTF-8 process: these run in subprocesses
# with PYTHONIOENCODING=utf-8 (strict).


def _has_surrogate(text):
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _odd_named_wav(directory):
    return directory / os.fsdecode(b"reun" + bytes([0xE9]) + b"one.wav")


def _run_strict_stdout(tmp_path, body):
    wav = _odd_named_wav(tmp_path)
    wav.write_bytes(b"\x00" * 1024)
    code = (
        "import json, os, sys\n"
        "from types import SimpleNamespace\n"
        "from unittest.mock import Mock\n"
        "import faster_whisper, meetcap\n"
        "m = Mock()\n"
        + f"m.transcribe.return_value = ([SimpleNamespace(start=s['start'], end=s['end'], text=s['text']) for s in {body['segments']!r}], SimpleNamespace(language='en', language_probability=1.0, duration=600.0, duration_after_vad={body['vad']!r}))\n"
        + "faster_whisper.WhisperModel = lambda *a, **k: m\n"
        "import json as _j, urllib.request as _ur\n"
        "class _Resp:\n"
        "    def __enter__(self): return self\n"
        "    def __exit__(self, *a): return False\n"
        + f"    def read(self): return _j.dumps({body['router']!r}).encode()\n"
        + "_ur.urlopen = lambda *a, **k: _Resp()\n"
        "meetcap.notify = lambda *a, **k: None\n"
        + f"meetcap.RECORDINGS_DIR = __import__('pathlib').Path({str(tmp_path)!r})\n"
        + "meetcap.export_jobs_path = lambda: meetcap.RECORDINGS_DIR / 'jobs.json'\n"
        + "meetcap.save_state = lambda *a, **k: None\n"
        + "meetcap.state.is_recording = False; meetcap.state.recording_proc = None; meetcap.state.recording_file = None; meetcap.state.recording_since = None; meetcap.state.is_transcribing = False; meetcap.state.last_error = None\n"
        + "wav = __import__('pathlib').Path(sys.argv[1])\n"
        + body["call"] + "\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code, str(wav)],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "TMPDIR": "/tmp", "PYTHONPATH": "src", "PYTHONIOENCODING": "utf-8", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"},
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    ), wav


def test_non_utf8_name_local_transcribe_under_strict_stdout(tmp_path):
    """Local writer + print() of the odd-named paths: a real UTF-8 process must not crash."""
    proc, wav = _run_strict_stdout(tmp_path, {"segments": [{"start": 0.0, "end": 1.0, "text": "oi"}], "vad": 120.0, "router": {}, "call": "r = meetcap.transcribe(wav); print('RETURNED', r.endswith('.txt'))"})
    assert proc.returncode == 0, proc.stderr[-600:]
    assert "[DONE]" in proc.stdout and not _has_surrogate(proc.stdout)
    txt = wav.with_suffix(".txt")
    assert meetcap._is_transcript_complete(txt)
    file_line = next(line for line in txt.read_text(encoding="utf-8").splitlines() if line.startswith("File:"))
    assert not any(0xD800 <= ord(ch) <= 0xDFFF for ch in file_line) and file_line.endswith("one.wav")


def test_non_utf8_name_router_writer_under_strict_stdout(tmp_path):
    """Router multipart filename carries an odd name: the request body must still encode."""
    proc, wav = _run_strict_stdout(tmp_path, {"segments": [], "vad": 0.0, "router": {"segments": [{"start": 0.0, "end": 1.0, "text": "oi"}], "model": "m", "language": "en"}, "call": "r = meetcap.transcribe_via_router(wav); print('RETURNED', r.endswith('.txt'))"})
    assert proc.returncode == 0, proc.stderr[-600:]
    assert "[DONE via router]" in proc.stdout
    assert meetcap._is_transcript_complete(wav.with_suffix(".txt"))


def test_non_utf8_name_guard_message_is_printable_under_strict_stdout(tmp_path):
    """A preserved-transcript error naming an odd-named recording must reach the caller as the
    `ok False` outcome — the print of the message must not raise and mask it."""
    wav = _odd_named_wav(tmp_path)
    wav.write_bytes(b"\x00" * 1024)
    wav.with_suffix(".txt").write_text(VALID_TXT, encoding="utf-8")
    proc, _ = _run_strict_stdout(tmp_path, {"segments": [], "vad": 0.0, "router": {}, "call": "r = meetcap.do_transcribe_last(); print('RESULT', json.dumps(r)); print('RESULT', json.dumps({'prior_kept': 'CANARY-PRIOR-7391' in wav.with_suffix('.txt').read_text(encoding='utf-8')}))"})
    assert proc.returncode == 0, proc.stderr[-600:]
    payload = [line[len("RESULT "):] for line in proc.stdout.splitlines() if line.startswith("RESULT ")]
    result, tail = json.loads(payload[0]), json.loads(payload[1])
    assert result["ok"] is False and "preserved for" in result["error"]
    assert not _has_surrogate(result["error"]) and tail["prior_kept"] is True


def test_retention_print_for_non_utf8_name_under_strict_stdout(tmp_path):
    """Review round 3d NIT: purging an expired, odd-named recording must not abort the retention
    loop on the print of its name (opt-in retention, strict UTF-8 stdout)."""
    wav = _odd_named_wav(tmp_path)
    wav.write_bytes(b"\x00" * 1024)
    wav.with_suffix(".txt").write_text(VALID_TXT, encoding="utf-8")
    old = time.time() - 100 * 86400
    os.utime(wav, (old, old))
    code = (
        "import json, os, sys\n"
        "import meetcap\n"
        "meetcap.notify = lambda *a, **k: None\n"
        "purged = meetcap.purge_old_recordings(__import__('pathlib').Path(sys.argv[1]), 7)\n"
        "print('RESULT', json.dumps([p if isinstance(p, str) else p.name for p in purged]))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "TMPDIR": "/tmp", "PYTHONPATH": "src", "PYTHONIOENCODING": "utf-8", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"},
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert proc.returncode == 0, proc.stderr[-600:]
    assert "[RETENTION] Purged" in proc.stdout and not _has_surrogate(proc.stdout)
    assert not wav.exists() and json.loads(proc.stdout.split("RESULT ", 1)[1]) == [wav.name]


def test_fd_is_closed_when_fdopen_fails_after_mkstemp(tmp_path, monkeypatch):
    """§9.2: if wrapping the fresh descriptor fails, the descriptor is closed and the temp file
    removed; the original exception propagates."""
    wav = make_recording(tmp_path, "test", 1.0)
    real_mkstemp = tempfile.mkstemp
    seen = {}

    def spying_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        seen["fd"], seen["name"] = fd, name
        return fd, name

    def failing_fdopen(fd, *args, **kwargs):
        raise MemoryError("cannot wrap descriptor")

    monkeypatch.setattr(tempfile, "mkstemp", spying_mkstemp)
    monkeypatch.setattr(os, "fdopen", failing_fdopen)
    _install_local_model(monkeypatch, segments=VALID_MODEL_SEGMENTS, info=_make_info(0.5))

    with pytest.raises(MemoryError):
        meetcap._write_transcript(wav, VALID_TXT, "test")

    with pytest.raises(OSError):
        os.fstat(seen["fd"])  # closed
    assert not os.path.exists(seen["name"])


def test_local_model_language_newline_does_not_inject_separator(tmp_path, monkeypatch):
    """The local writer takes `Language:` from the model's `info.language`; a value with an
    embedded separator must not turn a silence transcript into a complete one (§9.1)."""
    wav = make_recording(tmp_path, "test", 1.0)
    txt = wav.with_suffix(".txt")
    _install_local_model(
        monkeypatch,
        segments=[],
        info=_make_info(0.0, language="en\n---\n[00:00 → 00:01] x"),
    )

    meetcap.transcribe(wav)

    text = txt.read_text(encoding="utf-8")
    assert [line for line in text.splitlines() if line == "---"] == ["---"], text
    assert "No speech detected" in text
    assert meetcap._is_transcript_complete(txt) is False
    language_line = next(line for line in text.splitlines() if line.startswith("Language:"))
    assert "\n" not in language_line and language_line.endswith(")"), language_line

# ── §9.2 The writer creates its own unique temporary file ───────────────────


def test_stale_writable_tmp_untouched_after_success(tmp_path, monkeypatch):
    """A pre-existing writable file at <stem>.tmp is byte-identical after a
    successful transcription; it is the only *.tmp in the directory."""
    wav = make_recording(tmp_path, "test", 1.0)
    txt = wav.with_suffix(".txt")
    stale = wav.with_suffix(".tmp")
    stale.write_text("STALE-11", encoding="utf-8")
    os.chmod(stale, 0o644)

    _install_local_model(monkeypatch, segments=VALID_MODEL_SEGMENTS, info=_make_info(0.0))

    result = meetcap.transcribe(wav)

    assert result == str(txt)
    assert stale.exists(), "pre-existing .tmp file must not be consumed by the writer"
    assert stale.read_bytes() == b"STALE-11"
    assert [p.name for p in tmp_path.glob("*.tmp") if p != stale] == []


def test_stale_writable_tmp_untouched_after_replace_failure(tmp_path, monkeypatch):
    """Same, when os.replace fails: the stale <stem>.tmp stays byte-identical,
    the OSError propagates, and no .txt appears."""
    wav = make_recording(tmp_path, "test", 1.0)
    txt = wav.with_suffix(".txt")
    stale = wav.with_suffix(".tmp")
    stale.write_text("STALE-11", encoding="utf-8")
    os.chmod(stale, 0o644)

    def failing_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(meetcap.os, "replace", failing_replace)
    _install_local_model(monkeypatch, segments=VALID_MODEL_SEGMENTS, info=_make_info(0.0))

    with pytest.raises(OSError):
        meetcap.transcribe(wav)

    assert stale.read_bytes() == b"STALE-11"
    assert [p.name for p in tmp_path.glob("*.tmp") if p != stale] == []
    assert not txt.exists()


def test_input_named_tmp_is_transcribed_to_txt_and_kept(tmp_path, monkeypatch):
    """An input recording named rec.tmp is transcribed to rec.txt and the input
    file is byte-identical afterwards."""
    rec_tmp = tmp_path / "rec.tmp"
    rec_tmp.write_bytes(b"RIFF-SYNTH")
    rec_txt = tmp_path / "rec.txt"

    _install_local_model(monkeypatch, segments=VALID_MODEL_SEGMENTS, info=_make_info(0.0))
    monkeypatch.setattr(meetcap, "notify", Mock())

    result = meetcap.standalone_transcribe_cmd(str(rec_tmp))

    assert result["ok"] is True, result
    assert result["file"] == str(rec_txt)
    assert rec_tmp.exists(), "input file named *.tmp must not be consumed"
    assert rec_tmp.read_bytes() == b"RIFF-SYNTH"


def test_broken_symlink_at_tmp_untouched(tmp_path, monkeypatch):
    """A broken symlink at <stem>.tmp must survive a successful transcription
    (the writer never touches a pre-existing .tmp entry).

    Listed as a pin in the lane brief, but misclassified: at base the fixed
    <stem>.tmp path is exactly what the base writer touches (the symlink's
    target is created in place, or the link is deleted by the failure cleanup),
    so the test fails at base — it is §9 behavior, kept as a contract test.
    """
    wav = make_recording(tmp_path, "test", 1.0)
    txt = wav.with_suffix(".txt")
    stale = wav.with_suffix(".tmp")
    stale.symlink_to(tmp_path / "missing-target")

    _install_local_model(monkeypatch, segments=VALID_MODEL_SEGMENTS, info=_make_info(0.0))

    result = meetcap.transcribe(wav)

    assert result == str(txt)
    assert stale.is_symlink(), "a broken symlink at the .tmp path must be left in place"



def _hook_tmp_file_write(monkeypatch, on_write):
    """Run on_write(file_object, kwargs) when the transcript writer writes its own temp file.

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
        def __init__(self, inner, armed, kwargs):
            self._inner, self._armed, self._kwargs = inner, armed, kwargs

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

        def write(self, data):
            if self._armed:
                self._armed = False
                on_write(self._inner, self._kwargs)
            return self._inner.write(data)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def _fdopen(fd, *args, **kwargs):
        return _Wrapped(real_fdopen(fd, *args, **kwargs), _name(fd).endswith(".tmp"), kwargs)

    monkeypatch.setattr(_os, "fdopen", _fdopen)

# ── §9.3 Classification and re-check by stat only ───────────────────────────


def test_symlink_loop_prior_is_unreadable(tmp_path, monkeypatch):
    """A symlink loop at <stem>.txt must classify as unreadable (not absent):
    silence retranscription raises ITE with `unreadable` (never a raw OSError),
    no *.tmp left behind."""
    wav = make_recording(tmp_path, "test", 1.0)
    txt = wav.with_suffix(".txt")
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    txt.symlink_to(loop)

    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))

    with pytest.raises(meetcap.IncompleteTranscriptError) as excinfo:
        meetcap.transcribe(wav)

    assert "unreadable" in str(excinfo.value)
    assert wav.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_same_length_replacement_during_write_is_preserved(tmp_path, monkeypatch):
    """A same-length replacement of the prior .txt with its mtime restored
    (new inode) between guard and replace → raise `changed during
    transcription`; the other writer's content stays; no *.tmp."""
    prior = OTHER_WRITER_TXT.replace("[00:02", "[00:0x")
    assert len(prior) == len(OTHER_WRITER_TXT)
    wav = make_recording(tmp_path, "test", 1.0, prior)
    txt = wav.with_suffix(".txt")

    def other_writer(_tmp_file, _kwargs):
        st = txt.stat()
        sibling = txt.with_suffix(".other-writer")
        sibling.write_text(OTHER_WRITER_TXT, encoding="utf-8")
        os.replace(sibling, txt)
        os.utime(txt, ns=(st.st_atime_ns, st.st_mtime_ns))

    _hook_tmp_file_write(monkeypatch, other_writer)
    _install_local_model(monkeypatch, segments=[], info=_make_info(0.0))

    with pytest.raises(meetcap.IncompleteTranscriptError, match="changed during transcription"):
        meetcap.transcribe(wav)

    assert "written by another writer" in txt.read_text(encoding="utf-8")
    assert list(tmp_path.glob("*.tmp")) == []


# ── §9.4 UTF-8 explicitly ────────────────────────────────────────────────────


def test_write_uses_utf8(tmp_path, monkeypatch):
    """The transcript writer must open its temporary file with an explicit encoding="utf-8"
    (spy on the os.fdopen call the writer uses since §9.2)."""
    wav = make_recording(tmp_path, "test", 1.0)
    txt = wav.with_suffix(".txt")

    calls = []
    _hook_tmp_file_write(monkeypatch, lambda _f, kwargs: calls.append(dict(kwargs)))
    _install_local_model(monkeypatch, segments=VALID_MODEL_SEGMENTS, info=_make_info(0.0))

    result = meetcap.transcribe(wav)

    assert result == str(txt)
    assert calls and calls[0].get("encoding") == "utf-8", calls


# ── §9.5 The separator is exactly `---` (pin) ───────────────────────────────


def test_pin_exact_separator_still_counts():
    """Pin: an exact `---` line still delimits the body for
    count_timestamped_lines (unchanged semantics)."""
    assert meetcap.transcript_segments.count_timestamped_lines(VALID_TXT) == 1
    assert (
        meetcap.transcript_segments.count_timestamped_lines(
            "# h\nFile: x\n\n---\n\n[00:00 → 00:01] a\n"
        )
        == 1
    )
