#!/usr/bin/env bash
# What a restored machine still needs after the stages, and an account of what is left to do.
# Called by recover_from_backup.sh; safe to run again. Never enables or starts a station service.
#
# Usage: finish_recovery.sh ARCHIVE
set -euo pipefail
ARCHIVE="$(readlink -f "${1:?Usage: finish_recovery.sh ARCHIVE}")"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/restore" && pwd)"
ROOT="${ISA_ROOT:-/opt/isadoraair}"
PAYLOADS="${RECOVERY_PAYLOAD_ROOT:-/var/lib/isadoraair/runtime-recovery}"
KEEP="$HOME/.local/state/isadoraair/station-state"
MANAGE=("$ROOT/venv/bin/python" -B "$ROOT/manage.py")
TODO=0
todo() { TODO=$((TODO + 1)); echo "  TO DO: $*"; }

echo "=== Units, schedules and histories ==="
LISTING="$(tar -tzf "$ARCHIVE")"
if grep -qE '^(\./)?station-state/state\.json$' <<< "$LISTING"; then
  MEMBER=station-state; grep -q '^\./station-state/' <<< "$LISTING" && MEMBER=./station-state
  rm -rf "$KEEP.new"; mkdir -p -m 700 "$KEEP.new"
  tar -xzf "$ARCHIVE" -C "$KEEP.new" --strip-components="$([ "$MEMBER" = station-state ] && echo 1 || echo 2)" --no-same-owner "$MEMBER"
  rm -rf "$KEEP"; mv "$KEEP.new" "$KEEP"
  python3 "$HERE/station_state.py" restore --state "$KEEP" --sudo
  sudo systemctl daemon-reload
else
  todo "this archive is older than script version 3.5.0: compare units, drop-ins, crontab and the companions' histories with the source by hand"
fi

echo
echo "=== Recovery payload, needed by the backups of this machine ==="
if [ -e "$PAYLOADS/current" ]; then
  echo "  one is already selected; left alone"
elif PAYLOAD_JSON="$(python3 "$HERE/runtime_recovery_archive.py" inspect --archive "$ARCHIVE")" \
  && PAYLOAD_ID="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("payload_id") or "")' "$PAYLOAD_JSON")" && [ -n "$PAYLOAD_ID" ]; then
  [[ "$PAYLOAD_ID" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo "ERROR: unusable payload id" >&2; exit 1; }
  sudo install -d -m 755 -o root -g root "$PAYLOADS" "$PAYLOADS/payloads"
  if ! sudo test -e "$PAYLOADS/payloads/$PAYLOAD_ID"; then
    sudo sh -c 'umask 022; exec python3 "$@"' sh "$HERE/runtime_recovery_archive.py" extract --archive "$ARCHIVE" --destination "$PAYLOADS/payloads/$PAYLOAD_ID"
  fi
  sudo env PYTHONDONTWRITEBYTECODE=1 "${MANAGE[@]}" prepare_runtime_recovery_payload --activate --base-root "$PAYLOADS" --payload-id "$PAYLOAD_ID" \
    || todo "the archive's payload could not be selected; see docs/RUNTIME_BACKUP_PAYLOAD.md"
else
  todo "the archive has no recovery payload; prepare one (docs/RUNTIME_BACKUP_PAYLOAD.md) before the first backup"
fi

echo
echo "=== Can this machine make a backup? ==="
command -v sshpass >/dev/null || todo "sudo apt install sshpass"
[ -f "$HOME/.iasboxbu.cred" ] || todo "put back ~/.iasboxbu.cred, the backup server's login"
[ -s "$HOME/.ssh/known_hosts" ] || todo "accept the backup server's host key once"
"${MANAGE[@]}" validate_runtime_recovery_payload --base-root "$PAYLOADS" --current --json --require-current-station-policy >/dev/null \
  || todo "the selected recovery payload does not satisfy this station's needs"
[ "$TODO" -gt 0 ] || echo "  yes"

echo
echo "=== Settings that name another machine's files or disks ==="
# By this script's own checkout: a restored older release does not have the command.
python3 "$HERE/restore_manage.py" --repo-root "$HERE/../.." --target-root "$ROOT" -- check_restored_paths \
  || todo "the files and disks named in Django Admin could not be checked; look at them by hand"

echo
echo "=== Compared with the source ==="
[ ! -f "$KEEP/state.json" ] || python3 "$HERE/station_state.py" report --state "$KEEP" || [ $? -eq 3 ]

echo
echo "=== Never in the archive ==="
echo "  the StereoTool program (without it the station cannot air), the web certificate and its renewal,"
echo "  SSH keys. Logins are there only encrypted. Sound cards: check every binding in Django Admin."
echo "  This database still names the live streams and mail recipients: never run both machines as the station."
