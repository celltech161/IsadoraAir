# r0175 installation and qualification

Use the protected Update Center job from a clean, accepted r0174 at `0c25b07585d2111d7ac1faed553a2e30c78a2df2`. Obtain the published
r0175 SHA and manifest digest from the authorized release record. The operator performs the install. **Each station needs its
own authorization.**

There is no migration. The job restarts Gunicorn and **does not restart the audio engine**. The analyzer watcher and timer
stay on.

## 1. Before

1. r0174, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. No road report is being made. This must print `inactive`; if it prints `activating`, wait and repeat it:

```bash
systemctl is-active isadoraair-generate-road-condition-audio.service
```

4. The Update Center must show one release, r0174 to r0175, no migration, and the restart of Gunicorn, and nothing else. If it
   shows anything else, stop.

## 2. Install and verify

Start the job in the Update Center. The web console drops for a few seconds. Then check:

1. The checkout is the published r0175 commit and clean (command 1 above).
2. The second command of part 1 again: **only Gunicorn** has a new PID and InvocationID.
3. The web console opens, playout is normal, the Update Center reports the protected updater as ready, and this prints
   nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 3. The first new report

Nothing needs to be started by hand. After the next scheduled retrieval of road conditions the report is made again, because
its wording has changed. Do not use `--force`, and do not load recorded storm data. To watch it:

```bash
journalctl -u isadoraair-sync-road-conditions.service -u isadoraair-generate-road-condition-audio.service --since "-45min" --no-pager | grep -v "Not due"
```

## 4. Qualification

| # | Check | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | The retrieval after the installation | succeeded, and the report was made after it | | |
| 2 | The report text (`road_report.txt`) against the current road records | every current record is in it, snow and ice before construction | | |
| 3 | The KanDrive Track | published, analyzed with D4-P, Ready to Air | | |
| 4 | Duration | the actual length is recorded | | |
| 5 | The next natural airing | plays from start to finish and the next Track follows | | |
| 6 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID unchanged | | |

A station without the road report completes only 6.

## 5. Recovery

**Updates go forward only.** If the job stops, follow what the Update Center reports. Do not check out r0174 by hand. If a
report cannot be made, the last published one stays as it is.
