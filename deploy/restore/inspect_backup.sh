#!/usr/bin/env bash
# deploy/restore/inspect_backup.sh -- IsadoraAir 1.2 Phase 4.
#
# Validates an IsadoraAir backup archive (as produced by
# deploy/backup_isadoraair.sh) WITHOUT extracting it to disk and without
# touching any live system state. Entirely read-only: every check below
# streams from the archive via `tar -xzO` (extract-to-stdout) rather than
# writing anything to a working directory, so this is always safe to run
# against a real production backup, including on the live host.
#
# Intended to be the first command run against any backup archive,
# whether during Phase 4's own staging validation or a real future
# emergency (see Phase 4 spec section 33) -- called automatically by
# 00-preflight.sh before any restore stage runs, but also fully useful
# stand-alone:
#
#   deploy/restore/inspect_backup.sh /path/to/isadoraair-backup-*.tar.gz
#
# Exit code: 0 if every REQUIRED check passes (warnings on OPTIONAL
# content -- StereoTool profile, station content, reports -- never fail
# the run, since a legitimate backup can have zero of any of those, e.g.
# a station with no operator-recorded voicetracks yet). Non-zero and a
# clearly labeled FAIL line if any required check fails -- "fail early
# and clearly", per the Phase 4 spec.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./lib.sh
source "$SCRIPT_DIR/lib.sh"

usage() {
  cat >&2 <<'EOF'
Usage: inspect_backup.sh <path-to-backup-archive.tar.gz>

Read-only validation of an IsadoraAir backup archive's structure. Never
extracts to disk, never touches any live system. See this script's own
header comment for exactly what is checked.
EOF
}

if [ $# -lt 1 ]; then
  usage
  exit 2
fi
ARCHIVE="$1"

require_cmd tar

FAIL=0
NOTE_GIT_SHA=""
NOTE_BACKUP_SCRIPT_VERSION=""
NOTE_CREATED=""
NOTE_GIT_BRANCH=""
NOTE_GIT_DIRTY=""

pass() { printf '%-28s PASS  %s\n' "$1" "${2:-}"; }
warn() { printf '%-28s WARN  %s\n' "$1" "${2:-}"; }
fail() { printf '%-28s FAIL  %s\n' "$1" "${2:-}"; FAIL=1; }

echo "Inspecting: $ARCHIVE"
echo

# ---- 1. Archive exists -------------------------------------------------
if [ ! -f "$ARCHIVE" ]; then
  fail "Archive exists" "no such file"
  echo
  echo "OVERALL: FAIL -- cannot proceed, archive does not exist."
  exit 1
fi
pass "Archive exists" "$(du -h "$ARCHIVE" | cut -f1)"

# ---- 2. Outer tar is readable ------------------------------------------
LISTING=""
if ! LISTING=$(tar -tzf "$ARCHIVE" 2>&1); then
  fail "Outer tar readable" "tar -tzf failed -- archive is truncated or corrupt"
  echo
  echo "OVERALL: FAIL -- archive fails its own integrity check, cannot inspect further."
  exit 1
fi
pass "Outer tar readable" "$(printf '%s\n' "$LISTING" | wc -l) entries"

# Helper: does the outer archive contain this exact top-level entry?
#
# Uses a herestring (<<<), NOT `printf ... | grep -q`, on purpose --
# grep -q exits the instant it finds a match, and for a large enough
# LISTING that happens before the producer side of a pipe has finished
# writing, which delivers it SIGPIPE; under this script's own `set -o
# pipefail` (inherited from lib.sh) that SIGPIPE becomes the pipeline's
# reported exit status even though grep itself matched successfully --
# turning a real match into a false "no match" here. This is the exact
# gotcha deploy/backup_isadoraair.sh's own APP_TAR_LISTING check already
# hit and documented; a herestring avoids it (bash feeds it via a real
# temp file, not a live pipe a downstream grep -q can SIGPIPE), matching
# that script's own established fix. Caught here by this script's own
# validation against a real archive during Phase 4 -- see this repo's
# Phase 4 completion report.
has_entry() {
  # Entries are written as "./NAME" (backup_isadoraair.sh tars the
  # workdir with `tar czf ... -C "$WORKDIR" .`) -- match both forms so
  # this stays correct even if a future script version stops using -C.
  grep -qE "^(\./)?$1\$" <<< "$LISTING"
}

# ---- 3. MANIFEST.txt ----------------------------------------------------
if has_entry "MANIFEST.txt"; then
  MANIFEST_CONTENT=$(tar -xzO -f "$ARCHIVE" ./MANIFEST.txt 2>/dev/null || tar -xzO -f "$ARCHIVE" MANIFEST.txt 2>/dev/null || true)
  if [ -z "$MANIFEST_CONTENT" ]; then
    fail "MANIFEST.txt" "listed but could not be extracted"
  else
    pass "MANIFEST.txt" "present"
    # grep here (no -q, no early exit) is not subject to the SIGPIPE/
    # pipefail gotcha explained on has_entry() above -- plain `grep`
    # reads its entire input before exiting either way. Piping is fine.
    NOTE_GIT_SHA=$(printf '%s\n' "$MANIFEST_CONTENT" | grep -E '^IsadoraAir Git SHA:' | sed -E 's/^IsadoraAir Git SHA:\s*//' || true)
    NOTE_BACKUP_SCRIPT_VERSION=$(printf '%s\n' "$MANIFEST_CONTENT" | grep -E '^Backup script version:' | sed -E 's/^Backup script version:\s*//' || true)
    NOTE_CREATED=$(printf '%s\n' "$MANIFEST_CONTENT" | grep -E '^Created \(UTC\):' | sed -E 's/^Created \(UTC\):\s*//' || true)
    NOTE_GIT_BRANCH=$(printf '%s\n' "$MANIFEST_CONTENT" | grep -E '^IsadoraAir Git Branch:' | sed -E 's/^IsadoraAir Git Branch:\s*//' || true)
    NOTE_GIT_DIRTY=$(printf '%s\n' "$MANIFEST_CONTENT" | grep -E '^IsadoraAir Git Dirty:' | sed -E 's/^IsadoraAir Git Dirty:\s*//' || true)
  fi
else
  fail "MANIFEST.txt" "missing from archive"
fi

# ---- 3b. Git cleanliness (r0060 Phase 6) --------------------------------
# Additive metadata -- an archive from before this feature existed (or a
# MANIFEST.txt this script couldn't read at all) simply has no
# "IsadoraAir Git Dirty:" line, which is WARN/not-applicable, never a
# structural FAIL: this is purely evidence about whether the recorded
# Git SHA reconstructs the exact code that was running, not about
# whether the archive's own DB/config/media content is valid.
case "$NOTE_GIT_DIRTY" in
  "")
    warn "Git checkout cleanliness" "manifest predates this feature (or MANIFEST.txt missing/unreadable) -- not applicable, not a failure. The recorded Git SHA's exact reconstruction cannot be confirmed for this archive."
    ;;
  false)
    pass "Git checkout cleanliness" "clean at backup time -- Git SHA ${NOTE_GIT_SHA:-unknown} (branch ${NOTE_GIT_BRANCH:-unknown}) exactly reconstructs the code that was running"
    ;;
  true)
    warn "Git checkout cleanliness" "DIRTY at backup time -- Git SHA ${NOTE_GIT_SHA:-unknown} does NOT reconstruct uncommitted changes. This is a valid operational backup but is NOT eligible to become the canonical sealed recovery authority."
    ;;
  *)
    warn "Git checkout cleanliness" "unknown (git was unavailable or this was not a git checkout at backup time) -- Git SHA ${NOTE_GIT_SHA:-unknown} is informational only"
    ;;
esac

# ---- 3c. Database catalog readability check (r0060 Phase 6) -----------
# Recorded by the backup script itself (pg_restore --list, run before
# upload) -- absence here means an archive predating this feature, which
# is WARN/not-applicable, never a structural FAIL. A present line always
# reads "ok" -- the backup script aborts before writing MANIFEST.txt at
# all if the real check failed, so there is no "present but failed" case
# to distinguish.
if [ -n "$MANIFEST_CONTENT" ] && printf '%s\n' "$MANIFEST_CONTENT" | grep -qE '^Database catalog check \(pg_restore --list\): ok$'; then
  pass "Database catalog check" "pg_restore --list succeeded at backup time (recorded in manifest)"
else
  warn "Database catalog check" "manifest predates this feature (or MANIFEST.txt missing/unreadable) -- not applicable, not a failure"
fi

# ---- 4. database.dump: exists + looks like PG custom format ------------
if has_entry "database\\.dump"; then
  # pg_dump -Fc always begins with the 5-byte magic "PGDMP" -- checked
  # by streaming just the first 5 bytes out, never extracting the whole
  # (potentially multi-GB) dump to disk.
  MAGIC=$(tar -xzO -f "$ARCHIVE" ./database.dump 2>/dev/null | head -c 5 || true)
  if [ "$MAGIC" = "PGDMP" ]; then
    pass "Database dump" "PGDMP custom-format magic confirmed"
  else
    fail "Database dump" "present but does not start with PGDMP -- not a pg_dump -Fc file (got: ${MAGIC:-empty})"
  fi
else
  fail "Database dump" "database.dump missing from archive"
fi

# ---- 5/6. app.tar.gz: exists, contains manage.py + .env -----------------
if has_entry "app\\.tar\\.gz"; then
  pass "Application archive" "app.tar.gz present"
  APP_LISTING=$(tar -xzO -f "$ARCHIVE" ./app.tar.gz 2>/dev/null | tar -tz 2>/dev/null || true)
  if [ -z "$APP_LISTING" ]; then
    fail "app.tar.gz readable" "could not list contents (corrupt or empty)"
  else
    # Matched as "*/manage.py" (one path component deep, whatever the
    # top-level directory is named) rather than hardcoding "isadoraair/"
    # -- backup_isadoraair.sh names it after PROJECT_DIR's basename,
    # which is a deploy-time choice, not a fixed constant.
    #
    # Herestrings (<<<), not `printf ... | grep -q` -- see has_entry()'s
    # comment above for why: APP_LISTING is large (100+ KB for a real
    # archive) and every one of these uses grep -q, so the early-exit/
    # SIGPIPE/pipefail false-negative is very much live here, not
    # theoretical -- it was caught by exactly this check, against a real
    # archive, during this script's own Phase 4 validation pass.
    if grep -qE '^[^/]+/manage\.py$' <<< "$APP_LISTING"; then
      pass "app.tar.gz: manage.py" "present"
    else
      fail "app.tar.gz: manage.py" "missing -- application tree was not captured (see backup script's own symlink-dereference safeguard)"
    fi
    if grep -qE '^[^/]+/\.env$' <<< "$APP_LISTING"; then
      pass "app.tar.gz: .env" "present"
    else
      fail "app.tar.gz: .env" "missing -- cannot recover DB/SECRET_KEY without it"
    fi
    if grep -qE '^[^/]+/\.env\.(bak|lock)$' <<< "$APP_LISTING"; then
      warn "app.tar.gz: .env.bak/.lock" "present -- should have been excluded by the backup script; not fatal to a restore, but investigate why the exclude flags didn't take effect"
    fi
  fi
else
  fail "Application archive" "app.tar.gz missing from archive"
fi

# ---- 7. Optional/conditional payloads -----------------------------------
# None of these are hard requirements -- a legitimate backup can
# legitimately have zero StereoTool profiles, zero station content, or
# no reports directory yet (see backup_isadoraair.sh's own conditionals).
check_optional_dir() {
  local label="$1" pattern="$2"
  local count
  count=$(printf '%s\n' "$LISTING" | grep -cE "^(\./)?${pattern}" || true)
  if [ "$count" -gt 0 ]; then
    pass "$label" "$count entries"
  else
    warn "$label" "no entries found -- may be legitimate (see backup script's own conditionals) or may indicate the backup ran on a host missing this content"
  fi
}

check_optional_dir "nginx config (etc-live)"       'etc-live/isadoraair\.nginx$'
check_optional_dir "nginx snippet (etc-live)"      'etc-live/isadoraair-locations\.conf$'
check_optional_dir "systemd units (etc-live)"      'etc-live/isadoraair-.*\.service$'
check_optional_dir "StereoTool unit (etc-live)"    'etc-live/stereotool\.service$'
check_optional_dir "StereoTool profile (.sts)"     'stereotool/.*\.sts$'
check_optional_dir "Station content (srv-content)" 'srv-content/'
check_optional_dir "iPortal production media"      'srv-content/production-media/media/'
check_optional_dir "Units, schedules, histories"  'station-state/state\.json$'
check_optional_dir "Reports"                       'reports/'


# ---- DR-10. Stereo Tool external-runtime provenance -----------------
# Backward compatibility: old archives legitimately lack this record and
# remain valid with a WARN. Once provenance.json exists, however, its hashes
# and bundled/not-bundled claims are an integrity contract and fail closed.
if has_entry 'stereotool/provenance\.json$'; then
  if command -v python3 >/dev/null 2>&1; then
    STEREOTOOL_PROVENANCE_VERIFY_OUTPUT=""
    STEREOTOOL_PROVENANCE_VERIFY_EXIT=0
    STEREOTOOL_PROVENANCE_VERIFY_OUTPUT=$(
      python3 "$SCRIPT_DIR/stereotool_provenance.py" \
        verify-archive --archive "$ARCHIVE" 2>&1
    ) || STEREOTOOL_PROVENANCE_VERIFY_EXIT=$?

    if [ "$STEREOTOOL_PROVENANCE_VERIFY_EXIT" -eq 0 ]; then
      pass "StereoTool provenance" "$STEREOTOOL_PROVENANCE_VERIFY_OUTPUT"
    else
      fail "StereoTool provenance" "$STEREOTOOL_PROVENANCE_VERIFY_OUTPUT"
    fi
  else
    fail "StereoTool provenance" "provenance exists but python3 is unavailable for validation"
  fi
else
  warn "StereoTool provenance" "archive predates DR-10 provenance metadata -- not applicable, not a failure"
fi


# ---- 8. Plaintext credential leak check (REQUIRED, every archive, every
#         format -- old backups never had these at all, so this can never
#         legitimately fire on a pre-encryption-feature archive either).
#         Runs regardless of manifest content -- this is the actual
#         security backstop, not merely a manifest-consistency check.
#         Matches the bare filename at ANY path in the archive, not just
#         top-level -- an accidental `cp` into the wrong place should still
#         be caught. ------------------------------------------------------
PLAINTEXT_CRED_HITS=$(printf '%s\n' "$LISTING" | grep -E '(^|/)\.(iasboxbu|syndicated_ingest|ogremote_ingest)\.cred$' || true)
if [ -n "$PLAINTEXT_CRED_HITS" ]; then
  fail "Plaintext credential check" "FOUND plaintext credential file(s) in archive -- this must never happen: $(printf '%s' "$PLAINTEXT_CRED_HITS" | tr '\n' ' ')"
else
  pass "Plaintext credential check" "no plaintext .iasboxbu.cred/.syndicated_ingest.cred/.ogremote_ingest.cred found anywhere in archive"
fi


# DR-10 security boundary: .stereo_tool.rc contains live processor state and
# may contain registration/license material. DR-10 records only its
# presence/size/SHA-256. Plaintext inclusion is never permitted; encrypted
# preservation belongs to DR-11/DR-12.
PLAINTEXT_STEREOTOOL_STATE_HITS=$(
  printf '%s\n' "$LISTING" \
    | grep -E '(^|/)\.stereo_tool\.rc$' \
    || true
)
if [ -n "$PLAINTEXT_STEREOTOOL_STATE_HITS" ]; then
  fail "StereoTool plaintext state" "FOUND plaintext .stereo_tool.rc in archive -- this must never happen"
else
  pass "StereoTool plaintext state" "no plaintext .stereo_tool.rc found anywhere in archive"
fi

# ---- 9. Encrypted recovery-credential preservation (2026-08-18,
#         backward-compatible -- an archive from before this feature
#         existed has no "Recovery credential encryption:" manifest line
#         at all, which is treated as "not applicable", never a failure).
# --------------------------------------------------------------------------
NOTE_RECOVERY_CRED_STATUS=""
if [ -n "$MANIFEST_CONTENT" ]; then
  NOTE_RECOVERY_CRED_STATUS=$(printf '%s\n' "$MANIFEST_CONTENT" | grep -E '^Recovery credential encryption:' | sed -E 's/^Recovery credential encryption:\s*//' || true)
fi
case "$NOTE_RECOVERY_CRED_STATUS" in
  "")
    warn "Recovery credential encryption" "manifest predates this feature (or MANIFEST.txt missing) -- not applicable, not a failure"
    ;;
  disabled*)
    pass "Recovery credential encryption" "disabled for this backup (not configured at the time) -- expected, not a failure"
    ;;
  enabled)
    pass "Recovery credential encryption" "enabled -- checking per-file ciphertext below"
    # Every "Recovery credential <name>: included" line in the manifest
    # must correspond to a real, non-empty recovery-credentials/<name>.cred.age
    # entry in the archive -- a manifest claiming inclusion with no
    # matching (or empty) ciphertext file is exactly the "looks protected
    # but isn't" failure mode this whole feature exists to prevent.
    while IFS= read -r credline; do
      cname=$(sed -E 's/^Recovery credential ([a-z_]+): included$/\1/' <<< "$credline")
      [ "$cname" = "$credline" ] && continue  # line didn't match the pattern at all
      agefile="recovery-credentials/${cname}.cred.age"
      if ! has_entry "recovery-credentials/${cname}\\.cred\\.age"; then
        fail "Recovery credential: ${cname}" "manifest says included but ${agefile} is missing from the archive"
        continue
      fi
      # Stream the ciphertext out and count bytes -- same extract-to-stdout
      # discipline as every other check here, never writes it to disk, and
      # never attempts to decrypt it (no private key available or needed
      # just to confirm it's a non-empty file).
      CIPHERTEXT_SIZE=$(tar -xzO -f "$ARCHIVE" "./${agefile}" 2>/dev/null | wc -c || echo 0)
      if [ "$CIPHERTEXT_SIZE" -gt 0 ]; then
        pass "Recovery credential: ${cname}" "${agefile} present, ${CIPHERTEXT_SIZE} bytes ciphertext"
      else
        fail "Recovery credential: ${cname}" "${agefile} is present but EMPTY -- not a valid encrypted credential"
      fi
    done <<< "$(printf '%s\n' "$MANIFEST_CONTENT" | grep -E '^Recovery credential [a-z_]+: included$' || true)"
    ;;
  *)
    warn "Recovery credential encryption" "unrecognized status in manifest: '${NOTE_RECOVERY_CRED_STATUS}'"
    ;;
esac

# ---- 10. Runtime-recovery payload extractability (r0041) -------------
# Everything above -- MANIFEST.txt content, `tar -tzf`, the credential
# checks -- is metadata-valid-or-not. None of it inspects individual
# archive member modes, so a self_contained_v3 archive whose synthetic
# runtime-recovery/ root got tarred at the wrong mode (0775 from an
# uncontrolled umask instead of the required 0755) used to pass this
# entire script's OVERALL PASS, then fail for the first time at real
# Stage 50/70/75 extraction -- exactly what a real E8 acceptance run
# hit. Reuses runtime_recovery_archive.py's own trusted-mode authority
# (verify-extractable: read-only, no filesystem writes, same rules
# extract_payload enforces) rather than re-implementing the rules here.
# Still read-only, matching this whole script's own contract.
if command -v python3 >/dev/null 2>&1; then
  RUNTIME_RECOVERY_VERIFY_OUTPUT=""
  RUNTIME_RECOVERY_VERIFY_EXIT=0
  RUNTIME_RECOVERY_VERIFY_OUTPUT=$(python3 "$SCRIPT_DIR/runtime_recovery_archive.py" verify-extractable --archive "$ARCHIVE" 2>&1) || RUNTIME_RECOVERY_VERIFY_EXIT=$?
  case "$RUNTIME_RECOVERY_VERIFY_EXIT" in
    0)
      pass "Runtime recovery extractability" "self_contained_v3 payload verified extractable (trusted mode contract satisfied)"
      ;;
    2|3)
      warn "Runtime recovery extractability" "no self-contained runtime-recovery payload in this archive -- not applicable"
      ;;
    *)
      fail "Runtime recovery extractability" "$RUNTIME_RECOVERY_VERIFY_OUTPUT"
      ;;
  esac
else
  warn "Runtime recovery extractability" "python3 not available -- could not run the safe-extraction authority"
fi

echo
if [ -n "$NOTE_GIT_SHA" ]; then
  echo "Git SHA:              $NOTE_GIT_SHA"
fi
if [ -n "$NOTE_BACKUP_SCRIPT_VERSION" ]; then
  echo "Backup script version: $NOTE_BACKUP_SCRIPT_VERSION"
fi
if [ -n "$NOTE_CREATED" ]; then
  echo "Created (UTC):        $NOTE_CREATED"
fi
echo

if [ "$FAIL" -ne 0 ]; then
  echo "OVERALL: FAIL -- one or more required checks failed. Do not proceed with a restore using this archive."
  exit 1
fi
echo "OVERALL: PASS -- archive structure is valid. Required content present."
MISSING_BUNDLES=""
for bundle in IsadoraAir syndicated-ingest ogremote-ingest; do
  has_entry "recovery/${bundle}\\.bundle\$" || MISSING_BUNDLES="$MISSING_BUNDLES $bundle"
done
if [ -z "$MISSING_BUNDLES" ] && has_entry 'recovery/SHA256SUMS$'; then
  echo "ONE-COMMAND RESTORE (recover_from_backup.sh): YES"
else
  echo "ONE-COMMAND RESTORE (recover_from_backup.sh): NO -- code bundles missing:${MISSING_BUNDLES:- checksums}. deploy/make_recovery_ready_archive.sh can add them on a machine with all three repositories."
fi
