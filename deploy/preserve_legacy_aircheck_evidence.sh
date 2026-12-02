#!/bin/bash
# Preserve the Legacy Aircheck Session-37 incident evidence OUTSIDE the active
# Library, with per-file byte counts and SHA-256 hashes (2.1-A).
#
# Operator-run, per station, BEFORE the retirement release is installed. It
# only ever READS the Library tree. Nothing is moved, renamed, truncated or
# deleted, and no directory is walked recursively: every source file is named
# explicitly (no glob), so an unexpected neighbour is reported, never touched.
#
#   deploy/preserve_legacy_aircheck_evidence.sh \
#       --source-dir /srv/isadoraair/music/Aircheck \
#       --evidence-dir /srv/isadoraair/evidence/legacy-aircheck-session37-KOGR \
#       [--record /path/to/incident-or-provenance-file ...] \
#       [--inventory /srv/isadoraair/music/Aircheck/aircheck-20261124-203605.m4a ...] \
#       [--execute]
#
# Without --execute it is a dry run: it checks every precondition, prints the
# exact plan with byte counts and writes nothing.
#
# Layout it creates (mode 0700; every file 0600/0400):
#   <evidence-dir>/staging-37/segment-00000N.aac  (exact copies, N = 1..5)
#   <evidence-dir>/staging-37/segments.ffconcat
#   <evidence-dir>/partial-37.m4a                  (the hidden partial M4A)
#   <evidence-dir>/records/<name>                  (each --record file)
#   <evidence-dir>/INVENTORY.tsv                   (--inventory: hashed in place, NOT copied)
#   <evidence-dir>/MANIFEST.tsv                    (relative path, bytes, sha256, source)
#   <evidence-dir>/SHA256SUMS                      (sha256sum -c compatible)
#
# Exit status 0 only when every copy was re-read from the evidence directory and
# matches the hash taken from the source before copying, and the source files
# are byte-for-byte unchanged afterwards. The evidence directory must not be
# inside the music Library, the Aircheck directories or the independent
# recorder's staging/publication/recovery directories.
set -euo pipefail
umask 077

SESSION=37
PARTIAL_NAME=".aircheck-20261124-220236.aircheck-partial-37.m4a"
STAGING_SUBDIR=".isadoraair-aircheck-staging/${SESSION}"
SEGMENTS=(segment-000001.aac segment-000002.aac segment-000003.aac segment-000004.aac segment-000005.aac)
CONCAT="segments.ffconcat"

source_dir=""
evidence_dir=""
execute=0
records=()
inventory=()

fail() { echo "preserve_legacy_aircheck_evidence: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --source-dir) source_dir=${2:?}; shift 2 ;;
        --evidence-dir) evidence_dir=${2:?}; shift 2 ;;
        --record) records+=("${2:?}"); shift 2 ;;
        --inventory) inventory+=("${2:?}"); shift 2 ;;
        --execute) execute=1; shift ;;
        -h|--help) sed -n '2,36p' "$0"; exit 0 ;;
        *) fail "unknown argument: $1" ;;
    esac
done
[ -n "$source_dir" ] && [ -n "$evidence_dir" ] || fail "--source-dir and --evidence-dir are required"
case "$source_dir" in /*) ;; *) fail "--source-dir must be absolute" ;; esac
case "$evidence_dir" in /*) ;; *) fail "--evidence-dir must be absolute" ;; esac
# No ".." components: resolve lexically so a crafted path cannot slip past the checks below.
case "$source_dir$evidence_dir" in *"/../"*|*"/.."|*"/./"*) fail "paths must be normalised (no '.' or '..' components)" ;; esac
source_dir=${source_dir%/}
evidence_dir=${evidence_dir%/}

[ -d "$source_dir" ] || fail "source directory does not exist: $source_dir"
[ ! -L "$source_dir" ] || fail "source directory is a symlink: $source_dir"
real_source=$(realpath -e -- "$source_dir")
# The evidence directory itself may not exist yet; resolve its nearest existing ancestor.
probe=$evidence_dir
while [ ! -e "$probe" ]; do probe=$(dirname "$probe"); done
real_probe=$(realpath -e -- "$probe")
real_evidence=${real_probe}${evidence_dir#"$probe"}

reject_inside() { # $1 = candidate, $2 = protected root
    case "$1/" in "$2"/*) fail "evidence directory $1 is inside the protected tree $2" ;; esac
    case "$2/" in "$1"/*) fail "evidence directory $1 contains the protected tree $2" ;; esac
}
for protected in "$real_source" /srv/isadoraair/music /srv/isadoraair/aircheck /srv/isadoraair/waveforms; do
    reject_inside "$real_evidence" "$protected"
done
[ ! -e "$evidence_dir" ] || [ -d "$evidence_dir" ] || fail "evidence path exists and is not a directory"
if [ -d "$evidence_dir" ] && [ -n "$(ls -A -- "$evidence_dir")" ]; then
    fail "evidence directory is not empty: $evidence_dir (refusing to mix or overwrite evidence)"
fi
src_dev=$(stat -c %d -- "$real_source")

declare -a plan_rel plan_src
add() { plan_rel+=("$1"); plan_src+=("$2"); }
for name in "${SEGMENTS[@]}"; do add "staging-${SESSION}/$name" "$source_dir/$STAGING_SUBDIR/$name"; done
add "staging-${SESSION}/$CONCAT" "$source_dir/$STAGING_SUBDIR/$CONCAT"
add "partial-${SESSION}.m4a" "$source_dir/$PARTIAL_NAME"
for rec in "${records[@]}"; do
    [ -f "$rec" ] && [ ! -L "$rec" ] || fail "--record must be a regular file (not a symlink): $rec"
    add "records/$(basename -- "$rec")" "$rec"
done
for inv in "${inventory[@]}"; do
    [ -f "$inv" ] && [ ! -L "$inv" ] || fail "--inventory must be a regular file (not a symlink): $inv"
done

# Every source must exist as a regular, non-symlink file.
for i in "${!plan_src[@]}"; do
    f=${plan_src[$i]}
    [ -f "$f" ] && [ ! -L "$f" ] || fail "missing or not a regular file: $f"
done
# The staging directory must hold exactly the expected entries; anything else is reported and left alone.
staging="$source_dir/$STAGING_SUBDIR"
expected=$(printf '%s\n' "${SEGMENTS[@]}" "$CONCAT" | sort)
actual=$(find "$staging" -mindepth 1 -maxdepth 1 -printf '%f\n' | sort)
if [ "$expected" != "$actual" ]; then
    echo "NOTE: unexpected entries in $staging (they will NOT be copied or touched):" >&2
    comm -13 <(printf '%s\n' "$expected") <(printf '%s\n' "$actual") >&2
    comm -23 <(printf '%s\n' "$expected") <(printf '%s\n' "$actual") | sed 's/^/MISSING: /' >&2
    [ -z "$(comm -23 <(printf '%s\n' "$expected") <(printf '%s\n' "$actual"))" ] || fail "expected evidence files are missing"
fi

echo "== plan ($([ "$execute" = 1 ] && echo EXECUTE || echo DRY RUN)) =="
total=0
for i in "${!plan_src[@]}"; do
    size=$(stat -c %s -- "${plan_src[$i]}")
    total=$((total + size))
    printf '%12d  %s  <-  %s\n' "$size" "${plan_rel[$i]}" "${plan_src[$i]}"
done
for inv in "${inventory[@]}"; do printf '%12d  (inventory only, not copied)  %s\n' "$(stat -c %s -- "$inv")" "$inv"; done
echo "total to copy: $total bytes"
avail=$(df -B1 --output=avail -- "$real_probe" | tail -n 1 | tr -d ' ')
echo "free at evidence location: $avail bytes"
[ "$avail" -gt $((total + total / 10 + 1048576)) ] || fail "not enough free space at the evidence location"
if [ "$(stat -c %d -- "$real_probe")" = "$src_dev" ]; then
    echo "NOTE: the evidence directory is on the same filesystem as the Library; prefer a separate disk if one is available." >&2
fi
[ "$execute" = 1 ] || { echo "dry run only; nothing written. Re-run with --execute."; exit 0; }

# --- execute -------------------------------------------------------------
declare -a before_sha
for i in "${!plan_src[@]}"; do
    before_sha[i]=$(sha256sum -- "${plan_src[$i]}" | cut -d' ' -f1)
done
mkdir -p -- "$evidence_dir"
chmod 700 -- "$evidence_dir"
mkdir -p -- "$evidence_dir/staging-${SESSION}" "$evidence_dir/records"
chmod 700 -- "$evidence_dir/staging-${SESSION}" "$evidence_dir/records"
: > "$evidence_dir/MANIFEST.tsv.tmp"
: > "$evidence_dir/SHA256SUMS.tmp"
printf 'path\tbytes\tsha256\tsource\n' >> "$evidence_dir/MANIFEST.tsv.tmp"
for i in "${!plan_src[@]}"; do
    rel=${plan_rel[$i]}
    dest="$evidence_dir/$rel"
    [ ! -e "$dest" ] || fail "destination already exists: $dest"
    cp --no-clobber --preserve=timestamps -- "${plan_src[$i]}" "$dest"
    chmod 400 -- "$dest"
    bytes=$(stat -c %s -- "$dest")
    sync -- "$dest" 2>/dev/null || true
    got=$(sha256sum -- "$dest" | cut -d' ' -f1)
    [ "$got" = "${before_sha[$i]}" ] || fail "hash mismatch after copy for $rel"
    [ "$bytes" = "$(stat -c %s -- "${plan_src[$i]}")" ] || fail "byte count mismatch after copy for $rel"
    printf '%s\t%s\t%s\t%s\n' "$rel" "$bytes" "$got" "${plan_src[$i]}" >> "$evidence_dir/MANIFEST.tsv.tmp"
    printf '%s  %s\n' "$got" "$rel" >> "$evidence_dir/SHA256SUMS.tmp"
done
printf 'path\tbytes\tsha256\n' > "$evidence_dir/INVENTORY.tsv"
for inv in "${inventory[@]}"; do
    printf '%s\t%s\t%s\n' "$inv" "$(stat -c %s -- "$inv")" "$(sha256sum -- "$inv" | cut -d' ' -f1)" >> "$evidence_dir/INVENTORY.tsv"
done
mv -- "$evidence_dir/MANIFEST.tsv.tmp" "$evidence_dir/MANIFEST.tsv"
mv -- "$evidence_dir/SHA256SUMS.tmp" "$evidence_dir/SHA256SUMS"
chmod 400 -- "$evidence_dir/MANIFEST.tsv" "$evidence_dir/SHA256SUMS" "$evidence_dir/INVENTORY.tsv"

# --- verify: re-read the copies from the evidence directory, and re-hash the sources ---
(cd -- "$evidence_dir" && sha256sum --check --strict --quiet SHA256SUMS) || fail "verification of the evidence copies FAILED"
for i in "${!plan_src[@]}"; do
    [ "$(sha256sum -- "${plan_src[$i]}" | cut -d' ' -f1)" = "${before_sha[$i]}" ] || fail "SOURCE CHANGED during preservation: ${plan_src[$i]}"
done
echo "OK: ${#plan_src[@]} file(s), $total bytes preserved and verified in $evidence_dir"
echo "Source files were not modified. Record the SHA256SUMS digest:"
sha256sum -- "$evidence_dir/SHA256SUMS"
