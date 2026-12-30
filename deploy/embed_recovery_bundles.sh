#!/usr/bin/env bash
# Writes the recovery/ part of a backup: one Git bundle per repository, a manifest and checksums.
# With it one archive and recover_from_backup.sh are enough to rebuild a station.
#
# Usage: embed_recovery_bundles.sh OUTPUT_DIR      (OUTPUT_DIR must not exist)
#
# Each bundle holds the checked-out commit and main, and only if both are part of the published main
# (origin/main): work that nobody has published may hold anything, so it never enters a backup.
# Exit status 3: a repository is missing, its tracked files are changed, or it is not on published
# commits, so no bundle may or could reconstruct the running code. The reason is printed and
# nothing is left behind.
set -euo pipefail
OUTPUT="${1:?Usage: embed_recovery_bundles.sh OUTPUT_DIR}"
PROJECT_DIR="${PROJECT_DIR:-/opt/isadoraair}"
SYNDICATED_DIR="${SYNDICATED_DIR:-$HOME/syndicated-ingest}"
OGREMOTE_DIR="${OGREMOTE_DIR:-$HOME/ogremote-ingest}"
NAMES=(IsadoraAir syndicated-ingest ogremote-ingest)
DIRS=("$PROJECT_DIR" "$SYNDICATED_DIR" "$OGREMOTE_DIR")
export GIT_OPTIONAL_LOCKS=0

[ ! -e "$OUTPUT" ] || { echo "ERROR: $OUTPUT already exists" >&2; exit 1; }
for i in 0 1 2; do
  [ -e "${DIRS[$i]}/.git" ] || { echo "REASON: no Git checkout of ${NAMES[$i]}"; exit 3; }
  changes="$(git --no-optional-locks -C "${DIRS[$i]}" status --porcelain --untracked-files=no)"
  [ -z "$changes" ] || { echo "REASON: tracked files of ${NAMES[$i]} are changed"; exit 3; }
  for ref in HEAD refs/heads/main; do
    [ "$ref" = HEAD ] || git -C "${DIRS[$i]}" show-ref --verify -q "$ref" || continue
    git -C "${DIRS[$i]}" show-ref --verify -q refs/remotes/origin/main \
      && git -C "${DIRS[$i]}" merge-base --is-ancestor "$ref" refs/remotes/origin/main \
      || { echo "REASON: ${ref#refs/heads/} of ${NAMES[$i]} is not part of its published main"; exit 3; }
  done
done

done_ok=0
trap '[ "$done_ok" = 1 ] || rm -rf "$OUTPUT"' EXIT
mkdir -p "$OUTPUT"
git init --bare -q "$OUTPUT/.verify"
COMMITS=()
for i in 0 1 2; do
  refs=(HEAD)
  git -C "${DIRS[$i]}" show-ref --verify -q refs/heads/main && refs+=(refs/heads/main)
  git -C "${DIRS[$i]}" bundle create -q "$OUTPUT/${NAMES[$i]}.bundle" "${refs[@]}"
  git -C "$OUTPUT/.verify" bundle verify -q "$OUTPUT/${NAMES[$i]}.bundle"
  COMMITS+=("$(git -C "${DIRS[$i]}" rev-parse HEAD)")
done
rm -rf "$OUTPUT/.verify"
python3 - "$OUTPUT/recovery-manifest.json" "${COMMITS[@]}" <<'PY'
import datetime, json, pathlib, sys
names = ("IsadoraAir", "syndicated-ingest", "ogremote-ingest")
pathlib.Path(sys.argv[1]).write_text(json.dumps({
    "schema_version": 1,
    "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "mode": "archive_only_online_dependencies",
    "repositories": {n: {"commit": c, "bundle": n + ".bundle"} for n, c in zip(names, sys.argv[2:])},
}, sort_keys=True, indent=2) + "\n", encoding="utf-8")
PY
( cd "$OUTPUT" && sha256sum ./*.bundle recovery-manifest.json | sed 's|  \./|  |' > SHA256SUMS && sha256sum -c --quiet SHA256SUMS )
chmod 0755 "$OUTPUT"
done_ok=1
