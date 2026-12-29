#!/usr/bin/env bash
# IsadoraAir backup — replaces the old backup_izzy.sh, which predated the
# current Django rewrite (2 of its 3 source paths, /etc/isadoraair and
# /home/jreed/isadoraair-dev, no longer exist) and never dumped the
# database at all — meaningless for a project that now stores everything
# that matters (Track/Category/Rotation/Playlist/ScheduleBlock/RBDSConfig/
# MonitorCheck/...) in PostgreSQL rather than flat files.
#
# What this backs up, into one timestamped tar.gz:
#   - A full pg_dump (custom format) of the database.
#   - The application tree: code, .env, media/ (UI Theme logos etc.) —
#     everything except what's regenerable (venv/, staticfiles/,
#     __pycache__/), redundant with GitHub (.git/), or a stray local
#     .env.bak/.env.lock working file (see the 2026-08-12 note below --
#     .env itself is still fully included, just not its ad hoc editor/
#     lock-file siblings).
#   - The LIVE nginx site config and shared snippet, and the LIVE systemd
#     unit files for the core services — see the 2026-08-12 note below for
#     why these are captured live rather than assumed to match deploy/'s
#     reference copies.
#   - StereoTool's .sts processing profile(s), if present (NOT the
#     StereoTool binaries/license themselves — those are externally
#     reprovisioned, see docs/DISASTER_RECOVERY.md).
#   - Small, operator-created /srv/isadoraair content (FX Cart audio,
#     voicetracks) and royalty/SoundExchange report filings, if present.
#   - The iPortal production-media store's DURABLE part: only
#     PRODUCTION_MEDIA_ROOT/media/ (default
#     /srv/isadoraair/production-media/media/), via
#     deploy/stage_production_media.sh. incoming/ (partial uploads), work/
#     (scratch) and locks/ are transient and are never backed up.
#   - If configured (BACKUP_RECOVERY_AGE_RECIPIENT/_FILE): age-encrypted
#     copies of ~/.iasboxbu.cred, ~/.syndicated_ingest.cred,
#     ~/.ogremote_ingest.cred, and secret-bearing ~/.stereo_tool.rc,
#     under recovery-credentials/*.age — see the 2026-08-18 and DR-11/12
#     notes below and deploy/encrypt_recovery_credentials.sh.
#     Disabled by default; never included in plaintext either way.
#   - The station's CURRENT Runtime Foundation E7 disaster-recovery
#     payload (an offline-capable copy of the E3 Kokoro/Piper TTS bundle
#     and/or E4 native fdkaac source material), under runtime-recovery/
#     -- see the 2026-08-29 note below and docs/RUNTIME_BACKUP_PAYLOAD.md.
#     Included only if a current payload has been explicitly prepared
#     and activated on this host (isadoraair.runtime_recovery /
#     manage.py prepare_runtime_recovery_payload --activate); this step
#     never builds, downloads, or acquires anything itself -- it only
#     validates and copies an already-prepared, already-validated local
#     payload. As of r0046, a normal run REQUIRES this payload to
#     positively contain every component this station's CURRENT
#     configuration automatically needs (kokoro/piper/fdkaac derived from
#     isadoraair.runtime_requirements, protected_updater from an
#     independent product/deployment rule) -- see the 2026-09-08 note
#     below. A station whose automatic policy needs nothing (no TTS
#     voices selected, no AAC/HE-AAC encoder, and -- on some future,
#     non-Phase-D deployment -- no protected_updater requirement either)
#     still runs exactly as before Runtime Foundation E7B existed.
#
# Deliberately excluded — see docs/DISASTER_RECOVERY.md for the full,
# explicit policy this was derived from:
#   - /srv/isadoraair/music (717+ GB, not this box's only copy; storage
#     resilience for the library itself is a separate future task, not
#     part of this application/config/database backup)
#   - /srv/isadoraair/waveforms (regenerable via `manage.py analyze_tracks`)
#   - /srv/isadoraair/aircheck, rip_staging (high-growth/transient — own
#     retention policy, not core DR state)
#   - /srv/isadoraair/mitd_artbell and similar large syndicated-show
#     staging trees (own future sizing decision, not small/medium state)
#
# 2026-08-12 disaster-recovery Phase 2: this script itself used to exist
# ONLY on the host (~/bin/backup_isadoraair.sh), absent from the repo
# entirely — a real DR gap, since losing the host meant losing the
# backup mechanism's own source alongside everything it was protecting.
# This repo copy is now the authoritative implementation. Also closes two
# concrete Phase-1-audit gaps:
#   - nginx: the OLD version of this script backed up
#     /etc/nginx/sites-available/isadoraair, which had silently diverged
#     from the file actually serving traffic,
#     /etc/nginx/sites-enabled/isadoraair (a plain file, not the symlink
#     Debian's convention assumes — see deploy/README.md's "One
#     authoritative nginx config" note). Phase 2 reconciled the live host
#     so sites-enabled is a real symlink to sites-available again, making
#     sites-available correct to back up — this script now also grabs the
#     shared snippets/isadoraair-locations.conf it `include`s, which
#     wasn't backed up at all before.
#   - StereoTool's .sts processing profile (station-specific on-air EQ/
#     loudness/AESMPX tuning) wasn't backed up at all before.
#
# 2026-08-12 follow-up: a DRY_RUN validation pass surfaced that the app
# archive step also swept up two pre-existing, untracked project-root
# files alongside the intended .env -- .env.bak (a stale hand-made copy,
# itself holding real secrets) and .env.lock (a lock file, not
# configuration). Neither is anything a restore needs; .env itself is
# still fully included. Both are now excluded explicitly.
#
# 2026-08-17 disaster-recovery Phase 4.5: the intended follow-up above
# has happened -- production's isadoraair-backup.service now runs THIS
# file directly (ExecStart=/opt/isadoraair/deploy/backup_isadoraair.sh,
# confirmed live). What Phase 4.5 actually found and fixed was that
# deploy/isadoraair-backup.service's own repo TEMPLATE had not been
# updated to match -- it still pointed at the old @@ISA_HOME@@/bin/
# path, meaning a fresh install rendering that template would install a
# unit pointing at a script the restore tooling never creates. See
# docs/DISASTER_RECOVERY.md's "Known deployment follow-up, resolved"
# section for the full history.
#
# 2026-08-18 disaster-recovery Phase 4.5 final follow-up: encrypted
# preservation of the three companion-project credential files
# (~/.iasboxbu.cred, ~/.syndicated_ingest.cred, ~/.ogremote_ingest.cred)
# that were previously deliberately excluded entirely (see "Secrets NOT
# included" in the manifest below). These now get an age-encrypted copy
# under recovery-credentials/*.age in the archive -- see
# deploy/encrypt_recovery_credentials.sh (the standalone helper this
# script calls for the actual encryption) for the full security model.
# In short: only a PUBLIC age recipient is ever configured on this host
# (BACKUP_RECOVERY_AGE_RECIPIENT/_FILE below); the matching PRIVATE key
# is never generated or stored here, so compromising this host or any
# backup archive it produces does not grant decryption capability.
# Disabled by default (neither env var set) -- a fresh generic install
# backs up exactly as before, with no new failure mode, until an
# operator deliberately opts in. Once opted in, failure is closed: see
# encrypt_recovery_credentials.sh's own header for the exact conditions
# that abort this backup before any upload. See
# docs/DISASTER_RECOVERY_RESTORE.md's "Encrypted recovery-credential
# preservation" section for the full operator-facing design and the
# manual decrypt-on-restore procedure (deliberately NOT automated here
# -- the private key must never be handled by anything running on this
# host).
#
# 2026-08-29 Runtime Foundation E7B: this is what makes the archive
# "backup v3" -- it can now carry a self-contained, offline-capable
# runtime recovery payload (Runtime Foundation E7A's own
# isadoraair.runtime_recovery contract: an E3 TTS bundle and/or E4
# native fdkaac source material) rather than requiring a restore to
# reconstruct Kokoro/Piper/fdkaac from the internet by hand. This
# script never builds or acquires that payload itself -- acquisition
# (isadoraair.runtime_recovery.RuntimeRecoveryBuilder, an explicit,
# operator-run `manage.py prepare_runtime_recovery_payload --apply`
# then `--activate`) stays a deliberately separate, out-of-band step;
# this script only validates the CURRENT already-prepared payload
# (manage.py validate_runtime_recovery_payload --current, the same
# read-only Python API a restore will later call) and, if it validates
# cleanly, copies it into the archive verbatim. See
# docs/RUNTIME_BACKUP_PAYLOAD.md for the full contract and the
# RECOVERY_PAYLOAD_ROOT / BACKUP_REQUIRED_RECOVERY_COMPONENTS env vars
# this step reads (both documented at their point of use below).
#
# 2026-09-08 (r0046) automatic required-component policy: before this,
# BACKUP_REQUIRED_RECOVERY_COMPONENTS was empty/unset by default, so a
# normal scheduled backup on a fully configured production station could
# still legally produce a legacy_non_self_contained archive -- nothing
# forced an operator to remember to set it. This depended on an
# operator-memory step that r0029 (see docs/DISASTER_RECOVERY_STATUS.md)
# made unnecessary: before r0029, WebRequestConfig/RoadConditionsConfiguration
# could synthesize via a hardcoded historical Kokoro binary that bypassed
# StationTTSVoice, so isadoraair.runtime_requirements couldn't see that
# demand; r0029 removed that bypass outright, so this station's real
# Kokoro/Piper/fdkaac demand is now always fully visible to it. This
# script therefore now calls `validate_runtime_recovery_payload
# --require-current-station-policy` by default (see
# isadoraair.runtime_recovery.resolve_automatic_recovery_policy) --
# derived directly from that same, now-complete authority, plus an
# independent protected_updater product/deployment rule that is NEVER
# inferred from the payload's own (possibly corrupted/missing) state.
# BACKUP_REQUIRED_RECOVERY_COMPONENTS remains available as a deliberate
# advanced/test override (an explicit list takes over completely instead
# of the automatic policy) -- see that variable's own comment below.
#
# Pushes the result via SFTP to a remote target configured in
# ~/.iasboxbu.cred (BAK_HOST, BAK_USER, BAK_PORT, BAK_PATH, BAK_PASS) —
# never hardcoded here; this file has no station-specific secrets in it.
#
# Also prunes remote isadoraair-backup-*.tar.gz files older than
# RETENTION_DAYS -- the date is parsed from the filename itself
# (YYYYMMDD, set at upload time), not the remote server's `ls -l` date
# column, which is formatted inconsistently across year boundaries
# ("Nov 20  2025" vs "Jul  8 02:20") and isn't reliably parseable.
#
# Real bug hit and fixed during original setup: opening two sftp sessions
# back-to-back (one to upload, a second right after to prune) got the
# second one "Connection reset" by this specific remote host, confirmed
# live -- the delete never ran. Fixed by listing the remote directory
# FIRST (before the slow pg_dump/tar work, giving the connections natural
# spacing) and combining the upload + all prune deletes into ONE final
# sftp session, plus a retry wrapper for general resilience against
# transient connection drops.
#
# DRY_RUN=1 (env var): builds the full archive from real production
# source paths exactly as normal, but skips ~/.iasboxbu.cred entirely and
# never opens an SFTP connection -- no remote listing, no upload, no
# prune. The finished archive is left at its local path (printed at the
# end) instead of being deleted, for exactly the kind of local
# tar -tzf/MANIFEST.txt verification pass this was added for. Nothing
# else about the archive-building logic changes -- this exercises the
# real backup path, not a separate one. Per the same contract, DRY_RUN
# also never writes/updates a backup-assurance receipt (see the
# 2026-09-10 note below) -- a dry run must never be mistaken for a real
# attempt by Monitoring or the weekly round-trip verifier.
#
# 2026-09-10 (r0060) Phase 6 recurring disaster-recovery assurance:
#   - `isadoraair/backup_assurance.py` (stdlib-only) now records a
#     durable, nonsecret "running" receipt near startup and updates it
#     to "success"/"failed" on exit -- see the ATTEMPT_ID/finalize trap
#     below. A separate, richer last-success.json receipt is written
#     ONLY after the real SFTP .partial -> final rename and same-session
#     pruning have actually completed. Both live under
#     $HOME/.local/state/isadoraair/backup-assurance (mode 0700 dir,
#     0600 files) -- see that module's own docstring for the exact
#     schemas and the security invariants (no secrets, no raw `git
#     status` output, no dirty filenames, ever).
#   - Git cleanliness (exact HEAD, branch-or-detached, dirty true/false/
#     unknown) is now captured once per run and recorded both in
#     MANIFEST.txt and in the receipts above -- a dirty checkout does
#     NOT abort the backup (the DB/config/media backup is still
#     valuable), but see docs/DISASTER_RECOVERY_STATUS.md's Phase 6
#     section: a dirty backup is not eligible to become the canonical
#     sealed recovery authority, and Monitoring surfaces it as WARNING.
#   - After `pg_dump -Fc` succeeds, `pg_restore --list` is now run
#     against the fresh database.dump (read-only, no DB connection) to
#     prove the catalog is actually readable before anything is
#     uploaded -- see the "Verifying database dump catalog" step below.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ASSURANCE_MODULE="$SCRIPT_DIR/../isadoraair/backup_assurance.py"

# Version of this Git-owned backup implementation. Archive format is
# classified separately in runtime-recovery-archive.json: this script
# can produce a legacy/non-self-contained 2.1.0 archive before a station
# deliberately activates a policy-satisfying payload, or a self-contained
# 3.0.0 archive after it does. The implementation version must never
# ambiguously stand in for both archive classes. 2.1.0 added the optional
# recovery-credentials/*.age directory (additive, backward compatible --
# an archive with encryption disabled or absent is still a fully valid
# 2.0.0-shaped backup in every other respect). 3.0.0: added the optional
# runtime-recovery/ Runtime Foundation E7 disaster-recovery payload --
# a MAJOR implementation bump, because this enables closing the
# "restore has to reconstruct Kokoro/Piper/fdkaac from the internet by
# hand" DR gap this whole backup mechanism exists for; restore tooling
# classifies an archive without a policy-satisfying runtime-recovery/
# payload as legacy format 2.1.0, never as self-contained v3 -- see
# docs/RUNTIME_BACKUP_PAYLOAD.md's "Backward compatibility" section.
# 3.2.0 (r0060, Phase 6): adds the pg_restore --list catalog readability
# check (before upload), git-cleanliness capture in MANIFEST.txt, and
# durable backup-assurance receipts (isadoraair/backup_assurance.py) --
# all additive to the archive's own on-disk shape (no new top-level
# member, no MANIFEST.txt line removed), so this does NOT change
# ARCHIVE class/format at all -- deploy/restore/inspect_backup.sh keeps
# reading a pre-3.2.0 archive exactly as before (the new manifest lines
# are simply absent, treated as WARN/not-applicable, never FAIL).
# 3.3.0 (DR-10): adds non-secret Stereo Tool external-runtime provenance.
# This is additive archive metadata only; it does NOT bundle the proprietary
# processor binary or plaintext runtime state and does not change the Runtime
# Foundation recovery archive class/format.
# 3.4.0 (DR-11/DR-12): preserves secret-bearing ~/.stereo_tool.rc through
# the existing public-key age recovery pipeline. Plaintext remains forbidden;
# only recovery-credentials/stereotool_state.cred.age may enter the archive.
# 3.5.0: recovery/ (code bundles, one-command restore) and station-state/
# (own units, enabled list, crontab, companions' histories).
SCRIPT_VERSION="3.5.0"

# See the DRY_RUN note in the header comment above.
DRY_RUN="${DRY_RUN:-0}"

RETENTION_DAYS=30
SFTP_RETRIES=3
SFTP_RETRY_DELAY=5

CONFIG_FILE="$HOME/.iasboxbu.cred"
# Env-overridable, defaulting to the same /opt/isadoraair convention
# deploy/'s own systemd units use (see deploy/README.md's ISA_ROOT) --
# this script isn't sed-rendered by the install loop like the *.service/
# *.timer/*.conf files, so it takes its one station-specific path as a
# plain shell default instead.
PROJECT_DIR="${PROJECT_DIR:-/opt/isadoraair}"
STEREOTOOL_DIR="${STEREOTOOL_DIR:-$HOME/stereotool}"
STEREOTOOL_RC="${STEREOTOOL_RC:-$HOME/.stereo_tool.rc}"
# Runtime Foundation E7B -- see the 2026-08-29/2026-09-08 header notes
# above and docs/RUNTIME_BACKUP_PAYLOAD.md. RECOVERY_PAYLOAD_ROOT is
# WHERE to look for the station's current, already-prepared-and-activated
# recovery payload (never created or written to by this script -- see
# isadoraair.runtime_recovery.resolve_current_recovery_payload_root).
#
# BACKUP_REQUIRED_RECOVERY_COMPONENTS is empty/unset by default. A
# normal scheduled backup with NO special environment override (the
# expected production configuration as of r0046) instead uses the
# AUTOMATIC policy: --require-current-station-policy derives which
# components (kokoro/piper/native_fdkaac/protected_updater) this
# station's CURRENT configuration and product architecture actually
# need, directly from isadoraair.runtime_recovery
# .resolve_automatic_recovery_policy -- no operator memory required, and
# it fails closed (aborts before upload) rather than ever silently
# downgrading to legacy_non_self_contained. Setting
# BACKUP_REQUIRED_RECOVERY_COMPONENTS to a non-empty comma-separated list
# (drawn from isadoraair.runtime_recovery.RECOVERY_POLICY_COMPONENT_NAMES)
# is a deliberate advanced/test override: it replaces the automatic
# policy entirely with that explicit list instead (e.g. for a sandbox/CI
# run where the automatic policy's own live-database dependency isn't
# available, or to deliberately pin a narrower/wider set than the
# station's real current configuration would produce).
RECOVERY_PAYLOAD_ROOT="${RECOVERY_PAYLOAD_ROOT:-/var/lib/isadoraair/runtime-recovery}"
BACKUP_REQUIRED_RECOVERY_COMPONENTS="${BACKUP_REQUIRED_RECOVERY_COMPONENTS:-}"
STAMP=$(date +%Y%m%d-%H%M%S)
WORKDIR="/tmp/isadoraair-backup-${STAMP}"
TMP_TAR="/tmp/isadoraair-backup-${STAMP}.tar.gz"
REMOTE_FILE="isadoraair-backup-${STAMP}.tar.gz"
# Uploaded under this name first, then server-side `rename`d to
# REMOTE_FILE only once the transfer has fully succeeded -- so a
# connection drop mid-upload can never leave a truncated file sitting
# under the same name a real, valid backup would use. See the upload
# step below.
REMOTE_PARTIAL="${REMOTE_FILE}.partial"

cleanup() {
  rm -rf "$WORKDIR"
  # DRY_RUN keeps the finished archive on disk for inspection instead of
  # deleting it here -- its path is printed explicitly near the end of
  # the script either way, so this is the ONLY place that decides
  # whether it survives, never an accident of forgetting to clean up.
  if [ "$DRY_RUN" != "1" ]; then
    rm -f "$TMP_TAR"
  fi
}

# r0060 Phase 6: bounded, nonsecret backup-assurance receipt bookkeeping.
# ATTEMPT_ID is set once attempt-start below has run; CURRENT_STAGE is
# updated at each major step so a failure receipt names roughly where
# things went wrong (never a stderr excerpt, never a filename -- see
# isadoraair/backup_assurance.py's own docstring for why). ATTEMPT_ID
# stays empty under DRY_RUN=1, so the finalize trap below never touches
# a receipt in that mode -- this is the ONLY gate that matters for the
# "DRY_RUN must not mutate assurance state" contract, deliberately
# simpler than also threading --dry-run through every call.
ATTEMPT_ID=""
CURRENT_STAGE="starting"

# The exit-code capture as the trap's OWN FIRST statement matters: any
# command run later inside this trap (including the backup_assurance.py
# CLI calls) would otherwise silently overwrite $? by the time the
# script actually exits, turning e.g. a real exit 1 failure into exit 0
# just because the LAST thing the trap happened to run succeeded. This
# preserves the script's original exit code unconditionally -- receipt-
# writing failure must never hide it (see the module's own docstring).
finalize() {
  local exit_code=$?
  if [ "$DRY_RUN" != "1" ] && [ -n "$ATTEMPT_ID" ]; then
    if [ "$exit_code" -eq 0 ]; then
      python3 "$ASSURANCE_MODULE" attempt-finish \
        --attempt-id "$ATTEMPT_ID" --outcome success --stage complete \
        >/dev/null 2>&1 || echo "Warning: failed to record backup-assurance success receipt (backup itself succeeded)." >&2
    else
      python3 "$ASSURANCE_MODULE" attempt-finish \
        --attempt-id "$ATTEMPT_ID" --outcome failed --stage "$CURRENT_STAGE" --exit-code "$exit_code" \
        >/dev/null 2>&1 || echo "Warning: failed to record backup-assurance failure receipt (original failure preserved below)." >&2
    fi
  fi
  cleanup
  exit "$exit_code"
}
trap finalize EXIT

if [ "$DRY_RUN" = "1" ]; then
  echo "DRY_RUN=1: skipping ${CONFIG_FILE} entirely -- no SFTP connection will be opened (no remote listing, no upload, no prune)."
  BAK_HOST="(dry-run, not used)"
  BAK_PATH="(dry-run, not used)"
else
  if [ ! -f "$CONFIG_FILE" ]; then
    echo "Error: credential file $CONFIG_FILE not found." >&2
    echo "Create it with BAK_HOST, BAK_USER, BAK_PORT, BAK_PATH, BAK_PASS." >&2
    exit 1
  fi
  # shellcheck disable=SC1090
  . "$CONFIG_FILE"
  : "${BAK_HOST:?BAK_HOST not set in $CONFIG_FILE}"
  : "${BAK_USER:?BAK_USER not set in $CONFIG_FILE}"
  : "${BAK_PATH:?BAK_PATH not set in $CONFIG_FILE}"
  : "${BAK_PASS:?BAK_PASS not set in $CONFIG_FILE}"
  BAK_PORT="${BAK_PORT:-22}"
  export SSHPASS="$BAK_PASS"

  if ! command -v sshpass >/dev/null 2>&1; then
    echo "Error: sshpass is not installed. Install with: sudo apt install sshpass" >&2
    exit 1
  fi
fi
if ! command -v pg_dump >/dev/null 2>&1; then
  echo "Error: pg_dump is not installed (postgresql-client)." >&2
  exit 1
fi
if ! command -v pg_restore >/dev/null 2>&1; then
  echo "Error: pg_restore is not installed (postgresql-client) -- required to verify the database dump's catalog is readable before upload (r0060 Phase 6)." >&2
  exit 1
fi
if ! command -v flock >/dev/null 2>&1; then
  echo "Error: flock is not installed (util-linux)." >&2
  exit 1
fi

# r0191: never while an update changes the application or the database. The
# protected updater makes the lock file (root-owned; reading it is enough to
# lock it), writes the hold, and then looks whether the lock is taken. This
# script takes the lock first and looks at the hold afterwards, so in whichever
# order the two meet, one of them sees the other. FD 8 stays open to the end.
#
# With a protected updater on this host the lock is required: a backup that the
# updater cannot see must not begin. The updater makes the file when it starts,
# before it accepts anything, and never replaces it. Without its folder and its
# configuration there is no protected updater here, and nothing to exclude.
UPDATER_STATE="${UPDATER_STATE:-/var/lib/isadoraair-updater}"
UPDATER_CONFIG="${UPDATER_CONFIG:-/etc/isadoraair/updater-bootstrap.json}"
UPDATER_OWNER="${UPDATER_OWNER:-0}"
updater_refuses() {
  echo "$1 Nothing was started." >&2
  exit 75
}
updater_lock_unusable() {
  updater_refuses "Error: $UPDATER_STATE/backup.lock $1, so an update could not see this backup. The protected updater makes the file when it starts (systemctl status updater-bootstrapd); see docs/UPDATE_CENTER.md."
}
if [ -e "$UPDATER_STATE" ] || [ -L "$UPDATER_STATE" ] || [ -e "$UPDATER_CONFIG" ] || [ -L "$UPDATER_CONFIG" ]; then
  if [ -e "$UPDATER_STATE" ] && { [ ! -d "$UPDATER_STATE" ] || [ ! -x "$UPDATER_STATE" ]; }; then
    updater_refuses "Error: cannot see whether an update is running ($UPDATER_STATE)."
  fi
  UPDATER_LOCK="$UPDATER_STATE/backup.lock"
  if [ -L "$UPDATER_LOCK" ] || { [ -e "$UPDATER_LOCK" ] && [ ! -f "$UPDATER_LOCK" ]; }; then
    updater_lock_unusable "is not a regular file"
  elif [ ! -e "$UPDATER_LOCK" ]; then
    updater_lock_unusable "is missing"
  elif [ ! -r "$UPDATER_LOCK" ]; then
    updater_lock_unusable "cannot be read"
  fi
  exec 8<"$UPDATER_LOCK"
  read -r UPDATER_LOCK_UID UPDATER_LOCK_MODE UPDATER_LOCK_LINKS < <(stat -L -c '%u %a %h' "/proc/$$/fd/8")
  if [ "$UPDATER_LOCK_UID" != "$UPDATER_OWNER" ] || [ "$UPDATER_LOCK_LINKS" != 1 ] || (( 8#$UPDATER_LOCK_MODE & 8#022 )); then
    updater_lock_unusable "is not the protected file it should be"
  fi
  if ! flock --exclusive --wait 10 8; then
    updater_refuses "Another backup is running."
  fi
  if [ "$(stat -c '%d:%i' "$UPDATER_LOCK" 2>/dev/null)" != "$(stat -L -c '%d:%i' "/proc/$$/fd/8")" ]; then
    updater_lock_unusable "was replaced"
  fi
  if [ -e "$UPDATER_STATE/backup.hold" ] || [ -L "$UPDATER_STATE/backup.hold" ]; then
    updater_refuses "An update holds backups, or they wait for a new recovery payload (see the Update Center). The scheduled backup follows by itself."
  fi
fi

ENV_FILE="$PROJECT_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
  echo "Error: $ENV_FILE not found -- can't read DB credentials." >&2
  exit 1
fi

# r0059 coordinated database-credential rotation: this is the one shared
# maintenance lock used by the .env writer, the explicit rotation command,
# formal backup, and supported Update Center admission. Backup holds a shared
# lease from before it reads DB credentials until process exit; rotation takes
# the same inode exclusively. FD 9 remains open for the script lifetime.
DB_MAINTENANCE_LOCK="${ENV_FILE}.lock"
exec 9>>"$DB_MAINTENANCE_LOCK"
chmod 600 "$DB_MAINTENANCE_LOCK"
if ! flock --shared --wait 1800 9; then
  echo "Error: timed out waiting for the database maintenance lock." >&2
  exit 1
fi
DB_ROTATION_PENDING="${ENV_FILE}.rotation-pending"
if [ -e "$DB_ROTATION_PENDING" ] || [ -L "$DB_ROTATION_PENDING" ]; then
  echo "Error: database credential recovery is pending; backup is blocked." >&2
  exit 1
fi

# Needed for the Runtime Foundation E7B recovery-payload validation step
# below (manage.py validate_runtime_recovery_payload) -- checked here,
# early, alongside this script's other prerequisite checks, rather than
# failing deep into the run after the database dump/app archive work.
APP_VENV_PYTHON="$PROJECT_DIR/venv/bin/python"
if [ ! -x "$APP_VENV_PYTHON" ]; then
  echo "Error: $APP_VENV_PYTHON not found or not executable -- needed to validate the Runtime Foundation E7 recovery payload." >&2
  exit 1
fi

# Runs an sftp batch script (read from stdin), retrying on failure --
# a real connection-reset was observed on this remote host when opening
# a second session immediately after a first one, so this isn't just
# theoretical hardening.
sftp_run() {
  local batch attempt=1
  batch="$(cat)"
  while true; do
    if output=$(sshpass -e sftp -P "$BAK_PORT" "${BAK_USER}@${BAK_HOST}" <<< "$batch" 2>&1); then
      printf '%s\n' "$output"
      return 0
    fi
    if [ "$attempt" -ge "$SFTP_RETRIES" ]; then
      printf '%s\n' "$output" >&2
      return 1
    fi
    echo "  sftp attempt ${attempt} failed, retrying in ${SFTP_RETRY_DELAY}s..." >&2
    attempt=$((attempt + 1))
    sleep "$SFTP_RETRY_DELAY"
  done
}

# Small, safe extraction of one field from a small trusted JSON blob
# this script itself just produced (validate_runtime_recovery_payload's
# --json output, or isadoraair/backup_assurance.py's git-state output)
# -- pure stdlib json, no eval, never passed anything the script didn't
# just generate itself.
recovery_json_get() {
  python3 -c "
import json, sys
data = json.loads(sys.argv[1])
for key in sys.argv[2].split('.'):
    data = (data or {}).get(key) if isinstance(data, dict) else None
if isinstance(data, list):
    print(','.join(str(x) for x in data))
elif data is None:
    print('')
else:
    print(data)
" "$1" "$2"
}

# Normalizes a Python-JSON-derived True/False/"" string (as
# recovery_json_get prints it) to the lowercase true/false/unknown
# tokens isadoraair/backup_assurance.py's CLI expects everywhere a
# tri-state git/validation flag is passed.
tribool_str() {
  case "$1" in
    True|true) echo "true" ;;
    False|false) echo "false" ;;
    *) echo "unknown" ;;
  esac
}

mkdir -p "$WORKDIR"

echo "IsadoraAir backup starting (script v${SCRIPT_VERSION})..."
echo "  Host:   ${BAK_HOST}"
echo "  Remote: ${BAK_PATH}"
echo

# r0060 Phase 6: one git-cleanliness read for the whole run, shared by
# MANIFEST.txt below and every backup-assurance receipt -- never
# recomputed mid-run (the working tree can't meaningfully change during
# this script's own execution, but reading it once keeps the manifest
# and the receipts from ever disagreeing with each other). Only the
# derived sha/branch/detached/dirty fields are ever kept -- see
# collect_git_state()'s own docstring for why raw `git status` output
# is never captured here at all.
GIT_STATE_JSON=$(python3 "$ASSURANCE_MODULE" git-state --repo-root "$PROJECT_DIR")
GIT_SHA_RAW=$(recovery_json_get "$GIT_STATE_JSON" sha)
GIT_BRANCH_RAW=$(recovery_json_get "$GIT_STATE_JSON" branch)
GIT_DETACHED_DISPLAY=$(tribool_str "$(recovery_json_get "$GIT_STATE_JSON" detached)")
GIT_DIRTY_DISPLAY=$(tribool_str "$(recovery_json_get "$GIT_STATE_JSON" dirty)")
GIT_SHA="${GIT_SHA_RAW:-unknown}"
GIT_BRANCH_DISPLAY="${GIT_BRANCH_RAW:-(detached or unknown)}"
if [ "$GIT_DIRTY_DISPLAY" = "true" ]; then
  echo "Warning: production checkout has uncommitted changes -- this backup will be recorded as a DIRTY backup. It is still a fully valid operational backup, but is NOT eligible to become the canonical sealed recovery authority (see docs/DISASTER_RECOVERY_STATUS.md)."
  echo
fi

if [ "$DRY_RUN" != "1" ]; then
  ATTEMPT_ID=$(python3 "$ASSURANCE_MODULE" attempt-start --stage "$CURRENT_STAGE" \
    --git-sha "$GIT_SHA_RAW" --git-branch "$GIT_BRANCH_RAW" \
    --git-detached "$GIT_DETACHED_DISPLAY" --git-dirty "$GIT_DIRTY_DISPLAY") || ATTEMPT_ID=""
  if [ -z "$ATTEMPT_ID" ]; then
    echo "Warning: could not record a backup-assurance 'running' receipt -- continuing with the backup itself." >&2
  fi
fi

TO_DELETE=()
if [ "$DRY_RUN" = "1" ]; then
  echo "DRY_RUN=1: skipping remote retention listing."
  echo
else
  # Listed up front, before the slower dump/tar work below, so this
  # connection is naturally spaced apart from the combined upload+prune
  # session at the end rather than opening two sftp sessions back-to-back.
  echo "Checking for backups older than ${RETENTION_DAYS} days to prune..."
  CUTOFF=$(date -d "${RETENTION_DAYS} days ago" +%Y%m%d)
  REMOTE_LISTING=$(sftp_run <<EOF
cd ${BAK_PATH}
ls -1 isadoraair-backup-*.tar.gz
bye
EOF
  )

  while IFS= read -r name; do
    # Only match our own naming pattern -- anything else on the remote
    # (there's no reason there would be, but this is a delete path) is
    # left alone rather than guessed at. Also never matches our own
    # *.partial staging name, so a leftover partial from a prior failed
    # run is never silently deleted here -- see the upload step for why
    # that's intentional (a human should notice and investigate it).
    if [[ "$name" =~ ^isadoraair-backup-([0-9]{8})-[0-9]{6}\.tar\.gz$ ]]; then
      file_date="${BASH_REMATCH[1]}"
      if [ "$file_date" -lt "$CUTOFF" ]; then
        TO_DELETE+=("$name")
      fi
    fi
  done <<< "$REMOTE_LISTING"

  if [ "${#TO_DELETE[@]}" -eq 0 ]; then
    echo "  Nothing older than ${RETENTION_DAYS} days."
  else
    echo "  Will prune ${#TO_DELETE[@]} backup(s):"
    printf '    %s\n' "${TO_DELETE[@]}"
  fi
  echo
fi

CURRENT_STAGE="pg_dump"
echo "Dumping PostgreSQL database..."
# Same DB_* values Django itself reads from .env via python-decouple --
# not duplicated in the cred file, so there's one source of truth for
# DB credentials.
DB_NAME=$(grep -E '^DB_NAME=' "$ENV_FILE" | head -1 | cut -d= -f2-)
DB_USER=$(grep -E '^DB_USER=' "$ENV_FILE" | head -1 | cut -d= -f2-)
DB_PASSWORD=$(grep -E '^DB_PASSWORD=' "$ENV_FILE" | head -1 | cut -d= -f2-)
# 2026-09-10 (r0060) bugfix: DB_HOST/DB_PORT are genuinely OPTIONAL --
# both have a real fallback default immediately below, matching
# Django's own decouple default for the same setting. Under this
# script's `set -o pipefail`, `grep ... | head -1 | cut ...` reports the
# PIPELINE's exit status as grep's own (1, "no match") whenever the key
# is absent from .env, even though head/cut both succeed -- which trips
# `set -e` and aborts the whole backup at this assignment, before the
# fallback on the next line ever runs. `|| true` restores the intended
# "absent means use the default" behavior. DB_NAME/DB_USER/DB_PASSWORD
# below are deliberately left as-is -- they are REQUIRED application
# configuration with their own explicit `:  "${VAR:?...}"` fail-closed
# guards a few lines down; this fix does not touch their semantics.
DB_HOST=$(grep -E '^DB_HOST=' "$ENV_FILE" | head -1 | cut -d= -f2- || true)
DB_PORT=$(grep -E '^DB_PORT=' "$ENV_FILE" | head -1 | cut -d= -f2- || true)
DB_HOST="${DB_HOST:-localhost}"
DB_PORT="${DB_PORT:-5432}"
: "${DB_NAME:?DB_NAME not found in $ENV_FILE}"
: "${DB_USER:?DB_USER not found in $ENV_FILE}"

PGPASSWORD="$DB_PASSWORD" pg_dump -Fc \
  -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" "$DB_NAME" \
  -f "$WORKDIR/database.dump"
# Belt-and-suspenders beyond `set -e`/pg_dump's own exit code: an empty
# or missing dump file must never silently pass as "the backup ran ok".
if [ ! -s "$WORKDIR/database.dump" ]; then
  echo "Error: database dump is empty or missing -- aborting before upload." >&2
  exit 1
fi
echo "  $(du -h "$WORKDIR/database.dump" | cut -f1) database dump"

# r0060 Phase 6, section C: recurring proof the dump's catalog is
# actually readable -- read-only (`--list` only reads the archive's own
# TOC, never connects to or mutates any database), bounded, and run
# BEFORE anything is uploaded so a corrupt/unreadable dump fails the
# backup closed rather than shipping a file that only LOOKS like a
# valid pg_dump -Fc archive (the existing PGDMP-magic check above is
# necessary but not sufficient -- it only proves the first 5 bytes are
# right).
CURRENT_STAGE="catalog_check"
echo "Verifying database dump catalog is readable (pg_restore --list)..."
if ! pg_restore --list "$WORKDIR/database.dump" > /dev/null; then
  echo "Error: pg_restore --list could not read the freshly-created database dump's catalog -- aborting before upload." >&2
  exit 1
fi
echo "  ok"

CURRENT_STAGE="app_archive"
echo "Archiving application tree (code, .env, media)..."
# -h/--dereference: PROJECT_DIR (/opt/isadoraair by convention) is itself
# a symlink to the real checkout. Without -h, tar does NOT follow a
# symlink passed as its own named argument -- it archives the symlink
# record itself (one tiny entry) and stops there, silently producing a
# ~4KB "app archive" containing no code, no .env, no media/. That's a
# successful exit code with `set -e`/`set -o pipefail` powerless to catch
# it, since tar itself never errors -- it just archived the wrong thing.
# Caught by the 2026-08-12 DRY_RUN validation pass; see
# isadoraair/tests/test_deploy_backup_script.py's symlink regression test.
tar -h -czf "$WORKDIR/app.tar.gz" \
  --exclude=".git" \
  --exclude="venv" \
  --exclude="__pycache__" \
  --exclude="*.pyc" \
  --exclude="staticfiles" \
  --exclude="$(basename "$PROJECT_DIR")/media/album_art_cache" \
  --exclude="$(basename "$PROJECT_DIR")/.env.bak" \
  --exclude="$(basename "$PROJECT_DIR")/.env.lock" \
  -C "$(dirname "$PROJECT_DIR")" "$(basename "$PROJECT_DIR")"
echo "  $(du -h "$WORKDIR/app.tar.gz" | cut -f1) app archive"

# Belt-and-suspenders beyond the -h flag above: confirm the archive we
# just built actually contains the application, not just a redigested
# symlink stub. manage.py is the single most load-bearing file possible
# to check for (its absence means literally nothing else here would
# work), .env is the specific thing a bare symlink-stub archive would
# have skipped that no other component of this backup captures elsewhere.
#
# Captured to a variable rather than piped straight into `grep -q`: under
# `set -o pipefail`, `grep -q` exiting the instant it finds a match sends
# tar a SIGPIPE on its next write, and pipefail reports THAT nonzero exit
# for the whole pipeline even though grep matched successfully -- a false
# abort, caught by this script's own DRY_RUN validation immediately after
# the -h fix above was first written.
APP_TAR_LISTING=$(tar -tzf "$WORKDIR/app.tar.gz")
if ! grep -qE "^$(basename "$PROJECT_DIR")/manage\.py$" <<< "$APP_TAR_LISTING"; then
  echo "Error: app.tar.gz is missing manage.py -- application tree was not captured. Aborting before upload." >&2
  exit 1
fi
if ! grep -qE "^$(basename "$PROJECT_DIR")/\.env$" <<< "$APP_TAR_LISTING"; then
  echo "Error: app.tar.gz is missing .env -- application tree was not captured. Aborting before upload." >&2
  exit 1
fi
# Mirror check for the 2026-08-12 follow-up exclusions: .env itself must
# be in, but its stray .env.bak/.env.lock siblings must stay out (the
# latter briefly leaked into every backup before the --exclude flags
# above were added).
if grep -qE "^$(basename "$PROJECT_DIR")/\.env\.(bak|lock)$" <<< "$APP_TAR_LISTING"; then
  echo "Error: app.tar.gz contains .env.bak or .env.lock -- exclude flags did not take effect. Aborting before upload." >&2
  exit 1
fi

CURRENT_STAGE="etc_live"
echo "Copying live nginx/systemd configs..."
mkdir -p "$WORKDIR/etc-live"
# sites-enabled/isadoraair MUST be a symlink to sites-available/isadoraair
# (see deploy/README.md's "One authoritative nginx config") -- that's
# exactly why sites-available is the correct, sufficient file to back up.
# If this ever becomes a plain file diverging from sites-enabled again,
# that split-brain is the bug to fix (on the host), not something to work
# around here.
[ -r /etc/nginx/sites-available/isadoraair ] && \
  cp /etc/nginx/sites-available/isadoraair "$WORKDIR/etc-live/isadoraair.nginx"
[ -r /etc/nginx/snippets/isadoraair-locations.conf ] && \
  cp /etc/nginx/snippets/isadoraair-locations.conf "$WORKDIR/etc-live/isadoraair-locations.conf"
for svc in isadoraair-gunicorn isadoraair-engine isadoraair-encoders isadoraair-monitoring isadoraair-rbds stereotool; do
  unit="/etc/systemd/system/${svc}.service"
  [ -r "$unit" ] && cp "$unit" "$WORKDIR/etc-live/"
done

CURRENT_STAGE="station_state"
echo "Collecting units, schedules and companion histories..."
export PROJECT_DIR                        # the same for the encrypted part, below
STATION_STATE_ARGS=(--output "$WORKDIR/station-state" --home "$HOME")
# What may hold a login is only in the encrypted part, written below. Without one it is left out, and named.
[ -z "${BACKUP_RECOVERY_AGE_RECIPIENT:-}${BACKUP_RECOVERY_AGE_RECIPIENT_FILE:-}" ] || STATION_STATE_ARGS+=(--encryption on)
[ "$DRY_RUN" = "1" ] || STATION_STATE_ARGS+=(--backup-host "$BAK_HOST" --backup-port "$BAK_PORT")
python3 "$SCRIPT_DIR/restore/station_state.py" collect "${STATION_STATE_ARGS[@]}"

CURRENT_STAGE="recovery_bundles"
echo "Embedding the code for a one-command restore..."
# A changed, missing or damaged repository must not cost the night's backup:
# the archive is then still complete for a restore with network access, and says so.
RECOVERY_BUNDLES_EXIT=0
RECOVERY_BUNDLES_OUTPUT=$(PROJECT_DIR="$PROJECT_DIR" "$SCRIPT_DIR/embed_recovery_bundles.sh" "$WORKDIR/recovery") || RECOVERY_BUNDLES_EXIT=$?
case "$RECOVERY_BUNDLES_EXIT" in
  0) RECOVERY_BUNDLES_LINE="yes" ;;
  3) RECOVERY_BUNDLES_LINE="no (${RECOVERY_BUNDLES_OUTPUT#REASON: })" ;;
  *) RECOVERY_BUNDLES_LINE="no (the code bundles could not be made, exit $RECOVERY_BUNDLES_EXIT)"
     echo "  WARNING: Git could not bundle one of the repositories; its message is above." >&2 ;;
esac
echo "  one-command restore: ${RECOVERY_BUNDLES_LINE}"

CURRENT_STAGE="stereotool"
echo "Copying StereoTool processing profile (.sts), if present..."
mkdir -p "$WORKDIR/stereotool"
STS_COUNT=0
if [ -d "$STEREOTOOL_DIR" ]; then
  while IFS= read -r -d '' sts; do
    cp -p "$sts" "$WORKDIR/stereotool/"
    STS_COUNT=$((STS_COUNT + 1))
  done < <(find "$STEREOTOOL_DIR" -maxdepth 1 -iname '*.sts' -print0)
fi
echo "  ${STS_COUNT} .sts profile(s)"

echo "Recording non-secret StereoTool external-runtime provenance..."
python3 "$SCRIPT_DIR/restore/stereotool_provenance.py" collect \
  --service-unit-file "$WORKDIR/etc-live/stereotool.service" \
  --service-unit-source-path "/etc/systemd/system/stereotool.service" \
  --profile-dir "$WORKDIR/stereotool" \
  --profile-source-root "$STEREOTOOL_DIR" \
  --runtime-state "$STEREOTOOL_RC" \
  --fallback-binary "$STEREOTOOL_DIR/stereo_tool_gui_64" \
  --output "$WORKDIR/stereotool/provenance.json"
echo "  provenance: stereotool/provenance.json"

CURRENT_STAGE="srv_content"
echo "Copying small operator-created station content (FX carts, voicetracks)..."
mkdir -p "$WORKDIR/srv-content"
for sub in carts voicetracks; do
  src="/srv/isadoraair/$sub"
  if [ -d "$src" ]; then
    cp -a "$src" "$WORKDIR/srv-content/$sub"
  fi
done
echo "  $(du -sh "$WORKDIR/srv-content" 2>/dev/null | cut -f1) of station content"

CURRENT_STAGE="production_media"
echo "Copying iPortal production media (durable media/ only)..."
# The root is resolved from .env by production/root_policy.py itself (the same
# last-assignment-wins parsing python-decouple uses at runtime, and the same
# safety policy) -- never by grep. A failing policy aborts the backup (set -e)
# rather than archiving the wrong tree. The helper names ONLY <root>/media as a
# copy source and re-checks the root -- see its header.
PRODUCTION_MEDIA_ROOT=$(python3 "$SCRIPT_DIR/../production/root_policy.py" check-env \
  --env-file "$ENV_FILE" --app-root "$PROJECT_DIR" --protected "$WORKDIR" --protected "$RECOVERY_PAYLOAD_ROOT")
"$SCRIPT_DIR/stage_production_media.sh" "$PRODUCTION_MEDIA_ROOT" "$WORKDIR/srv-content" \
  --protected "$PROJECT_DIR" --protected "$WORKDIR" --protected "$RECOVERY_PAYLOAD_ROOT"

CURRENT_STAGE="reports"
echo "Copying royalty/SoundExchange report filings, if present..."
# 2026-09-10 (r0060) bugfix: same `set -o pipefail` gotcha as the
# DB_HOST/DB_PORT fix above -- REPORTS_ROOT is genuinely optional (see
# the fallback default immediately below), so an absent grep match must
# not abort the whole backup here either.
REPORTS_DIR=$(grep -E '^REPORTS_ROOT=' "$ENV_FILE" | head -1 | cut -d= -f2- || true)
REPORTS_DIR="${REPORTS_DIR:-/var/lib/isadoraair/reports}"
if [ -d "$REPORTS_DIR" ]; then
  cp -a "$REPORTS_DIR" "$WORKDIR/reports"
  echo "  $(du -sh "$WORKDIR/reports" 2>/dev/null | cut -f1) of report filings"
else
  echo "  (none found at $REPORTS_DIR)"
fi

CURRENT_STAGE="runtime_recovery"
echo "Validating and including the current Runtime Foundation E7 recovery payload..."

# One human-readable "component: reason" line per required component's
# diagnostic reasons -- pure stdlib json, safe (component names and
# config-derived labels only, e.g. "enabled encoder 'FM' selects
# he_aac" -- never secrets; see resolve_automatic_recovery_policy's own
# docstring). Empty policy/reasons prints nothing.
recovery_json_get_reasons() {
  python3 -c "
import json, sys
data = json.loads(sys.argv[1]).get('policy') or {}
reasons = data.get('reasons') or {}
for name in sorted(reasons):
    for reason in reasons[name]:
        print(f'  {name}: {reason}')
" "$1"
}

# r0046: the automatic policy is the normal path -- an explicit
# BACKUP_REQUIRED_RECOVERY_COMPONENTS is a deliberate advanced/test
# override that replaces it entirely (see that variable's own comment
# above). Exactly one of the two is ever passed.
if [ -n "$BACKUP_REQUIRED_RECOVERY_COMPONENTS" ]; then
  RECOVERY_POLICY_MODE_ARGS=(--require-components "$BACKUP_REQUIRED_RECOVERY_COMPONENTS")
else
  RECOVERY_POLICY_MODE_ARGS=(--require-current-station-policy)
fi

set +e
RECOVERY_PAYLOAD_STATUS_JSON=$("$APP_VENV_PYTHON" "$PROJECT_DIR/manage.py" \
  validate_runtime_recovery_payload --base-root "$RECOVERY_PAYLOAD_ROOT" --current --json \
  "${RECOVERY_POLICY_MODE_ARGS[@]}")
RECOVERY_PAYLOAD_EXIT=$?
set -e

# What the (automatic or explicit) policy actually required is reported
# in the JSON output even on the NOT-CONFIGURED (exit 2) path -- read it
# here rather than re-deriving it from BACKUP_REQUIRED_RECOVERY_COMPONENTS,
# so the automatic policy's own resolution (never duplicated in Bash)
# is always the single source of truth for "is a policy actually active."
RECOVERY_PAYLOAD_POLICY_REQUIRED_PRECHECK=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" policy.required)

RECOVERY_PAYLOAD_INCLUDED=0
if [ "$RECOVERY_PAYLOAD_EXIT" -eq 2 ] && [ -z "$RECOVERY_PAYLOAD_POLICY_REQUIRED_PRECHECK" ]; then
  # Exit 2 = RecoveryPayloadNotConfiguredError specifically (never any
  # other failure), AND the active policy (automatic or explicit)
  # requires nothing at all -- Runtime Foundation E7B simply hasn't been
  # adopted on this host, and nothing says it must be. Same, unchanged
  # backup behavior as before Runtime Foundation E7 existed. Under the
  # r0046 automatic policy this is only possible for a station whose
  # current configuration needs no TTS voice and no AAC/HE-AAC encoder,
  # AND (on some future, non-Phase-D deployment) no protected_updater --
  # for a normal current production station this branch is unreachable.
  echo "  no current recovery payload is configured at ${RECOVERY_PAYLOAD_ROOT} -- Runtime Foundation E7B not yet adopted on this host. Continuing without runtime-recovery/ in this archive."
  RECOVERY_PAYLOAD_MANIFEST_BLOCK="Runtime recovery payload: not included (no current payload configured at ${RECOVERY_PAYLOAD_ROOT})"
elif [ "$RECOVERY_PAYLOAD_EXIT" -ne 0 ]; then
  # Every other failure is fatal, unconditionally -- exit 2 with a
  # required-components policy configured (the payload MUST exist),
  # exit 1 (found but invalid/tampered/stale/wrong-digest), or exit 1
  # for a configured-but-unsafe base_root/current pointer. A configured-
  # but-broken payload is never treated as "not yet adopted."
  echo "Error: Runtime Foundation E7 recovery payload validation failed -- aborting before upload rather than producing a backup that appears to carry a trustworthy runtime recovery payload when it does not." >&2
  echo "$RECOVERY_PAYLOAD_STATUS_JSON" >&2
  exit 1
else
  RECOVERY_PAYLOAD_RESOLVED_PATH=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" resolved_path)
  RECOVERY_PAYLOAD_ID=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" payload_id)
  RECOVERY_PAYLOAD_SCHEMA_VERSION=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" schema_version)
  RECOVERY_PAYLOAD_PRODUCT_DIGEST=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" product_contract_sha256)
  RECOVERY_PAYLOAD_TTS_STATE=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" components.tts.state)
  RECOVERY_PAYLOAD_NATIVE_STATE=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" components.native_fdkaac.state)
  RECOVERY_PAYLOAD_TTS_COMPONENTS=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" tts_components)
  RECOVERY_PAYLOAD_PIPER_FRESHNESS=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" piper_freshness.state)
  RECOVERY_PAYLOAD_POLICY_REQUIRED=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" policy.required)
  RECOVERY_PAYLOAD_POLICY_SATISFIED=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" policy.satisfied)
  RECOVERY_PAYLOAD_POLICY_SOURCE=$(recovery_json_get "$RECOVERY_PAYLOAD_STATUS_JSON" policy.source)
  RECOVERY_PAYLOAD_POLICY_REASONS=$(recovery_json_get_reasons "$RECOVERY_PAYLOAD_STATUS_JSON")

  mkdir -p "$WORKDIR/runtime-recovery"
  # r0041: this directory has no source item of its own to inherit a mode
  # from (unlike everything copied into it below), so a bare `mkdir -p`
  # leaves it at the umask-derived default -- 0775 under a permissive
  # umask (e.g. 002, as an interactive shell or a differently-configured
  # invoker might have), NOT the 0755 deploy/restore/
  # runtime_recovery_archive.py's trusted extractor requires. That exact
  # gap reached a real E8 run once (Stage 50 failure, r0040 acceptance):
  # this passed inspect_backup.sh and the E8 export's own integrity
  # checks, then failed for the first time at actual extraction. Fixed
  # here deterministically, independent of whatever umask is in effect --
  # never rely on ambient umask for a mode this archive's own restore
  # contract enforces exactly. Everything copied INTO this directory by
  # `cp -R` below already carries its own source mode (the trusted
  # payload's own 0755 dirs / 0644 files) unaffected by umask, since cp
  # only falls back to a umask-derived default for a destination with no
  # corresponding source item -- this directory is the only one that ever
  # has none.
  chmod 0755 "$WORKDIR/runtime-recovery"
  # The backup unit runs as the application account. The trusted source
  # remains administrator-owned 0755/0644 and is readable but not
  # writable. Do not attempt to preserve root ownership in the caller's
  # workdir; byte identity is re-proven on the copy immediately below.
  cp -R "$RECOVERY_PAYLOAD_RESOLVED_PATH/." "$WORKDIR/runtime-recovery/"

  # Belt-and-suspenders, matching the app.tar.gz manage.py/.env checks
  # above: re-validate the COPY actually inside the working directory
  # (a direct payload-path call, not --current) before trusting it goes
  # into the final archive -- proves the copy itself round-tripped
  # correctly, never just the original.
  if ! "$APP_VENV_PYTHON" "$PROJECT_DIR/manage.py" validate_runtime_recovery_payload "$WORKDIR/runtime-recovery" >/dev/null; then
    echo "Error: the copied runtime-recovery payload inside the backup working directory failed re-validation -- aborting before upload." >&2
    exit 1
  fi

  echo "  included: payload ${RECOVERY_PAYLOAD_ID} (tts=${RECOVERY_PAYLOAD_TTS_STATE} [${RECOVERY_PAYLOAD_TTS_COMPONENTS}], native_fdkaac=${RECOVERY_PAYLOAD_NATIVE_STATE})"
  RECOVERY_PAYLOAD_INCLUDED=1
  RECOVERY_PAYLOAD_MANIFEST_BLOCK="Runtime recovery payload: included
Runtime recovery payload ID: ${RECOVERY_PAYLOAD_ID}
Runtime recovery payload schema version: ${RECOVERY_PAYLOAD_SCHEMA_VERSION}
Runtime recovery product-contract digest: ${RECOVERY_PAYLOAD_PRODUCT_DIGEST}
Runtime recovery tts component: ${RECOVERY_PAYLOAD_TTS_STATE} (${RECOVERY_PAYLOAD_TTS_COMPONENTS})
Runtime recovery native fdkaac component: ${RECOVERY_PAYLOAD_NATIVE_STATE}
Runtime recovery Piper station-selection freshness: ${RECOVERY_PAYLOAD_PIPER_FRESHNESS}
Runtime recovery required-component policy source: ${RECOVERY_PAYLOAD_POLICY_SOURCE:-(none configured)}
Runtime recovery required-component policy: ${RECOVERY_PAYLOAD_POLICY_REQUIRED:-(none configured)}
Runtime recovery required-component policy satisfied: ${RECOVERY_PAYLOAD_POLICY_SATISFIED:-n/a}
Runtime recovery required-component policy reasons:
${RECOVERY_PAYLOAD_POLICY_REASONS:-  (none)}"
fi

# Only a payload satisfying a NON-EMPTY explicit policy earns archive
# format 3.0.0 / self_contained_v3. Before station adoption, this E7B-
# capable script keeps producing a clearly labelled legacy 2.1.0
# archive, preserving nightly-backup availability without overstating DR.
RECOVERY_ARCHIVE_METADATA_JSON=$(python3 "$SCRIPT_DIR/restore/runtime_recovery_archive.py" \
  write-metadata \
  --status-json "$RECOVERY_PAYLOAD_STATUS_JSON" \
  --script-version "$SCRIPT_VERSION" \
  --output "$WORKDIR/runtime-recovery-archive.json")
RECOVERY_ARCHIVE_FORMAT=$(recovery_json_get "$RECOVERY_ARCHIVE_METADATA_JSON" archive_format_version)
RECOVERY_ARCHIVE_CLASS=$(recovery_json_get "$RECOVERY_ARCHIVE_METADATA_JSON" recovery_class)
echo

CURRENT_STAGE="recovery_credentials"
echo "Encrypting recovery credentials (if configured)..."
# See deploy/encrypt_recovery_credentials.sh's own header for the full
# security model and failure policy. Run unconditionally (including under
# DRY_RUN) -- DRY_RUN's own contract is "no SFTP connection", not "skip
# every filesystem operation"; exercising this step locally under DRY_RUN
# is exactly how an operator proves the mechanism works before trusting it
# on a real nightly run. This step never touches ~/.iasboxbu.cred's SFTP
# credentials (BAK_HOST etc.) -- it only ever reads protected source-file
# bytes as opaque blobs to encrypt, including secret-bearing Stereo Tool
# runtime state, never parsing/using any value from those files.
RECOVERY_CRED_DIR="$WORKDIR/recovery-credentials"
RECOVERY_CRED_STATUS_OUTPUT=""
if ! RECOVERY_CRED_STATUS_OUTPUT=$(STATION_STATE_DIR="$WORKDIR/station-state" "$SCRIPT_DIR/encrypt_recovery_credentials.sh" "$RECOVERY_CRED_DIR"); then
  echo "Error: encrypted recovery-credential preservation is configured but failed -- see output above. Aborting before upload rather than producing a backup that appears to protect recovery credentials when it does not." >&2
  echo "$RECOVERY_CRED_STATUS_OUTPUT" >&2
  exit 1
fi
RECOVERY_CRED_ENABLED=0
RECOVERY_CRED_LINES=""
while IFS= read -r line; do
  case "$line" in
    STATUS=enabled) RECOVERY_CRED_ENABLED=1 ;;
    STATUS=disabled) RECOVERY_CRED_ENABLED=0 ;;
    "CRED "*) RECOVERY_CRED_LINES="${RECOVERY_CRED_LINES}${line}"$'\n' ;;
  esac
done <<< "$RECOVERY_CRED_STATUS_OUTPUT"
if [ "$RECOVERY_CRED_ENABLED" -eq 1 ]; then
  echo "  enabled -- see manifest for per-file inclusion status"
  RECOVERY_CRED_MANIFEST_BLOCK="Recovery credential encryption: enabled
Recovery credential cipher: age"
  while IFS= read -r line; do
    [ -z "$line" ] && continue
    # "CRED iasboxbu included" -> "Recovery credential iasboxbu: included"
    name="${line#CRED }"; name="${name% *}"
    status="${line##* }"
    RECOVERY_CRED_MANIFEST_BLOCK="${RECOVERY_CRED_MANIFEST_BLOCK}
Recovery credential ${name}: ${status}"
  done <<< "$RECOVERY_CRED_LINES"
else
  echo "  disabled (BACKUP_RECOVERY_AGE_RECIPIENT/_FILE not configured) -- ~/.iasboxbu.cred, ~/.syndicated_ingest.cred, ~/.ogremote_ingest.cred, and ~/.stereo_tool.rc are NOT included in this archive"
  RECOVERY_CRED_MANIFEST_BLOCK="Recovery credential encryption: disabled (BACKUP_RECOVERY_AGE_RECIPIENT/_FILE not configured)"
fi
echo

CURRENT_STAGE="manifest"
echo "Writing backup manifest..."
# GIT_SHA/GIT_BRANCH_DISPLAY/GIT_DETACHED_DISPLAY/GIT_DIRTY_DISPLAY were
# already captured once, early in this run (see the git-state block
# near the top) -- reused here verbatim rather than re-reading git a
# second time, so the manifest and every backup-assurance receipt can
# never disagree about the state of the same checkout.
if [ "$GIT_DIRTY_DISPLAY" = "true" ]; then
  GIT_DIRTY_MANIFEST_NOTE="NOTE: this checkout had uncommitted changes at backup time -- the Git SHA
above does NOT reconstruct the exact code that was running. This is a
fully valid OPERATIONAL backup, but per docs/DISASTER_RECOVERY_STATUS.md
it is NOT eligible to become the canonical sealed recovery authority."
elif [ "$GIT_DIRTY_DISPLAY" = "unknown" ]; then
  GIT_DIRTY_MANIFEST_NOTE="NOTE: checkout cleanliness could not be determined (git unavailable or
this is not a git checkout) -- treat the Git SHA above as informational
only."
else
  GIT_DIRTY_MANIFEST_NOTE="NOTE: checkout was clean at backup time -- the Git SHA above exactly
reconstructs the code that was running."
fi
cat > "$WORKDIR/MANIFEST.txt" <<MANIFEST
IsadoraAir disaster-recovery backup manifest
=============================================
Backup script version: ${SCRIPT_VERSION}
Archive format version: ${RECOVERY_ARCHIVE_FORMAT}
Runtime recovery archive class: ${RECOVERY_ARCHIVE_CLASS}
Created (UTC):          $(date -u -Iseconds)
IsadoraAir Git SHA:     ${GIT_SHA}
IsadoraAir Git Branch:  ${GIT_BRANCH_DISPLAY}
IsadoraAir Git Dirty:   ${GIT_DIRTY_DISPLAY}
${GIT_DIRTY_MANIFEST_NOTE}
Database catalog check (pg_restore --list): ok
Database name:          ${DB_NAME}
One-command restore:    ${RECOVERY_BUNDLES_LINE}

Contents of this archive:
  database.dump                          pg_dump -Fc of the database
  app.tar.gz                             application tree (code, .env, media/)
  etc-live/isadoraair.nginx              live nginx site config (sites-available/isadoraair)
  etc-live/isadoraair-locations.conf     live shared nginx location-block snippet
  etc-live/isadoraair-*.service          live systemd units, 5 core services
  etc-live/stereotool.service            live StereoTool supervision unit (if present)
  recovery/*.bundle                      code of IsadoraAir and the companions, for recover_from_backup.sh
  station-state/                         own units and drop-ins, enabled and active lists, crontab, companions' histories; what may hold a login is named in state.json, not stored
  stereotool/*.sts                       StereoTool processing profile(s) (${STS_COUNT} found)
  stereotool/provenance.json            non-secret external runtime identity; binary/runtime state are NOT bundled
  srv-content/carts/                     FX Cart audio (operator-uploaded)
  srv-content/voicetracks/               recorded voicetrack audio (operator-created)
  srv-content/production-media/media/    iPortal immutable production media (permanent bytes only)
  reports/                               SoundExchange/royalty report filings (if present)
  runtime-recovery/                      Runtime Foundation E7 disaster-recovery payload (if configured -- see below)
  runtime-recovery-archive.json          machine-readable archive/recovery classification
  recovery-credentials/*.age             age-encrypted protected recovery inputs (if configured -- see below; NEVER plaintext)

Deliberately EXCLUDED from this backup (see docs/DISASTER_RECOVERY.md):
  /srv/isadoraair/music        717+ GB audio library -- separate storage-resilience task
  /srv/isadoraair/waveforms    regenerable via manage.py analyze_tracks
  /srv/isadoraair/aircheck     high-growth, own retention policy
  /srv/isadoraair/rip_staging  transient working directory
  /srv/isadoraair/mitd_artbell 44+ GB syndicated-show staging, own future sizing decision
  /srv/isadoraair/production-media/{incoming,work,locks}  partial uploads / scratch / locks (transient)
  .git/, venv/, __pycache__/, staticfiles/, media/album_art_cache/
  .env.bak, .env.lock                    stray local files, not restore-relevant (.env itself IS included)

${RECOVERY_PAYLOAD_MANIFEST_BLOCK}
NOTE: an included runtime recovery payload is the actual Runtime
Foundation E3/E4 offline material (wheels, models, native source
archives) needed to restore Kokoro/Piper/fdkaac without network access
-- see docs/RUNTIME_BACKUP_PAYLOAD.md. It was NOT built or acquired by
this backup run; it is a copy of whatever an operator already prepared
and activated on this host via manage.py prepare_runtime_recovery_payload.
Only archive format 3.0.0 / class self_contained_v3 is self-contained
for Runtime Foundation E restore. An E7B-capable script run without a
policy-satisfying payload writes archive format 2.1.0 / class
legacy_non_self_contained, even if an optional payload happened to be
copied; the script implementation version never doubles as the archive
class.

${RECOVERY_CRED_MANIFEST_BLOCK}
NOTE: an "included" recovery credential above is ciphertext only, decryptable
solely with the age PRIVATE key held externally (never on this host) --
see docs/DISASTER_RECOVERY_RESTORE.md "Encrypted recovery-credential
preservation". It is NOT a bootstrap source for retrieving this archive
in the first place -- ~/.iasboxbu.cred's own external off-host copy is
still what a recovery starts from; this encrypted copy is for keeping
those protected recovery inputs current/authoritative going forward and
for restoring them once the archive is already in hand. Stereo Tool state,
when present, is recovery-credentials/stereotool_state.cred.age and decrypts
back to ~/.stereo_tool.rc; plaintext .stereo_tool.rc is never archived.

Secrets NEVER included in ANY form, even encrypted -- must be
reprovisioned from elsewhere on restore (see docs/DISASTER_RECOVERY.md
"Secret reprovisioning boundary"):
  acme.sh / Let's Encrypt DNS-01 provider credentials
  StereoTool license (not a Phase 5 blocker -- see docs/DISASTER_RECOVERY_RESTORE.md; StereoTool runs unlicensed with only an occasional watermark until manually relicensed post-restore)
MANIFEST

CURRENT_STAGE="final_archive"
echo "Building final archive..."
tar czf "$TMP_TAR" -C "$WORKDIR" .
echo "Archive created:"
ls -lh "$TMP_TAR"
echo

CURRENT_STAGE="integrity_check"
echo "Verifying archive integrity before upload..."
if ! tar -tzf "$TMP_TAR" > /dev/null; then
  echo "Error: freshly-built archive failed its own integrity check -- aborting before upload." >&2
  exit 1
fi
echo "  ok"

# r0041: being metadata-valid (RECOVERY_PAYLOAD_INCLUDED=1's own
# validate_runtime_recovery_payload re-check above) is not the same as
# being extractable -- neither that check nor a plain `tar -tzf` inspects
# individual member modes. Prove the archive is actually acceptable to
# the exact safe extractor Stage 50/70/75 will run, on the real finished
# archive, before it ever leaves this host -- reusing that extractor's
# own trusted-mode authority (deploy/restore/runtime_recovery_archive.py)
# rather than re-implementing its rules here. This is the check whose
# absence let a mode-0775 runtime-recovery/ root (see the mkdir/chmod
# comment above) reach a real E8 acceptance run: inspect_backup.sh and
# this same integrity check both already passed it.
if [ "$RECOVERY_PAYLOAD_INCLUDED" -eq 1 ]; then
  echo "Verifying the runtime-recovery payload is extractable (real safe-extraction authority, no filesystem writes)..."
  if ! python3 "$SCRIPT_DIR/restore/runtime_recovery_archive.py" verify-extractable --archive "$TMP_TAR" >/dev/null; then
    echo "Error: the runtime-recovery payload embedded in the freshly-built archive is not acceptable to the trusted safe extractor Stage 50/70/75 will use -- aborting before upload rather than producing a backup that claims self_contained_v3 but cannot actually be extracted." >&2
    exit 1
  fi
  echo "  ok"
fi
echo

# r0060 Phase 6: archive identity for last-success.json, computed once
# the final archive is finished and integrity-checked -- never before
# (a hash of a not-yet-final archive would be meaningless) and never
# recomputed after upload (the local file and the just-uploaded remote
# bytes are the same bytes; sha256sum is cheap, but there is no reason
# to run it twice).
ARCHIVE_BYTES=$(stat -c%s "$TMP_TAR" 2>/dev/null || stat -f%z "$TMP_TAR")
ARCHIVE_SHA256=$(sha256sum "$TMP_TAR" | cut -d' ' -f1)

if [ "$DRY_RUN" = "1" ]; then
  echo "DRY_RUN=1: not uploading, not pruning. Archive left in place for inspection:"
  echo "  ${TMP_TAR}"
  echo
  echo "IsadoraAir backup dry run completed successfully (local archive only, nothing touched remotely)."
else
  CURRENT_STAGE="upload"
  echo "Uploading via SFTP (staged, then promoted atomically; pruning old backups in the same session)..."
  {
    echo "cd ${BAK_PATH}"
    echo "put ${TMP_TAR} ${REMOTE_PARTIAL}"
    # Only reachable if the put above fully succeeded (sftp batch mode
    # stops on the first failed command) -- so a connection drop mid-
    # upload can never leave a file sitting under the FINAL name that a
    # later listing/restore would mistake for a complete, valid backup.
    # The rename itself is a fast server-side metadata operation, not a
    # second data transfer, so it isn't a second place this can partially
    # fail in a way that matters.
    echo "rename ${REMOTE_PARTIAL} ${REMOTE_FILE}"
    for name in "${TO_DELETE[@]}"; do
      echo "rm ${name}"
    done
    echo "bye"
  } | sftp_run

  echo "Upload complete: ${REMOTE_FILE}"
  if [ "${#TO_DELETE[@]}" -gt 0 ]; then
    echo "Pruned ${#TO_DELETE[@]} backup(s) older than ${RETENTION_DAYS} days."
  fi
  echo

  # r0060 Phase 6, section A: last-success.json is written HERE and
  # ONLY here -- strictly after the .partial -> final rename and any
  # same-session prune deletes above have already completed
  # successfully (sftp_run only returns 0 once the WHOLE batch,
  # including the rename and every `rm`, succeeded). Every validation
  # boolean recorded below is true precisely because this script would
  # already have exited nonzero earlier if it weren't --
  # record_success() itself refuses to write a receipt claiming
  # remote_promotion without it actually being true.
  CURRENT_STAGE="record_success"
  RECOVERY_POLICY_SATISFIED_DISPLAY="true"
  if [ "$RECOVERY_PAYLOAD_INCLUDED" -eq 1 ] && [ -n "${RECOVERY_PAYLOAD_POLICY_SATISFIED:-}" ]; then
    RECOVERY_POLICY_SATISFIED_DISPLAY=$(tribool_str "$RECOVERY_PAYLOAD_POLICY_SATISFIED")
    [ "$RECOVERY_POLICY_SATISFIED_DISPLAY" = "unknown" ] && RECOVERY_POLICY_SATISFIED_DISPLAY="true"
  fi
  PRODUCT_CONTRACT_ARGS=()
  if [ -n "${RECOVERY_PAYLOAD_PRODUCT_DIGEST:-}" ]; then
    PRODUCT_CONTRACT_ARGS=(--product-contract-sha256 "$RECOVERY_PAYLOAD_PRODUCT_DIGEST")
  fi
  python3 "$ASSURANCE_MODULE" record-success \
    --remote-filename "$REMOTE_FILE" \
    --archive-bytes "$ARCHIVE_BYTES" \
    --archive-sha256 "$ARCHIVE_SHA256" \
    --backup-script-version "$SCRIPT_VERSION" \
    --archive-format-version "$RECOVERY_ARCHIVE_FORMAT" \
    --recovery-class "$RECOVERY_ARCHIVE_CLASS" \
    --retention-days "$RETENTION_DAYS" \
    --git-sha "$GIT_SHA_RAW" --git-branch "$GIT_BRANCH_RAW" \
    --git-detached "$GIT_DETACHED_DISPLAY" --git-dirty "$GIT_DIRTY_DISPLAY" \
    "${PRODUCT_CONTRACT_ARGS[@]}" \
    --database-catalog true \
    --archive-integrity true \
    --runtime-extractable true \
    --recovery-policy-satisfied "$RECOVERY_POLICY_SATISFIED_DISPLAY" \
    --remote-promotion true \
    || echo "Warning: failed to record backup-assurance success receipt (backup itself succeeded and was uploaded)." >&2

  echo "IsadoraAir backup completed successfully."
fi
