# r0185 installation and qualification

Use the protected Update Center job from a clean, accepted r0184 at `c9f6a536fc076d13c93490dc1eb0e221fe4d68b4`. Obtain the published
r0185 SHA and manifest digest from the authorized release record. The operator performs the install. **KOGR and WRJE are separate: each needs its
own authorization**, and this guide applies to each by itself.

The job restarts Gunicorn **and the audio engine**, so the program stops for a few seconds and the item on air resumes near its position. There is no migration
and nothing to install or restart by hand afterwards.

Run every command as the station's own user, away from the top of the hour, with no live show, upload, CD rip or Remote DJ session, and
no urgent message or alert on the air. A long music Track is a good moment.

## 1. Before

1. r0184, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. The Update Center must show one release, r0184 to r0185, the restarts of Gunicorn and the audio engine, no migration, and nothing
   else. If it shows anything else, stop.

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

7. With the analyzer inactive, count the jobs, the Tracks that are Ready to Air and the held Tracks. This only reads. **Keep the output:**

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from collections import Counter; from library.models import MediaReview as M, Track, TrackAnalysisJob as J; print(sorted(Counter(J.objects.values_list("state", flat=True)).items()), "ready:", Track.objects.filter(ready2air=True).count(), "held:", sorted(M.objects.filter(current=True, decision="held").values_list("track_id", flat=True)))'
```

   Tracks held with r0184 will not be loaded after the restart. If one of them is to air, release it first.

**From here on, whatever happens, finish with both started again (part 3).**

## 2. Install and verify

Immediately before starting the job, command 5 must still print `inactive`. Start the job in the Update Center. Then check:

1. The checkout is the published r0185 commit and clean (command 1 above).
2. Command 2 of part 1 again: **Gunicorn and the engine** have a new PID and InvocationID; Monitoring, RBDS, the Active Message worker and the Manual Aircheck
   recorder have the same ones as before.
3. The program is on the air again and the next item starts normally.
4. The counts of part 1 again: the same numbers, and **the same held Tracks**. The update holds nothing, whatever the findings say, and withdraws no
   approval. (Decisions and deliveries made meanwhile may change them.)
5. The web console opens, the Update Center reports the protected updater as ready, and this prints nothing:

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

Hard-reload each page once (Ctrl+Shift+R). For tests 1 to 7 use **one ordinary music Track** that you do not mind missing for an hour.

| # | Do | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Track Detail: change **Comments** and choose **Save Changes**; then put it back and save again | it is saved; within a few seconds the waveform is *Verified* again (or *Analysis pending*, then *Verified*); cue points and locks are as before | | |
| 2 | Click the **Integrity** status, and reload the page while it says *Analyzing* | it goes on after the reload and ends with a status; under *Technical details* there are answers for the file and for *On-air decoder*; Ready to Air, cue points and the program are unchanged | | |
| 3 | Find the Track in **Coming Up**, at least two songs ahead (insert it there if needed), and **Hold** it in Track Detail | Ready to Air is off; within a few seconds the row says *On hold* and offers only Swap | | |
| 4 | **Swap** that row for another Track | the new Track stands in its place and plays in its turn | | |
| 5 | Try to insert the held Track | it is refused with the reason | | |
| 6 | **Release Hold** with Ready to Air switched on, and insert the Track once more | it plays, without any restart | | |
| 7 | While it plays, **Hold** it; release it afterwards | it plays to its end | | |
| 8 | Range-verified Cue Out, below | see below | | |
| 9 | The counts of part 1 | *held* and *ready* differ only by your own decisions and ordinary work | | |
| 10 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID as after the update, playout normal | | |

**Optional:** instead of the swap in test 4, leave the held row alone. When its turn comes the next item plays, and Recent Events shows *Skipped held
log item*.

**Test 2:** if the on-air check gives no answer, the details say *Playback was not verified*, also beside *Excellent*. The two are separate answers. Click
again to repeat it.

### Test 8: Cue Out of range-verified audio

This needs *Cue Out playout* enabled in Django Admin > Analysis Configuration. The query lists up to 10 Tracks whose audio is verified only inside the
file and whose Cue Out is at least 5 seconds before the end. It only reads:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 <<'EOF'
from django.db.models import F; from library.models import Track
rows = Track.objects.filter(ready2air=True, cue_marker_state__cue_out_seconds__audio_revision__startswith="range:", cue_out_seconds__lte=F("duration_seconds") - 5).order_by("pk")
print(rows.count(), "found"); [print(t.pk, t.category_id, t.format, round(t.cue_out_seconds, 1), round(t.duration_seconds, 1)) for t in rows[:10]]
EOF
```

**None found:** the test does not apply at this station. KOGR had none on December 24. WRJE should have some, because its library has many such files.

1. In Track Detail, listen to **Last 20 seconds** of one of them: after the Cue Out there must be nothing you want to air.
2. Insert it and let it play to its Cue Out. The next item follows as usual, nothing audible is lost, and the deck is free at the Cue Out.
3. This shows a `Cue Out at` line for it:

```bash
journalctl -u isadoraair-engine --since '1 hour ago' --no-pager | grep -E 'Cue Out at|to the end of its file'
```

4. A Track without a Cue Out plays to the end of its file.

**This is not a campaign.** Suspect Tracks stay in the library and on the air as they are until an operator decides otherwise, one Track at a time.

## 5. Recovery

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0184 by hand and do not
reverse migrations.

- **Cue Outs:** Django Admin > Analysis Configuration > Cue Out playout > Disabled. It counts from the next Track that is loaded and ends all Cue Outs.
- **One Track's Cue Out:** clear it, or lock it to the end.
- **One hold:** release it in Track Detail or Media review.
- **A fault in the release itself** is corrected by a following numbered release through the Update Center.
