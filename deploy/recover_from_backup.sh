#!/usr/bin/env bash
# Archive-only bare-metal recovery bootstrap.
#
# Operator contract:
#   1. Install a fresh supported Ubuntu release.
#   2. Copy one accepted IsadoraAir backup archive onto the machine.
#   3. Run this script as the intended IsadoraAir operator account:
#        recover_from_backup.sh /tmp/isadoraair-backup-YYYYMMDD-HHMMSS.tar.gz
#
# The backup itself carries recovery/IsadoraAir.bundle plus the two private
# companion repository bundles. Public OS/Python dependencies are installed
# from normal online sources. No writable recovery USB, frozen E8 closure,
# GitHub SSH key, or separately-packaged recovery-media root is required.
#
# This file is intentionally only a bootstrap. The actual restore remains the
# versioned deploy/restore machinery from the exact IsadoraAir commit embedded
# in the supplied backup.
set -euo pipefail

usage() {
  echo "Usage: $0 /path/to/isadoraair-backup-*.tar.gz" >&2
}

fail() {
  echo "ERROR: $*" >&2
  return 1
}

if [ "$#" -ne 1 ]; then
  usage
  exit 2
fi

ARCHIVE="$(readlink -f "$1")"
ISA_USER="$(id -un)"
ISA_GROUP="$(id -gn)"

if [ "$(id -u)" -eq 0 ]; then
  fail "Do NOT run archive recovery with sudo/root. Run it as the intended IsadoraAir operator account."
  exit 1
fi
if [ ! -f "$ARCHIVE" ]; then
  fail "backup archive not found: $ARCHIVE"
  exit 1
fi
for cmd in tar git python3 sha256sum sudo; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    fail "required command is missing on the fresh host: $cmd"
    exit 1
  fi
done

ARCHIVE_SHA256="$(sha256sum "$ARCHIVE" | awk '{print $1}')"
STATE_ROOT="$HOME/.local/state/isadoraair/archive-recovery/$ARCHIVE_SHA256"
RECOVERY_ROOT="$STATE_ROOT/recovery"

mkdir -p "$STATE_ROOT"
chmod 700 "$HOME/.local/state/isadoraair/archive-recovery" "$STATE_ROOT" 2>/dev/null || true

echo "IsadoraAir Archive Recovery"
echo "==========================="
echo "Archive:  $ARCHIVE"
echo "SHA256:   $ARCHIVE_SHA256"
echo "Operator: $ISA_USER (uid $(id -u))"
echo

echo "Validating archive readability..."
tar -tzf "$ARCHIVE" >/dev/null

MANIFEST_CONTENT="$(tar -xzO -f "$ARCHIVE" ./MANIFEST.txt 2>/dev/null || tar -xzO -f "$ARCHIVE" MANIFEST.txt 2>/dev/null || true)"
if [ -z "$MANIFEST_CONTENT" ]; then
  fail "MANIFEST.txt is missing from the backup archive"
  exit 1
fi
EXPECTED_APP_SHA="$(printf '%s\n' "$MANIFEST_CONTENT" | grep -E '^IsadoraAir Git SHA:' | sed -E 's/^IsadoraAir Git SHA:[[:space:]]*//' || true)"
if ! [[ "$EXPECTED_APP_SHA" =~ ^[0-9a-f]{40}$ ]]; then
  fail "backup manifest does not contain a usable IsadoraAir Git SHA"
  exit 1
fi

echo "Backup application SHA: $EXPECTED_APP_SHA"
echo "Extracting embedded recovery code bundles..."
rm -rf "$RECOVERY_ROOT"
mkdir -p "$RECOVERY_ROOT"

python3 - "$ARCHIVE" "$STATE_ROOT" <<'PY'
import pathlib, sys, tarfile
archive = pathlib.Path(sys.argv[1])
out = pathlib.Path(sys.argv[2]).resolve()
with tarfile.open(archive, "r:gz") as tf:
    selected = []
    for member in tf.getmembers():
        name = member.name[2:] if member.name.startswith("./") else member.name
        if not (name == "recovery" or name.startswith("recovery/")):
            continue
        p = pathlib.PurePosixPath(name)
        if p.is_absolute() or ".." in p.parts:
            raise SystemExit(f"unsafe recovery member path: {member.name}")
        if member.issym() or member.islnk() or not (member.isdir() or member.isfile()):
            raise SystemExit(f"unsupported recovery member type: {member.name}")
        member.name = name
        selected.append(member)
    if not selected:
        raise SystemExit("this backup has no recovery/ code bundles, so one command cannot restore it. "
                         "Add them with deploy/make_recovery_ready_archive.sh on a machine that has "
                         "IsadoraAir at the backup's commit and both companion repositories.")
    tf.extractall(out, members=selected, filter="data")
PY

for required in \
  "$RECOVERY_ROOT/SHA256SUMS" \
  "$RECOVERY_ROOT/IsadoraAir.bundle" \
  "$RECOVERY_ROOT/syndicated-ingest.bundle" \
  "$RECOVERY_ROOT/ogremote-ingest.bundle"; do
  if [ ! -s "$required" ]; then
    fail "required embedded recovery item is missing or empty: $required"
    exit 1
  fi
done

(
  cd "$RECOVERY_ROOT"
  sha256sum -c SHA256SUMS
)

VERIFY_REPO="$STATE_ROOT/bundle-verify.git"
rm -rf "$VERIFY_REPO"
git init --bare -q "$VERIFY_REPO"
for bundle in IsadoraAir.bundle syndicated-ingest.bundle ogremote-ingest.bundle; do
  git -C "$VERIFY_REPO" bundle verify "$RECOVERY_ROOT/$bundle" >/dev/null
  echo "  $bundle: verified"
done

if ! git bundle list-heads "$RECOVERY_ROOT/IsadoraAir.bundle" | grep -q "^$EXPECTED_APP_SHA "; then
  fail "embedded IsadoraAir.bundle does not advertise the backup's recorded commit $EXPECTED_APP_SHA"
  exit 1
fi

# The bundle's checked-out commit, and what the manifest beside it says it is.
intended_commit() {
  local label="$1" advertised recorded
  advertised="$(git bundle list-heads "$RECOVERY_ROOT/$label.bundle" HEAD | cut -d' ' -f1)"
  recorded="$advertised"
  if [ -f "$RECOVERY_ROOT/recovery-manifest.json" ]; then
    recorded="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["repositories"][sys.argv[2]]["commit"])' "$RECOVERY_ROOT/recovery-manifest.json" "$label")"
  fi
  if ! [[ "$advertised" =~ ^[0-9a-f]{40}$ ]] || [ "$advertised" != "$recorded" ]; then
    fail "the archive contradicts itself about the commit of $label: bundle ${advertised:-none}, manifest ${recorded:-none}"
    return 1
  fi
  printf '%s\n' "$advertised"
}

# A checkout this script has just cloned: main at the archive's commit, also if the bundle's main was further on. That
# main is known as origin/main. A commit that is not part of it stays detached.
seat_on_main() {
  local repo="$1" commit="$2"
  git -C "$repo" show-ref --verify -q refs/remotes/origin/main || git -C "$repo" update-ref refs/remotes/origin/main "$commit"
  if git -C "$repo" merge-base --is-ancestor "$commit" refs/remotes/origin/main; then
    git -C "$repo" checkout -q -B main "$commit"
    git -C "$repo" branch -q --set-upstream-to=origin/main main
  fi
}

seed_checkout() {
  local bundle="$1" target="$2" label="$3" commit="$4" present
  if [ -d "$target/.git" ]; then
    # Only the archive's own commit, unchanged, is this restore's work or as good as it.
    present="$(git -C "$target" rev-parse -q --verify 'HEAD^{commit}' || echo none)"
    if [ "$present" != "$commit" ]; then
      fail "$label at $target is at commit $present, but the archive's is $commit. It was not touched. Move it away, or check that commit out, and run the same command again."
      return 1
    fi
    if [ -n "$(git -C "$target" status --porcelain --untracked-files=no)" ]; then
      fail "$label at $target is at the archive's commit, but its tracked files are changed. It was not touched. Undo the changes or move it away, and run the same command again."
      return 1
    fi
    echo "$label checkout already exists at $target, at the archive's commit; preserving it for resume."
    # An earlier run may have left the GitHub address, which needs a login this machine may not have.
    git -C "$target" remote set-url origin "$bundle"
    return 0
  fi
  if [ -e "$target" ] && [ -n "$(ls -A "$target" 2>/dev/null)" ]; then
    fail "$target exists, is non-empty, and is not a Git checkout"
    return 1
  fi
  mkdir -p "$(dirname "$target")"
  # Complete and on the disk before it has its name: a run that is cut off leaves no half checkout.
  rm -rf "$target.restoring"
  git clone "$bundle" "$target.restoring"
  if [ "$(git -C "$target.restoring" rev-parse HEAD)" != "$commit" ]; then
    fail "the clone of $label is not at the archive's commit $commit"
    return 1
  fi
  seat_on_main "$target.restoring" "$commit"
  sync
  [ ! -d "$target" ] || rmdir "$target"
  mv "$target.restoring" "$target"
}

# First, because a checkout that does not belong to this archive ends the restore before it changes anything.
# The application must end on main at the archive's commit, and this script never moves a main it did not make.
if [ -d /opt/isadoraair/.git ] && PRESENT="$(git -C /opt/isadoraair rev-parse -q --verify refs/heads/main)" && [ "$PRESENT" != "$EXPECTED_APP_SHA" ]; then
  fail "main of the checkout at /opt/isadoraair is at commit $PRESENT, but the archive's release is $EXPECTED_APP_SHA. It was not touched. Move the checkout away, and run the same command again."
  exit 1
fi
for name in syndicated-ingest ogremote-ingest; do
  commit="$(intended_commit "$name")"
  seed_checkout "$RECOVERY_ROOT/$name.bundle" "$HOME/$name" "$name" "$commit"
done

if [ -d /opt/isadoraair/.git ]; then
  echo "IsadoraAir checkout already exists at /opt/isadoraair; preserving it for resume."
  git -C /opt/isadoraair remote set-url origin "$RECOVERY_ROOT/IsadoraAir.bundle"
elif [ -e /opt/isadoraair ] && [ -n "$(ls -A /opt/isadoraair 2>/dev/null)" ]; then
  fail "/opt/isadoraair already exists with non-Git content; refusing to overwrite it"
  exit 1
else
  APP_SEED="$STATE_ROOT/IsadoraAir-seed"
  rm -rf "$APP_SEED"
  git clone "$RECOVERY_ROOT/IsadoraAir.bundle" "$APP_SEED"
  seat_on_main "$APP_SEED" "$EXPECTED_APP_SHA"
  sudo rm -rf /opt/isadoraair.restoring
  sudo mkdir -p /opt/isadoraair.restoring
  sudo chown "$ISA_USER:$ISA_GROUP" /opt/isadoraair.restoring
  cp -a "$APP_SEED/." /opt/isadoraair.restoring/
  sync
  [ ! -d /opt/isadoraair ] || sudo rmdir /opt/isadoraair
  sudo mv /opt/isadoraair.restoring /opt/isadoraair
fi

if ! git -C /opt/isadoraair cat-file -e "${EXPECTED_APP_SHA}^{commit}" 2>/dev/null; then
  fail "seeded IsadoraAir checkout cannot resolve $EXPECTED_APP_SHA"
  exit 1
fi
git -C /opt/isadoraair checkout --detach "$EXPECTED_APP_SHA"

# The restore tools are those of the backed-up release. Releases before r0192 cannot finish on their
# own (docs/DISASTER_RECOVERY_RESTORE.md), so for them this script must come from a newer checkout.
TOOLS=/opt/isadoraair/deploy
if [ ! -f "$TOOLS/finish_recovery.sh" ]; then
  TOOLS="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
  if [ ! -f "$TOOLS/finish_recovery.sh" ] || [ ! -f "$TOOLS/restore/bare_metal_restore.sh" ]; then
    fail "this backup is of a release whose own restore tools cannot finish. Clone https://github.com/celltech161/IsadoraAir.git and run deploy/recover_from_backup.sh from that checkout, with the same archive."
    exit 1
  fi
  echo "The backed-up release has older restore tools; using those in $TOOLS."
fi

echo
echo "Installing IsadoraAir OS prerequisites from online Ubuntu/Snap sources..."
"$TOOLS/restore/10-packages.sh" \
  --archive "$ARCHIVE" \
  --apply \
  --force-production-target \
  --with-all-optional

echo
echo "Starting canonical bare-metal restore..."
RESTORE_EXIT=0
"$TOOLS/restore/bare_metal_restore.sh" \
  --archive "$ARCHIVE" \
  --apply \
  --force-production-target \
  --owner "$ISA_USER:$ISA_GROUP" \
  --isa-user "$ISA_USER" \
  --resume \
  --non-interactive || RESTORE_EXIT=$?

# Also after a failed validation: otherwise the checkouts keep a temporary bundle as their
# origin, and a detached HEAD, which the Update Center refuses.
adopt_remote() {
  local repo="$1" url="$2" commit main
  [ -d "$repo/.git" ] || return 0
  git -C "$repo" remote set-url origin "$url"
  commit="$(git -C "$repo" rev-parse HEAD)"
  if ! git -C "$repo" symbolic-ref -q HEAD >/dev/null; then
    main="$(git -C "$repo" rev-parse -q --verify refs/heads/main || true)"
    if [ "$main" = "$commit" ]; then
      git -C "$repo" checkout -q main
    elif [ -z "$main" ] && git -C "$repo" merge-base --is-ancestor "$commit" refs/remotes/origin/main 2>/dev/null; then
      git -C "$repo" checkout -q -b main "$commit"
      git -C "$repo" branch -q --set-upstream-to=origin/main main
    else
      echo "NOTE: $repo is at $commit and stays detached: main here is ${main:-absent, and that commit is not known to be published}. It was not moved."
    fi
  fi
}
adopt_remote /opt/isadoraair https://github.com/celltech161/IsadoraAir.git
adopt_remote "$HOME/syndicated-ingest" git@github.com:celltech161/syndicated-ingest.git
adopt_remote "$HOME/ogremote-ingest" git@github.com:celltech161/ogremote-ingest.git

if [ "$RESTORE_EXIT" -ne 0 ]; then
  fail "the restore stopped (see above). After correcting the cause, run the same command again: it resumes."
  exit "$RESTORE_EXIT"
fi

# What the Update Center needs of the checkout. The reason if it does not have it.
off_main() {
  local repo="$1" commit="$2" branch head
  branch="$(git -C "$repo" symbolic-ref -q --short HEAD || true)"
  head="$(git -C "$repo" rev-parse -q --verify HEAD || true)"
  if [ "$branch" != main ]; then echo "$repo is ${branch:+on branch $branch, }not on main"
  elif [ "$head" != "$commit" ]; then echo "main of $repo is at ${head:-no commit}, the archive's release is $commit"
  elif [ -n "$(git -C "$repo" status --porcelain --untracked-files=no 2>&1)" ]; then echo "tracked files of $repo are changed"
  else return 1; fi
}
APP_PROBLEM="$(off_main /opt/isadoraair "$EXPECTED_APP_SHA")" || APP_PROBLEM=""

echo
FINISH_EXIT=0
"$TOOLS/finish_recovery.sh" "$ARCHIVE" || FINISH_EXIT=$?

echo
if [ -n "${APP_PROBLEM:-}" ]; then
  echo "  FAILED: the Update Center cannot install updates: $APP_PROBLEM. Put main at the archive's release by hand, then check it out."
  FINISH_EXIT=4
fi
case "$FINISH_EXIT" in
  0)
    echo "Archive-only bare-metal recovery PASS."
    echo "Put back and checked: the application, its database, the companions, units, histories, the private part if the archive has one, and the recovery payload."
    echo "Yours to do: what is listed as TO DO above, and any other login in recovery-credentials/, which only you can decrypt." ;;
  6)
    echo "Archive restored, PRIVATE PART PENDING: units, a crontab or companion files that may hold a login are still encrypted in the archive."
    echo "This is not a full recovery yet. Decrypt recovery-credentials/station_private.cred.age (docs/DISASTER_RECOVERY_RESTORE.md), then run: $TOOLS/finish_recovery.sh $ARCHIVE"
    exit 6 ;;
  5)
    echo "Archive restored, WITHOUT a recovery payload: this archive has none."
    echo "This is not a full recovery. Prepare a payload before the first backup (docs/RUNTIME_BACKUP_PAYLOAD.md)." ;;
  *)
    fail "recovery INCOMPLETE: something the archive holds could not be put back or checked (see FAILED above). After correcting the cause, run the same command again: it resumes." || true
    exit 4 ;;
esac
echo "Services remain under the restore framework's controlled bring-up boundary."
