# R7 durable analysis: engineering handoff

Roadmap 2.29 R7. Accepted design `39c5ef20322ac04a865caa2c7eb62fad99ad6eb6`; baseline r0171
`24bee4a30381b5dd1b788fb9bb59748f512f9e88` with the Gunicorn restart rule `29df28830ec71f13b52b77c4c93de8e967b7c693`.
Operation, installation, rollback and the production checklist: [ANALYSIS_JOBS.md](../ANALYSIS_JOBS.md).

Nothing is installed. **R7 is not complete until the final fallback timer is qualified at both stations** (30 minutes ± 30 s, decided 2026-12-22 instead of 15 minutes).

## What was built

| Part | Files |
|---|---|
| Job table, one row per Track | `library/models.py` (`TrackAnalysisJob`), `library/migrations/0111_trackanalysisjob.py` |
| Requests, retries, claim and completion, status, events | `library/services/analysis_jobs.py` (new) |
| Worker | `library/services/analysis_worker.py` (new), started by `analyze_tracks` |
| Error codes, stages, time limits | `analyze_tracks.py`, `audio_identity.py`, `stereo_analysis.py` |
| Wake-ups | `cue_markers.request_analysis`, upload view, `import_songs`, `cd_rip_run`, `fix_unknown_artists` |
| Track Detail | `library/views.py`, `library/urls.py`, `track_detail.html`; one word in `categories.html` |
| Units, for manual installation | `deploy/isadoraair-analyze.path` and `deploy/isadoraair-analyze.service.d/10-watcher.conf` (both new) |
| Test runs keep the wake file in their own folder | `isadoraair/test_runner.py` |

The decoder commands, the strict audio identity, the calculation of waveform and markers, and every synchronous publisher
are unchanged.

## Differences from the accepted design

1. **A file that keeps changing is bounded:** three attempts at once, three after 5 minutes, then failed. It starts again by
   itself only after the file has been left alone for 5 minutes.
2. **Overrides:** if a marker was edited after the override was confirmed, the analysis runs *without* it and says so. The
   design said "refused".
3. **`import_songs`, CD rip and `fix_unknown_artists` also wake the worker** (one line each); the design left that to the
   sweep.
4. **WAV and AIFF conversion** writes to a hidden temporary name first. Before, a killed conversion left a file that blocked
   every later attempt.
5. **Legacy decoder failures are "ambiguous"** (one retry), because that decoder does not say why it stopped.
6. **More than 10 failures in one run** become 10 events and one summary.
7. **A synchronous analysis that already did the work** settles a waiting background job without decoding again, if a new
   analysis would write nothing (review finding B2 below). An operator's request is always carried out.
8. `requested_by` a producer is not recorded; only operators have a name. Origins are operator, import, request and change.
9. **The two service settings are a drop-in**, not a changed `isadoraair-analyze.service` (found while preparing r0172): the
   protected updater refuses a release that changes the template of a service its signed policy does not name.

## Review corrections (on `3056644`)

Each was reproduced on the reviewed commit by the new test, then corrected.

| Finding | Reproduced | Correction |
|---|---|---|
| **B1** an edit between the worker's check and the analysis | the operator's new locked value was overwritten | the confirmation's revision goes to `analyze_one_track`, which compares it with the one snapshot that also decides whether the result is stale. The worker no longer checks separately. An expired override is dropped, the analysis goes on, and the result says so |
| **B2** settled by an analysis with other thresholds | the request was closed without an analysis; the old Next Start stayed | the stored envelope is exactly what the detector reads, so the detection is repeated on it (no decode) with the effective thresholds. Settled only if that would write nothing: same value, protected, or nothing found. Otherwise analyzed normally. No schema change |
| **B3** killed before the binding was recorded | the sweep took the missing or older binding for a changed file and restored the retry allowance, for ever | `claim` records the file and the settings in the same transaction as `running`. The third interruption is final; a file that really changed is still tried again |

## Qualification

All of this is **isolated**: generated audio, disposable databases, no station data. There is **no production evidence yet**.

### Tests

| Group | Result |
|---|---|
| New: jobs, retries, queue, wake-up, markers, events, access, mixed versions, two connections (`test_analysis_jobs_r7`) | 42 of 42 |
| New: browser (`test_analysis_jobs_browser_r7`; skipped without Playwright) | 3 of 3 |
| Analyzer, D4-P, cue markers, reanalysis, waveform integrity, Track Detail controls | all pass |
| Neighbors, 95 modules: publication, `sync_track_file`, Weather and AMBER, road reports, announcements, Aircheck, imports, reconciliation, deletion, permissions, Monitoring, updater | no failure that r0171 does not have |
| `manage.py check`, `makemigrations --check` | clean |

**Not exercised here, on r0171 either:** Active Messages retention, publication and real-deck tests (69 errors) stop in
their own setup, because the media validator cannot run inside the test sandbox. Active Messages publish through
`sync_track_file`, whose suites pass.

**Other failures, identical on untouched r0171:** 39 updater recovery tests (file modes of this checkout), 3 worker-policy
and 1 r0124 release test (later releases, and a commit this clone does not have), 1 Aircheck remux test, 1 reconciliation
test (the priority the suites were started with). One Track-deletion test fails only after certain other suites, and passes
alone; **this is inherited**: untouched r0171 does the same (178 tests, the same error). An earlier suite empties the
permission table that the test needs. The full repository suite was not run.

### Browser (headless Chromium, live test server, analyzer in a separate connection)

| Checked | Result |
|---|---|
| first analysis: pending, stage while running, result; Next Start and waveform appear without a page load | pass |
| a second page opened during the analysis shows the same state | pass |
| retry scheduled and failed, with reason and "earlier waveform and cue points are kept"; the same button tries again | pass |
| unsaved Next Start is kept when an analysis finishes; the page says so | pass |

### Performance (KOGR, i7-8700, low priority, `qualification/measure.py`)

Real `analyze_tracks` processes on D4-P; medians. Both versions, same machine, same generated files.

| | r0171 | R7 |
|---|---|---|
| nothing to do: elapsed / CPU | 1.19 / 1.19 s | 1.26 / 1.25 s |
| 4-minute FLAC, whole process: elapsed / CPU | 1.60 / 2.94 s | 1.73 / 3.03 s |
| 2-hour MP3, whole process: elapsed / CPU | 10.28 / 34.1 s | 10.65 / 34.5 s |
| peak memory of any process | 177 MiB | 181 MiB |

| R7 only | |
|---|---|
| request to start of analysis (process start included) | 1.0 to 1.1 s |
| 4-minute / 2-hour analysis itself | 0.48 / 9.3 s |
| 5,000 requests (a large category) become jobs | 0.9 s |
| one run with 5,000 failed jobs on record, nothing changed | 0.4 s more |
| the same when settings changed for all of them | 9 s, once |

The job adds roughly 0.1 s per process, about the spread between repeated runs. The generated files are simple signals and
these runs used several cores, so the times are for comparing versions, not a forecast. **WRJE is not measured.**

### Watcher (the two shipped unit files as temporary user units at KOGR, systemd 259, stand-in worker)

40 requests at random times: all processed, in 21 starts. A worker that always fails: 8 requests, the watcher stays
active, and one more request after the repair clears everything. Not tested: the system units themselves, a reboot.

## Changed test expectations

| Test | Before | Now |
|---|---|---|
| `test_r0124_reanalyze` | up to 15 min decoded in the request (200/400) | always 202; the result is read from the job |
| same, long files | a click sets `analysis_requested_at`; overrides refused | a click creates a job; a confirmed override is accepted |
| same, unit file | text of r0124 | plus the two new settings |
| `test_cue_marker_authority` reanalyze | 200, or 409 without confirmation | 202, or 400 without confirmation |
| `test_analyze_tracks_command` order | by Track id | Tracks never analyzed first |
| `test_stereo_analysis_d4p` relocated Track | needs a second run | finished in the same run |
| same, undecodable file | tried every minute, for ever | one retry, then failed |

## Release contract, derived

- **Migration:** `library.0111`, `CreateModel` only. No existing table is altered, no rows are filled, no manual operation.
- **Restart:** Gunicorn (it serves the new requests, and every release must restart it).
- **No engine restart.** The engine, the Aircheck recorder and the Active Message worker keep their loaded modules and only
  load `analyze_tracks.py` anew. That file therefore imports nothing newer than r0171, which a test enforces; r0171's own
  publication suites also ran with only this file replaced.
- **Between the update and its migration** the worker says that the table is not there yet and exits cleanly.
- **Static files, dependencies, protected updater, companion repositories:** unchanged.
- **By hand:** the two units, any time after the update.

## Limits

- One file at a time: an operator's request waits for the file being analyzed, at most its 30-minute decode limit.
- A retry starts at the next timer run, not at its exact second.
- A repaired file is noticed by itself about 5 minutes after it was last changed; Reanalyze Track is immediate.
- A failure whose only change is a different decoder message counts as the same failure.
- Seeing "retry" or "failed" requires opening the Track or Recent Events; there is no list of failed Tracks yet
  (FLAC-I/J can read the same table).
