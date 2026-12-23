# R7: durable analysis jobs — audit and proposed design

Roadmap 2.29 R7, with 1.24 and 3.3. Baseline r0171 `24bee4a30381b5dd1b788fb9bb59748f512f9e88` plus the accepted companion
`29df28830ec71f13b52b77c4c93de8e967b7c693`. Figures are from KOGR (i7-8700), 2026-12-22, read-only.

**Status: approved and implemented.** This is the design as reviewed. What was built, including its differences from
this text, is in [HANDOFF.md](HANDOFF.md); how to operate it is in [ANALYSIS_JOBS.md](../ANALYSIS_JOBS.md).

## 1. What r0171 does

`isadoraair-analyze.timer` starts `manage.py analyze_tracks` every minute. It takes every Track that has
`analysis_requested_at` or has no Next Start, in id order, one at a time.

| Finding | Effect |
|---|---|
| **A1.** In the last 24 hours, 1,386 of 1,387 runs found nothing. Each costs about 0.8 s of CPU, nearly all of it starting Django | about 19 CPU-minutes a day for nothing |
| **A2.** "No Next Start" means "not analyzed yet" | a file that cannot be decoded, **and** a file analyzed correctly in which no Next Start was found, are decoded again every minute, for ever. KOGR has no such Track today |
| **A3.** A failure is only printed to the journal, and the request is cleared | a failed reanalysis of a Track that has a Next Start disappears without a trace. Track Detail said "queued" and never says more |
| **A4.** Track Detail decodes inside the Gunicorn request up to 15 minutes of audio, and queues anything longer | one of three web workers is held; a request over Gunicorn's 30 s limit is killed; two different behaviors |
| **A5.** Queued requests cannot carry an operator's marker override or name | long files refuse overrides; the audit trail has no operator |
| **A6.** The work list is read once, in id order | an operator's click waits behind a whole category reset |
| **A7.** `transcode` of a WAV or AIFF has no time limit | a stuck ffmpeg would stop all background analysis |

What is good and stays: `analyze_one_track` binds its result to a file witness, checks again under the Track's row lock,
uses the marker revision read before the decode, and publishes waveform and markers together on D4-P. **A stale attempt
already cannot overwrite newer media or an operator's edit.** A failed attempt already keeps the old waveform and markers.

## 2. Callers

| Caller | Today | Proposed |
|---|---|---|
| Track Detail → Reanalyze Track (the only interactive decode) | in the request, or queued over 15 min | **job**, always 202 |
| Category → Reset Analysis | `request_analysis` | job, below interactive work |
| Category / Track → Repick | no decode | unchanged |
| Library and Contributor upload | new Track without Next Start | job, wake after commit |
| `import_songs`, CD rip, `fix_unknown_artists` | same | same; not changed by hand, found by the sweep if they do not wake |
| `prep_mitd_show` | clears markers, `request_analysis` | unchanged; `request_analysis` wakes |
| `analyze_tracks` by hand (`--force`, `--limit`) | direct | unchanged |
| `sync_track_file`, `publish_media` (syndicated shows, OGRemote, Weather, AMBER, road reports) | synchronous | **unchanged** |
| Active Messages (`playout`), announcement renderer, `road_conditions/synthesis` | synchronous | **unchanged** |
| Aircheck registration (`aircheck/manual/maintenance`) | synchronous | **unchanged** |
| Companion repositories | call `publish_media` / `sync_track_file` | **unchanged** |

The synchronous callers publish media that must be complete before it airs. They get no job. If one analyzes a Track that
has a job waiting, its success settles that job, because the file witness matches.

## 3. The job

One additive table, `library_trackanalysisjob` (migration `0111`). **One row per Track**: the current or last analysis.
Repeated clicks join the row; history goes to Recent Events.

| Group | Fields |
|---|---|
| identity | `track` (unique), `state`, `request_serial` |
| request | `requested_at`, `requested_by`, `origin` (operator, category, import, producer, sweep), `override`, `override_revision` |
| attempt | `attempts`, `attempt_token`, `attempt_serial`, `started_at`, `finished_at`, `next_attempt_at`, `stage`, `backend` |
| binding | `source` (path and file witness), `configuration` (backend, rate, window, points, thresholds) |
| outcome | `result` (verified, unverified, no Next Start found, marker outcome), `error_class`, `error_code`, `reason`, `episode` |

- **`Track.analysis_requested_at` stays the request that producers write.** The worker turns it into a job. Existing
  producers, and a station whose units are not yet changed, keep working.
- **No database-level foreign key** (`db_constraint=False`, cascade in Django). The Aircheck recorder deletes Tracks and is
  not restarted by updates; with a real constraint its old code would fail to delete a Track that has a job.
- **States:** pending → running → completed, retry scheduled, or failed. A new request during an attempt raises
  `request_serial`; the finished attempt then returns the row to pending instead of completed.
- **Claim:** one short transaction (`FOR UPDATE SKIP LOCKED`) sets `running`, a fresh token and the binding. Decoding
  happens outside any transaction. **Completion** updates the row only where the token still matches. The media and
  markers themselves are protected by the existing witness, row lock and marker revision.
- **One worker**, guarded by a PostgreSQL session advisory lock as in `active_message_worker`. Whoever gets the lock knows
  that a row still `running` was interrupted. No lease clock is needed.

**What the operator can tell apart**

| Situation | Shown by |
|---|---|
| never analyzed | no Next Start, no waveform, no job |
| pending or running | the job |
| analyzed, no Next Start found | completed, `result` says so, same file and settings: **not analyzed again** |
| failed | failed, with reason |
| failed, earlier analysis kept | failed, and a waveform or markers exist |

## 4. Which work, and when

Order: operator requests, then new imports, then category resets; oldest first. One file at a time. An operator's request
waits for at most the file being decoded.

| Class | Examples | Policy |
|---|---|---|
| source | decoder refuses the file, no audio stream, inconsistent length | failed at once |
| ambiguous | "ffprobe could not read the file" (also said when ffprobe crashes) | one retry after 1 min, then failed |
| missing | file not there | retries after 1, 5 and 15 min, then failed |
| changed | file replaced or Track moved during the decode | again at once, at most 3 times, then 5 min |
| waiting | a guarded publication of the file is unsettled | wait; not counted as an attempt |
| operational | time limit, decoder killed, disk full, waveform busy, database | 1, 5, 15, 60 min; failed after 5 attempts |
| interrupted | worker died or the host restarted | again; failed after 3 interruptions, so one file cannot stop the queue |

A **failed** job starts again only if the file or its analysis settings changed, or an authorized operator asks. The sweep
compares the stored witness (one `stat` per failed job, no decoding). The classes need error codes on the existing
exceptions; the decoder calls and the strict identity contract do not change, and `media_integrity` is **not** run
automatically. Track Detail can name `check_media_integrity` in the reason.

Time limits: the decode keeps its existing 1,800 s; transcoding gets the same. The longest KOGR recording is 7,352 s; a
two-hour file takes 27 s on D4-P and 72 s on legacy.

## 5. Waking the worker

| | Idle cost | Request to start | Verdict |
|---|---|---|---|
| timer every minute (now) | 1,387 starts a day | 0 to 60 s | remains the fallback |
| **systemd `.path`** | none | about 20 ms, plus about 0.8 s to start Django at KOGR | **proposed** |
| resident worker with `LISTEN/NOTIFY` | a Django process and connection, always | milliseconds | another service to manage and restart; saves only the 0.8 s |

After its transaction commits, the producer creates `/run/isadoraair/analysis.wake`. No privilege is needed. The worker
**removes the file, then** looks for work, and repeats until there is none. If the file cannot be written, the request is
still in the database and the timer finds it.

Tested with temporary systemd user units on KOGR (systemd 259):

| Test | Result |
|---|---|
| request arriving after the worker's last look, before its exit: `PathChanged=` | **lost** (1 start, request left) |
| the same with `PathExists=` | processed (2 starts) |
| 60 requests at random times, worker 0.15 s each | all processed in 40 starts |
| time from file to start, 8 samples | 16 to 25 ms |
| worker that always fails, systemd's default start limit | 5 starts, then **the watcher is dead** |
| the same with no start limit | 200 starts in seconds, then **the watcher is dead** |
| the same with no start limit and `ExecStartPre` removing the file | one start per request; the watcher lives |

So: `PathExists=`, `StartLimitIntervalSec=0`, and `ExecStartPre=-/usr/bin/rm -f …`. The road-report watcher uses
`PathChanged=`; its sync tick covers the lost edge. It is not changed here.

**Long runs:** after 10 minutes the worker finishes the current file, creates the wake file and exits. The next start uses
the code then installed. Today a large batch keeps running old code across an update.

**After a boot** `/run` is empty; the timer's first run (1 min) recovers interrupted and pending jobs. Scheduled retries are
also started by the timer, so a retry can be up to one interval late.

## 6. Units and the updater

Neither `isadoraair-analyze` unit is managed by the protected updater, and a manifest cannot name a `.path` at all (its unit
pattern accepts only `.service` and `.timer`).

| Option | Consequence |
|---|---|
| **A. Install by hand** (precedent: r0150) | documented commands at each station, after the release. Until then everything works through the timer, up to 60 s later |
| B. Teach the updater `.path` | new protected runtime generation 17, signing, and its own qualification |

**Proposed: A.** Files: a new `isadoraair-analyze.path`, and `isadoraair-analyze.service` with the two settings above. The
timer stays at one minute in this release. Changing it needs evidence from both stations. (Decided 2026-12-22: 30 minutes ± 30 s, not the 15 minutes proposed here; see [ANALYSIS_JOBS.md](../ANALYSIS_JOBS.md).)

## 7. Track Detail

`POST …/reanalyze/` stores the job and answers 202 at once, for every length. `GET …/analysis/` returns the job in one or
two queries. The page asks every 2 s while work is pending or running, stops when hidden or finished, and asks once when it
loads, so navigation, refresh and restarts lose nothing.

It shows the state, elapsed time from the server's clock, the backend, the reason and the next retry, and the stage
(converting, decoding, publishing), without a percentage. On success it reloads the waveform and markers with the
functions the page already has, unless the operator has unsaved marker edits; then it says so and leaves them.

An override keeps its confirmation and the marker revision it was given for. If a marker is edited before the job runs, the
override is refused, as today. Permission, locking and Repick are unchanged.

## 8. Monitoring

Recent Events, through the existing `emit_event`; events send no email.

- one warning when a job becomes **failed**, not for retries. `episode` (file witness, settings, error) prevents a second
  one for the same failure, also after more than the 60-second coalescing window;
- one informational event when a Track with a reported failure is analyzed successfully.

## 9. Cost

| Idle, per day at KOGR | Starts | CPU |
|---|---|---|
| today | 1,440 | about 19 min |
| this release (timer kept) | 1,440 | about 19 min |
| later, 15-minute timer (superseded: 30 minutes, about 48 starts) | 96 | about 1.3 min |

Existing D4-P measurements (KOGR, one CPU): 4 min of music 0.8 s; 60 min 21 s; 120 min 27 s; peak memory about 245 MiB. The
job adds four short statements per analysis. **WRJE has not been measured**; its start-up and decode times are to be taken
there after installation.

## 10. Expected release

- **Migration:** `library.0111`, one new table; nothing existing is altered or filled.
- **Restarts:** Gunicorn (mandatory in every release). Long-running services import `library.models` but do not use the
  job, so no engine restart is expected. To be derived from the final code.
- **Unchanged:** dependencies, protected updater, companion repositories, engine, scheduler. Static files: none expected.
- **By hand after the update:** the two unit files. Undoing them restores the timer-only behavior.

## 11. Decisions requested

1. The new table, one row per Track, without a database-level foreign key (section 3).
2. `PathExists=` watcher, installed by hand (sections 5 and 6), rather than a new protected runtime generation.
3. One file at a time, operator requests first (section 4).
4. The retry table (section 4).
5. Failures appear in Recent Events only, without email (section 8).
6. The one-minute timer stays in this release.

## 12. Plan after approval

1. Table, claim and completion, error codes, classification; tests.
2. Worker and wake-up; `analyze_tracks` keeps its command line; tests including the late-request case.
3. Reanalyze and status endpoints, Track Detail; browser check.
4. Monitoring events; documentation; unit templates and installation steps.
5. Qualification: focused suites, short and two-hour generated media, idle and latency measurements.

Not included: R10 admission, repair, quarantine, R8/R9, FLAC-G, mono envelope, Cue Out, legacy retirement.
