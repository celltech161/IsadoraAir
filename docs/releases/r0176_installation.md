# r0176 installation and qualification

Use the protected Update Center job from a clean, accepted r0175 at `4f9c883e7a4b23dc15f317d4f58d41a3b0deae58`. Obtain the published
r0176 SHA and manifest digest from the authorized release record. The operator performs the install. **Each station needs its
own authorization**, and so does the recorder restart in part 4.

The job applies one additive migration, `library.0113_automatic_cue_out`, restarts Gunicorn and the Active Message worker and
**does not restart the audio engine**. Automatic Cue Out is Off afterwards.

Run every command as the station's own user, away from the top of the hour, with no upload, CD rip or Remote DJ session and
no Active Message being prepared. The web console drops for a few seconds.

## 1. Before

1. r0175, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. The Update Center must show one release, r0175 to r0176, the migration
   `library.0113_automatic_cue_out`, and the restarts of Gunicorn and the Active Message
   worker, and nothing else. If it shows anything else, stop.

4. Hold the background analyzer. Requests made meanwhile wait:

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

1. The checkout is the published r0176 commit and clean (command 1 above).
2. This must print `[X] 0113_automatic_cue_out`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

3. The second command of part 1 again: **only Gunicorn and the Active Message worker** have a new PID and InvocationID.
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

Always:

```bash
sudo systemctl start isadoraair-analyze.path isadoraair-analyze.timer
```

Both must print `active`:

```bash
systemctl is-active isadoraair-analyze.path isadoraair-analyze.timer
```

If the 30-minute fallback timer is installed, its drop-in stays in force.

## 4. Later: the Aircheck recorder

Separately authorized, at any later time. The conditions are those of
[MANUAL_AIRCHECK.md](../MANUAL_AIRCHECK.md#installing-the-release-d-corrections): no recording, no finalization or registration pending, and none scheduled to
start within 30 minutes. The Aircheck page must show it ready and idle immediately before:

```bash
sudo systemctl restart isadoraair-manual-aircheck.service
```

Afterwards the Aircheck page and Monitoring must show the recorder ready. Do not restart it to complete the installation.

## 5. Qualification

First, with Automatic Cue Out still Off, at each station:

| # | Do | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Analysis Configuration in Django admin | Automatic Cue Out is Off, threshold −90 | | |
| 2 | Reanalyze one song | waveform, Cue In and Next Start as before; Cue Out empty | | |
| 3 | The next natural Weather or syndicated delivery, and Active Message | published and aired as before | | |
| 4 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID unchanged, playout normal | | |

Test 3 needs no artificial messages; the release can be accepted before it occurs.

Then, when the operator chooses to try it, at KOGR first, on **one** music category:

| # | Do | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 5 | Set the category to Below threshold in Categories | no cue point moves | | |
| 6 | Reanalyze three or four of its Tracks that end in silence, and listen around the marker | Cue Out appears as Auto; no sound is lost after it | | |
| 7 | Change the category's threshold and use Update Cue Points | calculated values may move; Tracks not yet reanalyzed are counted as needing it | | |
| 8 | On one Track: Lock to end, Reset Cue Points, unlock, Reset Cue Points | empty while locked; returns as Auto | | |
| 9 | Move Next Start behind an automatic Cue Out and save | accepted, and Cue Out moves with it | | |
| 10 | One of these Tracks airs naturally | it still plays to the end of its file | | |

**Do not reanalyze the whole library for this release.**

## 6. Recovery

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0175 by
hand and do not reverse the migration. To stop using the feature, set Automatic Cue Out to Off; playout never depends on it.
