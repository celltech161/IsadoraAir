# r0178 installation and qualification

Use the protected Update Center job from a clean, accepted r0177 at `e78cb5c5ca1beef0094b3a5bfff0949bd9b87f78`. Obtain the published
r0178 SHA and manifest digest from the authorized release record. The operator performs the install. **Each station needs its
own authorization.**

There is no migration. The job restarts Gunicorn and **does not restart the audio engine**. The analyzer watcher and timer
stay on, a running reanalysis continues, and the station's Cue Out settings stay as they are.

## 1. Before

1. r0177, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. No upload is running, and no Remote DJ is connected.
4. The Update Center must show one release, r0177 to r0178, no migration, and the restart of Gunicorn, and nothing else. If it
   shows anything else, stop.

## 2. Install and verify

Start the job in the Update Center. The web console drops for a few seconds. Then check:

1. The checkout is the published r0178 commit and clean (command 1 above).
2. The second command of part 1 again: **only Gunicorn** has a new PID and InvocationID.
3. Playout is normal, the Update Center reports the protected updater as ready, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

**Reload every open Console and Remote DJ page.** A page opened before the update keeps the old deck cards.

## 3. Qualification

| # | Check | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | A Track with several cue points, live or Up Next, beside its Track Detail | the same markers in the same places and colors | | |
| 2 | A Track with a Cue Out | its amber marker is shown, whatever the station's Cue Out setting | | |
| 3 | Up Next, a Track with an album and one without | the title is shown; nothing is shown | | |
| 4 | One ordinary transition | the Up Next Track goes live, and the other deck shows the new Track's markers and album | | |
| 5 | Remote DJ on a phone in portrait | compact Up Next card with the album and "Starts at", no waveform on it | | |
| 6 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID unchanged | | |

## 4. Recovery

**Updates go forward only.** If the job stops, follow what the Update Center reports. Do not check out r0177 by hand. Nothing
in this release writes to a Track, a waveform or a file.
