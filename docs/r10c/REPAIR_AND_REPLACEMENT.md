# R10-C, r0186: repair, replacement, Require review, On Hold

Baseline r0185 `69760afc`. For operators: [MEDIA_REPAIR.md](../MEDIA_REPAIR.md), [MEDIA_REVIEW.md](../MEDIA_REVIEW.md). Hour Refill:
[2_27_GENERAL_AVAILABILITY.md](../roadmap/2_27_GENERAL_AVAILABILITY.md).

## 1. Parts

| Part | Where |
|---|---|
| Operation, retention, storage | `library/services/media_remediation.py`, model `MediaRemediation` |
| Exchange of the audio | `media_publication.swap_audio`: `publish` with a `swap` in place of `sync_track_file` |
| Repair | `media_repair.stage` as before, into a private folder of the Library (`control=True`) |
| Steps in the background | `analysis_worker`, one at a time, before playback checks and analyses |
| Tags | `tag_edits.write_tags`, moved from `views` unchanged |
| Policy for approvals | `MediaAdmissionConfig`, `media_review.approval_refusal` |
| On Hold | `hour_refill_causality.policy_cause`, `HourRefillPolicy.capture_media_hold` |
| Pages | `_media_review.html` (both places), `track_detail.html`, Django Admin |

## 2. States

`pending` → `preparing` → `ready` → `approved` → `applying` → `completed`; also `failed` and `cancelled`. The page calls them Preparing a
candidate, Verifying, Awaiting operator approval, Waiting to be applied, Applying, Refreshing analysis, Completed. A partial unique
constraint allows one open operation per Track. The row has the Track's number and not a foreign key, so the record and the original
outlive a deleted Track.

## 3. Applying

1. Copy the candidate into publication staging, write the Track's own tags into it (replacement only), decode the result strictly.
2. Lock the path, then the Track, then the waveform, in the order every publisher uses.
3. Ask again: operation still approved; same Track at the same path; file unchanged since the approval; same review or hold; not managed by another
   part; on no deck; the prepared file holds the audio that was verified.
4. A hard link of the original, then the journal. Contents, link, the original's folder and the folder above it are synced first. If that
   fails, the links go and the waveform is bound to the unchanged file again. From the journal on no deck opens the path.
5. Rename over the live file. A deck that has the old file open keeps it.
6. One database transaction: audio facts, markers, waveform, analysis job, acceptance, operation `completed`, retention date, journal receipt.
7. Remove the journal.

| Interrupted | After recovery |
|---|---|
| before 4 | nothing happened; the operation waits for the operator again |
| 4 to 6 | old file, markers and waveform back; the operation waits again |
| after 6 | completed; the original is kept |

Every candidate and its folders are synced before the row that names it. The first step compares the staged copy with the SHA-256
of the verified candidate, before any tag is written.

Tested with the order of every sync, a failing sync at each step, a lost original and a lost candidate, SIGKILL at five boundaries, with a failing database, disk, full disk and decoder.

**Identical** means equal PCM digest, rate and frame count, from a decode of each file. Without a current measurement of the old file it is
"not proven" and handled as other audio. A repair is identical by its own proof.

## 4. Who needs a restart

| Process | Why |
|---|---|
| Gunicorn | pages, Admin, new fields |
| Audio engine | the On Hold switch is read by its evidence recorder, runner and installer. The deck-open fence itself did not change |
| not: Active Message worker, Manual Aircheck recorder | they neither publish nor recover, and their calls of `analyze_tracks` and `cue_markers` did not change |
| not: analyzer, deliveries | started anew each time. The analyzer must be inactive during the update, as before |

Migration `library.0117_media_remediation`: two new tables and one nullable column. The signed probe classifies each operation as
additive, **so no authorization file is needed** (`MigrationTests` pins this). The rehearsed plan has no blockers. Protected updater, dependencies, systemd and
timers are unchanged.

## 5. Measurements

KOGR's host, low priority, generated audio, one run each. WRJE's disk is slower and was not measured.

| | Size | Prepare | Apply, then verify again | Path closed to decks |
|---|---|---|---|---|
| Replace, MP3, 4 min | 10 MB | 4.2 s | 1.5 s | 0.06 s |
| Replace, FLAC, 4 min | 15 MB | 1.0 s | 1.6 s | 0.07 s |
| Repair, FLAC, 4 min | 15 MB | 1.8 s | 1.6 s | 0.07 s |
| Replace, MP3, 60 min | 86 MB | 15.2 s | 16.8 s | 0.40 s |

The live file is not decoded for a replacement; it is read for its checksum. A repair decodes it once more, for the proof. The review state of a Track takes 19 queries, 21 ms (86 ms after the
60-minute file). Approving 500 Tracks in Bulk Edit: 3.5 s with *Report only*, 5.8 s with *Require review*.

## 6. Persistent import results: a release of its own

Not included. Today the browser holds the batch: uploads go one by one, the answers live in the page, and an import finishes before its analysis
does. *Imported with warnings*, *Needs review* and *with repair* are only known minutes later, so a real batch needs:

- two tables (batch, file) and links from upload, import and the analysis job to them;
- private staging for files that failed, with retry, discard, a retention limit and accounting, which imports do not have;
- a changed upload endpoint with a page that can be left and found again, also for Contributors, who see only their own files;
- repair **before** a Track exists: today's operation needs a Track to apply to.

It would touch every import, the busiest path of the Library, while repair and replacement work without it. Recommended after r0187, with one additive migration
and a Gunicorn restart. Until then the Media review list shows suspect imports.

## 7. Limits

- **MP3 has no repair.** An MP3 with Lyrics3 or a cut last frame can only be accepted, held or replaced.
- A candidate must decode strictly **as a whole file**. An MP3 replacement with foreign data that upsets the decoder is refused, although a Library file
  like it may be range-verified and air well.
- Same format only. WAV and AIFF, files outside a Category folder and paths through a link are refused.
- An original that does not decode strictly cannot be put back through the page.
- Whether the new recording is the right one, and complete, only listening tells.
- Originals share the Library's disk. Nothing is deleted automatically; the Admin page shows the space.
- A repair is offered only after an integrity check of the present file. The check runs by itself after a failed analysis; for a file that is
  range-verified the operator clicks the status first.
- *Require review* covers operator approvals. Deliveries follow in r0187.

## 8. Qualification at a station

After a numbered release is installed. KOGR first, off air, with a generated or spare file in a Track that is not Ready to Air.

1. **Media repairs and replacements** opens in Django Admin and shows 0 originals. **Media Review and Admission** says *Report only*, On Hold follows *Automatic skip*.
2. Replace the file. Leave the page while it is prepared and come back. Discard. The Track is unchanged.
3. Replace it again, listen, apply. Title, categories and Ready to Air are as before, the waveform is new, one original is listed.
4. Put the original back.
5. Hold the Track, replace it, check that the hold stays, release it.
6. Click the Integrity status of a FLAC with foreign metadata, prepare the repair, compare all eight cue points before and after.
7. Load a Track on a deck: applying is refused with the reason, and the program is not touched.
8. Set *Require review*, try to approve a damaged Track that is not ready: refused. Set it back.
9. WRJE: one damaged MP3 that the operator chose, with a clean copy. Watch the time on its slower disk. Then the operator's own pace.

**If something goes wrong.** Discard or cancel an operation; put a wrong file right with its kept original; set the policies back in Admin. A fault
of the program is corrected by the next numbered release. Do not check out an older release, do not reverse the migration, and do not touch
`.media-publication/`: it holds journals and originals.
