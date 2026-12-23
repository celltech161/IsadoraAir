# r0172 installation and production qualification

Use the protected Update Center job from a clean, accepted r0171 at `24bee4a30381b5dd1b788fb9bb59748f512f9e88`. Obtain the
published r0172 SHA and manifest digest from the authorized release record. The operator performs the install.
**Installing at WRJE needs its own authorization**; the same procedure applies there.

The job applies one additive migration and restarts Gunicorn. It **does not restart the audio engine**. The watcher is
installed by hand in part 3; if that is postponed or fails, the station keeps working through the existing timer.

Run every command as the station's own user. Choose a time away from the top of the hour, with no upload, CD rip or Remote
DJ session. The web console drops for a few seconds.

## 1. Before

1. r0171, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. Record the analysis settings and category overrides. Keep the output. The last line counts the Tracks that have no Next
   Start; after the update each of them is tried once more, and those that fail are then left alone:

```bash
(cd /opt/isadoraair && grep '^TRACK_ANALYSIS_BACKEND=' .env; ./venv/bin/python -B manage.py shell -v 0 -c 'from library.models import Category, Track; print(list(Category.objects.exclude(analysis_backend=None).order_by("code").values_list("code", "analysis_backend"))); print("no Next Start:", Track.objects.filter(filepath__isnull=False, next_start_seconds__isnull=True).count())')
```

4. The Update Center must show one release, r0171 to r0172, with the migration `library.0111_trackanalysisjob` and the
   Gunicorn restart, and nothing else. If it shows anything else, stop.

5. Hold the background analyzer. Uploads made meanwhile simply wait:

```bash
sudo systemctl stop isadoraair-analyze.timer
```

6. Wait until it is idle. This must print `inactive`; if it prints `activating`, an analysis is still running, so repeat it:

```bash
systemctl is-active isadoraair-analyze.service
```

**From here on, whatever happens, finish with the timer started again (part 4).**

## 2. Install and verify

Start the job in the Update Center. Then check:

1. The checkout is the published r0172 commit and clean (command 1 above).
2. The migration is applied. This must print `[X] 0111_trackanalysisjob`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

3. The second command of part 1 again: **only Gunicorn** has a new PID and InvocationID. The engine's are identical.
4. The third command of part 1 again: the backend and the overrides are identical.
5. The web console opens, playout is normal, no service has failed, and the Update Center reports the protected updater as
   ready:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished, restart Gunicorn:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 3. Install the watcher

May be done later. Two new files; the installed `isadoraair-analyze.service` is **not** replaced, so station-specific changes
in it, and existing drop-ins, stay in force. The protected updater does not manage these files.

1. Look at the present service and drop-ins, and keep the output:

```bash
systemctl cat isadoraair-analyze.service
```

   If it already contains `StartLimitIntervalSec=`, `ExecStartPre=` or a drop-in called `10-watcher.conf`, stop and report.

2. Install the drop-in, then the watcher:

```bash
sudo install -D -m 644 -o root -g root /opt/isadoraair/deploy/isadoraair-analyze.service.d/10-watcher.conf /etc/systemd/system/isadoraair-analyze.service.d/10-watcher.conf
```

```bash
sed -e "s|@@ISA_ROOT@@|/opt/isadoraair|g" /opt/isadoraair/deploy/isadoraair-analyze.path | sudo tee /etc/systemd/system/isadoraair-analyze.path > /dev/null && sudo systemctl daemon-reload
```

3. Check the service. It must show `StartLimitIntervalUSec=0`, the command `/usr/bin/rm -f /run/isadoraair/analysis.wake`, and
   every drop-in from step 1. **Do not enable the watcher without this:**

```bash
systemctl show isadoraair-analyze.service -p StartLimitIntervalUSec -p ExecStartPre -p DropInPaths
```

4. Enable the watcher:

```bash
sudo systemctl enable --now isadoraair-analyze.path
```

5. Check. The watcher must be `active` and `enabled`, and the folder must belong to the station's user:

```bash
systemctl is-active isadoraair-analyze.path; systemctl is-enabled isadoraair-analyze.path; ls -ld /run/isadoraair
```

## 4. Start the timer again

Always, with or without the watcher:

```bash
sudo systemctl start isadoraair-analyze.timer && systemctl list-timers isadoraair-analyze.timer --no-pager
```

Its interval stays one minute. After about two minutes the journal shows a run that ends with "Done.":

```bash
journalctl -u isadoraair-analyze.service -n 15 --no-pager
```

## 5. Production qualification

Use **selected Tracks only**; do not reanalyze the whole library. No reboot is needed. Prefer Tracks that are not about to
air. For the tests that damage a file, upload your own test FLAC, **not Ready to Air**, and delete it afterwards.

This shows the last ten jobs, how long each waited and how long it took. It only reads:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py shell -v 0 -c 'from library.models import TrackAnalysisJob as J
for j in J.objects.order_by("-requested_at")[:10]:
    print(j.track_id, j.state, j.origin, j.backend, "waited", j.started_at and round((j.started_at-j.requested_at).total_seconds(),1), "took", j.finished_at and j.started_at and round((j.finished_at-j.started_at).total_seconds(),1), j.reason)')
```

| # | Do | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Reanalyze Track on an ordinary song | the page answers at once; "Analyzing" within about 2 s at KOGR (WRJE: record it); then the result, D4-P | | |
| 2 | Stay on the page of test 1 | the waveform and cue points are redrawn without a reload | | |
| 3 | Reanalyze a recording longer than 15 minutes | the page answers at once; status and elapsed time while it runs; completed | | |
| 4 | Refresh the page, and open another page and return, during test 3 | the same status is shown | | |
| 5 | Reanalyze a Track with a locked Next Start | it keeps its value; the page says it was protected | | |
| 6 | Change a cue point without saving, then click Reanalyze Track | refused with "Save or revert"; the edit is still there | | |
| 7 | Upload one ordinary song | analyzed within seconds, with a waveform and Next Start | | |
| 8 | Reanalyze **one small category** (at most about 20 Tracks; command below, r0172 has no button for it) and at once Reanalyze a Track of another category | the operator's Track is next after the file being analyzed; then the category completes | | |
| 9 | Failure and explicit retry (below) | failed once, not repeated; the retry succeeds | | |
| 10 | Recent Events after test 9 | one "Track analysis failed", one "Track analysis recovered"; **no email or SMS** | | |
| 11 | A request that wakes nobody (below) | completed by the timer within about 2 minutes | | |
| 12 | Timer only (below) | completed within about 2 minutes without the watcher | | |
| 13 | The next natural Weather, syndicated or OGRemote delivery | published and Ready to Air as before | | |
| 14 | The next natural Aircheck recording and Active Message | registered or aired as before | | |
| 15 | At the end: failed services, Monitoring, engine PID and InvocationID | none failed, all OK, the engine unchanged since part 1, playout normal | | |

Tests 13 and 14 need no artificial alerts or messages; the release can be accepted before they occur.

**Test 8.** Replace `CATEGORY` with the category's code. It prints the number of Tracks. Unprotected cue points may change
slightly:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py shell -v 0 -c 'from library.models import Track; from library.services import cue_markers; print(cue_markers.request_analysis(Track.objects.filter(category__code="CATEGORY")))')
```

**Test 9.** Replace `FILE` with the test Track's own file (shown as Filename in Track Detail, inside its category folder) and
check it twice: this damages that file.

```bash
cp -p "FILE" ~/r0172-test.flac && truncate -s -20000 "FILE"
```

Click Reanalyze Track: "Analysis failed", a reason, and the earlier waveform is kept. Wait three minutes: the number of
attempts does not rise. Restore the file and click Reanalyze Track again: it completes.

```bash
cp -p ~/r0172-test.flac "FILE"
```

**Test 11.** Replace `TRACK` with a Track ID. This writes the request as an older program would, without a wake-up:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py shell -v 0 -c 'from django.utils import timezone; from library.models import Track; print(Track.objects.filter(pk=TRACK).update(analysis_requested_at=timezone.now()))')
```

**Test 12.** Stop the watcher, click Reanalyze Track, wait for the result, and start the watcher again:

```bash
sudo systemctl stop isadoraair-analyze.path
```

```bash
sudo systemctl start isadoraair-analyze.path
```

## 6. Timer only, rollback and recovery

- **Back to the timer only.** This is enough; the drop-in does no harm without the watcher:

```bash
sudo systemctl disable --now isadoraair-analyze.path
```

- **Remove both files as well**, only after the command above. The service is then exactly as before:

```bash
sudo rm /etc/systemd/system/isadoraair-analyze.path /etc/systemd/system/isadoraair-analyze.service.d/10-watcher.conf && sudo systemctl daemon-reload
```

- **Pending jobs** are in the database and need no handling. They wait while the timer is stopped, and continue when it
  starts. A job that was running when the worker or the host stopped is tried again, at most twice.
- **Updates go forward only.** If the job stops, start the analysis timer (part 4) and follow what the Update Center reports.
  Do not check out r0171 by hand, do not reverse the migration and do not remove the table. Between the new code and
  its migration the analyzer only says that jobs are not available yet; requests stay stored.
- Synchronous producers do not depend on the jobs, the timer or the watcher.

## 7. What completes R7

r0172 is the implementation and its first production qualification. **R7 stays partly open until the
30-minute (± 30 s) fallback timer has been qualified at both stations** (decided 2026-12-22; it replaces the 15 minutes named
here before). Do not change the interval now; [ANALYSIS_JOBS.md](../ANALYSIS_JOBS.md) says how it will be done. Collect:

| Evidence | How | KOGR | WRJE |
|---|---|---|---|
| request to start of analysis | tests 1, 7 and 8 with the job list above | | |
| timer runs per day and their CPU time | command below, after a full day | | |
| a producer that does not wake | test 11 | | |
| a lost wake-up | test 12 | | |
| how late a scheduled retry starts | a natural retry, or test 9 with the file renamed instead of truncated (retries after 1, 5 and 15 minutes) | | |
| recovery after a reboot with work waiting | only at a suitable maintenance opportunity | | |

```bash
journalctl -u isadoraair-analyze.service --since yesterday --until today -o cat --no-pager | awk '/Consumed/{for(i=1;i<=NF;i++){if($i=="CPU")break; if($i~/^[0-9.]+ms$/)s+=$i/1000; else if($i~/^[0-9.]+min$/)s+=$i*60; else if($i~/^[0-9.]+s$/)s+=$i} n++} END{print n" runs, "s" CPU seconds"}'
```

With 30 minutes, at most about 48 instead of 1,440 timer runs a day are expected. A scheduled retry, a request that wakes
nobody, and a lost wake-up may then wait up to about 30 minutes.
