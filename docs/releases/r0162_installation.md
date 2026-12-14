# r0162 manual installation, verification and recovery

r0162 drops a database column. Install it only in a maintenance window that the station operator has authorized, with playout stopped for part of it. Update Center will show `migration_manual_gate_required`; that is correct. Do not start an install job, a dry-run job or a migration approval.

Read the whole procedure before starting. The [release notes](r0162.md) explain why it is manual.

## Before you schedule

- The station is on r0161 (`e8c08ea810718ebb6d054546e8d078b244713855`), clean, with a healthy schema and no active updater job.
- You have the exact published r0162 commit SHA from the publication report.
- You have `sudo`, alternative programming or an agreed silent period, and a named person who decides on recovery.
- No station work depends on the old release or on `file_hash`: pilots or runbooks that pin the installed commit, repair scripts, reports, other database users.
- The window does not cross a scheduled content ingest. A persistent timer stopped across its time runs as soon as it is started again.
- No manual aircheck or program recording is in progress or scheduled.

## The steps

Run the shell blocks **in order, in one dedicated Bash session**, as the application account. Start it with `bash`, so that a failed check ends only that session. If a session ends, start another and run the settings block again with the same `EVIDENCE_DIR`.

Any failed command stops the procedure. Go to [Recovery](#recovery).

### 1. Settings (before the window)

<!-- step: settings -->
```bash
set -euo pipefail
umask 077
live=/opt/isadoraair
baseline=e8c08ea810718ebb6d054546e8d078b244713855
implementation=f538adfddda4645b0fe68f7a2b299cabd961f0d5
implementation_tree=e236e1135d79f7913a3447fd850245da1419632d
migration=0107_remove_track_file_hash
previous_migration=0106_playouttransportconfig_fade_stop_recovery
: "${R0162_COMMIT:?Export the exact published r0162 SHA first}"
: "${EVIDENCE_DIR:?Export an absolute, private directory outside the checkout first}"
[[ $R0162_COMMIT =~ ^[0-9a-f]{40}$ && $EVIDENCE_DIR = /* ]]
case "$(realpath -m "$EVIDENCE_DIR")/" in "$(realpath "$live")/"*) echo "EVIDENCE_DIR is inside the checkout"; exit 1 ;; esac
mkdir -p -m 700 -- "$EVIDENCE_DIR"
app_py="$live/venv/bin/python"
test "$(id -un)" = "$(stat -Lc %U "$live/venv")"
env_value() { grep -E "^$1=" "$live/.env" | head -1 | cut -d= -f2- || true; }
db_name="$(env_value DB_NAME)" db_user="$(env_value DB_USER)" db_password="$(env_value DB_PASSWORD)"
db_host="$(env_value DB_HOST)" db_port="$(env_value DB_PORT)"
db_host="${db_host:-localhost}" db_port="${db_port:-5432}"
: "${db_name:?}" "${db_user:?}"
# The connection details are given to the PostgreSQL client commands only.
pg_client() { PGDATABASE="$db_name" PGUSER="$db_user" PGPASSWORD="$db_password" PGHOST="$db_host" PGPORT="$db_port" command "$@"; }
psql() { pg_client psql "$@"; }
pg_dump() { pg_client pg_dump "$@"; }
pg_restore() { pg_client pg_restore "$@"; }
manage() { (cd "$live" && "$app_py" -B manage.py "$@"); }
sql() { psql -X -v ON_ERROR_STOP=1 -At "$@"; }
other_sessions() { sql -c "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND backend_type = 'client backend' AND pid <> pg_backend_pid()"; }
fingerprint() {
  sql -c "SELECT 'tracks ' || count(*) || ' ' || md5(coalesce(string_agg((to_jsonb(t) - 'file_hash')::text, '' ORDER BY id), '')) FROM library_track t"
  sql -c "SELECT 'duplicates ' || count(*) || ' ' || md5(coalesce(string_agg(to_jsonb(c)::text, '' ORDER BY id), '')) FROM library_duplicatecandidate c"
}
families=('isadoraair*' 'syndicated*' 'ogremote*' 'web-requests*' 'wx*' 'amber*')
units() { systemctl list-units --no-legend --plain "$@" | awk '{print $1}'; }
not_station_runtime='^isadoraair-(cpu-floor|vm|updater)'
playout='^isadoraair-(engine|encoders|rbds)\.service$'
```

### 2. Source and schema preflight (before the window, read only except `git fetch`)

<!-- step: preflight -->
```bash
test "$(git -C "$live" rev-parse HEAD)" = "$baseline"
test "$(git -C "$live" branch --show-current)" = main
test -z "$(git -C "$live" status --porcelain)"
test "$(git -C "$live" config --get remote.origin.url)" = https://github.com/celltech161/IsadoraAir.git
git -C "$live" fetch --no-tags origin refs/heads/main:refs/remotes/origin/main
git -C "$live" merge-base --is-ancestor "$R0162_COMMIT" refs/remotes/origin/main
test "$(git -C "$live" rev-parse "$R0162_COMMIT^")" = "$implementation"
test "$(git -C "$live" rev-parse "$implementation^")" = "$baseline"
test "$(git -C "$live" rev-parse "$implementation^{tree}")" = "$implementation_tree"
test "$(git -C "$live" log -1 --diff-filter=A --format=%H "$R0162_COMMIT" -- deploy/releases/r0162.json)" = "$R0162_COMMIT"
git -C "$live" diff --quiet "$baseline" "$R0162_COMMIT" -- requirements.txt deploy/updater_runtime \
  deploy/updater_bootstrap deploy/updater_attestations 'deploy/*.service' 'deploy/*.timer' deploy/isadoraair.nginx
git -C "$live" show "$R0162_COMMIT:docs/releases/r0162_preflight.sql" > "$EVIDENCE_DIR/preflight.sql"
git -C "$live" show "$R0162_COMMIT:deploy/releases/r0162.json" > "$EVIDENCE_DIR/r0162.json"
manage migrate --check
psql -X -f "$EVIDENCE_DIR/preflight.sql" | tee "$EVIDENCE_DIR/preflight.txt"
grep -Eq '^ *BLOCKERS=0$' "$EVIDENCE_DIR/preflight.txt"
```

Read `preflight.txt`. Stop unless the two indexes (and, on PostgreSQL 18, the NOT NULL constraint) are the only dependents, `0106` is the newest library migration, and every listed outside role or database setting is understood.

### 3. Recovery checkpoint (before the window)

Take and verify the normal full backup while the station is still live. It protects against losing the host; the database dump taken in step 6 is what recovery uses.

<!-- step: backup -->
```bash
sudo systemctl start isadoraair-backup.service
sudo systemctl start isadoraair-backup-verify.service
```

Both must finish successfully (`journalctl -u isadoraair-backup.service -u isadoraair-backup-verify.service -n 40`). Record the installed commit, the active services and timers, and the health of program audio, streams and RBDS.

Neither of those restores anything. Prove now, while nothing is at stake, that recovery B works on this station: restore a current dump into a scratch database and drop it again.

<!-- step: restore-proof -->
```bash
proof_db="${PROOF_DB:-${db_name}_r0162_proof}"
pg_dump -Fc -f "$EVIDENCE_DIR/proof.dump"
read -r encoding collate ctype < <(psql -X -At -F ' ' -c "SELECT pg_encoding_to_char(encoding), datcollate, datctype FROM pg_database WHERE datname = current_database()")
sudo -u postgres createdb -O "$db_user" -T template0 -E "$encoding" --lc-collate="$collate" --lc-ctype="$ctype" "$proof_db"
pg_client nice -n 10 pg_restore --no-owner --single-transaction --exit-on-error -d "$proof_db" "$EVIDENCE_DIR/proof.dump"
sudo -u postgres dropdb "$proof_db"
```

If this fails, do not schedule the window until it is understood.

### 4. Quiesce everything except playout (window starts, still on air)

This records what is active now, so that exactly that is started again. It leaves PostgreSQL, the audio processor and the protected updater services running. User-level timers, cron entries and any other job outside these unit families that loads the application must also be stopped by hand here, and started again in step 9.

<!-- step: quiesce -->
```bash
window_start="$(date '+%Y-%m-%d %H:%M:%S')"
if [[ ! -s "$EVIDENCE_DIR/triggers-active.txt" ]]; then
  units --type=timer --type=path --state=active "${families[@]}" | sort > "$EVIDENCE_DIR/triggers-active.txt"
  units --type=service --state=active "${families[@]}" \
    | { grep -vE "$not_station_runtime" || true; } | sort > "$EVIDENCE_DIR/services-active.txt"
fi
cat "$EVIDENCE_DIR/triggers-active.txt" "$EVIDENCE_DIR/services-active.txt"
xargs -r sudo systemctl stop < "$EVIDENCE_DIR/triggers-active.txt"
for attempt in $(seq 1 120); do
  running="$(units --type=service --state=activating "${families[@]}")"
  [[ -z $running ]] && break
  echo "waiting for: $running"; sleep 5
done
test -z "$running"
{ grep -vE "$playout" "$EVIDENCE_DIR/services-active.txt" || true; } | xargs -r sudo systemctl stop
```

Do not kill a running ingest job to get past the wait. If one is still running, start the triggers again and reschedule.

### 5. Stop playout (**off air from here**)

<!-- step: stop-playout -->
```bash
{ grep -E "$playout" "$EVIDENCE_DIR/services-active.txt" || true; } | xargs -r sudo systemctl stop
test -z "$(units --type=service --state=active,activating "${families[@]}" | { grep -vE "$not_station_runtime" || true; })"
sleep 2
test "$(other_sessions)" = 0
```

If a database session remains, find it (`SELECT pid, usename, application_name, state FROM pg_stat_activity`) and close the program that owns it. Do not continue with another session connected.

### 6. Database checkpoint

<!-- step: checkpoint -->
```bash
test "$(other_sessions)" = 0
pg_dump -Fc -f "$EVIDENCE_DIR/pre-0107.dump"
pg_restore --list "$EVIDENCE_DIR/pre-0107.dump" > "$EVIDENCE_DIR/pre-0107.toc"
sha256sum "$EVIDENCE_DIR/pre-0107.dump" | tee "$EVIDENCE_DIR/pre-0107.dump.sha256"
sql -c "\copy (SELECT id, file_hash FROM library_track WHERE file_hash <> '' ORDER BY id) TO STDOUT WITH CSV" > "$EVIDENCE_DIR/hashes.csv"
fingerprint | tee "$EVIDENCE_DIR/fingerprint-before.txt"
```

### 7. Advance the source and verify the plan

<!-- step: advance -->
```bash
test "$(git -C "$live" rev-parse HEAD)" = "$baseline"
test -z "$(git -C "$live" status --porcelain)"
git -C "$live" merge --ff-only "$R0162_COMMIT"
test "$(git -C "$live" rev-parse HEAD)" = "$R0162_COMMIT"
test -z "$(git -C "$live" status --porcelain)"
manage check
pending="$(manage showmigrations --plan | grep -F '[ ]')"
printf '%s\n' "$pending"
test "$(printf '%s\n' "$pending" | wc -l)" = 1
printf '%s\n' "$pending" | grep -E "library\.$migration\$" > /dev/null
manage sqlmigrate library "$migration" | tee "$EVIDENCE_DIR/migration.sql"
test "$(grep -vE '^(BEGIN;|COMMIT;|--)' "$EVIDENCE_DIR/migration.sql" | grep .)" = 'ALTER TABLE "library_track" DROP COLUMN "file_hash" CASCADE;'
```

### 8. Migrate and verify

The lock timeout makes the migration fail cleanly, changing nothing, if something still holds the table.

<!-- step: migrate -->
```bash
test "$(other_sessions)" = 0
(export PGOPTIONS='-c lock_timeout=10s'; manage migrate library "$migration")
```

<!-- step: verify -->
```bash
manage migrate --check
manage showmigrations library | grep -F "[X] $migration" > /dev/null
test "$(sql -c "SELECT count(*) FROM information_schema.columns WHERE table_name = 'library_track' AND column_name = 'file_hash'")" = 0
test "$(sql -c "SELECT count(*) FROM pg_indexes WHERE tablename = 'library_track' AND indexname LIKE 'library_track_file_hash%'")" = 0
fingerprint | tee "$EVIDENCE_DIR/fingerprint-after.txt"
cmp "$EVIDENCE_DIR/fingerprint-before.txt" "$EVIDENCE_DIR/fingerprint-after.txt"
manage check
manage shell -c 'from library.models import DuplicateCandidate as D, Track as T; print(T.objects.count(), D.objects.count(), list(T.objects.order_by("-id").values_list("id", flat=True)[:3])); list(T.objects.select_related("artist")[:50])'
```

### 9. Start playout first, then everything that was active

<!-- step: start -->
```bash
for unit in isadoraair-engine.service isadoraair-encoders.service isadoraair-rbds.service; do
  if grep -qx "$unit" "$EVIDENCE_DIR/services-active.txt"; then sudo systemctl start "$unit"; fi
done
```

Confirm program audio on air before going on.

<!-- step: start-rest -->
```bash
{ grep -vE "$playout" "$EVIDENCE_DIR/services-active.txt" || true; } | xargs -r sudo systemctl start
xargs -r sudo systemctl start < "$EVIDENCE_DIR/triggers-active.txt"
units --type=service --state=active "${families[@]}" | { grep -vE "$not_station_runtime" || true; } | sort > "$EVIDENCE_DIR/services-after.txt"
units --type=timer --type=path --state=active "${families[@]}" | sort > "$EVIDENCE_DIR/triggers-after.txt"
cmp "$EVIDENCE_DIR/services-active.txt" "$EVIDENCE_DIR/services-after.txt"
cmp "$EVIDENCE_DIR/triggers-active.txt" "$EVIDENCE_DIR/triggers-after.txt"
```

## Operational acceptance

1. Program audio, internet streams and RBDS are healthy, and the engine is advancing through the log.
2. Log in. Library opens; Track Detail loads; a harmless metadata edit saves and can be put back.
3. Library Reconciliation opens with the retained report and shows no hash column or error.
4. Django admin no longer lists duplicate candidates.
5. Timers show their normal next times. The analyzer and the next scheduled ingest complete normally. Persistent timers that came due during the window run once when started.
6. No schema errors since the window began:

   `journalctl --since "$window_start" | grep -E 'file_hash|UndefinedColumn|ProgrammingError'` returns nothing.

7. Update Center reports the station up to date at r0162 with a current schema.

Record this as a manual installation. Do not run an updater job to mark it successful.

## Recovery

Recover only while everything is still stopped. If services have been started again, stop them with steps 4 and 5 first, **and understand that restoring the dump discards everything written since it was taken** (play history, edits, new Tracks). After real use on r0162, prefer a fix forward.

### A. The column has not been dropped

Step 8's migrate did not succeed (check: `manage showmigrations library` does not mark `0107`). The database is unchanged. Put the source back if step 7 ran, then run step 9.

<!-- step: recover-before-drop -->
```bash
test "$(sql -c "SELECT count(*) FROM information_schema.columns WHERE table_name = 'library_track' AND column_name = 'file_hash'")" = 1
test -z "$(git -C "$live" status --porcelain)"
git -C "$live" reset --keep "$baseline"
test "$(git -C "$live" rev-parse HEAD)" = "$baseline"
manage migrate --check
```

### B. Preferred after the drop: restore the checkpoint database

This restores into a new database and swaps names, so the migrated database is kept for examination. It needs free space for a second copy.

<!-- step: recover-restore -->
```bash
test "$(other_sessions)" = 0
sha256sum --check "$EVIDENCE_DIR/pre-0107.dump.sha256"
restore_db="${RESTORE_DB:-${db_name}_r0162_restore}"
failed_db="${FAILED_DB:-${db_name}_r0162_failed}"
read -r encoding collate ctype < <(sql -F ' ' -c "SELECT pg_encoding_to_char(encoding), datcollate, datctype FROM pg_database WHERE datname = current_database()")
sudo -u postgres createdb -O "$db_user" -T template0 -E "$encoding" --lc-collate="$collate" --lc-ctype="$ctype" "$restore_db"
pg_restore --no-owner --single-transaction --exit-on-error -d "$restore_db" "$EVIDENCE_DIR/pre-0107.dump"
(db_name="$restore_db"; fingerprint) | cmp - "$EVIDENCE_DIR/fingerprint-before.txt"
sudo -u postgres psql -v ON_ERROR_STOP=1 -d postgres -c "ALTER DATABASE \"$db_name\" RENAME TO \"$failed_db\""
sudo -u postgres psql -v ON_ERROR_STOP=1 -d postgres -c "ALTER DATABASE \"$restore_db\" RENAME TO \"$db_name\""
git -C "$live" reset --keep "$baseline"
test "$(git -C "$live" rev-parse HEAD)" = "$baseline"
manage migrate --check
sql -c "\copy (SELECT id, file_hash FROM library_track WHERE file_hash <> '' ORDER BY id) TO STDOUT WITH CSV" | cmp - "$EVIDENCE_DIR/hashes.csv"
```

Recreate any database-level setting that `preflight.txt` listed. Then run step 9.

### C. Separately approved fallback: reverse only `0107`

Use this only when the restore cannot be used and the person responsible approves it. It works **only with r0162 still checked out**, and only if nothing later than `0107` has been applied. Reversing recreates an empty column; the block then reloads the values exported in step 6. Objects that `CASCADE` removed are not recreated.

<!-- step: recover-reverse -->
```bash
test "$(other_sessions)" = 0
test "$(git -C "$live" rev-parse HEAD)" = "$R0162_COMMIT"
manage migrate --plan library "$previous_migration" | tee "$EVIDENCE_DIR/reverse-plan.txt"
test "$(grep -cE '^library\.' "$EVIDENCE_DIR/reverse-plan.txt")" = 1
grep -qx "library.$migration" "$EVIDENCE_DIR/reverse-plan.txt"
(export PGOPTIONS='-c lock_timeout=10s'; manage migrate library "$previous_migration")
printf '%s\n' 'BEGIN;' \
  'CREATE TEMP TABLE r0162_hashes (id bigint PRIMARY KEY, file_hash varchar(64)) ON COMMIT DROP;' \
  '\copy r0162_hashes FROM pstdin WITH CSV' \
  'UPDATE library_track t SET file_hash = h.file_hash FROM r0162_hashes h WHERE t.id = h.id;' \
  'COMMIT;' > "$EVIDENCE_DIR/reload-hashes.sql"
psql -X -v ON_ERROR_STOP=1 -f "$EVIDENCE_DIR/reload-hashes.sql" < "$EVIDENCE_DIR/hashes.csv"
sql -c "\copy (SELECT id, file_hash FROM library_track WHERE file_hash <> '' ORDER BY id) TO STDOUT WITH CSV" | cmp - "$EVIDENCE_DIR/hashes.csv"
git -C "$live" reset --keep "$baseline"
test "$(git -C "$live" rev-parse HEAD)" = "$baseline"
manage migrate --check
fingerprint | cmp - "$EVIDENCE_DIR/fingerprint-before.txt"
```

Then run step 9.

`git reset --keep` refuses to discard local changes. Never use a forced reset, and never create or delete rows in `django_migrations` or updater state by hand. For host loss or a damaged database see [Disaster recovery](../DISASTER_RECOVERY_RESTORE.md).

## Read-only preflight for another station

This changes nothing on the station. Use it before scheduling that station's window. Deployment there needs its own authorization.

1. **Installed release.** `git -C /opt/isadoraair rev-parse HEAD` and `git -C /opt/isadoraair status --porcelain`. Compare the SHA with Update Center's installed release. Anything older than r0161 needs those releases first.
2. **Schema dependencies.** Copy [`r0162_preflight.sql`](r0162_preflight.sql) to the station, or read it from a fetched ref with `git show`, then run it through the application's own connection:

   ```bash
   cd /opt/isadoraair && PGOPTIONS='-c default_transaction_read_only=on' venv/bin/python -B manage.py dbshell -- -X -f /path/to/r0162_preflight.sql
   ```

   `BLOCKERS=0` is required. Also read the role, setting and hash-count sections.
3. **Scheduled and outside consumers.**

   ```bash
   systemctl list-timers --all
   systemctl --user list-timers --all
   crontab -l
   sudo crontab -l
   ls /etc/cron.d /etc/cron.daily /etc/cron.weekly /etc/cron.hourly
   grep -rIl -E 'file_hash|find_duplicate_tracks|apply_duplicate_resolutions' /etc/cron* /etc/systemd/system /usr/local/bin "$HOME" --exclude-dir=venv --exclude-dir=.git 2>/dev/null
   ```

   Review every match, and any reporting or backup tool on another host that reads the database.
4. **Service inventory.** `systemctl list-units --type=service --type=timer --type=path --all 'isadoraair*' 'syndicated*' 'ogremote*' 'web-requests*' 'wx*' 'amber*'`. Note anything outside these families that loads the application or calls `manage.py`; add it to steps 4 and 9 for that station.
