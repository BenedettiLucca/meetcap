# Transcript completeness and ASR response contract

Status: accepted contract for the Meetcap transcript-integrity work (private tracking issue).
Base: meetcap `eae876d`.
Scope: current Python daemon only. The Rust parity milestone (meetcap#55–62) and any ASR
model promotion (tracked separately in the private ASR evaluation backlog) are separate and must consume this document as an
acceptance contract, not change it.

## 1. Problem (verified at `eae876d`)

Both transcript writers build a header that already contains the `---` separator:

- `transcribe_via_router` (`src/meetcap.py` L311-361) formats `result.get("segments", [])`.
  A successful HTTP 200 whose JSON carries only `text`, omits `segments`, or carries an
  empty/whitespace/malformed segment list yields a transcript with zero timestamped lines.
- `transcribe` (`src/meetcap.py` L364-434) yields the same for a silent or empty
  `model.transcribe` result.
- `_is_transcript_complete` (`src/meetcap.py` L437-454) returns True for any non-empty
  file containing a `---` line, so a header-only file counts as complete for
  `purge_old_recordings` (WAV deletion, L457-510, called at daemon startup L1041 and after
  `stop_recording` L300) and for job selection in `do_transcribe_last` (L513-553).

Consequences: an ambiguous ASR response can overwrite a previous valid transcript, can be
enqueued for vault export, and — under opt-in retention — can qualify its WAV for deletion.

## 2. Definitions

- **Timestamped line**: a line matching `TIMESTAMPED_LINE_RE` (section 3). This is the
  writer's own output format `[start → end] text` where `start`/`end` are `M:SS`,
  `MM:SS` or `H:MM:SS` (hours of any width, e.g. `1:39:00`, `12:00:00`) and at least one
  non-whitespace character of text follows `] `.
- **Complete transcript**: a `.txt` that exists, is non-empty, contains a `---` line, and
  has at least one timestamped line. Only a complete transcript may qualify a WAV for
  retention deletion.
- **Valid response**: an ASR response whose segments pass `validate_segments` and leave at
  least one timestamped line after formatting.
- **Genuine silence**: the local faster-whisper path produced zero valid segments and
  reported `duration_after_vad` as a real finite number with
  `0.0 <= duration_after_vad <= SILENCE_SPEECH_TOLERANCE_S` (a negative, boolean or
  non-numeric value cannot confirm silence).
- **Ambiguous output**: anything else that yields zero timestamped lines. Ambiguous output
  is never written and never counts as a conclusion.

## 3. Public surface (frozen — lanes implement and test against these names)

### `src/transcript_segments.py`

- `TIMESTAMPED_LINE_RE` — compiled pattern. `TIMESTAMPED_LINE_RE.match(line)` is True for
  every line produced by `format_transcript_lines` and False for the silence marker line
  and for a line whose text part is whitespace-only. Timestamp grammar per segment 2.
- `count_timestamped_lines(text: str) -> int` — number of lines in `text` for which
  `TIMESTAMPED_LINE_RE.match(line)` is True (raw lines, no stripping).
- `validate_segments(segments) -> list[dict]` — each element must be a `Mapping` with
  `start`, `end` real numbers (`int`/`float`, **not** `bool`), finite, `>= 0`, `end >= start`,
  and `text` a `str`. Elements whose `text.strip()` is empty are **dropped** (not an error).
  Returns `[{"start": float, "end": float, "text": str}]` with stripped text, input order
  preserved, no text altered. Raises `ValueError` naming the first invalid element
  (index and reason). `aggregate_segments` and `format_transcript_lines` keep their current
  behavior.

### `src/meetcap.py`

- `class IncompleteTranscriptError(RuntimeError)` — raised by either writer when the
  response is not valid. Its message carries only counts/reasons (e.g. number of segments
  received, which field was invalid) — never response text.
- `SILENCE_SPEECH_TOLERANCE_S = 1.0` — module constant.
- `transcribe_via_router(wav_path)`: parse the body; a non-JSON body, a non-`Mapping` body,
  a segment list that fails `validate_segments`, or an empty validated list all raise
  `IncompleteTranscriptError` **before any file is created**: no `.tmp`, no new `.txt`,
  and a pre-existing `.txt` at `wav_path.with_suffix(".txt")` is byte-identical afterwards.
  A valid response is written exactly as today (same header lines, same atomic
  `.tmp` + `os.replace`). Header field formatting is unchanged.
- `transcribe(wav_path)`: `seg_dicts` go through `validate_segments` (a `ValueError` is
  wrapped into `IncompleteTranscriptError`). If the validated list is empty: genuine
  silence writes a **silence transcript** — the usual header, then the single body line
  `No speech detected: {duration:.1f}s of audio, {speech:.1f}s of speech after VAD.`
  (`duration = info.duration`, `speech = info.duration_after_vad`) — and returns its path;
  otherwise it raises `IncompleteTranscriptError` with nothing written. `duration_after_vad`
  is  read with `getattr(info, "duration_after_vad", None)` and only consulted when the
  validated list is empty; a missing or non-numeric value means silence cannot be confirmed.
  The model/device candidate loop is unchanged, except that it excludes
  `IncompleteTranscriptError` from the CUDA-retry check by type: an ambiguous result is never
  a retryable CUDA error, so it propagates immediately (no silent model switching), even if
  its message happens to contain a CUDA token.
- `_is_transcript_complete(txt_path)`: unchanged file checks; True only when a `---` line
  is present **and** `count_timestamped_lines(content) >= 1`.
- `do_transcribe_last()`: selection is unchanged (uses the new completeness). After a
  writer returns `txt`: if `_is_transcript_complete(Path(txt))` is False (the silence
  case), do **not** call `enqueue_export_job`, `notify` with a body containing
  `No speech detected`, and return `{"ok": True, "file": txt, "silence": True}`. Otherwise
  behave exactly as today (notify done, `enqueue_export_job(txt)`, return `{"ok": True,
  file: txt}`). When both writers raise, behave exactly as today: `{"ok": False, "error":
  str(e)}`, nothing enqueued, WAV still selectable next time. A header-only, silence or
  whitespace-only transcript never makes its WAV "done": the WAV stays selectable even when
  a newer WAV already has a complete transcript.
- `standalone_transcribe_cmd(wav_path_str)`: unchanged, except that a silence transcript is
  an explicit outcome there too — `notify` body `No speech detected` and return
  `{"ok": True, "file": txt, "silence": True}` instead of `Transcript done`.
- `purge_old_recordings(...)`: code unchanged; behavior changes only through
  `_is_transcript_complete`. Documented policy (README): opt-in only (`MEETCAP_RETENTION_DAYS`
  default `0` = disabled); an expired WAV is deleted only with a complete transcript, and its
  `.txt` is preserved.

## 4. Invariants (acceptance for any implementation, Python now, Rust later)

1. A header-only transcript is never a conclusion: it is not complete, never qualifies a WAV
   for deletion, and is never treated as a finished job.
2. Ambiguous or invalid ASR output never creates, replaces or truncates a transcript file.
   A previous valid transcript survives byte-identical.
3. A WAV is never removed on the basis of an empty, whitespace-only, header-only or
   silence transcript. Retention stays default-off; opt-in deletion requires a complete
   transcript and an expired mtime.
4. Genuine silence gets an explicit outcome (silence transcript + notification), never an
   automatic deletion and never a vault export.
5. Failures stay visible and retryable by user action: an ambiguous result raises, the WAV
   remains selectable, and no automatic retry loop is introduced (transcription stays
   command-triggered; the only automatic calls are the existing purge and export reconcile).
6. No duplicate export: a transcript is enqueued only after a complete write; the existing
   `enqueue_export_job` dedup and `reconcile_export_jobs` semantics are preserved.
7. Logs and error messages never contain transcript text; they carry file names, counts and
   reasons only.
8. Timestamps, atomic writes and the transcript line format are unchanged; existing valid
   notes and transcripts stay compatible (`>99 min` lines like `[1:39:00 → 1:39:05]` remain
   complete).

## 5. Required coverage (synthetic files and mocked responses only)

- Router writer: text-only 200, missing segments, empty segments, whitespace-only segments,
  malformed times (missing key, non-numeric, NaN, negative, `end < start`, boolean,
  non-string text, non-mapping segment), partial failure (valid + invalid mix), non-JSON
  body, prior valid transcript preserved, valid write, overlap, `>99 min` and multi-digit
  hour lines.
- Local writer: genuine silence, empty-with-speech (ambiguous), missing `duration_after_vad`,
  whitespace-only segments, overlap, `>99 min`, replacement of a previous partial file.
- Lifecycle: retention default-off, opt-in preservation of incomplete results, valid
  expiry follows the documented policy, purge on daemon startup and after stop, retry
  selection after a failed/ambiguous run, no export for silence or failure, single export
  for a valid transcript across re-run and reconcile, sanitized logs.

## 6. Frozen test adjudication

`tests/test_retention.py` fixtures at L74-82 (`test_purge_deletes_wav_older_than_n_days_with_complete_transcript`)
and L117-124 (`test_purge_logs_removed_files`) use a non-timestamped body (`Hello world`,
`Body`) as their "complete transcript". Under this contract those bodies are header-only
transcripts and must not qualify. The two `txt_content` literals are corrected to carry a
timestamped line; assertions are unchanged. All other existing tests stay as they are.

## 7. Retranscription guard (S04B — last integrity gate)

Scope: the same two writers and their callers, on top of the integrated contract. Base for
this section: `ps12/integration` at `2a4ebb7`. Nothing here adds automatic removal of any
file; the retention policy of section 3 is unchanged.

### 7.1 Rule

A **complete transcript is never replaced by a non-complete one.** Immediately before the
atomic write, each writer decides whether the new transcript is complete
(`transcript_segments.count_timestamped_lines(transcript) >= 1`; the header always carries the
`---` separator). If the new transcript is **not** complete (the silence transcript) and a
prior **complete** transcript exists at `wav_path.with_suffix(".txt")`
(`_is_transcript_complete` is True), the writer writes nothing — no `.tmp` is created, the
prior `.txt` stays byte-identical, the WAV stays — and raises `IncompleteTranscriptError`
whose message names the WAV file and the reason (`previous complete transcript preserved;
retranscription yielded no speech (duration_after_vad=…s)`) and never contains transcript text.

Everything else is unchanged: a complete new transcript replaces a complete old one atomically
(explicit re-transcription), an invalid or ambiguous response raises before any write (section
3), and genuine silence on a recording **without** a complete prior transcript (new recording,
or a prior header-only/silence transcript) still writes the silence transcript with the
explicit outcome of section 3. That is the distinction: legitimate silence is a verdict about
a recording that has no content yet; the same verdict over existing content is a
contradiction, and the existing content wins.

### 7.2 Write failures

If `write_text` on the `.tmp` or `os.replace` raises `OSError`, the writer removes its own
`.tmp` (best effort, `unlink(missing_ok=True)`), then re-raises. The prior `.txt` is never
touched (the atomic replace never ran) and stays byte-identical. The exception propagates as
today; callers report it as a failure.

### 7.3 Callers

`do_transcribe_last` and `standalone_transcribe_cmd` keep their current exception handling:
the raise surfaces as `{"ok": False, "error": str(e)}` and the failure notification; no export
job is enqueued; the WAV remains and stays selectable (its complete transcript is intact, so
job selection no longer treats it as pending unless the user re-transcribes it explicitly).

### 7.4 Required coverage (independent RED/GREEN tests, synthetic files only)

- Complete prior transcript + local retranscription that is falsely silent (`segments=[]`,
  `duration_after_vad` in {0.0, 0.5, 1.0}) → `IncompleteTranscriptError`; prior `.txt`
  byte-identical; WAV present; no `.tmp`; message free of the prior transcript's text.
- Complete prior + ambiguous (`duration_after_vad` 120.0) or invalid segment → unchanged
  behavior (raise, byte-identical).
- Complete prior + router degenerate response, then local raising → prior byte-identical.
- Complete prior + write failure: `os.replace` raising `OSError`, and `write_text` raising
  `OSError` → prior byte-identical, exception propagates, no `.tmp` left behind.
- New recording (no prior) + silence → silence transcript written (explicit outcome) — pin.
- Prior header-only transcript + silence → silence transcript written (prior was not complete).
- Complete prior + complete new transcript → replaced atomically (`.tmp` + `os.replace`).
- Lifecycle: `do_transcribe_last` and `standalone_transcribe_cmd` with complete prior and
  falsely silent local retranscription → `ok False`, error mentions the preserved transcript,
  no export job, WAV and `.txt` intact; no new automatic deletion anywhere.

## 8. Guard hardening (review round 3 findings)

Scope: the same two writers, on top of section 7 (base `f9c9945`). Five demonstrated findings
motivate it: a complete-but-unreadable prior was overwritten (fail-open); a transcript written
between the guard and the write was overwritten (check-then-act race); a recording name
containing a line break that mimics a timestamped line made a *silence* transcript count as
complete (header treated as content); the failure cleanup deleted a pre-existing file that
happened to sit at the `.tmp` path; and a non-`OSError` from `write_text` (e.g.
`UnicodeEncodeError` under a non-UTF-8 locale) left the `.tmp` behind.

### 8.1 Completeness counts the body only

`transcript_segments.count_timestamped_lines(text)` counts matching lines **after the first
line that is exactly `---`**; when the text has no separator, all lines count (body-only
inputs such as formatted lines keep working). The header — title, `Date:`, `File:`, `Model:`,
`Language:`, `Duration:` — never makes a transcript complete, whatever a file name contains.
`_is_transcript_complete` keeps its definition (separator present and ≥ 1 timestamped line in
the body) and its fail-safe direction for retention and job selection: unreadable or odd files
are *not* complete and are never purged.

### 8.2 Fail-closed on an unreadable prior

Before writing, the writer classifies the prior `.txt` as **absent**, **incomplete** (readable,
not complete), **complete**, or **unreadable** (exists but reading raises `OSError`). A
non-complete new transcript is written only when the prior is absent or incomplete. Complete →
section 7.1 unchanged. Unreadable → nothing is written and `IncompleteTranscriptError` is
raised with `previous transcript unreadable, preserved for <wav>: <reason>`; "cannot verify"
is never treated as "incomplete". The message never carries transcript text.

### 8.3 Re-check immediately before the replace

At guard time the writer records a fingerprint of the prior `.txt` — `(st_mtime_ns, st_size)`,
or `None` when absent. Immediately before `os.replace` it recomputes the fingerprint; any
difference, including absent → present, means another writer produced a transcript in the
meantime: the `.tmp` is removed and `IncompleteTranscriptError("transcript changed during
transcription, preserved for <wav>")` is raised — the other writer's content stays. This
narrows the race to the gap between re-check and replace; two concurrent writers on one
recording remain unsupported (the daemon's `is_transcribing` flag prevents it; running the
standalone command against a recording the daemon is transcribing is operator error).

### 8.4 Only the writer's own `.tmp` is removed

Before writing, the writer notes whether `tmp_path` already exists. Failure cleanup removes
the `.tmp` only when the writer created it. A pre-existing file at that path is never deleted
by a transcription path.

### 8.5 Cleanup on any exception, never masking it

The cleanup runs for any exception raised by `write_text`, the re-check or `os.replace` (not
only `OSError`), then the exception is re-raised unchanged. A failing cleanup (`unlink`
raising) never replaces the original exception.

### 8.6 One write path

Both writers write through one private helper that performs, in order: classify prior → guard
(section 7.1 and 8.2) → note pre-existing `.tmp` → write `.tmp` → re-check fingerprint (8.3) →
`os.replace` → cleanup on any exception (8.4, 8.5). Transcript format, header, callers,
retention, retry and export logic are unchanged. The separate section-7 helper may be folded
into this one; its behavior is covered by the existing tests.

### 8.7 Required coverage (RED at the base for the new behavior; pins for what already holds)

- `count_timestamped_lines`: a header line that matches the pattern before `---` is not
  counted; text without a separator counts all matching lines (pin).
- Recording named `x\n[00:00 → 00:01] y.wav`: silence retranscription over a complete prior →
  raise, prior byte-identical; without prior → silence transcript written and
  `_is_transcript_complete` is False.
- Unreadable prior (`chmod 0o000`, permissions restored in `finally`) + silence → raise with
  `unreadable`, bytes identical, via `transcribe`, `do_transcribe_last` and
  `standalone_transcribe_cmd`; WAV intact; no `.tmp`.
- Race: a complete transcript appears between the guard and the write (hook `Path.write_text`
  for the `.tmp` path to create it first) → raise with `changed during transcription`; the
  final `.txt` holds the other writer's content; no `.tmp`.
- Pre-existing read-only file at the `.tmp` path + write failure → that file still exists,
  byte-identical; nothing deleted.
- `UnicodeEncodeError` from `write_text` on the `.tmp` path → `.tmp` absent, exception
  propagates, prior identical.
- Cleanup failure: `os.replace` raising `OSError("disk full")` while `Path.unlink` raises →
  the propagated error is the `disk full` one; prior identical.
- Router path: write failure leaves no `.tmp` and the prior intact (pin from section 7).

## 9. Write path, final hardening (review round 3b findings)

Scope: the same write path, on top of section 8. Review round 3b demonstrated with running
code that (a) a recording name containing a line break followed by `---` turns the `File:`
header line into the separator, so a *silence* transcript counts as complete — overwriting a
complete and even an unreadable prior, enqueuing a vault export and qualifying the WAV for
purge; (b) the fixed `<stem>.tmp` path is the wrong design: a pre-existing writable file there
is overwritten in place, and an input file whose name ends in `.tmp` is overwritten with text
and renamed away; (c) `exists()` hides symlink loops, so such priors were classified as absent
and such `.tmp` entries were deleted by cleanup; (d) the `(mtime_ns, size)` fingerprint misses
a same-length replacement with a preserved mtime; (e) `write_text` without an explicit encoding
fails under a non-UTF-8 locale; (f) a whitespace-padded `---` was accepted as separator.

### 9.1 Header fields are single-line

Every value interpolated into the transcript header that is not generated by the writer —
the recording name (`File:`), the model identifier (`Model:`) and the language
(`Language:`) — passes through one helper that replaces every character `str.splitlines()`
treats as a line break — `\r`, `\n`, the other control characters (Unicode category `Cc`) and
the line/paragraph separators U+2028/U+2029 (`Zl`, `Zp`) — with a space, and likewise the
surrogates (`Cs`) that a name with non-UTF-8 bytes yields (they cannot be written to a UTF-8
stream at all). The same helper is used wherever a recording is named in a message, on stdout, in the
router's multipart header, or in the retention log lines (`purge_old_recordings` changes only its
log output, not its decisions). The first line equal to `---` in a transcript
is therefore always the separator the writer emitted, whatever the file name or the ASR
response contained.

### 9.2 The writer creates its own unique temporary file

`_write_transcript` no longer uses `<stem>.tmp`. After the guard passes it creates
`<stem>.<random>.tmp` in the transcript's directory with `tempfile.mkstemp(dir=…, prefix=…,
suffix=".tmp")` (same filesystem, so `os.replace` stays atomic), writes the transcript to that
descriptor, re-checks the prior (9.3), replaces, and — on any exception — removes that file,
which it always created, and re-raises unchanged. No pre-existing file is ever read, overwritten,
moved or deleted by a transcription path: not a stale `<stem>.tmp` left by an older crash, not
an input recording whose name ends in `.tmp`, not a symlink. Sections 7.2, 8.4 and 8.5 apply to
this unique file; "no `.tmp` left behind" in tests means no `*.tmp` in the directory.
Test hooks intercept `os.fdopen` and recognise the writer's temp file by name (`*.tmp`).
The transcript is created with the `mkstemp` mode `0o600` (owner-only; previously `0o644`
under the usual umask) — the daemon and the exporter run as the same user.

### 9.3 Classification and re-check by `stat` only

`_classify_prior_transcript` calls `stat()` once: `FileNotFoundError` → absent; any other
`OSError` → unreadable (symlink loops included); otherwise it reads the file (read failure →
unreadable) and classifies. The fingerprint is `(st_dev, st_ino, st_mtime_ns, st_size)`. The
re-check before `os.replace` recomputes it; any difference → section 8.3; a `stat` error during
the re-check raises the preserved error (`IncompleteTranscriptError`, "previous transcript
unreadable, preserved for <wav>: <reason>") — never a raw `OSError`.

### 9.4 UTF-8 explicitly

The temporary file is written through `os.fdopen(fd, "w", encoding="utf-8")` (the readers already
decode UTF-8), so a transcript is written correctly under any locale. The non-`OSError` cleanup
path stays covered by a mocked write. If wrapping the fresh descriptor fails, the descriptor is
closed before the temp file is removed.

### 9.5 The separator is exactly `---`

`count_timestamped_lines` and the prior classification treat a line as separator only when it
equals `---` (no stripping); `splitlines()` already handles `\r\n` and `\r`. A padded line is
content, never a separator.

### 9.6 Required coverage (RED at the base for the new behavior; pins for what already holds)

- Recording named `x\n---\n[00:00 → 00:01] y.wav` and `x\n  ---  \n[00:00 → 00:01] y.wav`,
  silence retranscription: over a complete prior → raise, bytes identical; over an unreadable
  prior → raise with `unreadable`, bytes identical; with no prior → transcript written,
  `_is_transcript_complete` False, no export job, and an expired WAV with that transcript is
  not purged. The written header has no line break inside `File:`.
- Router response whose `model` or `language` contains `\n---\n[00:00 → 00:01] x`: the written
  transcript has the separator exactly once (the router path rejects an empty body before any
  header is built; the empty-body silence case is covered on the local writer).
- Pre-existing writable file at `<stem>.tmp`: byte-identical after a successful transcription
  and after an `os.replace` failure.
- Input recording named `rec.tmp` (writable): transcribed to `rec.txt`, input byte-identical.
- Broken symlink and symlink loop at `<stem>.tmp`: untouched. Symlink loop at `<stem>.txt`:
  classified unreadable, silence preserved with `unreadable`, no `*.tmp`.
- Same-length replacement of the prior during the write with its mtime restored (`os.utime`) →
  raise with `changed during transcription`; the other content stays.
- `os.fdopen` called with `encoding="utf-8"` (spy) — and under `LC_ALL=C`
  (`PYTHONUTF8=0`, `PYTHONCOERCECLOCALE=0`, subprocess) a valid transcript is written.
- A recording whose name carries a byte that is not valid UTF-8 is transcribed by both writers
  under a strict UTF-8 stdout (`PYTHONIOENCODING=utf-8`, subprocess — pytest's capture does not
  enforce `errors="strict"`), and a preserved-transcript error naming it reaches the caller as the
  `ok False` outcome instead of raising from the `print` of the message.
- Padded `---` line is content, not a separator: a transcript whose only `---` is padded has
  no separator, so it is not complete, and `count_timestamped_lines` treats the text as
  separator-less (all lines count, as in 8.1).


### 9.7 Accepted residuals (review round 3c)

- A symlink at the `.txt` path: `os.replace` swaps the symlink itself for a regular file; the
  target keeps its old content. This is the POSIX atomic-replace semantics and is kept — following
  the link would require a non-atomic write.
- A prior transcript in UTF-16, or a UTF-8 file whose first line is a padded/BOM-prefixed
  separator, classifies as `incomplete` (the readers decode UTF-8); out of scope.
- Stems longer than ~242 bytes fail in `mkstemp` with `ENAMETOOLONG` (previously ~251 with the
  fixed `.tmp` suffix).
