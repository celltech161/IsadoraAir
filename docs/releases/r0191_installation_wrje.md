# r0191 installation and acceptance: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0191_installation_kogr.md) and needs its own authorization.

> **Two things are different from every earlier release:**
>
> 1. **Do not stop the analyzer.** Not its watcher, not its timer, not its service. The update does that itself. A unit that is stopped when the update begins stays stopped afterwards.
> 2. **Plan time for the recovery payload on the same day** (part 4). Until it is refreshed the station makes **no backups**.

Use the protected Update Center job from a clean, accepted r0190 at `2044851560c2162b1b04db18affba3e5bf5fe58b`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

**WRJE:** r0191 can be installed from r0190 only. **If command 3 of part 1 shows r0189 (`55638358111b6d80906ea1d93dc9ceb3ba0cceb6`), stop and report it.** Many waveforms of WRJE's older Tracks are not verified yet, so the
analyzer may have much to do. The update waits only for the run that is under way, not for the whole queue.

The job changes the protected updater from generation 16 to 17 and restarts **Gunicorn only**. There is no migration. The audio engine is not restarted and the program goes on; pages are unavailable
for some seconds. There is nothing to install by hand.

Run every command as the station's own user, in one terminal.

## 1. Before

1. **No upload is in progress,** no CD rip and no import command. A restart of Gunicorn ends an upload that is under way.
2. **Until the job has ended, nobody runs `manage.py analyze_tracks`, with or without `--force`, `manage.py publish_media --recover`, or `deploy/backup_isadoraair.sh` by hand.** The installed r0190
   does not know the new protection. What the station starts by itself is covered.
3. The current release: r0190, clean checkout. This must print the commit above and nothing more:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

4. The updater: this must print `active 16 previous 15 activation None`:

```bash
sudo python3 -I -c 'import json; s = json.load(open("/var/lib/isadoraair-updater-bootstrap/runtime-state.json")); print("active", s["active_generation"], "previous", s["previous_generation"], "activation", s["activation"])'
```

5. The recovery payload is valid today. This must print `payload valid and current`:

```bash
cd /opt/isadoraair && ./venv/bin/python -B manage.py validate_runtime_recovery_payload --base-root /var/lib/isadoraair/runtime-recovery --current --json --require-current-station-policy > /dev/null && echo "payload valid and current"
```

6. The last backup succeeded (`Result=success`), and its archive can be fetched back and verified. The second command must end with `PASSED`:

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

```bash
/opt/isadoraair/deploy/verify_backup_roundtrip.sh
```

   **Without a verified backup, stop.** It is the last one until part 4 is done.
7. At least 2 GB are free:

```bash
df -h /opt/isadoraair /var/lib/isadoraair
```

8. Record the services:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0191-services-before.txt
```

9. Record the analyzer and the backup timer as they are. **Only look; do not stop or start anything.** The watcher and both timers are normally `active`; the services are `inactive`, or `activating` while they work:

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-analyze.service isadoraair-backup.timer isadoraair-backup.service -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0191-units-before.txt
```

   If the watcher or a timer is stopped and should not be, start it before the update.
10. Pending analysis work. This only reads. It may be more than 0; the work waits and goes on afterwards:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from collections import Counter; from library.models import MediaRemediation as M, Track, TrackAnalysisJob as J; print("analysis:", sorted(Counter(J.objects.values_list("state", flat=True)).items()), "| repairs, replacements and splits open:", M.objects.filter(state__in=M.OPEN).count(), "| tracks:", Track.objects.count(), "ready:", Track.objects.filter(ready2air=True).count())'
```

11. The Update Center must show one release, r0190 to r0191, protected updater generation 17, the restart of `isadoraair-gunicorn`, and nothing else: no migration, no engine restart, no manual step. Its **Plan
    fingerprint** must be the authorized one. If anything differs, stop.

## 2. Install

Start the job in the Update Center. **The analyzer keeps running; that is right.**

- The first part, checking the whole release history, takes about half a minute. Generation 17 then takes over, and only after that anything is held.
- **Until Gunicorn has restarted the page is still r0190's.** It shows the current step by its internal name. `waiting_for_analyzer` means that the update waits for an analysis or a backup that is under way. That
  is normal. It lasts as long as that work, at most 75 minutes, and nothing has been changed by then. This page shows no time and has no Cancel button; both come with r0191.
- To see what it is waiting for, look at the two services. `activating` is the one at work. **Do not stop it:**

```bash
systemctl is-active isadoraair-analyze.service isadoraair-backup.service
```

- To see the hold, while the update applies its changes. It lists `analyzer.hold` and `backup.hold`:

```bash
ls -l /var/lib/isadoraair-updater | grep -E 'hold|lock'
```

When the page comes back, reload it once (Ctrl+Shift+R).

## 3. Verify the update

1. The job says **Needs Attention**, with *The release is installed* and *Backups wait until the recovery payload is refreshed*. The page has the notice **Backups wait for the recovery payload**. After this one
   update that is as intended: the update succeeded, and part 4 ends the wait. If another unit is named, see part 6.
2. The exact release. The first two lines are the authorized commit and tree, then comes no line from `status`, and the last is the authorized manifest SHA-256:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0191.json
```

3. The handover. This must print `active 17 previous 16 activation None`, then `True`:

```bash
sudo python3 -I -c 'import json; s = json.load(open("/var/lib/isadoraair-updater-bootstrap/runtime-state.json")); print("active", s["active_generation"], "previous", s["previous_generation"], "activation", s["activation"]); print(s["active_descriptor_sha256"] == "91c79ad484a966bc0cad67e1633755521104a63a23dd668d9c8dd9c29ef014d5")'
```

4. Gunicorn restarted and the audio engine did not:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0191-services-after.txt; diff ~/r0191-services-before.txt ~/r0191-services-after.txt
```

   Only **Gunicorn** has a new `MainPID` and `InvocationID`. **The engine's `MainPID` and `InvocationID` are unchanged**, and so are those of the others.
5. The analyzer is back **by itself**. Compared with before, each unit has the additional drop-in `05-update-hold.conf`; the station's own drop-ins, such as `20-fallback.conf`, are still listed. The watcher and the
   analyzer's timer are as they were. **Only `isadoraair-backup.timer` is `inactive`:**

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-analyze.service isadoraair-backup.timer isadoraair-backup.service -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0191-units-after.txt; diff ~/r0191-units-before.txt ~/r0191-units-after.txt
```

6. The two lock files are there, `analyzer.lock` and `backup.lock`, both root's, with the updater's note `work-locks.json`, and of the holds only `backup.hold`:

```bash
ls -l /var/lib/isadoraair-updater | grep -E 'hold|lock'
```

7. Pending work goes on: command 10 of part 1 again. After some minutes there are no more waiting analyses than before. As a test, press **Reanalyze** on one Track: it is done as usual.
8. On the Update Center page, open the job: **Duration of each step** lists the steps with their times. Keep a copy for the record. The part that generation 16 did still took long; it is quick from the next release on.
9. Service health: the console opens, the Update Center reports the protected updater as ready, Monitoring is OK apart from a note about the backup, the program is on the air, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 4. Refresh the recovery payload: required, today

**Follow [r0191_recovery_payload.md](r0191_recovery_payload.md) from beginning to end.** Until then the station makes no backups.

## 5. Station acceptance

| # | Check | Accept when | Done |
|---|---|---|---|
| 1 | Release, tree, manifest | the authorized values | |
| 2 | Updater | generation 17 active, 16 previous | |
| 3 | Engine and the other services | same `MainPID` and `InvocationID` as before; only Gunicorn is new | |
| 4 | Analyzer | watcher and timer as before the update, without anybody starting them; a Reanalyze is done | |
| 5 | Page | step durations are shown; after part 4 the job says *Succeeded*, and that background work has been restored since | |
| 6 | Recovery payload | generation 17 in force and valid; the page no longer mentions it | |
| 7 | Backups | no `backup.hold`, nightly timer `active` at its usual time, and a backup that fell due has run once | |
| 8 | Archive | a backup made after the refresh was uploaded, **fetched back and verified** | |
| 9 | The next morning | the nightly backup ran at its time: `Result=success` | |
| 10 | The next ordinary release | installed without SSH before or after; checking the history takes about a second | |

**The station is accepted when 1 to 9 are done.** 10 follows with the next release.

## 6. If something does not work

**Updates go forward only.** Do not check out r0190 by hand. **Never delete `analyzer.hold`, `backup.hold` or `held-work.json`**, and do not start a held unit by force: it will not start, and the hold is there for a reason.

- **The job ended and says that nothing was changed** (`ANALYZER_BUSY`, `BACKUP_BUSY`): work was still running after 75 minutes. Everything is back as before. Start the update again when that work has ended.
- **`HOLD_NOT_ESTABLISHED`:** nothing was changed. A unit would have started in spite of the hold, or a lock file cannot be relied on. The message names it. Report it.
- **Needs Attention:** the release is installed. If it says that backups wait for the recovery payload, that is not a fault: do part 4. Otherwise the unit named on the page did not start again: look at it with
  `systemctl status`, start it, press **Recheck**.
- **Analyzer Held:** the update broke off in the middle. The analyzer and the backup stay held on purpose, also after a reboot. **Leave the hold.** Report the job's message. The following successful update releases it;
  **Recheck** releases it only if release and database are found to agree.
- **`LIVE_CHECKOUT_DIRTY` after a power failure:** some files of the release may be missing. Report what `git status` in `/opt/isadoraair` lists. If it is only files of this release, run there, as the station's own user,
  `git reset --hard HEAD`, restart Gunicorn, press **Recheck**.

### The job shows as running, but nothing moves

Generation 16 has a gap of some seconds at the handover. If the updater or the machine stopped exactly then, the job stays *running* for ever. **Nothing was changed.** Do this only if **both** are true: the job has shown no
progress for ten minutes, **and** command 4 of part 1 still prints `active 16`. (With `active 17` the update is waiting or working: leave it.) Then, one after another:

```bash
sudo systemctl stop updater-bootstrapd
```

```bash
sudo /usr/bin/python3 -I -B -c 'import json, sys; from pathlib import Path; b = Path("/var/lib/isadoraair-updater-bootstrap"); sys.path.insert(0, str(b / "slots" / json.loads((b / "runtime-state.json").read_text())["active_slot"])); from isadoraair_updater.config import load_config; from isadoraair_updater.jobs import JobStore; c = load_config(Path("/etc/isadoraair/station.json"), enforce_protection=True); s = JobStore(c.jobs_root, c.logs_root); jobs = [j["job_id"] for j in s.list_states() if j["state"] == "running" and "runtime_activation_requested" in j["milestones"] and "runtime_activation_accepted" not in j["milestones"]]; [s.fail(j, "HANDOFF_INTERRUPTED", "the change of the updater runtime was interrupted before it was accepted; nothing was changed", manual=False) for j in jobs]; print("ended:", jobs)'
```

```bash
sudo systemctl start updater-bootstrapd
```

The second must print `ended:` with one job. It ends only a job in exactly this state. Then start the update again.

### Power was lost in the first minute of this update

The signs are "could not check for updates", or a job that ends with "trusted fetch failed" although the network is fine. Nothing of the release was changed. The updater's own Git store may be damaged. With no update running,
find its folder:

```bash
sudo python3 -I -c 'import json; print(json.load(open("/etc/isadoraair/station.json"))["trusted_repository"])'
```

Stop `updater-bootstrapd`, rename that folder by adding `.damaged`, start `updater-bootstrapd`. The next job makes a new store and verifies the whole history again. For the application's own folder see "If the job stops, or
something needs attention" in [GENERATION17.md](../engineering/r0191/GENERATION17.md).

### Escalate

If none of this fits, leave everything as it is: the program goes on without the analyzer and without the backup. Report the job's number, its message, and the output of:

```bash
sudo journalctl -u updater-bootstrapd -n 100 --no-pager
```
