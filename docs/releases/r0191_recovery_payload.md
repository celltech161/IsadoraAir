# r0191: refresh the recovery payload

**Do this on the day of the update, on each station.** r0191 brings updater generation 17. The disaster-recovery payload in force still holds generation 16, so **backups wait, and the station has no new backup,
until this is done.** The page says *Backups wait for the recovery payload*.

It is the existing procedure of [RUNTIME_BACKUP_PAYLOAD.md](../RUNTIME_BACKUP_PAYLOAD.md). It copies the installed updater's public material; no private key is involved. No service is
stopped, and the program is not affected. It needs about 400 MB of disk space for each payload. **Do not delete `backup.hold`** and do not point `current` at an older payload: neither gives a valid backup.

Use one terminal, as the station's own user.

## 1. Plan

This only reads:

```bash
cd /opt/isadoraair && sudo env PYTHONDONTWRITEBYTECODE=1 ./venv/bin/python -B manage.py prepare_runtime_recovery_payload --plan --phase-d --base-root /var/lib/isadoraair/runtime-recovery
```

Go on only if it says all of this. Otherwise stop and report the output:

- `plan: READY`
- `active:` … **generation 17**, descriptor `91c79ad484a966bc0cad67e1633755521104a63a23dd668d9c8dd9c29ef014d5`
- `previous:` … generation 16
- `activation in progress: False`
- `private key material included: False`

## 2. Prepare

```bash
cd /opt/isadoraair && sudo env PYTHONDONTWRITEBYTECODE=1 ./venv/bin/python -B manage.py prepare_runtime_recovery_payload --apply --phase-d --base-root /var/lib/isadoraair/runtime-recovery
```

It must say `validation result: PASS`. Note the **payload id** in its first line, `phase-d-runtime-recovery-` with date and time. The new payload is not in force yet, and backups still wait.

## 3. Put it in force

Replace `PAYLOAD-ID` with the id from step 2:

```bash
cd /opt/isadoraair && sudo env PYTHONDONTWRITEBYTECODE=1 ./venv/bin/python -B manage.py prepare_runtime_recovery_payload --activate --base-root /var/lib/isadoraair/runtime-recovery --payload-id PAYLOAD-ID
```

The payload it replaces stays in `payloads/`.

## 4. Validate, as the nightly backup does

Without `sudo`:

```bash
cd /opt/isadoraair && ./venv/bin/python -B manage.py validate_runtime_recovery_payload --base-root /var/lib/isadoraair/runtime-recovery --current --json --require-current-station-policy > /dev/null && echo "payload valid and current"
```

It must print `payload valid and current`. If not, repeat the command without `> /dev/null && echo …` and report what it says.

## 5. Backups go on by themselves

Wait up to two minutes, or press **Recheck** in the Update Center. Then this must print `active` and no line with `backup.hold`:

```bash
systemctl is-active isadoraair-backup.timer; ls /var/lib/isadoraair-updater | grep hold
```

If the nightly time passed while backups waited, **one** backup starts now by itself. The next regular time is unchanged:

```bash
systemctl list-timers --no-pager isadoraair-backup.timer
```

If backups still wait after five minutes although step 4 passed, press **Recheck**, then report what the page says. Do not remove the hold.

## 6. Back up and verify

1. If no backup started by itself, press **Run Backup Now** on the Update Center page. Wait until the **Backup** panel shows *Idle* again. With r0191 the panel does not refresh itself: reload the page after about a minute.
2. The backup succeeded. This must print `Result=success` and a time after step 5:

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

3. Fetch the archive back and verify it. This changes nothing at the destination and must end with `PASSED`:

```bash
/opt/isadoraair/deploy/verify_backup_roundtrip.sh
```

4. The **Backup** panel says *Archive verified independently* with today's date and *(the latest backup)*. The notice about the recovery payload is gone, and the job of r0191 says *Succeeded*, with the note that
   background work has been restored since.

Only now is the station's disaster recovery complete again.
