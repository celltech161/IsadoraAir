#!/usr/bin/env bash
# Add embedded Git recovery bundles to an existing accepted IsadoraAir backup.
#
# This is deliberately a packaging helper, not a second backup implementation:
# it leaves the supplied archive untouched and emits a new recovery-ready copy.
# Backups of script version 3.5.0 and later hold recovery/ already. This is for
# older archives, and for a night on which the bundles could not be made.
set -euo pipefail
umask 022   # the restore refuses an archive whose payload folders are not 0755

usage() {
  echo "Usage: $0 SOURCE_BACKUP.tar.gz OUTPUT_RECOVERY_READY.tar.gz" >&2
}

fail() {
  echo "ERROR: $*" >&2
  return 1
}

if [ "$#" -ne 2 ]; then
  usage
  exit 2
fi

SOURCE="$(readlink -f "$1")"
OUTPUT="$(readlink -m "$2")"
PROJECT_DIR="${PROJECT_DIR:-/opt/isadoraair}"
SYNDICATED_DIR="${SYNDICATED_DIR:-$HOME/syndicated-ingest}"
OGREMOTE_DIR="${OGREMOTE_DIR:-$HOME/ogremote-ingest}"

for cmd in tar git python3 sha256sum mktemp; do
  command -v "$cmd" >/dev/null 2>&1 || { fail "required command missing: $cmd"; exit 1; }
done
[ -f "$SOURCE" ] || { fail "source archive not found: $SOURCE"; exit 1; }
[ ! -e "$OUTPUT" ] || { fail "output already exists: $OUTPUT"; exit 1; }

for repo in "$PROJECT_DIR" "$SYNDICATED_DIR" "$OGREMOTE_DIR"; do
  [ -d "$repo/.git" ] || { fail "required Git checkout missing: $repo"; exit 1; }
  if git --no-optional-locks -C "$repo" status --porcelain --untracked-files=no | grep -q .; then
    fail "tracked files are dirty in $repo; refusing to build a recovery authority that cannot exactly reconstruct the running checkout"
    exit 1
  fi
done

tar -tzf "$SOURCE" >/dev/null
MANIFEST_CONTENT="$(tar -xzO -f "$SOURCE" ./MANIFEST.txt 2>/dev/null || tar -xzO -f "$SOURCE" MANIFEST.txt 2>/dev/null || true)"
[ -n "$MANIFEST_CONTENT" ] || { fail "MANIFEST.txt missing from source archive"; exit 1; }
BACKUP_APP_SHA="$(printf '%s\n' "$MANIFEST_CONTENT" | grep -E '^IsadoraAir Git SHA:' | sed -E 's/^IsadoraAir Git SHA:[[:space:]]*//' || true)"
CURRENT_APP_SHA="$(git -C "$PROJECT_DIR" rev-parse HEAD)"
if [ "$BACKUP_APP_SHA" != "$CURRENT_APP_SHA" ]; then
  fail "source backup records IsadoraAir $BACKUP_APP_SHA but current checkout is $CURRENT_APP_SHA; package bundles from the exact backup revision instead"
  exit 1
fi

WORKDIR="$(mktemp -d /tmp/isadoraair-recovery-ready.XXXXXX)"
cleanup() { rm -rf "$WORKDIR"; }
trap cleanup EXIT

mkdir -p "$WORKDIR/archive"
tar -xzf "$SOURCE" -C "$WORKDIR/archive"

if [ -e "$WORKDIR/archive/recovery" ]; then
  fail "this archive already contains recovery/ -- use it as it is"
  exit 1
fi
APP_SHA="$CURRENT_APP_SHA"
SYNDICATED_SHA="$(git -C "$SYNDICATED_DIR" rev-parse HEAD)"
OGREMOTE_SHA="$(git -C "$OGREMOTE_DIR" rev-parse HEAD)"
echo "Creating embedded Git bundles..."
PROJECT_DIR="$PROJECT_DIR" SYNDICATED_DIR="$SYNDICATED_DIR" OGREMOTE_DIR="$OGREMOTE_DIR" \
  "$(dirname "${BASH_SOURCE[0]}")/embed_recovery_bundles.sh" "$WORKDIR/archive/recovery"

echo "Building recovery-ready archive..."
tar czf "$OUTPUT" -C "$WORKDIR/archive" .
tar -tzf "$OUTPUT" >/dev/null

# Prove the embedded payload survived the outer repack intact.
VERIFY_DIR="$WORKDIR/verify"
mkdir -p "$VERIFY_DIR"
python3 - "$OUTPUT" "$VERIFY_DIR" <<'PY'
import pathlib, sys, tarfile
archive = pathlib.Path(sys.argv[1])
out = pathlib.Path(sys.argv[2])
with tarfile.open(archive, "r:gz") as tf:
    members = []
    for m in tf.getmembers():
        name = m.name[2:] if m.name.startswith("./") else m.name
        if name == "recovery" or name.startswith("recovery/"):
            m.name = name
            members.append(m)
    tf.extractall(out, members=members, filter="data")
PY
(
  cd "$VERIFY_DIR/recovery"
  sha256sum -c SHA256SUMS
)

OUTPUT_SHA="$(sha256sum "$OUTPUT" | awk '{print $1}')"
OUTPUT_BYTES="$(stat -c%s "$OUTPUT" 2>/dev/null || stat -f%z "$OUTPUT")"

echo
echo "Recovery-ready archive created:"
echo "  $OUTPUT"
echo "  bytes:  $OUTPUT_BYTES"
echo "  sha256: $OUTPUT_SHA"
echo "  IsadoraAir:        $APP_SHA"
echo "  syndicated-ingest: $SYNDICATED_SHA"
echo "  ogremote-ingest:   $OGREMOTE_SHA"
