#!/usr/bin/env bash
# deploy/restore/30-postgresql.sh -- IsadoraAir 1.2 Phase 4.
#
# PostgreSQL bootstrap (role + database, matching docs/DISASTER_RECOVERY.md's
# documented sequence, made explicit/deterministic about encoding+locale
# rather than relying on cluster defaults -- see below) + pg_restore of
# the backup's database.dump.
#
# Reads DB_USER/DB_PASSWORD/DB_HOST/DB_PORT from the ALREADY-RESTORED
# .env at the target root (20-application.sh must run first) -- never
# invents a password. The database NAME actually operated on is
# $RESTORE_DB_NAME (isadoraair in a real restore, isadoraair_restore_test
# under --staging-root), which can differ from whatever DB_NAME literally
# says inside .env -- that's intentional, it's what lets a staging run
# restore into an isolated database using the exact same real credentials
# without editing .env.
#
# Guarded by guard_db_overwrite: refuses to pg_restore over a database
# that already has tables, unless --force-db.
#
# Usage:
#   deploy/restore/30-postgresql.sh --archive PATH [--plan|--apply]
#     [--staging-root PATH] [--force-db] [--resume [--adopt-pre-ledger]]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./lib.sh
source "$SCRIPT_DIR/lib.sh"

restore_parse_common_args "$@"

# Every failure of this stage names the operation it happened in: `set -e`
# alone ends the script without a word (r0192: a .env with no DB_PORT line
# did exactly that). OPERATION never contains a credential.
OPERATION="starting"
TMPDIR_DUMP=""
stage30_exit() {
  local status=$?
  [ -z "$TMPDIR_DUMP" ] || rm -rf "$TMPDIR_DUMP"
  [ "$status" -eq 0 ] || log_error "30-postgresql: FAILED while $OPERATION (exit $status)."
}
trap stage30_exit EXIT

log_info "=== 30-postgresql ==="
guard_production_target
require_cmd psql
require_cmd pg_restore
require_cmd createuser
require_cmd tar

if [ -z "$RESTORE_ARCHIVE" ] || [ ! -f "$RESTORE_ARCHIVE" ]; then
  log_error "No valid --archive given. Run 00-preflight.sh first."
  exit 1
fi

ENV_FILE="$RESTORE_TARGET_ROOT/.env"
if [ ! -f "$ENV_FILE" ]; then
  log_error ".env not found at $ENV_FILE -- run 20-application.sh first (it restores .env, which this stage reads DB credentials from)."
  exit 1
fi

OPERATION="reading the database settings from $ENV_FILE"
# `|| true`: an absent line is not a failure here; it is judged below.
DB_USER=$(grep -E '^DB_USER=' "$ENV_FILE" | head -1 | cut -d= -f2- || true)
DB_PASSWORD=$(grep -E '^DB_PASSWORD=' "$ENV_FILE" | head -1 | cut -d= -f2- || true)
DB_HOST=$(grep -E '^DB_HOST=' "$ENV_FILE" | head -1 | cut -d= -f2- || true)
# The port as the application itself reads it (python-decouple's rules:
# blanks and one pair of quotes around the value are not part of it).
# Absent or empty means PostgreSQL's 5432, as in isadoraair/settings.py.
DB_PORT=$(python3 -c 'import sys; from pathlib import Path; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv[1]); from restore_manage import parse_dotenv; print(parse_dotenv(Path(sys.argv[2])).get("DB_PORT", ""))' "$SCRIPT_DIR" "$ENV_FILE")
DB_HOST="${DB_HOST:-localhost}"
DB_PORT="${DB_PORT:-5432}"
for setting in DB_USER DB_PASSWORD; do
  if [ -z "${!setting}" ]; then
    log_error "$setting is missing or empty in $ENV_FILE -- the restored application needs it, and this stage never invents one."
    exit 1
  fi
done
if ! [[ "$DB_PORT" =~ ^[0-9]{1,5}$ ]] || [ "$((10#$DB_PORT))" -lt 1 ] || [ "$((10#$DB_PORT))" -gt 65535 ]; then
  log_error "DB_PORT in $ENV_FILE is not a port number from 1 to 65535. Correct that line, or remove it to use PostgreSQL's default port 5432."
  exit 1
fi
export PGPASSWORD="$DB_PASSWORD"
log_info "DB target: ${DB_USER}@${DB_HOST}:${DB_PORT}/${RESTORE_DB_NAME} (password read from .env, not logged)"

# ---- Resume/adopt: verify already-durably-completed work rather than
#      re-running role bootstrap/pg_restore -- r0043/r0044. Same shared
#      independent-verification philosophy as 20-application.sh's own
#      resume/adopt branch (see that script's own comment for the full
#      "complete" vs "absent + --adopt-pre-ledger" contract) -- a
#      "complete" ledger state is NEVER trusted alone, and adoption is
#      NEVER inferred merely because a database exists: the actual
#      database is independently re-queried for the exact same evidence
#      this stage's own post-restore verification (section 6 below)
#      already establishes. Neither branch runs without --resume; a
#      ledger that does not yet record this stage complete AND no
#      --adopt-pre-ledger falls through to today's exact behavior
#      unchanged (a non-empty database still requires --force-db --
#      unknown/non-restore-owned content stays fail-closed).
_stage30_verify_durable_output() {
  local context="$1"
  STAGE30_VERIFY_OK=1
  STAGE30_TABLE_COUNT=$(psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$RESTORE_DB_NAME" -tAc \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'" 2>/dev/null || echo "")
  STAGE30_MIGRATIONS_EXISTS=""
  if [ -n "$STAGE30_TABLE_COUNT" ] && [ "$STAGE30_TABLE_COUNT" -gt 0 ] 2>/dev/null; then
    STAGE30_MIGRATIONS_EXISTS=$(psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$RESTORE_DB_NAME" -tAc \
      "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'django_migrations'" 2>/dev/null || echo "")
  fi
  if [ -z "$STAGE30_TABLE_COUNT" ] || [ "$STAGE30_TABLE_COUNT" -eq 0 ] || [ "$STAGE30_MIGRATIONS_EXISTS" != "1" ]; then
    log_error "30-postgresql: $context FAILED -- database '$RESTORE_DB_NAME' does not currently hold the expected restored content (table_count=${STAGE30_TABLE_COUNT:-<unreachable>}, django_migrations present=${STAGE30_MIGRATIONS_EXISTS:-no})."
    STAGE30_VERIFY_OK=0
  fi
}

# settle_inherited_update_job -- the dump can hold an update job that still
# owns the Update Center's one active lock: it ended, but nobody opened the
# page between the update and the backup, or the backup was made while it
# ran. Its updater was the source machine's. This one never had it, so
# nothing would ever end it and every later update would be refused.
#
# Only this row is touched, and only here: straight after this stage loaded
# it from an archive, or adopted a database that an earlier run had loaded. It ends as "interrupted" with the reason; what it said
# before is kept in that reason, and every other field stays. A job this
# machine's updater has a record of (a restore in place) is left alone: the
# page asks that updater and ends it by itself. Nothing of the updater's own
# is read beyond that file's existence, and nothing of it is changed.
# Running it again finds nothing to do.
settle_inherited_update_job() {
  local db=(psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$RESTORE_DB_NAME" -v ON_ERROR_STOP=1 -qtA)
  local job records="/var/lib/isadoraair-updater/jobs"
  if [ "$("${db[@]}" -c "SELECT to_regclass('public.updatecenter_updatejob') IS NOT NULL")" != "t" ]; then
    log_info "Update jobs: this release has no Update Center table -- nothing to do."
    return 0
  fi
  job=$("${db[@]}" -c "SELECT id FROM updatecenter_updatejob WHERE active_lock = 1")
  if [ -z "$job" ]; then
    log_info "Update jobs: the archive lists none as running."
    return 0
  fi
  if [ -z "$RESTORE_STAGING_ROOT" ] && sudo test -e "$records/$job.json"; then
    log_warn "Update job $job is listed as running and this machine's own updater has a record of it -- left alone. The Update Center reads its outcome from the updater."
    return 0
  fi
  log_apply "ending update job $job, which came with the archive as still running"
  "${db[@]}" -v job="$job" <<'SQL'
UPDATE updatecenter_updatejob
   SET failure_detail = left('This entry came with a restored backup, which listed the update as "' || state
         || '" at step "' || current_step || '". It ran on the machine the backup was made on; the updater of this '
         || 'machine never had it. The installed release and the database are what the backup contained.'
         || CASE WHEN failure_detail = '' THEN '' ELSE ' Recorded before: ' || failure_detail END, 10000),
       state = 'interrupted', failure_classification = 'RESTORED_FROM_ARCHIVE',
       finished_at = coalesce(finished_at, now()), active_lock = NULL
 WHERE id = :'job'::uuid AND active_lock = 1;
SQL
  log_info "Update job $job: ended as interrupted (RESTORED_FROM_ARCHIVE). New updates are not blocked by it."
}

OPERATION="verifying a database restored earlier"
if [ "$RESTORE_RESUME" -eq 1 ] && [ "$RESTORE_MODE" = "apply" ]; then
  STAGE_STATE=$(restore_ledger_stage_state "30-postgresql") || exit 1
  if [ "$STAGE_STATE" = "complete" ]; then
    log_info "30-postgresql: --resume -- ledger records this stage already complete for this exact archive/target; verifying durable output rather than re-running pg_restore."
    _stage30_verify_durable_output "resume verification"
    if [ "$STAGE30_VERIFY_OK" -ne 1 ]; then
      log_error "30-postgresql: ledger and database disagree -- refusing to guess which is authoritative; investigate manually (or remove the stale ledger entry at $(restore_ledger_path)) before retrying."
      exit 1
    fi
    log_info "30-postgresql: resume verification PASS -- $STAGE30_TABLE_COUNT table(s), django_migrations present. Not re-running pg_restore."
    restore_ledger_record "30-postgresql"
    log_info "30-postgresql: PASS (resumed/verified)"
    exit 0
  elif [ "$STAGE_STATE" = "absent" ] && [ "$RESTORE_ADOPT_PRE_LEDGER" -eq 1 ]; then
    log_info "30-postgresql: --resume --adopt-pre-ledger -- no ledger entry exists yet for this stage; independently verifying the existing database before adopting it."
    _stage30_verify_durable_output "adoption verification"
    if [ "$STAGE30_VERIFY_OK" -ne 1 ]; then
      log_error "30-postgresql: adoption FAILED -- refusing to treat the existing database as already restored. Investigate manually (or --force-db a normal restore) instead."
      exit 1
    fi
    log_info "30-postgresql: adoption verification PASS -- $STAGE30_TABLE_COUNT table(s), django_migrations present. Adopting -- recording this stage complete without re-running pg_restore."
    settle_inherited_update_job
    restore_ledger_record "30-postgresql" --detail '{"adopted":true}'
    log_info "30-postgresql: PASS (adopted)"
    exit 0
  fi
  log_info "30-postgresql: --resume given, but the ledger does not yet record this stage complete for this archive/target (and --adopt-pre-ledger was not given, or adoption is not applicable) -- proceeding with the normal restore below."
fi

# r0036 fed createuser --pwprompt's two "Enter password" prompts over a
# stdin pipe, on the assumption that createuser always reads them from
# there. Real PostgreSQL does not: its password prompt (simple_prompt())
# opens /dev/tty directly whenever a controlling terminal is available,
# and reads/echoes-off there instead -- completely bypassing stdin. This
# was confirmed empirically against the installed createuser/psql 18.6
# binaries (Ubuntu 26.04.1, matching E8's target OS): with no controlling
# terminal the piped password IS consumed correctly (this is why r0036's
# own mocked-createuser test and even a quick manual check both looked
# fine), but under a real controlling tty -- exactly what an operator's
# interactive session or a pty-allocating orchestrator gives a restore
# run -- createuser instead blocks on /dev/tty, or (per E8) reads
# whatever unrelated input arrives there, silently creating the role
# with the WRONG password while still exiting 0. This is the r0040
# regression fix; --pwprompt must never be used here again.
#
# Replacement: create the role with NO password at all (createuser
# --no-password has nothing to prompt for), then set the password
# separately via SQL. DB_PASSWORD never appears in this script's own SQL
# text, in any command's argv, or in anything do_or_plan/log_apply would
# echo:
#   1. It is written to a private (mode 0600, owner-only) temp file as a
#      plain shell assignment, using bash's own `printf '%q'` quoting --
#      not manual/ad-hoc escaping -- so every byte (quotes, $, backslashes,
#      whitespace) round-trips exactly when the file is later `source`d.
#   2. Ownership passes to the `postgres` OS user -- the one privilege
#      crossing already required for every other `sudo -u postgres` call
#      in this stage -- so only postgres/root can read it. This
#      deliberately avoids `sudo --preserve-env`: whether that is even
#      permitted depends on the target's own sudoers policy, which
#      cannot be verified ahead of time against a not-yet-provisioned E8
#      box, whereas a private file postgres already owns needs no such
#      grant.
#   3. The postgres-owned process sources that file, then feeds a STATIC
#      SQL script (no secret, no shell interpolation -- see the heredoc
#      below) to psql on its own stdin. That script uses psql's
#      `\getenv` to read the password straight out of its own process
#      environment, and `:'var'` literal-substitution to have psql --
#      never this shell -- do the SQL string-quoting.
set_postgresql_role_password() {
  local envfile sqlfile status=0
  envfile="$(mktemp /tmp/isadoraair-restore-role-env.XXXXXX)"
  sqlfile="$(mktemp /tmp/isadoraair-restore-role.XXXXXX.sql)"
  chmod 600 "$envfile"
  printf 'RESTORE_ROLE_NAME=%q\nRESTORE_ROLE_PASSWORD=%q\n' "$DB_USER" "$DB_PASSWORD" > "$envfile"
  cat > "$sqlfile" <<'SQL'
\getenv restore_role_name RESTORE_ROLE_NAME
\getenv restore_role_password RESTORE_ROLE_PASSWORD
\if :{?restore_role_name}
\else
\warn 'RESTORE_ROLE_NAME missing from environment -- refusing to guess'
\quit 1
\endif
\if :{?restore_role_password}
\else
\warn 'RESTORE_ROLE_PASSWORD missing from environment -- refusing to guess'
\quit 1
\endif
ALTER ROLE :"restore_role_name" PASSWORD :'restore_role_password';
SQL
  # r0042 sibling audit (found while tracing 75-protected-updater.sh's
  # own privileged-scratch-in-caller-tree defect): unlike that case,
  # these two files are still jreed-owned right up until the chown
  # below, so an ordinary rm can always reach them -- but under `set -e`
  # a failing chown here would abort this whole script before EITHER
  # cleanup line below ever ran, leaving a stray mode-600 file holding
  # DB_PASSWORD in shell-quoted form. Guarded explicitly rather than
  # relying on set -e to do the right thing.
  if ! sudo chown postgres:postgres "$envfile" "$sqlfile"; then
    rm -f "$envfile" "$sqlfile"
    return 1
  fi
  sudo -u postgres bash -c 'set -a; source "$1"; set +a; exec psql -p "$3" -v ON_ERROR_STOP=1 -d postgres -f "$2"' _ "$envfile" "$sqlfile" "$DB_PORT" || status=$?
  sudo rm -f "$envfile" "$sqlfile"
  return "$status"
}

create_postgresql_role_with_password() {
  sudo -u postgres createuser -p "$DB_PORT" --no-password "$DB_USER"
  set_postgresql_role_password
}

# ---- 1. Role + database existence (read-only; safe under --plan too, and
#         needed together to decide the role-bootstrap path below) --------
# The administrator commands use the same port as the application: a
# station on another port must never have its role made in the cluster
# that happens to listen on 5432.
OPERATION="connecting to PostgreSQL on this machine, port $DB_PORT, as its administrator"
if [ "$RESTORE_MODE" = "apply" ] && ! sudo -u postgres psql -p "$DB_PORT" -d postgres -tAc "SELECT 1" >/dev/null; then
  log_error "PostgreSQL does not answer on port $DB_PORT of this machine. Is it running, and is that the port of its cluster (pg_lsclusters)? The port comes from DB_PORT in $ENV_FILE; without that line it is 5432."
  exit 1
fi
OPERATION="looking for the role and the database"
ROLE_EXISTS=$(sudo -u postgres psql -p "$DB_PORT" -tAc "SELECT 1 FROM pg_roles WHERE rolname = '${DB_USER}'" 2>/dev/null || true)
ROLE_IS_SUPERUSER=""
if [ "$ROLE_EXISTS" = "1" ]; then
  ROLE_IS_SUPERUSER=$(sudo -u postgres psql -p "$DB_PORT" -tAc "SELECT 1 FROM pg_roles WHERE rolname = '${DB_USER}' AND rolsuper" 2>/dev/null || true)
fi
DB_EXISTS=$(sudo -u postgres psql -p "$DB_PORT" -tAc "SELECT 1 FROM pg_database WHERE datname = '${RESTORE_DB_NAME}'" 2>/dev/null || true)
TARGET_DB_TABLE_COUNT=""
if [ "$DB_EXISTS" = "1" ]; then
  TARGET_DB_TABLE_COUNT=$(sudo -u postgres psql -p "$DB_PORT" -tAc \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'" \
    -d "$RESTORE_DB_NAME" 2>/dev/null || true)
fi
TARGET_DB_HAS_CONTENT=0
if [ "$DB_EXISTS" = "1" ] && [ "${TARGET_DB_TABLE_COUNT:-0}" -gt 0 ] 2>/dev/null; then
  TARGET_DB_HAS_CONTENT=1
fi

# ---- 2. Role bootstrap ----------------------------------------------------
# A failed E8 run can leave the role present with the WRONG password
# (exactly the r0036 bug above) while the target database is still empty
# or absent -- an immediate rerun must converge on the correct password
# instead of forever replaying it, without ever touching a role/database
# this tool doesn't unambiguously own. State handled:
#   1. role absent                                    -> create + set password
#   2/3. role exists, target DB absent or empty        -> synchronize password
#   4. role exists, target DB has restored content     -> refuse (untouched)
#   5. role exists and is a PostgreSQL superuser        -> refuse (untouched)
OPERATION="setting up the database role"
if [ "$ROLE_EXISTS" != "1" ]; then
  do_or_plan_redacted \
    "create PostgreSQL login role '$DB_USER' (password from $ENV_FILE: $(redact "$DB_PASSWORD"))" \
    create_postgresql_role_with_password
elif [ "$ROLE_IS_SUPERUSER" = "1" ]; then
  log_error "Role '$DB_USER' already exists and is a PostgreSQL SUPERUSER -- this does not look like a role this restore tool ever created. Refusing to touch its password automatically; resolve manually (drop/rename it first if a fresh role really is intended)."
  [ "$RESTORE_MODE" = "apply" ] && exit 1
elif [ "$TARGET_DB_HAS_CONTENT" -eq 1 ]; then
  log_error "Role '$DB_USER' already exists and '$RESTORE_DB_NAME' already has $TARGET_DB_TABLE_COUNT restored table(s) -- leaving its password untouched (either a completed prior restore or an unrelated pre-existing installation; either way not safe to auto-resync). Re-run with --force-db only if you intend to overwrite its data; otherwise resolve manually."
  [ "$RESTORE_MODE" = "apply" ] && exit 1
else
  log_warn "Role '$DB_USER' already exists and '$RESTORE_DB_NAME' is absent or empty -- synchronizing its password to $ENV_FILE's value (safe: there is no restored content yet for a wrong password to protect)."
  do_or_plan_redacted \
    "synchronize existing PostgreSQL role '$DB_USER' password to $ENV_FILE's value (password: $(redact "$DB_PASSWORD"))" \
    set_postgresql_role_password
fi

# ---- 3. Database bootstrap ------------------------------------------------
# Encoding/locale made EXPLICIT here rather than relying on the cluster's
# own default matching -- docs/DISASTER_RECOVERY.md flagged this as a
# real gap ("Not explicitly forced by any CREATE DATABASE flag") on a
# target whose default locale differs from production's
# (en_US.UTF-8/libc). Deterministic per Phase 4's own mandate.
OPERATION="creating the database"
if [ "$DB_EXISTS" = "1" ]; then
  log_info "Database '$RESTORE_DB_NAME' already exists -- skipping CREATE DATABASE."
else
  do_or_plan sudo -u postgres psql -p "$DB_PORT" -c "CREATE DATABASE ${RESTORE_DB_NAME} OWNER ${DB_USER} ENCODING 'UTF8' LC_COLLATE 'en_US.UTF-8' LC_CTYPE 'en_US.UTF-8' TEMPLATE template0"
fi
do_or_plan sudo -u postgres psql -p "$DB_PORT" -c "GRANT ALL PRIVILEGES ON DATABASE ${RESTORE_DB_NAME} TO ${DB_USER}"

# ---- 4. Guard against overwriting real content ---------------------------
OPERATION="checking that the database holds nothing yet"
if [ "$RESTORE_MODE" = "apply" ]; then
  guard_db_overwrite "$RESTORE_DB_NAME" "$DB_USER" "$DB_HOST" "$DB_PORT"
fi

# ---- 5. pg_restore --------------------------------------------------------
# pg_restore needs a real seekable file for -Fc (custom format) -- unlike
# inspect_backup.sh's other checks, this cannot be streamed through a
# pipe. Extracted to a private temp dir, cleaned up on exit regardless of
# outcome (stage30_exit), never left lying around with a station's full database
# dump in it.
TMPDIR_DUMP="$(mktemp -d /tmp/isadoraair-restore-dbdump.XXXXXX)"

if [ "$RESTORE_MODE" = "apply" ]; then
  OPERATION="taking database.dump out of the archive"
  log_apply "extracting database.dump to $TMPDIR_DUMP (temporary, removed on exit)"
  tar -xzO -f "$RESTORE_ARCHIVE" ./database.dump > "$TMPDIR_DUMP/database.dump"
  OPERATION="loading the dump with pg_restore over $DB_HOST:$DB_PORT"
  # In one transaction: a load that is cut off leaves an empty database, which the next run accepts.
  log_apply "pg_restore -h $DB_HOST -p $DB_PORT -U $DB_USER -d $RESTORE_DB_NAME --no-owner --single-transaction $TMPDIR_DUMP/database.dump"
  pg_restore -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$RESTORE_DB_NAME" --no-owner --single-transaction "$TMPDIR_DUMP/database.dump"
  log_info "pg_restore completed."

  # ---- 6. Verification (direct DB inspection -- the Python venv doesn't
  #         exist yet at this point in the restore order, see
  #         deploy/restore/README.md's dependency map, so this checks via
  #         psql directly rather than manage.py). ------------------------
  OPERATION="checking the restored database"
  TABLE_COUNT=$(psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$RESTORE_DB_NAME" -tAc \
    "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")
  log_info "Restored database has $TABLE_COUNT table(s) in the public schema."
  if [ "$TABLE_COUNT" -eq 0 ]; then
    log_error "pg_restore reported success but the database has zero tables -- something is wrong. Investigate before proceeding."
    exit 1
  fi

  MIGRATIONS_EXISTS=$(psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$RESTORE_DB_NAME" -tAc \
    "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'django_migrations'")
  if [ "$MIGRATIONS_EXISTS" = "1" ]; then
    APPLIED_COUNT=$(psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$RESTORE_DB_NAME" -tAc "SELECT count(*) FROM django_migrations")
    log_info "django_migrations table present with $APPLIED_COUNT applied migration row(s) -- migration state was preserved by the dump/restore, as expected (a restore against the exact recorded Git SHA should not need to run migrate)."
  else
    log_error "No django_migrations table found -- this does not look like a valid IsadoraAir database dump."
    exit 1
  fi

  # ---- 7. An update the archive still lists as running (r0192) -----------
  OPERATION="ending an update job that came with the archive"
  settle_inherited_update_job
  restore_ledger_record "30-postgresql"
  log_info "30-postgresql: PASS"
else
  log_plan "extract database.dump to a temp file, then: pg_restore -h $DB_HOST -p $DB_PORT -U $DB_USER -d $RESTORE_DB_NAME --no-owner <dump>"
  log_plan "verify table count > 0 and django_migrations exists via direct psql query"
  log_plan "end an update job the archive still lists as running, unless this machine's own updater has a record of it"
  log_info "30-postgresql: PLAN complete"
fi
