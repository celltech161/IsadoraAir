# R10-B implementation: handoff for independent review

Baseline r0181 `9f55f164a3889db553a3de9211958dfb47fe7d8a`; investigation `512811006a299e3eea6eb8875505836df2033a80`. Target r0182. How
it works and what it means: [../RANGE_ANALYSIS.md](../RANGE_ANALYSIS.md).

## Changed files

| File | Change |
|---|---|
| `library/services/range_analysis.py` (new) | the fallback: when it runs, and what its answer becomes |
| `library/services/decoder_errors.py` (new) | tells a failed program or host from refused contents |
| `library/services/stereo_analysis.py` | `analyze_range`; `AnalysisFailed.refuses_file`. The ordinary path has the same steps and commands |
| `library/services/media_integrity.py` | inspector version; range bounds in the report; D4-P may make the range decode |
| `library/services/audio_identity.py` | range algorithm, `measured_revision`; clearer failure codes. The strict digest is unchanged |
| `library/services/waveform_cache.py` | `range_verified` states, `measurable`, checks of the evidence |
| `library/services/cue_markers.py` | two rules that keep a range Cue Out off the air and an operator's older one on it |
| `library/services/integrity_checks.py`, `analysis_jobs.py`, `analysis_worker.py` | report reuse, outcome, opt-in |
| `library/management/commands/analyze_tracks.py` | `range_fallback` (default off), evidence in the cache |
| `library/views.py`, `track_detail.html` | separate answers and wording |
| `docs/`, tests | this document, the three guides, `test_range_analysis.py`; the prototype is retired |

## Audit of consumers

Every use of `trusted`, `current_audio_revision`, `revision`, `same_audio` and Cue Out was read. The tables in RANGE_ANALYSIS.md are the
result. The ways in which a range could pass for a strict file, and what stops each:

| Way | Stopped by | Test |
|---|---|---|
| approval, override, Reset Cue Points, category update | the revision `range:` + digest | `MarkerTests` |
| a request already answered | the verdict's own outcome is recorded | `test_a_request_already_answered_keeps_the_outcome` |
| promotion, backup, restore | the identity's algorithm travels in the file | `test_backup_restore_and_reconciliation` |
| a strict identity with a range label, or the reverse | `range_problem` | `CacheTests` |
| reconciliation, duplicates, relink | `revision` and `same_audio` refuse the algorithm | `StrictConsumerTests` |
| a process still running r0181 | it does not know the algorithm | `scripts/mixed.py read` with r0181's checkout |
| **the engine loading the new cache reader beside its old `audio_identity`** | the reader does without the new names | `test_beside_an_earlier_audio_identity`, `mixed.py` with `OLD` |

The last one was found in this audit: the engine imports `audio_identity` at start and `waveform_cache` only at its first Cue Out, so
after an update without an engine restart both releases can meet in one process.

**Cue Out exclusion.** Every calculated or approved range Cue Out is refused by the engine as it runs today; no engine change was needed.
Not excluded: a value an operator locked, or enters, while nothing identifies the audio. That is r0181's rule for a manual decision.
Excluding those as well would need an engine change, and is not proposed.

## Results

| Files | Result |
|---|---|
| generated corpus, 83 | 35 pass as before, 18 range-verified, 30 refused; for each refused file the accepted inspector's method, completeness and findings |
| 80 KOGR files that pass (24 FLAC, 24 MP3, 10 M4A, 16 short, 6 MP2) | every stored value and every program identical to r0181 |
| 22 KOGR Lyrics3 failures | every stored value identical to the intact counterpart (2 complete, 20 no loss found) |
| mono, 22.05 and 48 kHz, 6 channels, one and two decodes | identical to the intact files |

KOGR (i7-8700), seconds, median of 3; files of 60 minutes and more once.

| File | r0181: wall / CPU | This: wall / CPU |
|---|---|---|
| 4-min FLAC, clean | 0.29 / 0.68 | 0.29 / 0.69 |
| 8-min MP3, clean | 0.68 / 2.27 | 0.71 / 2.21 |
| 120-min FLAC, clean | 8.05 / 23.6 | 7.99 / 23.7 |
| MP3 with Lyrics3 | 0.31 / 0.90 refused, then 0.74 / 1.32 inspected | 0.67 / 1.87 |
| damaged MP3 | 0.20 / 0.49 refused, then 0.46 / 0.75 inspected | 0.42 / 1.02 |
| 4-min FLAC, wrapped | 0.28 / 0.68 refused, then 0.72 / 1.30 inspected | 0.79 / 1.58 |
| 60-min MP2 with Lyrics3 | 4.8 / 16.4 refused | 10.0 / 33.5 |
| 120-min FLAC, wrapped | 8.1 / 23.9 refused | 23.0 / 54.6 |

Peak memory of one process: 143 MB at most, 122 MB for the longest clean file. No temporary files. WRJE was not measured.

**Tests**, isolated database and generated media, no full run of the repository:

| Suites | Result |
|---|---|
| `test_range_analysis` (new), checksum prototype | 41 (with the corrections below) and 7 passed |
| jobs, D4-P, mono, windows, road conditions, no-air media | 790 passed |
| integrity checks and Cue Out playout; Cue Out and marker controls | 53 and 79 passed |
| inspector, marker authority, trust display, imports, waveform checks | 120 passed |
| reconciliation, duplicates, category drift | 253 passed |
| guarded publication, `sync_track_file`, Track deletion | 151 of 152 (inherited, below) |
| browser: analysis jobs, Cue Out | 6 and 3 passed |
| Active Messages publication and rendering, `weather_ingest` | 679 of 708, 1 skipped (inherited, below) |
| release chain and r0181 contract; `check`; migration drift | 37 passed; no issues; no changes |

Inherited, reproduced on r0181 with the same tests: `test_bulk_response_distinguishes_completed_failed_and_blocked_deletes` fails after
the publication suite in one process and passes alone; 28 Active Message tests cannot run in this sandbox, the same 28 on both. So
Active Message publication is covered here only by its unchanged code and strict entry point.

Changed expectations in older tests: an injected failure now also states what the look at the file finds; an unchanged file is looked at
again when an operator asks; the page says "as part of an analysis".

## Corrections after the review of `39d925a4`

- **An operator's integrity check** now takes over an automatic one that is still waiting, at any priority: it gets the operator's name
  and time, and an analysis no longer answers it. Checks that already run, and an operator's earlier request, stay as they were.
  The row is locked meanwhile; before, a request could be lost if an analysis stored its answer at that moment.
- **Reanalyze Track** always makes the fallback after a strict refusal. An integrity answer spares only background requests.

## Limits

- An incomplete last frame, unknown bytes, and refused M4A and WAV files stay refused. So do several audio streams.
- `no_loss_found` cannot exclude a loss, and one missing MP3 frame, or changed bytes inside a frame, cannot be seen without a checksum.
- An `ffprobe` that fails without a reason still counts as an unreadable file. An input/output error does too.
- On the legacy backend a refused file fails as before and gets its integrity check afterwards.
- An automatic integrity check that waits behind other work is answered by the analysis if that comes first.
- After a return to r0181 these waveforms are shown as unverified and Reset Cue Points refuses them.

## Expected release

Gunicorn restart only. No migration, dependency, static file, unit, timer or protected updater change; no engine restart. The guide must
require, before the update:

1. `sudo systemctl stop isadoraair-analyze.path isadoraair-analyze.timer`;
2. `systemctl is-active isadoraair-analyze.service` says `inactive`. **Stopping the first two does not stop a running analysis.** At
   WRJE an analyzer went on with the older code through the r0181 update. A worker ends by itself within about 10 minutes plus its
   file; repeat the check until it says `inactive`;
3. only if it must be interrupted: `sudo systemctl stop isadoraair-analyze.service`. The queue is in the database. After the update, the
   interrupted Track is taken up again (class *interrupted*), and the number of pending jobs must be the one noted before, less those
   finished since;
4. after the update, start both units again and check that they are active.

## Previously failed Tracks: proposal, not authorized

The update reopens none of them; a test holds that. WRJE's counts on 2026-12-24: 15,159 pending, 2,340 failed (1,890 undecodable, 450
unreadable), of which **one** has an integrity answer (an incomplete last frame). The automatic checks wait behind the pending
analyses, so how many of the failed ones are recoverable is **not known**. The R10-A sample suggests a good third (78 of 200).

1. Let the pending queue finish. Those Tracks get the fallback in the same attempt, and need no remediation.
2. The waiting integrity checks of the failed Tracks then run by themselves, one at a time. Count the answers with the read-only command
   in [README.md](README.md).
3. Select failed jobs whose answer is `strict_audio_range` and whose file is unchanged. Damaged and unproven files are left alone.
4. Request 25 of them with `cue_markers.request_analysis`, which queues behind other work. Review outcomes, Next Start and a few Tracks by
   ear. Then batches of at most 250, each started by the operator.
5. Stop if a batch gives anything other than `range_verified` for more than a few files, or any warning in Monitoring.

Ready to Air is not touched at any step. A small command with a required limit would be better than a shell for this; it is not part
of this candidate.

## Reproducing

```
production/tests/run_with_validation_service.sh /path/to/venv/bin/python -B manage.py test library.tests.test_range_analysis
[CHECKOUT=/path/to/r0181] /path/to/venv/bin/python -B docs/r10b/scripts/real.py OUT.json FILE...
/path/to/venv/bin/python -B docs/r10b/scripts/compare.py A.json B.json
[CHECKOUT=/path/to/r0181] /path/to/venv/bin/python -B docs/r10b/scripts/perf.py analyze|inspect FILE
/path/to/venv/bin/python -B docs/r10b/scripts/mixed.py write|read FOLDER STRICT RANGED
```
