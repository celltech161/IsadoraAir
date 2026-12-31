# 2.29 Tier 1: analysis settings in Django Admin

> Since r0197 there is only D4-P, and the analysis backend is no setting any more ([ANALYSIS_JOBS.md](../ANALYSIS_JOBS.md#one-analysis)). What follows is
> how it was introduced in r0180; the part about Cue Out playout still holds.

Two proven features move from `.env` switches to **Django Admin > Analysis Configuration**. Their algorithms and playout
semantics are unchanged. Behavior is described in [CUE_OUT.md](../CUE_OUT.md#playout) and
[ANALYSIS_JOBS.md](../ANALYSIS_JOBS.md#one-analysis).

| Setting | Order of authority | Read |
|---|---|---|
| Track analysis backend | category override, Admin choice, `TRACK_ANALYSIS_BACKEND` | once, when an analysis begins |
| Cue Out playout | Admin choice, `PLAYOUT_CUE_OUT_ENABLED` | once, when the engine loads a Track |

Both start as **Follow legacy configuration**, so an update changes nothing at any station and a new installation keeps the
safe defaults (Legacy, off). `.env` is never written.

## Who analyzes, and how each caller gets the backend

| Caller | Path | Resolved |
|---|---|---|
| Background jobs: Track Detail, category-wide, new Tracks, imports, CLI | `analysis_worker` | once per attempt; recorded in the job and passed to the analysis |
| Library synchronization, Aircheck registration | `sync_track_file` > `analyze_one_track` | when the analysis begins |
| Guarded publication: Weather, alerts, road reports, announcements, Urgent PA, syndicated shows | `media_publication` | before the strict decode; the prepared result keeps it to the end |
| Active Messages | `sync_track_file` in the worker process | when the analysis begins |

Kept as they are: first native Weather publication sets its categories to D4-P, and a prepared publication's own backend.

Results of an older attempt cannot replace newer ones: the job token, file witness, marker revision and waveform start time
that decided this before are unchanged.

A changed backend counts as changed settings (as a category override does since r0172): successful Tracks are never
repeated; Tracks that failed, or in which no Next Start was found, are tried once more.

## Restarts for the release

| Service | Why |
|---|---|
| Gunicorn | Admin page; mandatory |
| Engine | reads the playout setting; from then on changes need no restart |
| Active Message worker | long-running and analyzes; until restarted it follows `.env` |
| Manual Aircheck recorder | the same, but restarted by the operator when idle, not by the update |

The analyzer and the scheduled publishers start a new process each time. Monitoring and RBDS use neither setting. A
process that was not restarted keeps to `.env`; it does not fail.

## Moving a station to Admin control (KOGR and WRJE alike)

1. After the update, open Analysis Configuration. Both sections should say what held before, decided by the station's `.env`
   file: D4-P, and enabled.
2. Restart the Aircheck recorder when it is idle.
3. Choose **D4-P** and **Enabled**, and save. Both sections now say decided by this page.
4. After the next Track is loaded, the engine's line says so too.

Leave both `.env` lines in place, agreeing with the page: a process that has not been restarted, and any older release, go by them.

To undo: choose Disabled, Legacy or Follow legacy configuration. No restart. Do not reverse the migration.

## Limits

- After an engine restart, a resumed Track goes by the setting at that time, not the one it first started with.
- A category's own backend still wins; the page lists such categories.
- `get_enhanced.py` in the separate syndicated-ingest repository reports and checks `TRACK_ANALYSIS_BACKEND` itself. The
  analysis it triggers follows the Admin choice, but its log would name the wrong backend if the two ever differ.
