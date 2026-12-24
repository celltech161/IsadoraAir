# r0182 installation and qualification

Use the protected Update Center job from a clean, accepted r0181 at `9f55f164a3889db553a3de9211958dfb47fe7d8a`. Obtain the published
r0182 SHA and manifest digest from the authorized release record. The operator performs the install. **Each station needs its
own authorization.**

There is no migration. The job restarts Gunicorn and **does not restart the audio engine**.

Run every command as the station's own user, away from the top of the hour, with no upload, CD rip or Remote DJ session. The web
console drops for a few seconds.

## 1. Before

1. r0181, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. The Update Center must show one release, r0181 to r0182, no migration, and the restart of Gunicorn and nothing else. If it shows
   anything else, stop.

4. Hold the background analyzer. Requests made meanwhile wait:

```bash
sudo systemctl stop isadoraair-analyze.path isadoraair-analyze.timer
```

5. **This does not stop an analysis that is running.** An analyzer that goes on through the update keeps using the older code. Do not
   start the Update Center job until this prints `inactive`:

```bash
systemctl is-active isadoraair-analyze.service
```

   `activating` means that it is still running. With a long queue it finishes its file after about 10 minutes and ends; repeat the
   command until then. That is the best way.

6. **Only if it must be interrupted:**

```bash
sudo systemctl stop isadoraair-analyze.service
```

   Then repeat command 5. If it prints `failed`, the analyzer was stopped, too; clear that and look again:

```bash
sudo systemctl reset-failed isadoraair-analyze.service
```

   Nothing is lost: the queue is in the database, a waveform is replaced only when it is complete, and earlier ones stay. The one
   Track that was being analyzed stays `running` in the count below until the analyzer starts again.

7. With the analyzer inactive, count the jobs. This only reads. **Keep the output:**

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from collections import Counter; from library.models import TrackAnalysisJob as J; print(sorted(Counter((s, r.get("outcome", "")) for s, r in J.objects.values_list("state", "result")).items())); print("range verified:", [t for t, r in J.objects.order_by("-finished_at").values_list("track_id", "result") if r.get("outcome") == "range_verified"][:5])'
```

**From here on, whatever happens, finish with both started again (part 3).**

## 2. Install and verify

Immediately before starting the job, command 5 must still print `inactive`. Start the job in the Update Center. Then check:

1. The checkout is the published r0182 commit and clean (command 1 above).
2. Command 2 of part 1 again: **only Gunicorn** has a new PID and InvocationID.
3. The count of part 1 again: the same numbers. The update queues nothing and reopens no failed job. (Requests that operators or
   deliveries made meanwhile may add to `pending`.)
4. The web console opens, playout is normal, the Update Center reports the protected updater as ready, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 3. Start the watcher and the timer again

Always:

```bash
sudo systemctl start isadoraair-analyze.path isadoraair-analyze.timer
```

Both must print `active`:

```bash
systemctl is-active isadoraair-analyze.path isadoraair-analyze.timer
```

The 30-minute fallback timer's drop-in stays in force. This must still print `RandomizedDelayUSec=1min` and name `20-fallback.conf`:

```bash
systemctl show isadoraair-analyze.timer -p RandomizedDelayUSec -p DropInPaths
```

**If jobs were pending or running**, the queue must go on. Click **Reanalyze Track** on any healthy Track: that wakes the analyzer, which
then continues with the rest. Without it the timer does so within about 30 minutes. A Track that was interrupted is taken up again by
itself, and its attempt is counted once. After a few minutes run the count again: `running` belongs to a new Track, `pending` falls
and `completed` rises.

## 4. Qualification

| # | Do | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Reanalyze one ordinary song | completed with D4-P, "Waveform verified for the current audio"; the same waveform and cue points | | |
| 2 | The count, right after the update | no failed job was reopened | | |
| 3 | WRJE: the count, after the queue has run for a while | it lists `range verified` Tracks, or none has occurred yet | n/a | |
| 4 | Open one of them | "Audio range verified"; Integrity gives three answers; a Cue Out, if there is one, is marked as not used on air | n/a | |
| 5 | Listen to its beginning and its end | sound and cue points are right | n/a | |
| 6 | The next natural Weather or syndicated delivery | published and Ready to Air as before | | |
| 7 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID unchanged, playout normal | | |

KOGR had no failed and no refused Track on December 24, 2026, so tests 3 to 5 have nothing to look at there. Do not create a defective
file for them. Tests 3 to 6 need no artificial event, and the release can be accepted before they occur.

**Do not reanalyze a whole category or library for this release, and do not request the failed Tracks again.** That is separate,
bounded work with its own authorization.

## 5. Recovery

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0181 by
hand. r0181 can read the waveforms written by r0182; it shows range-verified ones as unverified.
