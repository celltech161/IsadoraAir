# r0173 installation and qualification

Use the protected Update Center job from a clean, accepted r0172 at `77131d269c28fcb9cc9bf90ea2defa673af98c1d`. Obtain the published
r0173 SHA and manifest digest from the authorized release record. The operator performs the install. **Each station needs its
own authorization**; finish the r0172 qualification at WRJE before installing there.

The job applies one additive migration and restarts Gunicorn. It **does not restart the audio engine**, and there is nothing
to install by hand afterwards.

Run every command as the station's own user, away from the top of the hour, with no upload, CD rip or Remote DJ session. The
web console drops for a few seconds.

## 1. Before

1. r0172, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. The Update Center must show one release, r0172 to r0173, with the migration `library.0112_trackintegritycheck` and the
   Gunicorn restart, and nothing else. If it shows anything else, stop.

4. Hold the background analyzer. Requests made meanwhile wait. If the watcher is not installed at this station, leave out
   its name:

```bash
sudo systemctl stop isadoraair-analyze.path isadoraair-analyze.timer
```

5. This must print `inactive`; if it prints `activating`, an analysis is still running, so repeat it:

```bash
systemctl is-active isadoraair-analyze.service
```

**From here on, whatever happens, finish with both started again (part 3).**

## 2. Install and verify

Start the job in the Update Center. Then check:

1. The checkout is the published r0173 commit and clean (command 1 above).
2. This must print `[X] 0112_trackintegritycheck`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

3. The second command of part 1 again: **only Gunicorn** has a new PID and InvocationID.
4. The web console opens, playout is normal, the Update Center reports the protected updater as ready, and this prints
   nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 3. Start the watcher and the timer again

Always. Leave out the watcher's name if it is not installed at this station:

```bash
sudo systemctl start isadoraair-analyze.path isadoraair-analyze.timer
```

Both must print `active`. After about two minutes the journal shows a run that ends with "Done.":

```bash
systemctl is-active isadoraair-analyze.path isadoraair-analyze.timer; journalctl -u isadoraair-analyze.service -n 15 --no-pager
```

## 4. Qualification

| # | Do | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Check Media Integrity on an ordinary FLAC and an ordinary MP3 | the page answers at once, then shows Audio completeness, Strict decoding and Verification method; waveform, cue points and Ready to Air are unchanged | | |
| 2 | Refresh the page after test 1 | the same answers | | |
| 3 | Damage a test file and click Reanalyze Track (below) | "Analysis failed", then Integrity by itself: Damaged or cut short, Refused, None | | |
| 4 | Restore the file | Integrity says the file has changed since the check; Reanalyze Track completes; Check Media Integrity then answers for the restored file | | |
| 5 | Reanalyze All Tracks on **one small category** (at most about 20 Tracks) | a confirmation, then "queued for reanalysis"; all complete. Unprotected cue points may change slightly | | |
| 6 | Recent Events | one failure and one recovery from tests 3 and 4; no email or SMS | | |
| 7 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID unchanged, playout normal | | |

**Test 3.** Upload your own test FLAC, **not Ready to Air**. Replace `FILE` with that Track's own file and check it twice: this
damages that file.

```bash
cp -p "FILE" ~/r0173-test.flac && truncate -s -20000 "FILE"
```

**Test 4.**

```bash
cp -p ~/r0173-test.flac "FILE"
```

Do not reanalyze or check the whole library.

## 5. Recovery

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0172 by
hand, do not reverse the migration and do not remove the table. Until code and table are both in place the analyzer only says
that jobs are not available yet; requests stay stored. An interrupted check is tried once more and then reported.
