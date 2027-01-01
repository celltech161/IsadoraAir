# Tier 1 closeout: engineering summary

Baseline r0196 (`e8e01071`; canonical main `8c713741`). This is the last part of roadmap 2.29 Tier 1: one analysis instead of two, the last gap in the
analyzer's lock, and deletions that do not leave audio files behind unnoticed. For operators:
[ACCEPTANCE_KOGR.md](ACCEPTANCE_KOGR.md), [ACCEPTANCE_WRJE.md](ACCEPTANCE_WRJE.md).

| Milestone | What | Described in |
|---|---|---|
| A | the earlier analysis is retired; D4-P is the only one | [ANALYSIS_JOBS.md](../ANALYSIS_JOBS.md#one-analysis) |
| B | `sync_track_file` takes the analyzer's lock | [ANALYSIS_JOBS.md](../ANALYSIS_JOBS.md#analysis-without-that-lock) |
| C | what became of the audio file is always said, remembered and tried again; unregistered files can be deleted | [TRACK_DELETION.md](../TRACK_DELETION.md) |

## A. The analysis: what was found, what was done

| Entry point | Analysis | Chose between the two? | Now |
|---|---|---|---|
| `analyze_tracks`, Reanalyze Track, browser uploads, CD ripping, reconciliation registration | background analyzer | yes | D4-P |
| `import_songs`, `fix_unknown_artists` | one measurement, `media_import` | yes | D4-P |
| `sync_track_file` | D4-P or the earlier one, by setting | yes | D4-P, under the lock |
| Refresh Waveform, integrity census, repair, replacement, splitting | D4-P or strict decoding only | no; a split was refused with the earlier one | the same, without the refusal |
| `publish_media` and everything on it: weather, alerts, road reports, OGRemote, syndicated shows | `media_publication` | yes | D4-P |
| Spoken announcements, dedications, Active Messages, Aircheck | `analyze_one` | yes | D4-P |
| VoiceTracks | their own capture, no Library analysis | no | unchanged |

Strict decoding, the test for the end of a file, range verification, format-specific reading, recovery of interrupted publications and the *playback with
GStreamer* check are not the earlier analysis. They all stay.

**Settings**

| Setting | Before | Now |
|---|---|---|
| Analysis Configuration, *Track analysis backend* | station default | not shown; the stored value stays and is ignored |
| Category, *Analysis backend* | override | the same |
| `TRACK_ANALYSIS_BACKEND` in `.env` | default when the station "follows" it | read by nothing; the line may stay or go |
| Analysis windows, thresholds, target points | shared by both | unchanged |

The two columns stay because services that an update does not restart still read them. A later release can drop them. Migration `0124` changes only help texts.
Nothing is analyzed again: a waveform of the earlier analysis stays in use and is shown as *older waveform*, as before. Cue points,
approvals and Ready to Air are not touched. A waiting job from before is done with D4-P.

**Companion programs.** The separately deployed ingest programs were read. None selects or needs the earlier analysis, and none has to change. One asks
`analysis_backend.for_category_code`, one uses `import_songs.parse_tags`, others `publish_media` and `remove_track_file`; all four still exist
with the same arguments and answers.

## B. The lock

An update waits for whoever holds the analyzer's lock. The command `sync_track_file` did not take it. Now it does, for at most five seconds, and otherwise
leaves the analysis to the background analyzer. The exit code, the text it prints on success, and its errors are the same; one
line is added in that case. The analyses that still run without the lock, and why, are listed in [ANALYSIS_JOBS.md](../ANALYSIS_JOBS.md#analysis-without-that-lock).

## C. Deletion

**Three files that an operator recognized as deleted Tracks.** All three are confirmed from the journal, the files' own times and the history of
uploads: each Track was deleted within a minute of a change to its file (one upload, one *write metadata to file*, one change whose origin is
not on record). The one-minute rule kept the file, as intended. Nothing tried again, and nobody was told: Track Detail ignored the answer.

| Way | Until r0196 | Now |
|---|---|---|
| Track Detail | answer ignored, back to the Library | stays and says it, unless both are gone |
| Library, several | totals; *kept* had no reason | totals, and the Track and reason for each |
| Damaged Tracks in Media Upload History | `removed` or `pending` | the same six results |
| Duplicate resolution | *completed*, *retained*, *failed* | the same six results |
| Django Admin | only errors; **no checks for use** | the same six results and the same checks as the Library |
| `find_orphaned_tracks --apply` | deleted every Track without a file, **also with the storage unmounted** | the Library's checks, and the storage must be there |
| Process ends between the commit and the cleanup | file and waveform forgotten | done by the background analyzer |
| Unregistered files | had to be imported to be deleted | deleted by name, after a second check |

## Decisions for the reviewer

1. **A small table, not a new worker.** `DeletedTrackFile` is written in the deleting transaction; the background analyzer does what is due each time it runs (every
   minute as delivered, about every 30 minutes with the slower fallback timer). Six tries, then an operator decides.
2. **The one-minute rule stands** for everybody. The result is *pending* instead of *kept*.
3. **A shared file, a link, a changed file, a file on a cart or a file of another part of the system is never tried again.** It needs a decision.
4. **`import_songs` passes over a file that was to be deleted** until it is gone or an operator keeps it. Otherwise a nightly import would bring the Track back.
5. **With an unknown engine state nothing is deleted** from pages or from Admin. The shell stays as the privileged way out.
6. **Django Admin refuses a Track that has voice tracks,** as the Library has since r0189. Until now it deleted them with it.
7. **`remove_track_file`, dedications, scheduled recordings and Active Messages keep their own rules.** They own their files.

## Corrections after the independent review

The review of `e04fcd32` found that other operations can come between a deletion and the removal of the file. Each finding was first reproduced there by a
failing test of `library.tests.test_deletion_lifecycle`.

| Finding | On `e04fcd32` | Now |
|---|---|---|
| B1 | a Track deleted while `import_songs` read its file came back | asked again under the path's lock, before a Track is made |
| B2 | the first removal did not look at **Keep the file**; a second row for the same file was not settled either | one path for the first try, later tries and the decision, under the lock of the row; Keep settles every row of the file |
| B3 | later tries did not ask who owns the file; a file with a second name was removed with its Track | both are asked at every try. Programs that own the file are the exception, and it is documented |
| B4 | a disk that was not mounted counted as *file gone*, also at the moment of the deletion | absence must be proven; otherwise the row waits for the storage |
| B5 | `sync_track_file` without the lock registered the Track as Ready to Air before it read the file | the file is read first. Damaged audio is not Ready to Air and keeps no cue point of the audio before |
| more than 500 rows | the 501st could not be seen or decided | every row can be decided; the page shows 200 and the total |
| waveform | a failed removal was only in the log | listed, tried again, and reported in System Events after the last try |
| timing | *within a few minutes* | *usually within half an hour*, as the stations' timers are |

Migration `0125`, which no station has, creates the same table with one more column: the part of the system that had the file when its Track was deleted.

**Second review, of `078acd5a`.** Each finding was again first reproduced by failing tests.

| Finding | On `078acd5a` | Now |
|---|---|---|
| C1, no record of the file | a file that was not there at the deletion counted as gone if the Library folder held anything | only if every record of the file names the device that is there; otherwise it stays listed |
| C1, another device number | `import_songs` registered the file again | a file of the same size is left alone until an operator decides; one of another size is a new delivery |
| C2 | a finished integrity check counted as an operator's acceptance | only an acceptance in Media Review of exactly this recording counts |
| `sync_track_file` with the lock | damaged audio stayed Ready to Air, as in r0196 | not Ready to Air, by the same rule, when its analysis has failed |

**Third review, of `5f0c6cc1` (D1).** With the lock, `sync_track_file` made a damaged recording Ready to Air that an operator had accepted without approving it for the
air. Now the same accepted recording keeps its readiness, on or off, and the operator's cue points, with and without the lock, whether it decodes or not. Other
audio does not inherit the acceptance, and a clean delivery is admitted as before.

The change to `sync_track_file` with the lock needed no redesign: after a failed analysis the command decodes the file once more, and only audio that does not decode is withdrawn. Good deliveries
run the same code as before, with the same one decode. Guarded publication, Aircheck, announcements and Active Messages do not use this path. What
remains: for the seconds of the analysis the Track of a damaged file is Ready to Air, and its file is in place. Only guarded publication closes that (carried
forward below).

## Measured

Generated audio in memory-backed storage, the same script on r0196 and on this version (`library/tests/measure_media_workflows.py`), one run each. *Decodes* are
decoder runs over the whole file; *processor* and *read* include the decoders.

| | r0196: decodes, processor, wall, read | Now |
|---|---|---|
| import, FLAC, 4 min | 1, 0.9 s, 0.6 s, 108 MB | 1, 1.0 s, 0.6 s, 108 MB |
| import, MP3, 4 min | 1, 1.2 s, 0.5 s, 111 MB | the same |
| import, FLAC, 60 min | 1, 11.2 s, 5.3 s, 1,579 MB | the same |
| import again, nothing changed | 0, under 0.1 s (60 min: 0.2 s) | the same |
| import, WAV, 4 min, converted by its analysis | 3, 2.1 s, 1.3 s, 422 MB | the same |
| `fix_unknown_artists`, WAV, 4 min | 2, 1.6 s, 0.9 s, 292 MB | 2, 1.7 s, 0.9 s, 292 MB |
| complete analysis, FLAC, 4 min | 1, 0.9 s, 0.5 s, 106 MB | the same |
| refresh of the waveform, FLAC, 4 min | 1, 0.9 s, 0.5 s, 106 MB | 1, 0.8 s, 0.5 s, 106 MB |
| `sync_track_file`, MP3, 4 min | 1, 1.2 s, 0.4 s, 99 MB | the same |
| deletion of 10 Tracks | 0.1 s, 0.2 s | 0.2 s, 0.2 s |
| deletion of 200 Tracks | 2.8 s, 3.9 s | 3.5 s, 4.8 s |

The r0196 figures are of D4-P, which its test station had switched on. Memory peaked at about 245 MB with both. A deletion needs 59 database statements
instead of 46: the row about the file, its lock, and the question who owns the file. A mechanical disk was not measured.

## Tests

One bounded lane on generated audio and isolated databases, in five parts; the reruns cover what was corrected afterwards, in tests only.

| Part | Tests | Result |
|---|---|---|
| analysis, import, publication, conversion, review, repair, splitting, census, reconciliation, duplicates, deletion, Admin, Aircheck and spoken files (three parts) | 2,253 | 3 tests needed adapting and pass now; 1 passes only at normal priority, and does; 17 fail on r0196 as well |
| the same in a browser (Chromium) | 60 | all but one, which needs Firefox |
| release contracts r0163 to r0196 and migration authorizations | 284 | all pass |
| Active Messages, limits and retention | in an earlier run of 955 | 89 errors, the same on r0196 |

**Inherited:** the test environment refuses the audio validation of Production Media (16 tests of VoiceTracks, 89 of Active Messages), and one test needs a real systemd. All were
repeated on unchanged r0196 and fail there in the same way. So the change of one VoiceTrack test (Django Admin now refuses) could not be run; the same case is
covered by `test_deletion_results`, which passes.

**Before and after:** `library.tests.test_deletion_results` states what an operator must be told. On r0196 all of its 7 tests of that time fail, 17 failures with
their cases; now they pass. `test_deleted_track_files` kills a real process between the commit and the cleanup, and covers retries, refused
removals, busy paths, replaced files, links, new owners, carts and repeated tries.

**After the corrections** the suites that use the changed code ran again: 60 tests of the deletion and of the command without the lock pass; 1,365 tests of imports,
publication, reconciliation, relocation, Aircheck files, spoken files, weather and dedications pass except 17 that fail for reasons of the
test environment (16 VoiceTrack tests as above, and one Aircheck test whose private sample is not in the repository) and one that had an empty Library
folder and was adapted; 36 tests of the scan's start pass; 17 of 18 browser tests pass (one needs Firefox); 360 release contracts pass. 52 of 53 tests of Active
Messages' retention fail in the same way on r0196. Decodes and times of imports are unchanged; the table above has the new figure for 200 deletions.

**After the second review** they ran once more: 136 tests of the deletion and the command and 95 of the analyzer, its lock, the checks and the refresh pass; of the
1,375 tests of the other affected suites the same 17 fail for the test environment, and one that stated the earlier rule for damaged audio was adapted;
23 of 24 browser tests pass (one needs Firefox); all 360 release contracts pass.

## Migrations and installation

`library.0124_analysis_backend_retired` changes help texts. `library.0125_deleted_track_file` creates one table. The Update Center's own classification
calls every operation additive, so **no migration authorization is needed** this time. Both were applied to a populated r0196 database; no row
changed, and r0196's code works with the new schema.

Expected plan: **Gunicorn restart only.** No new package, no protected updater change, no signing, no recovery payload refresh, no manual step. The
engine, the encoders, the recorder and the other services keep the modules that they have loaded. Every one of them loads the deletion module when it starts, so
none mixes the old and the new one. What they load later (the recorder: `sync_track_file`) uses no name that their older modules lack.

**Going back:** r0196's code ignores the table. Files still waiting for their removal stay, and show up as unregistered files.

## Limits

- Files that deletions left behind before this release have no row. They look like any other unregistered file.
- A deletion by code in a shell (`queryset.delete()`) still leaves the audio file, on purpose, and writes no row.
- Services that an update does not restart delete as r0196 did until their next start. Of these, only the recorder deletes Tracks, with rules of its own.
- Guarded publication, announcements, Active Messages and Aircheck analyze without the shared lock (roadmap 1.24).
- Not tested: a station's real Library, a mechanical disk, a real power cut. The interruption was a killed process.

## Proposed closeout of 2.29 Tier 1

> Tier 1 is complete with r0197, subject to acceptance at both stations. Every file that enters the Library is decoded strictly, measured once by one
> analysis, and recorded with the identity of its audio. Damage, replaced audio and incomplete files are found, shown in Media Review and decided by
> an operator. Waveforms can be renewed without touching a cue point, WAV and AIFF are converted without loss under guard, unregistered files can be
> imported or deleted, and a deletion says what became of the file. Tier 2 and Tier 3 are parked. Carried forward: a lock shared by all analyses
> (1.24), Bidirectional Metadata Synchronization (3.11), the move of the remaining `sync_track_file` users to guarded publication, dropping the two
> unused columns.
