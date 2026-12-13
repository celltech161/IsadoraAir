# r0161 manual installation and legacy acceptance on KOGR

Use this procedure only after the exact r0161 commit has been canonically published and the operator has separately authorized the installation window. Confirm the accepted [release notes](r0161.md), [manifest](../../deploy/releases/r0161.json) and [dependency record](r0161_dependencies.json). WRJE acceptance has its own authorization.

## Preflight and sequence

1. Record the published and authorized r0161 commit and recoverable r0160 checkpoint. Include the application venv, source, database and release runtime state in the checkpoint. Capture clean production Git status at r0160, protected runtime generation 16, healthy static generation `51e5be48e614a42e6910`, active services, the analyzer service environment, and health of program audio, encoders, recorder and RBDS. Confirm no active updater job and no analyzer, synchronization, or file repair affecting the proposed acceptance sample. Coordinate with the existing foreign-ID3 work. Leave its timers, jobs and files under their current operator.
2. Confirm an ordinary Update Center read-only plan from r0160 names the separately authorized r0161 SHA. It must show manual Python requirements handling. Protocol 5 and protected runtime generation 16 remain applicable. The trusted backend checks the requirements file digest, but the wheel digest is verified by the operator. Even after NumPy is installed, the plan remains blocked for automatic execution. Launch no Update Center install job, DRY_RUN job or migration approval to clear that gate.
3. In the maintenance window, install and verify the exact wheel in the **application** venv as the existing application owner. The protected updater runs with its own runtime and interpreter. If package qualification fails, stop with source still at r0160 and follow the recovery section.
4. After successful qualification, use the separately authorized manual application fast-forward. Follow the existing exact-SHA manual source practice and restart only Gunicorn. There is no migration or migration companion, static build, nginx change, unit installation or protected-runtime rotation. The next timer-triggered analysis uses a fresh invocation of the same oneshot. Leave `TRACK_ANALYSIS_BACKEND` unset or explicitly `legacy` in the actual app and analyzer environments.

## Exact application-account commands

Run the following from a Bash session as the verified application account. Supply the absolute maintenance evidence directory and the exact SHA from the **separate** authorization. The directory should be new, operator-private and outside the application checkout.

```bash
set -euo pipefail
umask 077
live=/opt/isadoraair
baseline=3a6ecd2e00e1466f443b790f3ae68668af12bacb
accepted=e373832e565a9f950adebd5f725e28fd8de4da03
app_py="$live/venv/bin/python"
: "${R0161_COMMIT:?Supply the exact separately authorized and published r0161 SHA}"
: "${EVIDENCE_DIR:?Supply a new absolute maintenance evidence directory outside the checkout}"
[[ $R0161_COMMIT =~ ^[0-9a-f]{40}$ ]]
[[ $EVIDENCE_DIR = /* ]]
test "$(git -C "$live" rev-parse HEAD)" = "$baseline"
test "$(git -C "$live" branch --show-current)" = main
test -z "$(git -C "$live" status --porcelain)"
test "$(git -C "$live" remote get-url origin)" = https://github.com/celltech161/IsadoraAir.git
test "$(id -un)" = "$(stat -Lc %U "$live/venv")"
test "${TRACK_ANALYSIS_BACKEND:-legacy}" = legacy
case "$(realpath -m "$EVIDENCE_DIR")/" in
  "$(realpath "$live")/"* ) exit 1 ;;
esac
mkdir -m 700 -- "$EVIDENCE_DIR"

git -C "$live" fetch --no-tags origin refs/heads/main:refs/remotes/origin/main
git -C "$live" merge-base --is-ancestor "$R0161_COMMIT" refs/remotes/origin/main
test "$(git -C "$live" rev-parse "$R0161_COMMIT^")" = "$accepted"
test "$(git -C "$live" log -1 --diff-filter=A --format=%H "$R0161_COMMIT" -- deploy/releases/r0161.json)" = "$R0161_COMMIT"
git -C "$live" show "$R0161_COMMIT:deploy/releases/r0161.json" > "$EVIDENCE_DIR/r0161.json"
git -C "$live" show "$R0161_COMMIT:docs/releases/r0161_dependencies.json" > "$EVIDENCE_DIR/dependencies.json"
git -C "$live" show "$R0161_COMMIT:requirements.txt" > "$EVIDENCE_DIR/requirements.txt"
printf '%s  %s\n' 2dc93f382ee43520faebd8f6d5a40d035788afc8052d28522fa4595183b6149b \
  "$EVIDENCE_DIR/requirements.txt" | sha256sum --check

wheel=numpy-2.4.4-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl
wheel_sha=27a8d92cd10f1382a67d7cf4db7ce18341b66438bdd9f691d7b0e48d104c2a9d
wheel_url=https://files.pythonhosted.org/packages/98/7c/21252050676612625449b4807d6b695b9ce8a7c9e1c197ee6216c8a65c7c/$wheel
curl --fail --show-error --silent --location --proto '=https' --tlsv1.2 \
  "$wheel_url" --output "$EVIDENCE_DIR/$wheel"
printf '%s  %s\n' "$wheel_sha" "$EVIDENCE_DIR/$wheel" | sha256sum --check
"$app_py" -m pip --isolated debug --verbose > "$EVIDENCE_DIR/pip-platform.txt" 2>&1
grep -E '^[[:space:]]+cp314-cp314-manylinux_2_(27|28)_x86_64$' "$EVIDENCE_DIR/pip-platform.txt"
"$app_py" - <<'PY'
import platform
import sys
import sysconfig
assert sys.prefix != sys.base_prefix
assert sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 14)
assert not sysconfig.get_config_var("Py_GIL_DISABLED")
assert platform.machine() == "x86_64" and platform.libc_ver()[0] == "glibc"
assert tuple(map(int, platform.libc_ver()[1].split(".")[:2])) >= (2, 27)
print(sys.executable, sys.version, sysconfig.get_config_var("SOABI"), platform.libc_ver())
PY

"$app_py" -m pip --isolated list --format=json > "$EVIDENCE_DIR/packages-before.json"
"$app_py" -m pip --isolated list --local --format=json > "$EVIDENCE_DIR/app-packages-before.json"
before_rc=0
"$app_py" -m pip --isolated check > "$EVIDENCE_DIR/pip-check-before.txt" 2>&1 || before_rc=$?
test "$before_rc" -le 1
cat "$EVIDENCE_DIR/pip-check-before.txt"

printf 'numpy==2.4.4 --hash=sha256:%s\n' "$wheel_sha" > "$EVIDENCE_DIR/numpy.lock"
"$app_py" -m pip --isolated --disable-pip-version-check install --dry-run --ignore-installed \
  --no-index --find-links "$EVIDENCE_DIR" --no-deps --only-binary=:all: \
  --require-hashes -r "$EVIDENCE_DIR/numpy.lock"
```

Review the resolver output, venv recovery checkpoint, and baseline `pip check` before continuing. Existing shared system-package findings may include `python-debian` or `whipper`. A command or interpreter failure is not a baseline dependency finding. Record any existing NumPy distribution and location. If it is already the accepted *verified* app-local wheel, do not reinstall it unnecessarily. If its provenance is unknown, explicitly approve replacement in the venv before continuing. The protected runtime gets no package installation.

```bash
"$app_py" -m pip --isolated --disable-pip-version-check install --force-reinstall \
  --no-index --find-links "$EVIDENCE_DIR" --no-deps --only-binary=:all: \
  --require-hashes -r "$EVIDENCE_DIR/numpy.lock"
"$app_py" -m pip --isolated list --format=json > "$EVIDENCE_DIR/packages-after.json"
"$app_py" -m pip --isolated list --local --format=json > "$EVIDENCE_DIR/app-packages-after.json"
after_rc=0
"$app_py" -m pip --isolated check > "$EVIDENCE_DIR/pip-check-after.txt" 2>&1 || after_rc=$?
test "$after_rc" -le 1
"$app_py" - "$EVIDENCE_DIR" <<'PY'
import json
import sys
import sysconfig
from pathlib import Path
import numpy as np

directory = Path(sys.argv[1])
assert np.__version__ == "2.4.4"
assert Path(np.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
assert np.arange(4, dtype=np.int64).sum() == 6

def inventory(name):
    return {row["name"].lower(): row["version"] for row in json.loads((directory / name).read_text())}

def findings(name):
    return set((directory / name).read_text().splitlines()) - {"", "No broken requirements found."}

for prefix in ("packages", "app-packages"):
    before = inventory(f"{prefix}-before.json")
    after = inventory(f"{prefix}-after.json")
    before.pop("numpy", None)
    assert after.pop("numpy", None) == "2.4.4"
    assert before == after, f"unexpected package changes in {prefix}"
assert not (findings("pip-check-after.txt") - findings("pip-check-before.txt")), "new dependency findings"
print(np.__version__, np.__file__, sysconfig.get_config_var("SOABI"))
PY
```

Inspect the complete before/after reports. The selected interpreter must import the app-local wheel and the dependency findings must have no new issues. Recheck that Update Center still reports manual requirements handling. Proceed only through the separately authorized operator path.

```bash
test "$(git -C "$live" rev-parse HEAD)" = "$baseline"
test -z "$(git -C "$live" status --porcelain)"
test "${TRACK_ANALYSIS_BACKEND:-legacy}" = legacy
git -C "$live" merge --ff-only "$R0161_COMMIT"
test "$(git -C "$live" rev-parse HEAD)" = "$R0161_COMMIT"
test -z "$(git -C "$live" status --porcelain)"
(cd "$live" && "$app_py" -B manage.py check &&
  "$app_py" -B manage.py migrate --check &&
  "$app_py" -B manage.py shell -c 'from django.conf import settings; assert settings.TRACK_ANALYSIS_BACKEND == "legacy"; print("effective_analysis_backend=legacy")')
```

After the actual service environment is verified, the authorized operator restarts `isadoraair-gunicorn.service` only. Gunicorn must reload the accepted waveform/cache readers and account for future single-Track operations. Legacy producer and playback behavior is unchanged. Do not restart or start the analyzer service, its timer, the engine, or other workers for this installation.

## KOGR acceptance

1. Record SHA, tree, clean source status, hash-verified NumPy identity and the unchanged protected runtime generation. Report the deployment as a manual release installation. There should be no synthetic successful updater job.
2. Check Gunicorn health, normal authenticated console and remoteDJ pages, and served static identity `51e5be48e614a42e6910`. Verify program audio, encoder streams, RBDS, recording and normal service lifecycles. Compare with the preflight service identities.
3. Verify no global D4-P variable or batch reanalysis request exists. Compare known stable control Track snapshots and cache hashes across the installation. Choose controls outside scheduled analysis and the independent FLAC repair campaign. Natural changes from already queued work or another operator must be attributed to their own work.
4. Observe the existing analyzer timer and an ordinary completed invocation. An empty poll is acceptable when there is no queued work. For the first naturally eligible analysis or a later individually authorized isolated control Track, verify legacy cache schema 2 and marker authority. Check trusted waveforms and ordinary Repick on approved control data. Keep D4-P and the [Enhanced Sessions pilot](r0161_enhanced_pilot.md) separate.

## Recovery

On dependency/ABI/import failure, keep the source on r0160 and restore the approved application-venv checkpoint or fix the verified app package before any source advance. Do not change the protected updater environment or unrelated shared packages. After source advance, preserve logs and use the established fix-forward or consistent station recovery process. Returning to r0160 requires separately authorized recovery of a compatible source, database and runtime checkpoint. Do not force-reset the live checkout or manufacture updater state. An accepted NumPy wheel can remain installed while legacy is selected. No schema operation is needed for this transition. [Update Center recovery](../UPDATE_CENTER.md#failure-retry-and-rollback) [Consistent recovery](../DISASTER_RECOVERY_RESTORE.md)
