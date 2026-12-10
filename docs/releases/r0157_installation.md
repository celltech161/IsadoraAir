# r0157 installation

r0157 installs from r0156 through Update Center, with no maintenance hold, no
migrations and no separate OS-operator restart. This page covers what to check
before and after the install, and how to restore r0156 safely. See the
[r0157 release notes](r0157.md) for what the release changes.

## 1. Before installing

- **Confirm r0156 is installed.** The station must be on r0156
  (`57a21a31f7b377b7d2ed5e260c1c1eea2990d8c0`) with a clean checkout. Update
  Center shows this.
- **Pick a quiet moment.** The encoder restart briefly interrupts each stream.
  The engine-restart safeguard applies when the install starts, as for any
  release that restarts the engine.
- **Nothing else to prepare.** No nginx, systemd, package or configuration
  change is needed. Do not purge CDN caches; r0157 does not rely on a purge.

## 2. Install

Start the install from Update Center as usual. The job:

1. advances the source to r0157;
2. runs collectstatic. This publishes the first content generation under
   `STATIC_ROOT/versions/`, and restores any private modes an older release
   widened;
3. restarts `isadoraair-gunicorn`, `isadoraair-engine`, `isadoraair-encoders`
   and `isadoraair-rbds`, in that order;
4. runs its normal postflight checks.

It does not restart Monitoring, the application workers or the Aircheck
recorder, which stays install-only.

If the job stops, follow the
[Update Center recovery procedure](../UPDATE_CENTER.md#failure-retry-and-rollback).
The updater is forward-only. Never roll back code alone with Git. If you roll
back to r0156, use section 5.

## 3. What to expect

- **Rendered pages and APIs.** Between source advance and the Gunicorn
  restart, rendered pages may briefly return 503 with `Retry-After: 10`. JSON
  APIs and `/healthz/` keep answering.
- **Already-open pages.** r0156 pages that are already open keep working as
  r0156 pages until reloaded. An ordinary reload then loads versioned assets;
  no hard refresh is needed.
- **Encoders.** Every encoder group goes through a fresh format-7 candidate
  (validation, preflight, probation). A group whose candidate fails rolls back
  to its v6 last-known-good, and its metadata keeps advancing. Encoder group
  state shows `now_playing_reader`:
  - `v7-poll` for the new reader;
  - `legacy-file-watch` while a v6 script is running.
- **Now Playing files.** `/run/isadoraair/now_playing_v2.json` appears with the
  engine's first publication. `/run/isadoraair/now_playing.json` remains.

## 4. Read-only post-install check

Run this after the install, and after any restore followed by a reinstall. It
changes nothing.

```bash
app=$(systemctl show -p WorkingDirectory --value isadoraair-gunicorn)
user=$(systemctl show -p User --value isadoraair-gunicorn)
cd "$app"
git --no-optional-locks log -1 --format='%H %s'
root=$(sudo -u "$user" venv/bin/python manage.py shell -c 'from django.conf import settings; print(settings.STATIC_ROOT)')
echo "STATIC_ROOT=$root"
sudo stat -c '%a %h %U %n' "$root/versions/.isadoraair-leases" "$root/versions/.isadoraair-private" \
    "$root/versions/.isadoraair-generations.json" "$root"/versions/[0-9a-f]*/.isadoraair-generation.json
sudo find "$root/versions/.isadoraair-leases" -maxdepth 1 -type f -printf '%m %n %p\n'
sudo -u "$user" venv/bin/python manage.py static_generations
```

Expected:

- **Commit.** The commit is r0157's release commit.
- **Modes.**
  - `.isadoraair-leases` and `.isadoraair-private` are `700`.
  - `.isadoraair-generations.json`, every `.isadoraair-generation.json` and
    every lease file are `600`.
  - The second column, the hard-link count, is `1` for every file. A file
    showing a count above 1 is the hard-link case in the release notes
    (boundary B). Its mode is left unchanged; report it.
- **Generations.** `static_generations` lists the current generation with no
  `WARNING` line.
- **Browser.** Open the Console and Update Center. Both load normally, and the
  page source names `/static/versions/<generation>/` assets.

If rendered pages return 503 while `/healthz/` answers, check the Gunicorn
journal:

```bash
journalctl -u isadoraair-gunicorn --since '-15 min' | grep -E 'static generation unavailable|must have mode'
```

A `must have mode 0700` line means a private directory is still widened, so
the repair did not take effect. Stop and report it with the section 4 output.
Do not `chmod` by hand.

A successful collectstatic's own repair warning is **not** kept by the
updater (boundary C). Confirm the repair from the modes above.

## 5. Restoring r0156

Restoring an older release on the same host, without a reboot, needs two
r0157-specific steps:

1. **Clear the Now Playing files.**
   - In the stopped-service window, with the engine, encoders and RBDS
     stopped, remove exactly
     `/run/isadoraair/now_playing_v2.json` and `/run/isadoraair/now_playing.json`
     before starting the restored services.
   - Keep the encoder last-known-good state and every other runtime file.
   - A reboot or cold restore empties `/run` and needs no action.
2. **Expect widened private modes.** r0156's collectstatic widens r0157's
   private bookkeeping under `STATIC_ROOT/versions/` to 0755/0644. While r0156
   runs, nginx can serve those internal files. The next r0157 install repairs
   them; run the section 4 check afterwards.

The restored r0156 serves its own unversioned assets, and the r0157
`versions/` directory stays in place for the next r0157 install to reuse.
See [Disaster recovery restore](../DISASTER_RECOVERY_RESTORE.md) for the full
restore procedure.
