# Integrity evidence and census

**Library Reconciliation, Integrity evidence** answers for the whole Library: which audio was verified, how, when, and what was
found. It needs `library.manage_tracks`.

It collects what is known and decodes nothing. The **census** below it is the opposite: it reads audio, only when an operator asks.

## The list

Each Track has a standing and any number of conditions.

| Standing | Meaning |
|---|---|
| Current | the present file has a verified waveform or a finished integrity check |
| Outdated | there is an answer, but the file has changed since |
| Unknown | there is none |

Standing says how good our knowledge is, not how good the audio is. **An older or unverified waveform is no sign of damaged audio**;
the page says so at each such Track. A Track can be *Current* and damaged.

| Group | Conditions |
|---|---|
| Findings | audio missing or damaged; FLAC holds less, or more, audio than it states; FLAC checksum differs; strict decoding failed; last MP3 frame incomplete; extent of a problem unknown; Track details (length, rate, format) differ from the file |
| Verification of the audio | whole file; the audio with other data around it; waveform names no verified audio; older waveform; file changed since; FLAC checksum not compared yet |
| Waveform file | copy of the cue points older; without its picture; missing; unusable; contradicts the Track; not read yet |
| Integrity check | checked as it is now; file changed since; without an answer; never checked |

Filter by condition, standing, Category and text; sort by Track, title, artist, Category, age of the verification or newest first. The
numbers in one filter follow the other. *Evidence* on a card names every answer, its time, the decoder, and what the D4-P analysis can
measure of the file. *Review* opens the same panel as Media review: listen, check, accept, hold, repair, replace. There is no other
action here, and none for a whole selection except the census.

**How old is it?** All numbers and filters use the waveform files as of the last reconciliation scan, whose time is shown, with the integrity
checks and failed analyses that are in the database now. The 25 Tracks of a page are looked at again when it is shown. One that has changed
since the scan is shown as it is now, and names the conditions it is listed for.

FLAC mismatches are in **Media review**, too, with their own filter. One stays there until newer evidence settles it:

- a later comparison **of the same kind** that gave an answer (checksum for checksum, length for length), or
- an analysis that found other audio in the file, so that the finding was about another recording.

An analysis that could not compare, a missing waveform, a file that was merely changed or moved, and the next scan settle nothing. A finding about a file that
has changed since is marked as such, and as *FLAC discrepancy found earlier, not settled since* in the evidence. Checksum and length are independent: a FLAC
shorter than it states is *Damaged* also when its checksum could not be compared. A mismatch that only an analysis after the last scan found is
on Track Detail at once and in these lists after the next scan.

## The scan's part

`reconcile_library` (or *Run reconciliation* on the page) reads each waveform file and writes one short row per Track to
`REPORTS_ROOT/library-reconciliation/integrity-evidence.json`. The next scan reads only those whose Track, audio file or waveform file
changed; it compares path, device, inode, size and both times.

- `--max-evidence-seconds 900` limits it. What is left is *Not read yet* and is read by the next scan.
- `--all-evidence` reads all waveform files again. Use it after a restore of the waveform folder, or if a disk is suspected: a changed byte
  under an unchanged status is not noticed otherwise.
- If the storage looks suspect, the last rows are kept. An error in this part does not cost the rest of the scan.

No media file is opened. The file can be deleted; the next scan writes it again, without FLAC findings that only an earlier scan had seen.

## The census

*Start a census* checks the Tracks that the list shows at that moment, with the integrity check that also runs for one Track
([MEDIA_INTEGRITY.md](MEDIA_INTEGRITY.md)). Its answers are stored in the same place and appear in the list, in Media review and on the Track.

- **Limits:** 200 files and 60 minutes unless changed, at most 5,000 files and 24 hours. When one is used up it pauses; *Continue* gives
  a new allowance. Without anybody continuing, nothing runs.
- **One at a time,** and one file at a time. The background analyzer runs it after all its other work. Immediately before it opens a
  file it looks again whether an update holds the analyzer, anything else waits, or the census was paused or cancelled.
  After a file the disk rests as long as the file took (at most 20 s).
- **Only at the lowest CPU and disk priority.** The system is asked whether both were really granted. If not, nothing is read: the census pauses and the page
  says which one failed. *Continue* tries again.
- **Nothing is read twice.** A current answer by the present rules and decoder is used. A second census costs only what changed.
- **Interruptions:** the place is kept in the database. After a crash or restart it goes on with the same file; a file that stopped the
  analyzer twice is passed over as *Without an answer*, with its reason. So is one that changed while it was read or took over 10 minutes.
  To try those again, start another census for them. An answer is stored only if the Track still has exactly the file that was read.
- **What counts against the allowance:** every file that was opened, also if reading it was interrupted, and the time of those that were finished. A file that is
  being read during *Pause* and *Continue* belongs to the earlier allowance; its answer is kept.
- **Updates and backups:** an update holds the analyzer as before. It waits for the file being read, at most 10 minutes, and the census
  goes on afterwards.
- *Cancel* keeps all answers.

**It only reports.** No Track is held, withdrawn from air, repaired, moved or deleted; no cue point and no waveform changes.
Starting, continuing, pausing and cancelling are recorded with the operator's name.

Since r0196 the same machinery also refreshes waveforms ([WAVEFORM_REFRESH.md](WAVEFORM_REFRESH.md)): the same allowance, order, *Pause* and
*Continue*. Only one run is open at a time, of either kind.

## Technical

- `library/services/integrity_evidence.py`: rows, conditions, list. `integrity_census.py`: the census. `GET /api/tracks/integrity-evidence/`,
  `GET|POST /api/tracks/integrity-census/`.
- **Why a file and not a table:** the rows are derived from files, by the scan that already writes its report there. A table would be a second
  place that can disagree with them, and would need writing on every analysis.
- **Why one table (`library_integritycensus`, migration `0121`, additive):** a census has a scope, a place and an allowance that must survive
  the analyzer's end, and is asked for by one process and run by another. Marking the Tracks' own check rows instead would delete the answers they hold.
  Results are **not** in it. Processes of an older release ignore it.
- `VERSION` in `integrity_evidence.py` must be raised when the same files could give another row.

## Measured

On generated data in the disposable test environment (`library/tests/measure_integrity_evidence.py`), except where stated.

| What | Result |
|---|---|
| Reading waveform files of a real size (202 kB) | 1,000 in 1.3 to 1.5 s, all of it CPU; no decoder and no audio file |
| Scan of 31,000 Tracks with small waveform files | first 10.0 s, of which evidence 6.6 s; next, unchanged, 3.9 s, of which evidence 0.6 s |
| Estimate for 31,000 real ones | first scan about 45 s of CPU on that host, 6.3 GB read. On a hard disk with one seek per file, 6 to 10 minutes; the limit is 15 |
| Stored rows; in the memory of one web process | 3.5 MB; 14.5 MB |
| List | 0.2 s; 0.8 s after a census of all 31,000 Tracks. The number of queries does not depend on the size of the Library |
| Census, 6 songs of 4 minutes | FLAC, MP3, M4A and WAV: 0.4 s each, about 2 full decodes for FLAC (FFmpeg and `flac -t`), 1 for the rest. Again: no decoder started |
