"""Unit tests for the retranscription guard and write-failure cleanup (contract §7).

Uses synthetic files and mocked ASR responses only.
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

# Capture the real router writer before conftest's autouse fixture replaces it.
ORIGINAL_ROUTER = meetcap.transcribe_via_router

CANARY = "CANARY-PRIOR-7391"

COMPLETE_PRIOR_TXT = (
    "# Meetcap Transcript\n"
    "Date: 2026-01-01 10:00\n"
    "File: meeting-test.wav\n"
    "Model: whisper-turbo (router/cuda/float16)\n"
    "Language: en\n"
    "Duration: 600.0s\n"
    "\n"
    "---\n"
    "\n"
    f"[00:00 → 00:05] {CANARY}\n"
)

HEADER_ONLY_TXT = (
    "# Meetcap Transcript\n"
    "Date: 2026-01-01 10:00\n"
    "File: meeting-test.wav\n"
    "Model: whisper-turbo (router/cuda/float16)\n"
    "Language: en\n"
    "Duration: 600.0s\n"
    "\n"
    "---\n"
    "\n"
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


def _silence_info(duration_after_vad: float) -> SimpleNamespace:
    return SimpleNamespace(
        language="en",
        language_probability=1.0,
        duration=600.0,
        duration_after_vad=duration_after_vad,
    )


def _valid_router_payload(text: str = "updated router transcript") -> dict:
    return {
        "model": "whisper-turbo",
        "language": "en",
        "duration": 10.0,
        "segments": [{"start": 0.0, "end": 4.0, "text": text}],
    }


@pytest.mark.parametrize("duration_after_vad", [0.0, 0.5, 1.0])
def test_complete_prior_preserved_on_local_silence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duration_after_vad: float
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    _install_local_model(monkeypatch, [], _silence_info(duration_after_vad))

    with pytest.raises(meetcap.IncompleteTranscriptError) as exc_info:
        meetcap.transcribe(wav_path)

    assert txt_path.read_bytes() == prior_bytes
    assert list(tmp_path.glob("*.tmp")) == []
    assert wav_path.is_file()
    msg = str(exc_info.value)
    assert wav_path.name in msg
    assert "previous complete transcript preserved" in msg
    assert (
        f"retranscription yielded no speech (duration_after_vad={duration_after_vad:.1f}s)"
        in msg
    )
    assert CANARY not in msg


def test_pin_no_prior_writes_silence_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    _install_local_model(monkeypatch, [], _silence_info(0.0))

    out = meetcap.transcribe(wav_path)
    txt_path = wav_path.with_suffix(".txt")
    assert Path(out) == txt_path
    content = txt_path.read_text(encoding="utf-8")
    assert "No speech detected: 600.0s of audio, 0.0s of speech after VAD." in content
    assert meetcap._is_transcript_complete(txt_path) is False
    assert list(tmp_path.glob("*.tmp")) == []


def test_header_only_prior_replaced_by_silence_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(HEADER_ONLY_TXT, encoding="utf-8")
    _install_local_model(monkeypatch, [], _silence_info(0.0))

    out = meetcap.transcribe(wav_path)
    assert Path(out) == txt_path
    content = txt_path.read_text(encoding="utf-8")
    assert "No speech detected: 600.0s of audio, 0.0s of speech after VAD." in content
    assert meetcap._is_transcript_complete(txt_path) is False
    assert list(tmp_path.glob("*.tmp")) == []


def test_complete_prior_replaced_by_valid_local_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    fixed_tmp = wav_path.with_suffix(".tmp")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")

    segments = [SimpleNamespace(start=0.0, end=3.0, text="fresh local transcript")]
    _install_local_model(monkeypatch, segments, _silence_info(3.0))

    real_replace = meetcap.os.replace
    calls: list[tuple[Path, Path]] = []

    def _spy_replace(src, dst) -> None:
        calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(meetcap.os, "replace", _spy_replace)

    out = meetcap.transcribe(wav_path)
    assert Path(out) == txt_path
    assert len(calls) == 1
    src, dst = calls[0]
    assert src.parent == tmp_path
    assert src.suffix == ".tmp"
    assert src != fixed_tmp
    assert src.name.startswith(f"{wav_path.stem}.")
    assert dst == txt_path
    content = txt_path.read_text(encoding="utf-8")
    assert "[00:00 → 00:03] fresh local transcript" in content
    assert CANARY not in content
    assert list(tmp_path.glob("*.tmp")) == []


def test_local_os_replace_failure_preserves_prior_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    segments = [SimpleNamespace(start=0.0, end=3.0, text="new content")]
    _install_local_model(monkeypatch, segments, _silence_info(3.0))

    def _raising_replace(src, dst) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(meetcap.os, "replace", _raising_replace)

    with pytest.raises(OSError, match="simulated replace failure"):
        meetcap.transcribe(wav_path)

    assert txt_path.read_bytes() == prior_bytes
    assert list(tmp_path.glob("*.tmp")) == []


class _FailingFdWriter:
    def __init__(self, real_file, exc: BaseException) -> None:
        self._real = real_file
        self._exc = exc

    def write(self, data: str) -> int:
        # Simulate a partial write before raising.
        self._real.write(data[:7])
        self._real.flush()
        raise self._exc

    def __enter__(self) -> _FailingFdWriter:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._real.close()
        return False


def test_local_write_text_failure_preserves_prior_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    segments = [SimpleNamespace(start=0.0, end=3.0, text="new content")]
    _install_local_model(monkeypatch, segments, _silence_info(3.0))

    real_fdopen = meetcap.os.fdopen
    monkeypatch.setattr(
        meetcap.os,
        "fdopen",
        lambda fd, *a, **k: _FailingFdWriter(
            real_fdopen(fd, *a, **k), OSError("simulated write failure")
        ),
    )

    with pytest.raises(OSError, match="simulated write failure"):
        meetcap.transcribe(wav_path)

    assert txt_path.read_bytes() == prior_bytes
    assert list(tmp_path.glob("*.tmp")) == []


def test_router_os_replace_failure_preserves_prior_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    _install_router(monkeypatch, _valid_router_payload())

    def _raising_replace(src, dst) -> None:
        raise OSError("simulated router replace failure")

    monkeypatch.setattr(meetcap.os, "replace", _raising_replace)

    with pytest.raises(OSError, match="simulated router replace failure"):
        meetcap.transcribe_via_router(wav_path)

    assert txt_path.read_bytes() == prior_bytes
    assert list(tmp_path.glob("*.tmp")) == []


def test_router_write_text_failure_preserves_prior_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")
    prior_bytes = txt_path.read_bytes()

    _install_router(monkeypatch, _valid_router_payload())

    real_fdopen = meetcap.os.fdopen
    monkeypatch.setattr(
        meetcap.os,
        "fdopen",
        lambda fd, *a, **k: _FailingFdWriter(
            real_fdopen(fd, *a, **k), OSError("simulated router write failure")
        ),
    )

    with pytest.raises(OSError, match="simulated router write failure"):
        meetcap.transcribe_via_router(wav_path)

    assert txt_path.read_bytes() == prior_bytes
    assert list(tmp_path.glob("*.tmp")) == []


def test_router_replaces_complete_prior_with_valid_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav_path = _make_wav(tmp_path)
    txt_path = wav_path.with_suffix(".txt")
    fixed_tmp = wav_path.with_suffix(".tmp")
    txt_path.write_text(COMPLETE_PRIOR_TXT, encoding="utf-8")

    _install_router(monkeypatch, _valid_router_payload("updated router transcript"))

    real_replace = meetcap.os.replace
    calls: list[tuple[Path, Path]] = []

    def _spy_replace(src, dst) -> None:
        calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(meetcap.os, "replace", _spy_replace)

    out = meetcap.transcribe_via_router(wav_path)
    assert Path(out) == txt_path
    assert len(calls) == 1
    src, dst = calls[0]
    assert src.parent == tmp_path
    assert src.suffix == ".tmp"
    assert src != fixed_tmp
    assert src.name.startswith(f"{wav_path.stem}.")
    assert dst == txt_path
    content = txt_path.read_text(encoding="utf-8")
    assert "[00:00 → 00:04] updated router transcript" in content
    assert CANARY not in content
    assert meetcap._is_transcript_complete(txt_path) is True
    assert list(tmp_path.glob("*.tmp")) == []
