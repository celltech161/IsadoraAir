# r0181 installation and qualification

Use the protected Update Center job from a clean, accepted r0180 at `6662acb3126b53cbda0abfb5aad20e94ec917da1`. Obtain the published
r0181 SHA and manifest digest from the authorized release record. The operator performs the install. **Each station needs its
own authorization**, and so does the recorder restart in part 4.

There is no migration. The job restarts Gunicorn and the Active Message worker and **does not restart the audio engine**.

Run every command as the station's own user, away from the top of the hour, with no upload, CD rip or Remote DJ session and
no Active Message being prepared. The web console drops for a few seconds.

## 1. Before

1. r0180, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. The Update Center must show one release, r0180 to r0181, no migration, and the restarts of Gunicorn and the Active Message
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

1. The checkout is the published r0181 commit and clean (command 1 above).
2. The second command of part 1 again: **only Gunicorn and the Active Message worker** have a new PID and InvocationID.
3. This must print `True admin`; the update changes neither setting in Django Admin > Analysis Configuration:

```bash
python3 -c "import json; s=json.load(open('/run/isadoraair/engine_state.json')); print(s['cue_out_playout'], s['cue_out_playout_source'])"
```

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

The 30-minute fallback timer's drop-in stays in force. This must still print `RandomizedDelayUSec=1min` and name `20-fallback.conf`:

```bash
systemctl show isadoraair-analyze.timer -p RandomizedDelayUSec -p DropInPaths
```

## 4. Later: the Aircheck recorder

Separately authorized, at any later time. The conditions are those of
[MANUAL_AIRCHECK.md](../MANUAL_AIRCHECK.md#installing-the-release-d-corrections): no recording, no finalization or registration pending, and none scheduled to
start within 30 minutes. The Aircheck page must show it ready and idle immediately before:

```bash
sudo systemctl restart isadoraair-manual-aircheck.service
```

Afterwards the Aircheck page and Monitoring must show the recorder ready. Do not restart it to complete the installation.

## 5. Qualification

| # | Do | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Reanalyze one stereo song | completed with D4-P; the same waveform and cue points as before | | |
| 2 | Reanalyze one mono Track and run the command below | it prints `1 unity`; Next Start is the same or a little later, Cue In the same or a little earlier | | |
| 3 | Listen to the end of that Track, if a cue point moved | the transition sounds right | | |
| 4 | The next natural Weather or syndicated delivery | published and Ready to Air as before | | |
| 5 | The next natural Active Message | aired as before | | |
| 6 | Part 4 | recorder ready after its restart | | |
| 7 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID unchanged, playout normal | | |

At KOGR, Track 37550 suits tests 2 and 3: its Next Start was 28.59 s, and about 28.74 s is expected. With **Reset Cue Points**
before the reanalysis, the same value is expected. At WRJE, skip tests 2 and 3 if no mono Track is known.

For test 2, with the Track's ID after `TRACK=`:

```bash
TRACK=37550; python3 -c "import json,sys; t=json.load(open('/srv/isadoraair/waveforms/'+sys.argv[1]+'.json')).get('tail') or {}; print(t.get('source_channels'), t.get('envelope_gain'))" "$TRACK"
```

Tests 4 and 5 need no artificial messages; the release can be accepted before they occur. **Do not reanalyze a whole category
or library for this release.**

## 6. Recovery

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0180 by
hand. r0180 can read the waveforms written by r0181, and plays their Cue Out.
