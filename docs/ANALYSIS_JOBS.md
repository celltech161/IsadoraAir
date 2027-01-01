# Background analysis jobs

Roadmap 2.29 R7. How a Track's waveform, Cue In, Next Start and automatic Cue Out are calculated in the background, what an operator sees,
and how the station's units are installed, checked and removed.

Publishers whose audio must be complete before it airs do **not** use this: Weather and AMBER, road reports, syndicated
shows, OGRemote and Urgent PA, Active Messages, announcements and Aircheck registration analyze synchronously, as before,
and never wait behind background work.

## How it works

1. A request is stored in PostgreSQL: Track Detail writes the job itself; every other producer sets
   `Track.analysis_requested_at` (or adds a Track without Next Start), and the worker turns that into a job.
2. After the commit the producer creates `/run/isadoraair/analysis.wake`. `isadoraair-analyze.path` sees it and starts
   `isadoraair-analyze.service` (`manage.py analyze_tracks`). Without the watcher, `isadoraair-analyze.timer` starts the
   same service within a minute. The file only shortens the wait; losing it loses nothing.
3. The worker takes one Track at a time: operator requests, then new Tracks, then category resets; oldest first. It does
   not interrupt a file. Only one worker runs (a lock on the file `/var/lib/isadoraair-updater/analyzer.lock`, held by the process until it ends; see `docs/UPDATE_CENTER.md`). After 10 minutes it finishes its file and
   hands over to a new process.

There is one row per Track in `library_trackanalysisjob`: the current or last analysis. It is not a history.

| State | Meaning |
|---|---|
| pending | waiting for the worker |
| running | being converted, analyzed or published |
| retry | failed for a reason that may pass; tried again at the time shown |
| completed | analyzed. "No Next Start found" is a result, not a failure, and is not repeated |
| failed | given up. An earlier waveform and earlier cue points stay in use |

A Track with no job, no waveform and no Next Start has never been analyzed.

`manage.py analyze_tracks` still works by hand: it runs the queue (`--limit N` for at most N jobs). `--force` analyzes the
whole library directly, as before, without jobs.

**During an update** the protected updater holds the analyzer: it writes `/var/lib/isadoraair-updater/analyzer.hold`, and
the watcher, the timer and the service do not start while that file exists. Every way in, `--force` and
`publish_media --recover` included, takes the same worker lock, and only then finishes interrupted publications. A worker
at work ends after the operation under way. Requests stay in the database and continue after the update. Never delete the
file by hand: it stays when an update ended with code and database possibly apart (docs/UPDATE_CENTER.md).

## One analysis

D4-P (`library/services/stereo_analysis.py`) is the only analysis since r0197. The choice between it and the earlier one is gone from Django Admin.
`Category.analysis_backend`, `AnalysisConfig.track_analysis_backend` and `TRACK_ANALYSIS_BACKEND` in a station's `.env` are ignored; the two columns stay for
services that an update does not restart. The management commands and their options are unchanged.

A station that used the earlier analysis keeps every waveform, cue point, approval and finished or failed job it made: retiring it analyzes nothing
again. Such waveforms go on being shown, checked and used for cue points; **Refresh Waveform** renews them where wanted ([WAVEFORM_REFRESH.md](WAVEFORM_REFRESH.md)).

One difference to know: the earlier analysis drew a waveform, marked as unverified, even for a file whose audio does not decode cleanly. D4-P does not. It verifies
the audio inside the file as a range where that is possible ([RANGE_ANALYSIS.md](RANGE_ANALYSIS.md)), and otherwise reports the file in Media Review.

## Failures and retries

| Class | Examples | Policy |
|---|---|---|
| source | the audio does not decode cleanly, no audio stream, inconsistent length, conversion target already exists, a WAV that a FLAC cannot hold exactly | failed at once |
| ambiguous | ffprobe could not read the file; the waveform could not be measured although the audio is not shown to be damaged | again after 1 min, then failed |
| missing | the file is not there | after 1, 5 and 15 min, then failed |
| changed | the file was replaced, or the Track moved, during the analysis | 3 times at once, then 3 times after 5 min, then failed |
| waiting | a guarded publication or a repair of the file is not settled | every minute; not counted as an attempt |
| operational | time limit, decoder killed or not startable, no memory, disk full, database | after 1, 5, 15 and 60 min, then failed |
| interrupted | the worker died or the host restarted | twice, then failed, so that one file cannot stop the queue |

A **failed** Track is not decoded again until

- its file changes, and has then been left alone for 5 minutes;
- its effective settings change (analysis settings, category thresholds; not the Cue Out settings alone); or
- an operator clicks **Reanalyze Track**, which also restores the full retry allowance.

Finding out costs one `stat` per failed job per run, no decoding.

`TrackAnalysisJob.outstanding` keeps what outlasts a request: a failed complete analysis while a refresh runs, and that the file was replaced with other
audio ([MEDIA_ANALYSIS.md](MEDIA_ANALYSIS.md)). The commands that analyze by themselves, `import_songs`, `fix_unknown_artists` and, since r0197,
`sync_track_file`, hold the worker's lock for each file.

`sync_track_file` waits at most 5 seconds for that lock, so that a delivery is not kept waiting. Without it, because the analyzer is at work or an update holds
it, the file is decoded once to make sure that it is sound, and only then is the Track registered as usual. Until the background analyzer has analyzed it, it plays
from its beginning to its end; cue points that were made for the audio before do not count for it. The command then ends successfully and says that the
analysis is left to the background analyzer. A file that does not decode fails the command, as always. Its Track is then **not Ready to Air**, the cue points of
the audio before do not count for it, and Media Review lists it. The next good delivery makes it Ready to Air again. If the Track had exactly this damaged file
already and an operator has **accepted** this recording in Media Review, nothing changes. A check that has only looked at the file is no acceptance.
An acceptance is no approval for the air either: the recording stays Ready to Air or not, as the operator left it, with and without the lock, and the operator's cue points
stay. If the decoder could not work (no time, not installed), nothing is recorded against the file. A new delivery that nobody could validate is still not Ready to Air.

With the lock the same holds since r0197: if the analysis fails and the audio does not decode, the Track is not Ready to Air. It is registered before its
analysis, as always, so this takes effect a few seconds later, when the analysis has failed. A failure that says nothing about the file (no time, no memory)
withdraws nothing.

### Analysis without that lock

| Who | Why it stays so |
|---|---|
| Guarded publication (`publish_media`, weather, alerts, road reports, OGRemote, syndicated shows) | It analyzes a private copy, and its own journal and locks make it recoverable ([MEDIA_INTEGRITY.md](MEDIA_INTEGRITY.md)). |
| Spoken announcements and dedications | A few seconds of audio that the program is waiting for. The files are the application's own. |
| Active Messages | Urgent audio must not wait behind a queue. It analyzes into a private folder. |
| Aircheck recordings | The recorder is a service that runs for months. It registers its own finished files. |

What they have in common is short or private work that must not wait for a queue of minutes. A lock that all of them could share belongs to the resource
governance of roadmap item 1.24.

Repairs are never automatic. When D4-P refuses a file's contents, the worker looks at its structure in the same attempt. If
the audio inside it is intact, that audio is analyzed and the job is completed as `range_verified`
([RANGE_ANALYSIS.md](RANGE_ANALYSIS.md)). If not, the job fails, and **Integrity** under File Info says what is wrong
([MEDIA_INTEGRITY.md](MEDIA_INTEGRITY.md)). An unchanged file is not looked at again unless an operator asks.

## Track Detail

**Reanalyze Track** records the request and returns at once, whatever the length. The line under the buttons follows the
job: pending, the stage and elapsed time, the result, a failure or the next retry; the reason is with the integrity details. It survives a refresh, navigation
and restarts. When an analysis succeeds the waveform and cue points are redrawn in place. Unsaved cue-point edits are never
replaced; the page says so instead.

**Reanalyze All Tracks** on the Categories page queues a whole category, behind operators' single requests and new Tracks.
Update Cue Points, beside it, only recalculates from saved waveforms.

Locked, approved and historical markers keep their values. An override must be confirmed, and applies only if no marker was
edited after it was given; otherwise the analysis runs without it and says so.

**Refresh Waveform** (r0196) is a job of the same kind that calculates no cue point: [WAVEFORM_REFRESH.md](WAVEFORM_REFRESH.md).

## Monitoring

Recent Events receives one **Track analysis failed** warning when a job is given up, and one **Track analysis recovered**
when that Track is analyzed later. Retries are not reported, and the same unchanged failure is not reported again. No email
or SMS is sent. If more than 10 Tracks fail in one run, the rest are counted in one event.

## Installing the watcher

By hand, once per station, **after** the release is installed and Gunicorn has been restarted. The protected updater does not
manage these files. Until they are installed everything works through the timer, up to a minute later.

Two new files; `isadoraair-analyze.service` itself is **not** changed or replaced, and other drop-ins stay in force:

- `isadoraair-analyze.path`, the watcher;
- `isadoraair-analyze.service.d/10-watcher.conf`, two settings that the service needs when the watcher starts it. **Never
  use the watcher without it.**

```bash
sudo install -D -m 644 -o root -g root /opt/isadoraair/deploy/isadoraair-analyze.service.d/10-watcher.conf /etc/systemd/system/isadoraair-analyze.service.d/10-watcher.conf
```

```bash
sed -e "s|@@ISA_ROOT@@|/opt/isadoraair|g" /opt/isadoraair/deploy/isadoraair-analyze.path | sudo tee /etc/systemd/system/isadoraair-analyze.path > /dev/null && sudo systemctl daemon-reload
```

Check the service before enabling the watcher. This must show `StartLimitIntervalUSec=0` and the `rm` command:

```bash
systemctl show isadoraair-analyze.service -p StartLimitIntervalUSec -p ExecStartPre -p DropInPaths
```

```bash
sudo systemctl enable --now isadoraair-analyze.path
```

**Verify:**

```bash
systemctl is-active isadoraair-analyze.path isadoraair-analyze.timer; ls -ld /run/isadoraair
```

Both must say `active`, and the folder must belong to the station's user. Then click Reanalyze Track on an ordinary song:
"Analyzing" should appear within about two seconds rather than up to a minute.

```bash
journalctl -u isadoraair-analyze.service -n 20 --no-pager
```

## Back to the timer only

```bash
sudo systemctl disable --now isadoraair-analyze.path
```

That is enough; the drop-in does no harm without the watcher. To remove both files as well, **after** the command above:

```bash
sudo rm /etc/systemd/system/isadoraair-analyze.path /etc/systemd/system/isadoraair-analyze.service.d/10-watcher.conf && sudo systemctl daemon-reload
```

## Backup and recovery

- **Jobs** are in the database and in its backups. A row restored as `running` is treated as interrupted and tried again.
- **The wake file** is in `/run` and needs no backup. After a boot the timer's first run finds pending and interrupted work.
- **Units:** `deploy/restore/90-system-config.sh` renders the watcher and its drop-in, so a restore delivers both. The watcher
  must still be enabled: `sudo systemctl enable --now isadoraair-analyze.path`.
- **An older release on a database that has the table** ignores it; deleting a Track still works, because the table has no
  database-level foreign key. Rows of deleted Tracks are removed by the next worker run.
- Reversing the migration (`migrate library 0110`) loses only the job records, not waveforms, markers or
  `analysis_requested_at`. Release recovery remains forward-only.

## The timer

It stays at one minute until the watcher is qualified **at both stations**. Then it becomes the final fallback: **every 30
minutes, plus or minus 30 seconds at random**, with the first run soon after a boot as before. There is no step in between.
**R7 is not complete until that is installed and checked at both stations.** What the longer interval changes:

| | 1 minute | 30 minutes ± 30 s |
|---|---|---|
| starts by the timer per day | 1,440 | at most about 48 |
| operator requests, uploads, imports, category resets | the watcher | the watcher |
| scheduled retries, and waiting for an unsettled publication | up to 1 min late | **up to about 30 min late**, unless something else starts the analyzer first |
| a producer that does not wake (an older or external script), a lost wake-up, first run after a boot | up to 1 min | up to about 30 min (1 to 2 min after a boot) |

Before it is changed, collect at each station:

- [ ] request to start for operator requests, an ordinary upload, and a category reset
- [ ] a request from a producer that does not wake is found by the timer
- [ ] a removed wake file: the request is still processed
- [ ] a reboot with work pending, at a time the operator chooses
- [ ] a scheduled retry that ran, and how late it was
- [ ] starts per day and their CPU time (`journalctl -u isadoraair-analyze.service --since yesterday`)

### Installing the 30-minute interval

**Not yet:** only when it has been authorized, after both stations have qualified the watcher.

It is a drop-in installed by hand, like the watcher's. The protected updater cannot do it: its signed policy does not name
`isadoraair-analyze.timer`, so it refuses a release that changes that template, and a manifest that declares the timer is a
manual blocker. A drop-in needs no new protected runtime and is undone by removing one file.

The interval counts from the analyzer's last start, whoever started it, so the watcher's starts postpone the fallback. Each
start does the same complete look for work. Setting an interval in a drop-in first clears the template's, the boot-time run
included; both are therefore named:

```bash
printf '%s\n' '[Timer]' 'OnBootSec=' 'OnBootSec=1min' 'OnUnitActiveSec=29min 30s' 'RandomizedDelaySec=1min' 'AccuracySec=1s' | sudo install -D -m 644 -o root -g root /dev/stdin /etc/systemd/system/isadoraair-analyze.timer.d/20-fallback.conf && sudo systemctl daemon-reload && sudo systemctl restart isadoraair-analyze.timer
```

29 min 30 s plus a random 0 to 60 s is 30 minutes ± 30 s. The same random part applies to the run after a boot. Check that
there are two entries, `OnBootUSec=1min` and `OnUnitActiveUSec=29min 30s`:

```bash
systemctl show isadoraair-analyze.timer -p TimersMonotonic -p RandomizedDelayUSec -p DropInPaths
```

Back to one minute:

```bash
sudo rm /etc/systemd/system/isadoraair-analyze.timer.d/20-fallback.conf && sudo systemctl daemon-reload && sudo systemctl restart isadoraair-analyze.timer
```

A restore from the repository delivers the one-minute timer; the drop-in has to be installed again.

## Later: managed by the updater (roadmap 3.3)

A release manifest can name only `.service` and `.timer` units, so the updater cannot install, compare or report on a
`.path`. Roadmap 3.3 would add that unit type to the protected runtime (a new signed generation). The two units here and the
road-report watcher are its first users. Until then their installation is a documented manual step.
