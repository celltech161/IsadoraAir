# r0184 installation and qualification

Use the protected Update Center job from a clean, accepted r0183 at `c8eda757fae7b33c23ca850fb9c2ed929b8d4560`. Obtain the published
r0184 SHA and manifest digest from the authorized release record. The operator performs the install. **Each station needs its
own authorization.**

The job applies one additive migration, `library.0116_media_review`, and restarts Gunicorn. It **does not restart the audio engine**, and
there is nothing to install or restart by hand afterwards.

Run every command as the station's own user, away from the top of the hour, with no upload, CD rip or Remote DJ session. The
web console drops for a few seconds.

## 1. Before

1. r0183, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. The Update Center must show one release, r0183 to r0184, the migration `library.0116_media_review`, the restart of
   Gunicorn, and nothing else. It must not ask for a migration authorization. If it shows anything else, stop.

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

7. With the analyzer inactive, count the jobs and the Tracks that are Ready to Air. This only reads. **Keep the output:**

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from collections import Counter; from library.models import Track, TrackAnalysisJob as J; print(sorted(Counter(J.objects.values_list("state", flat=True)).items()), "ready:", Track.objects.filter(ready2air=True).count())'
```

**From here on, whatever happens, finish with both started again (part 3).**

## 2. Install and verify

Immediately before starting the job, command 5 must still print `inactive`. Start the job in the Update Center. Then check:

1. The checkout is the published r0184 commit and clean (command 1 above).
2. This must print `[X] 0116_media_review`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

3. Command 2 of part 1 again: **only Gunicorn** has a new PID and InvocationID.
4. The counts of part 1 again: the same numbers. The update queues nothing, reopens no failed job and changes no Track. (Requests, approvals and
   deliveries made meanwhile may change them.)
5. The web console opens, playout is normal, the Update Center reports the protected updater as ready, and this prints nothing:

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

Open **Library > Reconciliation > Media review**. The list needs no scan. Hard-reload the page once (Ctrl+Shift+R).

Use **one** suspect Track for tests 2 to 5, and choose one that the present and the next hour do not need.

| # | Do | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Open Media review; try a filter and another page | the list opens promptly; suspect Tracks show *Needs review* and are still Ready to Air as before | | |
| 2 | Choose **Review** at the Track and play it in the browser | it plays, or the page says that the browser cannot play this format | | |
| 3 | Click **Check on-air playback** | after a short time GStreamer *played the file to its end*, *could not play the file*, or there is *No answer*; Ready to Air and the program are unchanged | | |
| 4 | Click **Check media integrity again** (**Check Media Integrity** in Track Detail) | the findings are renewed; **Ready to Air is as before, and there is no hold** | | |
| 5 | Decide what you really think of this Track: **Accept as-is…** or **Hold: needs repair or replacement…** | see below | | |
| 6 | Track Detail of the same Track, File Info > Media Review | the same state and history | | |
| 7 | The count of `ready:` once more | differs only by your own decisions and ordinary work | | |
| 8 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID unchanged, playout normal | | |

**Test 5, accepted:** the state is *Accepted as-is* with your name and the time; the technical findings are still there; Ready to Air did not
change (if it was off, the dialog offered to switch it on).

**Test 5, held:** the dialog lists what a hold does not stop yet. Afterwards the state is *Held* and Ready to Air is off, and Track Detail refuses to
switch it on. A deck that has loaded the Track, or is playing it, goes on. **Release hold** ends it and offers Ready to Air again.

**If the list is empty,** use the Media Review panel in Track Detail of one ordinary Track that is not needed soon: tests 2 to 4, then hold and release
it. *Accept as-is* appears only while something adverse is known or the Track is held. On December 24, KOGR had no failed analysis and no adverse integrity
answer, so its list may be empty or nearly so; acceptance of a suspect Track is then shown at WRJE.

**This is not a campaign.** The release starts none: no bulk decisions, no quarantine, no repair, and no reanalysis of the failed Tracks. They
may stay in the list, and on the air, for as long as you like.

## 5. Recovery

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0183 by hand, and
do not reverse the migration: that would delete the decisions. Older processes ignore the two new tables. A decision made by mistake is
corrected by another one on the same page.
