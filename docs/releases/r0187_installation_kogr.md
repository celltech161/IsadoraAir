# r0187 installation and qualification: KOGR

This guide is for **KOGR only**. WRJE has [its own](r0187_installation_wrje.md) and needs its own authorization.

Use the protected Update Center job from a clean, accepted r0186 at `9fdc22231f0187dc221080db916fc86b08e64837`. Obtain the published r0187 SHA and manifest digest from the
authorized release record. The operator performs the install.

The job applies one additive migration, `library.0118_recurring_deliveries`, and restarts Gunicorn **and the audio engine**, so the program stops for a few
seconds and the item on air resumes near its position. There is nothing to install or restart by hand afterwards.

Run every command as the station's own user, away from the top of the hour, with no live show, upload, CD rip or Remote DJ session, and
no urgent message or alert on the air. A long music Track is a good moment.

## 1. Before

1. r0186, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. The Update Center must show one release, r0186 to r0187, the migration `library.0118_recurring_deliveries`, the restarts of Gunicorn and
   the audio engine, and nothing else. It must not ask for a migration authorization. If it shows anything else, stop.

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

**From here on, whatever happens, finish with both started again (part 3).**

## 2. Install and verify

Immediately before starting the job, command 5 must still print `inactive`. Start the job in the Update Center. Then check:

1. The checkout is the published r0187 commit and clean (command 1 above).
2. The migration. This must print `[X] 0118_recurring_deliveries`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

3. Command 2 of part 1 again: **Gunicorn and the engine** have a new PID and InvocationID; Monitoring, RBDS, the Active Message worker and the Manual Aircheck
   recorder have the same ones as before.
4. The program is on the air again and the next item starts normally.
5. The counts of part 1 again: the same numbers, and **the same held Tracks**. The update holds nothing, whatever the findings say, and withdraws no
   approval. The number of failed analyses is also the same: nothing is analyzed again. (Decisions and deliveries made meanwhile may change them.)
6. The policy for deliveries. This only reads, and must print `deliveries: playable | keep: 14 days, 2000 MB | open: 0 | refused: 0`. In front of it is
   `approval: report`, unless the station chose *Require review* earlier:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 <<'EOF'
from library.models import MediaAdmissionConfig, RecurringDelivery
c, rows = MediaAdmissionConfig.load_or_default(), RecurringDelivery.objects
print("approval:", c.approval, "| deliveries:", c.deliveries, "| keep:", c.keep_days, "days,", c.keep_megabytes, "MB | open:", rows.filter(state__in=RecurringDelivery.OPEN).count(), "| refused:", rows.filter(state="refused").count())
EOF
```

7. The web console opens, the Update Center reports the protected updater as ready, and this prints nothing:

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

Hard-reload each page once (Ctrl+Shift+R).

| # | Do | Accept when | Done |
|---|---|---|---|
| 1 | Django Admin > **Media Review and Admission** | *Recurring deliveries* is *Prefer playable fresh audio*, 14 days, 2,000 MB; nothing else changed | |
| 2 | Library Reconciliation > **Media review** > *Refused deliveries* | it opens and shows 0 | |
| 3 | **Import:** upload two or three files you want in the Library, into the Category you choose | each file has its own line, and "3 of 3 files imported"; the Tracks are in that Category and get a waveform within a few minutes | |
| 4 | **Import, more than 100 files at once**, see below | see below | |
| 5 | Watch one hour of the program | the items follow each other normally | |
| 6 | The next KIN hour, with the script as it is today | it is delivered as before | |
| 7 | The counts of part 1, and the check of part 2 | *held* and *ready* differ only by your own decisions and ordinary work | |
| 8 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID as after the update, playout normal | |

**Leave *Recurring deliveries* at *Prefer playable fresh audio*,** and start no library-wide analysis.

### More than 100 files at once

Use a real batch: at least 101 files that you want in the Library anyway, in all below the batch limit (*Config > Upload Configuration* in Admin, 1,000 MB at KOGR on
December 25). Use the browser you normally use. **No such batch at hand:** leave the test open and do it with the next one. Do not import files only for this.

Note the number of files and the number of Tracks in that Category first. Accept when

- the progress names the files ("files 26 to 50 of 120") and goes on to the end;
- the result says "120 of 120 files imported", or names every file that was not, with a reason;
- the Category has that many Tracks more, none of them twice;
- the analyzer works through them, and the program is not disturbed.

If the upload stops, use the button *Upload the … files that were not imported*. A file marked "may or may not have been imported" must be looked up in the Library first.

### KOGR's download scripts

They are not part of this installation: [r0187_companion_kogr.md](r0187_companion_kogr.md), with its own authorization, when this guide is done.

## 5. Recovery

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0186 by hand and
do not reverse the migration.

- **Findings should not be published:** Django Admin > *Media Review and Admission* > *Recurring deliveries*: **Require strict verification**. It counts from the next
  delivery, without a restart. The previous audio then stays in service after every finding.
- **A delivery was refused:** the previous audio is in service. Library Reconciliation > Media review > **Refused deliveries** gives the reason and plays the file. Run the
  delivery again when the source is good, or use **Replace file…** on Track Detail. There is no "publish anyway".
- **A published recording with a finding is not acceptable:** **Hold** its Track, or replace the file.
- **Refused files take too much room:** lower the two limits in the same Admin page, or delete single files in the list. *0 days* keeps none.
- **A publication that was interrupted:** the next run of the analyzer finishes or undoes it. Do not touch `.media-publication/` in the Library.
- **A Track with an incomplete last frame ends in the wrong place:** correct or clear its Cue Out on Track Detail. Without one it plays to the end of its file.
- **A fault in the release itself** is corrected by a following numbered release through the Update Center.
