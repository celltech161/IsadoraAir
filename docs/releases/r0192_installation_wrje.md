# r0192 installation and acceptance: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0192_installation_kogr.md) and needs its own authorization.

> **Do not stop the analyzer or the backup timer.** The update holds them itself and brings them back. A unit that is stopped when the update begins stays stopped afterwards.
>
> **WRJE:** the analyzer may still have many older Tracks to do. The update waits only for the run that is under way, not for the whole queue.

Use the protected Update Center job from a clean, accepted r0191 at `f8bf4b4c8830f8d51ac995813bef99da90fd115d`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

The job restarts **Gunicorn only**. There is no migration, the protected updater stays at generation 17, and the recovery payload is **not** refreshed. The audio engine is
not restarted and the program goes on; pages are unavailable for some seconds. There is nothing to install by hand.

Run every command as the station's own user, in one terminal.

## 1. Before

1. **No upload is in progress,** no CD rip and no import command. A restart of Gunicorn ends an upload that is under way.
2. The current release: r0191, clean checkout. This must print the commit above and nothing more:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

3. The Update Center shows no notice about the recovery payload or about held work, and in its **Backup** panel the last successful backup is not older than a day.
   **Without a successful backup, stop.** The recovery payload is current; this must print `payload valid and current`:

```bash
cd /opt/isadoraair && ./venv/bin/python -B manage.py validate_runtime_recovery_payload --base-root /var/lib/isadoraair/runtime-recovery --current --json --require-current-station-policy > /dev/null && echo "payload valid and current"
```

4. At least 2 GB are free:

```bash
df -h /opt/isadoraair /var/lib/isadoraair
```

5. Record the services:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0192-services-before.txt
```

6. Record the analyzer and the backup timer. **Only look; do not stop or start anything:**

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0192-units-before.txt
```

7. The Update Center must show one release, r0191 to r0192, the restart of `isadoraair-gunicorn`, and nothing else: no migration, no engine restart, no new updater generation, no manual step. Its **Plan
   fingerprint** must be the authorized one. If anything differs, stop.

## 2. Install

Start the job in the Update Center.

- Checking the release history takes some seconds at most.
- If an analysis or a backup is under way, the page says what it waits for, how long it has waited, and offers **Cancel update** until the first change. It waits at most 75 minutes. **Do not stop that work.**

When the page comes back after the restart, reload it once (Ctrl+Shift+R).

## 3. Verify the update

1. The job says **Succeeded**, and there is no notice about held work or the recovery payload.
2. The exact release. The first two lines are the authorized commit and tree, then comes no line from `status`, and the last is the authorized manifest SHA-256:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0192.json
```

3. Gunicorn restarted and the audio engine did not:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0192-services-after.txt; diff ~/r0192-services-before.txt ~/r0192-services-after.txt
```

   Only **Gunicorn** has a new `MainPID` and `InvocationID`. **The engine's `MainPID` and `InvocationID` are unchanged**, and so are those of the others.
4. The analyzer and the backup timer are back **by themselves**. This prints no difference:

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0192-units-after.txt; diff ~/r0192-units-before.txt ~/r0192-units-after.txt
```

5. The recovery payload is still current: the command of step 3 in part 1 prints `payload valid and current` again.
6. Service health: the console opens, Monitoring is OK, the program is on the air, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 4. Backup acceptance

The backup is the part of the station that this release changes most. **No restore is made on the station.**

1. In the Update Center press **Run Backup Now** and leave the page open. The panel follows the backup by itself and ends with a new *Last successful backup*, larger than before by about 100 MB.
2. What the backup says about the new parts:

```bash
sudo journalctl -u isadoraair-backup.service --since today -o cat --no-pager | grep -E 'one-command restore|unit files and drop-ins|encryption is not set up|WARNING|completed successfully'
```

   - **`one-command restore: yes`**. If it says `no`, the reason follows. The backup itself is good. Record the reason; do not change a companion checkout for this without asking.
   - **`not in the plain part: N`**: those files are in the encrypted part. **If lines say *encryption is not set up*,** the files they name are **not in the backup
     at all**. That is no fault of the update. Record it as open: "Encrypted recovery-credential preservation" in
     [DISASTER_RECOVERY_RESTORE.md](../DISASTER_RECOVERY_RESTORE.md) says how to set it up.
   - **`WARNING: … cannot be read`** names a unit that only root can read. It is not in the backup. The restore document has the remedy.
3. The archive can be fetched back and verified. This must end with `PASSED`:

```bash
/opt/isadoraair/deploy/verify_backup_roundtrip.sh
```

4. Keep the private `age` key and a copy of the archive **away from the station**: without the key the encrypted part cannot be opened.

## 5. Station acceptance

| # | Check | Accept when | Done |
|---|---|---|---|
| 1 | Release, tree, manifest | the authorized values | |
| 2 | Engine and the other services | same `MainPID` and `InvocationID` as before; only Gunicorn is new | |
| 3 | Analyzer and backup timer | as before the update, without anybody stopping or starting them | |
| 4 | Recovery payload | valid and current, not refreshed | |
| 5 | Backup | uploaded, **fetched back and verified**; what it says about the new parts is recorded | |
| 6 | Split page | Track Detail of any FLAC Track, **Split Track…**: *First part (A)* and *Second part (B)* are inside their cards. Leave the page without making parts | |
| 7 | The next split that the station needs anyway | after **Apply** the page returns to where the split was started and names both Tracks with links. **Do not split a Track only for this** | |
| 8 | The next morning | the nightly backup ran at its time: `Result=success` | |

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

**The station is accepted when 1 to 6 and 8 are done.** 7 follows when there is a split.

## 6. If something does not work

**Updates go forward only.** Do not check out r0191 by hand. **Never delete `analyzer.hold`, `backup.hold` or `held-work.json`**, and do not start a held unit by force.

- **Analyzer Busy, Backup Busy or Cancelled before changes:** nothing was changed and everything is back as before. Start the update again when that work has ended.
- **Needs Attention:** the release is installed, but the unit named on the page did not start again. Look at it with `systemctl status`, start it, press **Recheck**.
- **Analyzer Held:** the update broke off in the middle. The analyzer and the backup stay held on purpose, also after a reboot. **Leave the hold** and report the job's message.
- **The backup fails:** the program is not affected. Report the output of `sudo journalctl -u isadoraair-backup.service -n 60 --no-pager`. The backup made before the update stays valid.

If none of this fits, leave everything as it is and report the job's number, its message, and the output of:

```bash
sudo journalctl -u updater-bootstrapd -n 100 --no-pager
```
