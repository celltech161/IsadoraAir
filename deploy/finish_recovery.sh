#!/usr/bin/env bash
# What a restored machine still needs after the stages, and an account of what is left to do.
# Called by recover_from_backup.sh; safe to run again. Never enables or starts a station service.
#
# Usage: finish_recovery.sh ARCHIVE [--keep-unit NAME]...
#   --keep-unit  accept this machine's own version of a private unit or drop-in that differs from the archive's. Remembered.
#
# Two kinds of lines matter:
#   FAILED   something this archive holds could not be put back, or is not valid
#   TO DO    commissioning: what no archive holds (logins, certificate, sound cards)
#
# Exit status: 0  in place and checked: units, schedules, histories, the private part if there is one, the payload
#              4  incomplete: at least one FAILED
#              6  the archive's private part is still encrypted; decrypt it and run this again
#              5  in place, but this archive has no recovery payload; one must be prepared by hand
#              other: this script was interrupted; run it again
set -euo pipefail
USAGE="Usage: finish_recovery.sh ARCHIVE [--keep-unit NAME]..."
ARCHIVE="$(readlink -f "${1:?$USAGE}")"; shift
KEEP_UNITS=("$@")
while [ $# -gt 0 ]; do
  [ "$1" = --keep-unit ] && [ -n "${2:-}" ] || { echo "$USAGE" >&2; exit 2; }
  shift 2
done
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/restore" && pwd)"
ROOT="${ISA_ROOT:-/opt/isadoraair}"
PAYLOADS="${RECOVERY_PAYLOAD_ROOT:-/var/lib/isadoraair/runtime-recovery}"
UPDATER_STATE="${UPDATER_RUNTIME_STATE:-/var/lib/isadoraair-updater-bootstrap/runtime-state.json}"
MEMORY="$HOME/.local/state/isadoraair"
KEEP="$MEMORY/station-state"
MANAGE=("$ROOT/venv/bin/python" -B "$ROOT/manage.py")
TODO=0 FAILED=0 NO_PAYLOAD=0 PENDING=0
todo() { TODO=$((TODO + 1)); echo "  TO DO: $*"; }
failed() { FAILED=$((FAILED + 1)); echo "  FAILED: $*"; }

ARCHIVE_ID="$(sha256sum "$ARCHIVE" | cut -d' ' -f1)"
LISTING="$(tar -tzf "$ARCHIVE")"

SEALED_PART=no; grep -qE '(^|/)recovery-credentials/station_private\.cred\.age$' <<< "$LISTING" && SEALED_PART=yes

echo "=== Units, schedules and histories ==="
if grep -qE '^(\./)?station-state/state\.json$' <<< "$LISTING"; then
  MEMBER=station-state; grep -q '^\./station-state/' <<< "$LISTING" && MEMBER=./station-state
  # Under its name only when it is complete and on the disk.
  rm -rf "$KEEP.new"; mkdir -p -m 700 "$KEEP.new"
  tar -xzf "$ARCHIVE" -C "$KEEP.new" --strip-components="$([ "$MEMBER" = station-state ] && echo 1 || echo 2)" --no-same-owner "$MEMBER"
  sync
  rm -rf "$KEEP"; mv "$KEEP.new" "$KEEP"
  # Judged as a whole before any of it is used. `restore` and `units` judge it again and use nothing of it if it is not whole.
  RECORD="$MEMORY/restored-private.json" OUTCOME="$MEMORY/private-units.json"
  PRIVATE=0; echo "Private part (units, crontab and companion files that may hold a login):"
  python3 "$HERE/station_state.py" private --state "$KEEP" --archive-id "$ARCHIVE_ID" --record "$RECORD" --outcome "$OUTCOME" --encrypted-part "$SEALED_PART" || PRIVATE=$?
  RESTORED=0 UNITS=0
  python3 "$HERE/station_state.py" restore --state "$KEEP" --archive-id "$ARCHIVE_ID" --journal "$MEMORY/restored-files.jsonl" || RESTORED=$?
  [ "$RESTORED" = 0 ] || failed "the companions' histories are not all in place; see above"
  sudo python3 "$HERE/station_state.py" units --state "$KEEP" --home "$HOME" --archive-id "$ARCHIVE_ID" --journal "$MEMORY/restored-units.jsonl" --outcome "$OUTCOME" "${KEEP_UNITS[@]}" || UNITS=$?
  case "$UNITS" in
    0) ;;
    3) todo "the units were made for another account's folder; install them by hand (~/.local/state/isadoraair/station-state/units)" ;;
    *) failed "the station's own unit files are not all in place; see above" ;;
  esac
  sudo systemctl daemon-reload || failed "systemd did not reload its units"
  if [ "$PRIVATE" = 6 ]; then
    if [ "$RESTORED" = 0 ] && { [ "$UNITS" = 0 ] || [ "$UNITS" = 3 ]; }; then
      PRIVATE=0
      python3 "$HERE/station_state.py" settled --state "$KEEP" --archive-id "$ARCHIVE_ID" --record "$RECORD" --outcome "$OUTCOME" || PRIVATE=$?
    else
      PRIVATE=4
    fi
  fi
  case "$PRIVATE" in
    0) ;;
    3) PENDING=1
       todo "decrypt recovery-credentials/station_private.cred.age, unpack it in the home folder and run this script again (docs/DISASTER_RECOVERY_RESTORE.md)" ;;
    5) todo "look at crontab.txt in ~/station-private and install it by hand" ;;
    *) failed "the archive's private part is not in place; see above" ;;
  esac
elif [ "$SEALED_PART" = yes ]; then
  failed "the archive holds a private part, but not the station-state that says what is in it"
else
  [ ${#KEEP_UNITS[@]} = 0 ] || failed "--keep-unit: this archive has no private part"
  # Every published backup before 3.5.0. It has no private part, so a ~/station-private here is another archive's.
  todo "this archive is older than script version 3.5.0: compare units, drop-ins, crontab and the companions' histories with the source by hand"
  [ ! -e "$HOME/station-private" ] || echo "  ~/station-private is not of this archive; it was not used"
fi

# Is this payload whole, does it fit the checkout's release and this station's needs? The reason if not.
payload_problem() {
  local out
  out="$("${MANAGE[@]}" validate_runtime_recovery_payload "$@" --json --require-current-station-policy 2>&1 >/dev/null)" && return 1
  echo "${out:-no reason given}" | tail -n 1 | cut -c1-400
}

# The generation and descriptor of the updater in a payload against those of the updater installed here.
updater_problem() {
  sudo python3 -I - "$1/protected-updater/restore-manifest.json" "$UPDATER_STATE" <<'PY' && return 1
import json, sys
try:
    kept = json.load(open(sys.argv[1]))["active"]
    here = json.load(open(sys.argv[2]))
    kept, here = (kept["generation"], kept["descriptor_sha256"]), (here["active_generation"], here["active_descriptor_sha256"])
except (OSError, ValueError, KeyError, TypeError) as exc:
    print(f"it cannot be compared with the installed updater: {type(exc).__name__}: {exc}"); sys.exit(1)
if kept != here:
    print(f"it holds updater generation {kept[0]}, installed is generation {here[0]}" + (" of another build" if kept[0] == here[0] else "")); sys.exit(1)
PY
  return 0
}

install_payload() {
  local id="$1" place="$PAYLOADS/payloads/$1" problem
  if ! sudo test -e "$place" && ! sudo test -L "$place"; then
    # Whole and flushed before it has its name, so an interruption leaves nothing that looks installed.
    sudo install -d -m 755 -o root -g root "$PAYLOADS" "$PAYLOADS/payloads" || return 1
    sudo rm -rf "$PAYLOADS/payloads/.incoming-$id" || return 1
    if ! sudo sh -c 'umask 022; exec python3 -B "$@"' sh "$HERE/runtime_recovery_archive.py" extract --archive "$ARCHIVE" --destination "$PAYLOADS/payloads/.incoming-$id" >/dev/null; then
      failed "the archive's recovery payload could not be unpacked"; return 1
    fi
    sync
    sudo mv -T "$PAYLOADS/payloads/.incoming-$id" "$place" || return 1
    sync
  fi
  # Judged before it is selected: a payload that does not fit is never in force.
  if problem="$(payload_problem "$place")" || problem="$(updater_problem "$place")"; then
    failed "the archive's recovery payload $id is not usable here and was not selected: $problem"; return 1
  fi
  if ! sudo env PYTHONDONTWRITEBYTECODE=1 "${MANAGE[@]}" prepare_runtime_recovery_payload --activate --base-root "$PAYLOADS" --payload-id "$id"; then
    failed "the archive's recovery payload $id could not be selected"; return 1
  fi
}

echo
echo "=== Recovery payload, needed by the backups of this machine ==="
INSPECT_EXIT=0 PAYLOAD_ID="" PAYLOAD_CLASS=""
PAYLOAD_JSON="$(python3 -B "$HERE/runtime_recovery_archive.py" inspect --archive "$ARCHIVE" 2>&1)" || INSPECT_EXIT=$?
if [ "$INSPECT_EXIT" = 0 ]; then
  read -r PAYLOAD_CLASS PAYLOAD_ID < <(python3 -c 'import json,sys; v=json.loads(sys.argv[1]); print(v["recovery_class"], v["payload_id"] or "")' "$PAYLOAD_JSON") || true
fi
HOLDS_FILES=0; grep -qE '^(\./)?runtime-recovery/.' <<< "$LISTING" && HOLDS_FILES=1

if sudo test -e "$PAYLOADS/current" || sudo test -L "$PAYLOADS/current"; then
  if PROBLEM="$(payload_problem --base-root "$PAYLOADS" --current)" || PROBLEM="$(updater_problem "$PAYLOADS/current")"; then
    failed "another recovery payload is selected here and is not usable; it was not replaced: $PROBLEM (docs/RUNTIME_BACKUP_PAYLOAD.md)"
  else
    echo "  one is already selected, valid and of the installed updater; left alone"
  fi
elif [ "$INSPECT_EXIT" != 0 ] && [ "$INSPECT_EXIT" != 2 ]; then
  failed "the archive's description of its recovery payload is damaged: $PAYLOAD_JSON"
elif [ "$PAYLOAD_CLASS" = self_contained_v3 ]; then
  if install_payload "$PAYLOAD_ID"; then
    if PROBLEM="$(payload_problem --base-root "$PAYLOADS" --current)" || PROBLEM="$(updater_problem "$PAYLOADS/current")"; then
      failed "the selected recovery payload is not valid: $PROBLEM"
    else
      echo "  the archive's payload $PAYLOAD_ID is installed, valid and of the installed updater"
    fi
  elif [ "$FAILED" = 0 ]; then
    failed "the archive's recovery payload could not be put in place"
  fi
elif [ "$HOLDS_FILES" = 1 ] && [ -z "$PAYLOAD_ID" ]; then
  failed "the archive holds payload files, but does not describe them"
else
  NO_PAYLOAD=1
  if [ -n "$PAYLOAD_ID" ]; then WHY="the archive's payload did not meet its station's needs when the backup was made"; else WHY="this archive has no recovery payload"; fi
  todo "$WHY: prepare one before the first backup (docs/RUNTIME_BACKUP_PAYLOAD.md)"
fi

echo
echo "=== Can this machine make a backup? ==="
BEFORE=$TODO
command -v sshpass >/dev/null || todo "sudo apt install sshpass"
[ -f "$HOME/.iasboxbu.cred" ] || todo "put back ~/.iasboxbu.cred, the backup server's login"
[ -s "$HOME/.ssh/known_hosts" ] || todo "accept the backup server's host key once"
if [ "$FAILED" -gt 0 ]; then echo "  not before what is FAILED above is corrected"
elif [ "$NO_PAYLOAD" = 1 ]; then echo "  not before a recovery payload is prepared"
elif [ "$TODO" = "$BEFORE" ]; then echo "  yes"; fi

echo
echo "=== Settings that name another machine's files or disks ==="
# By this script's own checkout: a restored older release does not have the command.
python3 "$HERE/restore_manage.py" --repo-root "$HERE/../.." --target-root "$ROOT" -- check_restored_paths \
  || todo "the files and disks named in Django Admin could not be checked; look at them by hand"

echo
echo "=== Compared with the source ==="
if [ -f "$KEEP/state.json" ] && grep -qE '^(\./)?station-state/state\.json$' <<< "$LISTING"; then
  python3 "$HERE/station_state.py" report --state "$KEEP" || [ $? -eq 3 ] || failed "the comparison with the source could not be made"
fi

echo
echo "=== Never in the archive ==="
echo "  the StereoTool program (without it the station cannot air), the web certificate and its renewal,"
echo "  SSH keys. Logins are there only encrypted. Sound cards: check every binding in Django Admin."
echo "  This database still names the live streams and mail recipients: never run both machines as the station."

echo
if [ "$FAILED" != 0 ]; then RESULT=INCOMPLETE; elif [ "$PENDING" = 1 ]; then RESULT="PENDING, the private part is still encrypted"; else RESULT=complete; fi
echo "=== Result: $RESULT, $FAILED failed, $TODO to do ==="
[ "$FAILED" = 0 ] || exit 4
[ "$PENDING" = 0 ] || exit 6
[ "$NO_PAYLOAD" = 0 ] || exit 5
