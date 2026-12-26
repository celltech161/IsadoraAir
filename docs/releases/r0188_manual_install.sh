#!/usr/bin/env bash
# The manual installation of r0188, in four steps. Use it only as the station's guide says:
#
#   bash r0188_manual_install.sh begin   RECORD COMMIT TREE MANIFEST_SHA256 PLAN_FINGERPRINT
#   bash r0188_manual_install.sh package RECORD
#   bash r0188_manual_install.sh advance RECORD
#   bash r0188_manual_install.sh confirm RECORD
#
# begin     writes down the authorized identities and checks everything. Changes nothing but the new folder RECORD.
# package   installs the one wheel, jiter 0.21.0, into the application's venv.
# advance   moves the checkout to the authorized commit and restarts Gunicorn at once.
# confirm   asks the Update Center's own planner what is installed. Changes nothing.
#
# Every step repeats the checks of "begin" and stops at the first thing it does not expect. The protected updater, its gate
# for Python requirements, the audio engine and the database are not touched.
set -euo pipefail
umask 022
APP=${APP:-/opt/isadoraair}
BASELINE=cdb637ee72e18db41d4f35fde56170a9d6012d2e       # r0187
ORIGIN=https://github.com/celltech161/IsadoraAir.git
MANIFEST=deploy/releases/r0188.json
REQUIREMENTS_SHA=d13d50e211ff7ac86d317696fac0eccaeade094b6bf33c7b7dcf288dbee58c78
VERSION=0.21.0
WHEEL=jiter-0.21.0-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.whl
WHEEL_SHA=60c07388a4a4222a42d8b3dc9f003ef051436f546a7674ab85163c9e771cea9e
WHEEL_URL=https://files.pythonhosted.org/packages/63/b2/00375e68615cbef1879f754fd659aa933e12c433e31718287017bea78692/$WHEEL
PAGE=http://127.0.0.1:8000/login/
SERVICES="isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck"
export PYTHONDONTWRITEBYTECODE=1

stop() { echo "STOPPED: $1" >&2; exit 1; }
ok() { echo "ok: $1"; }
step=${1:-}; [ $# -ge 2 ] || stop "usage: begin RECORD COMMIT TREE MANIFEST_SHA256 PLAN_FINGERPRINT | package RECORD | advance RECORD | confirm RECORD"
RECORD=$(realpath -m "$2")
PY=$APP/venv/bin/python
repo() { git --no-optional-locks -C "$APP" "$@"; }
# Django of the installed release, with a database connection that cannot write.
django() { (cd "$APP" && PGOPTIONS='-c default_transaction_read_only=on' "$PY" -B manage.py shell -v 0 -c "$1"); }
pip() { "$PY" -m pip --isolated --disable-pip-version-check "$@"; }
page() { curl -s -o /dev/null -m 5 -w '%{http_code}' -H 'X-Forwarded-Proto: https' "$PAGE" || true; }
services() { systemctl show $SERVICES -p Id -p ActiveState -p MainPID -p InvocationID; }
one_service() { systemctl show "$1" -p MainPID -p InvocationID; }

[ -x "$PY" ] || stop "there is no $PY"
[ "$(id -un)" = "$(stat -Lc %U "$APP/venv")" ] || stop "run this as $(stat -Lc %U "$APP/venv"), who owns $APP/venv"
case "$RECORD/" in "$(realpath "$APP")"/*) stop "the record must be outside the application";; esac
# Two of these at once would be one too many. The lock is on the venv's folder and ends with this program.
exec 9<"$APP/venv/"; flock -n 9 || stop "another run of this procedure is active"

if [ "$step" = begin ]; then
    [ $# = 6 ] || stop "begin needs RECORD COMMIT TREE MANIFEST_SHA256 PLAN_FINGERPRINT, all from the authorization"
    [[ $3 =~ ^[0-9a-f]{40}$ && $4 =~ ^[0-9a-f]{40}$ && $5 =~ ^[0-9a-f]{64}$ && $6 =~ ^[0-9a-f]{64}$ ]] || stop "the identities must be complete"
    [ ! -e "$RECORD" ] || stop "$RECORD exists; name a new folder"
    mkdir -p -m 700 "$RECORD"
    printf 'COMMIT=%s\nTREE=%s\nMANIFEST_SHA=%s\nFINGERPRINT=%s\n' "$3" "$4" "$5" "$6" > "$RECORD/authorized"
fi
[ -f "$RECORD/authorized" ] || stop "no $RECORD/authorized; start with begin"
. "$RECORD/authorized"

no_other_update() {
    django 'from updatecenter.models import UpdateJob; import sys; n = UpdateJob.objects.filter(active_lock=1).count(); print("update jobs running:", n); sys.exit(bool(n))' \
        || stop "an Update Center job is active, or the database did not answer"
}

checkout_at() {
    [ "$(repo rev-parse HEAD)" = "$1" ] || stop "the checkout is not at $1"
    [ "$(repo symbolic-ref -q --short HEAD)" = main ] || stop "the checkout is not on the branch main"
    [ -z "$(repo status --porcelain)" ] || stop "the checkout is not clean"
    [ "$(repo config --get remote.origin.url)" = "$ORIGIN" ] || stop "origin is not $ORIGIN"
}

release_is_authorized() {
    repo merge-base --is-ancestor "$COMMIT" refs/remotes/origin/main || stop "$COMMIT is not on the published main"
    repo merge-base --is-ancestor "$BASELINE" "$COMMIT" || stop "$COMMIT does not follow r0187"
    [ "$(repo rev-parse "$COMMIT^{tree}")" = "$TREE" ] || stop "the tree is not the authorized one"
    [ "$(repo show "$COMMIT:$MANIFEST" | sha256sum | cut -d' ' -f1)" = "$MANIFEST_SHA" ] || stop "the manifest is not the authorized one"
    [ "$(repo show "$COMMIT:requirements.txt" | sha256sum | cut -d' ' -f1)" = "$REQUIREMENTS_SHA" ] || stop "requirements.txt is not the expected one"
    [ "$(repo diff -U0 "$BASELINE" "$COMMIT" -- requirements.txt | grep '^[-+][^-+]')" = "+jiter==$VERSION" ] || stop "requirements.txt has other changes"
    # The code of the installed r0187 decides, not that of the release: chain r0001-r0188, signed policy, plan, fingerprint.
    (cd "$APP" && DJANGO_SETTINGS_MODULE=isadoraair.settings "$PY" -B - "$BASELINE" "$COMMIT" "$FINGERPRINT" <<'PY'
import json, os, sys
from pathlib import Path
sys.path.insert(0, os.getcwd())
import django
django.setup()
from updatecenter.protected_release_validator import _production_repository
repository = _production_repository(Path.cwd())
from isadoraair_updater import release
from protected_bootstrap.policy import parse_policy_dict
baseline, commit, fingerprint = sys.argv[1:]
policy = parse_policy_dict(json.loads(Path("deploy/updater_runtime/protected-policy.json").read_text()), label="installed policy")
units = release.resolve_known_managed_units(active_policy=policy)
# This loads and cross-checks the whole chain first.
plan = release.derive_plan(repository, commit, baseline, "r0188", known_units=units)
assert plan.target_commit == commit and plan.releases_in_plan == ("r0188",), "another target"
assert plan.fingerprint == fingerprint, f"the plan's fingerprint is {plan.fingerprint}, not the authorized one"
assert release.manual_blockers(plan, known_units=units) == ("PYTHON_REQUIREMENTS_MANUAL",), "other blockers"
assert plan.services_requiring_restart == ("isadoraair-gunicorn",), "other restarts"
for field in ("migrations_required", "apt_packages_new", "systemd_units_changed", "systemd_units_new_required", "systemd_units_new_optional",
              "systemd_units_removed_or_renamed", "collectstatic_required", "nginx_changed", "runtime_components_changed",
              "manual_bootstrap_required", "protected_runtime_transition"):
    assert not getattr(plan, field), field
print("ok: trusted release chain and plan", plan.fingerprint)
PY
    ) || stop "the trusted planner of the installed release does not confirm the authorized plan"
}

interpreter() {
    "$PY" - <<'PY' || stop "this interpreter or platform is not the one the wheel is for"
import platform, sys, sysconfig
assert sys.prefix != sys.base_prefix, "not a venv"
assert sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 14) and not sysconfig.get_config_var("Py_GIL_DISABLED"), sys.version
assert platform.machine() == "x86_64" and platform.libc_ver()[0] == "glibc", (platform.machine(), platform.libc_ver())
assert tuple(map(int, platform.libc_ver()[1].split(".")[:2])) >= (2, 17), platform.libc_ver()
print("ok: Python", platform.python_version(), platform.machine(), *platform.libc_ver())
PY
}

recovery_checkpoint() {
    # The nightly backup's own receipt, or, if this station's backup writes none, what the operator states.
    if [ -n "${CHECKPOINT:-}" ]; then echo "$CHECKPOINT" > "$RECORD/checkpoint"; ok "recovery checkpoint, stated by the operator: $CHECKPOINT"; return; fi
    "$PY" - "$BASELINE" <<'PY' || stop "no backup of r0187 from the last 30 hours; make one first, or see the guide"
import datetime, json, os, sys
r = json.load(open(os.path.expanduser("~/.local/state/isadoraair/backup-assurance/last-success.json")))
age = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(r["completed_at"].replace("Z", "+00:00"))
assert r["git_sha"] == sys.argv[1] and not r["git_dirty"], "the last backup was made at " + r["git_sha"]
assert datetime.timedelta(0) <= age < datetime.timedelta(hours=30), f"the last backup is {age} old"
print("ok: backup", r["remote_filename"], "of r0187,", round(age.total_seconds() / 3600, 1), "hours old")
PY
}

quiet() {
    local unit
    for unit in isadoraair-analyze.path isadoraair-analyze.timer isadoraair-analyze.service isadoraair-backup.service; do
        case "$(systemctl is-active "$unit" || true)" in active|activating|reloading|deactivating) stop "$unit is still active";; esac
    done
    ok "analyzer and backup are not running"
}

checks() {
    checkout_at "$BASELINE"; ok "r0187, branch main, clean"
    interpreter
    recovery_checkpoint
    quiet
    no_other_update
    echo "checking the release and its plan; this takes up to a minute"
    release_is_authorized
}

# Prints: none, verified, or other. "verified" means the same version, in this venv, and every file as in the verified wheel.
jiter_state() {
    "$PY" - "$VERSION" "$RECORD/$WHEEL" <<'PY'
import importlib.metadata as m, importlib.util, sys, zipfile
from pathlib import Path
version, wheel = sys.argv[1], Path(sys.argv[2])
found = [d for d in m.distributions() if (d.metadata["Name"] or "").lower() == "jiter"]
if not found and importlib.util.find_spec("jiter") is None:
    print("none"); sys.exit()
def same(d):
    root = Path(d.locate_file("")).resolve()
    if d.version != version or not root.is_relative_to(Path(sys.prefix).resolve()): return False
    with zipfile.ZipFile(wheel) as z:
        return all((root / n).is_file() and (root / n).read_bytes() == z.read(n) for n in z.namelist() if not n.endswith("/RECORD") and not n.endswith("/"))
print("verified" if len(found) == 1 and wheel.is_file() and same(found[0]) else
      "other: " + (", ".join(f"{d.version} in {d.locate_file('')}" for d in found) or "a module without package information"))
PY
}

fetch_wheel() {
    [ -f "$RECORD/$WHEEL" ] || { [ -n "${WHEEL_FILE:-}" ] && cp "$WHEEL_FILE" "$RECORD/$WHEEL"; } \
        || curl --fail --show-error --silent --location --proto '=https' --tlsv1.2 "$WHEEL_URL" --output "$RECORD/$WHEEL" || stop "the wheel could not be downloaded"
    echo "$WHEEL_SHA  $RECORD/$WHEEL" | sha256sum --check --quiet || { mv "$RECORD/$WHEEL" "$RECORD/refused-wheel"; stop "the wheel is not the reviewed one"; }
    ok "the wheel has the reviewed SHA-256"
}

inventory() {
    pip list --format=json > "$RECORD/packages-$1.json"; pip list --local --format=json > "$RECORD/packages-local-$1.json"
    local rc=0; pip check > "$RECORD/pip-check-$1.txt" 2>&1 || rc=$?
    [ "$rc" -le 1 ] || stop "pip check could not run"
}

package() {
    checks
    fetch_wheel
    local state; state=$(jiter_state)
    case "$state" in
        verified) ok "jiter $VERSION is already installed, with the files of this wheel; nothing to do"; inventory after; echo existing > "$RECORD/package"; return;;
        none) ;;
        *) stop "an unexpected jiter is installed ($state). Nothing was changed. The operator and the reviewer decide; do not uninstall it";;
    esac
    [ ! -e "$RECORD/package" ] || stop "this record says that the package was installed, but it is not there"
    inventory before
    echo "jiter==$VERSION --hash=sha256:$WHEEL_SHA" > "$RECORD/jiter.lock"
    local args=(install --no-index --find-links "$RECORD" --no-deps --only-binary=:all: --require-hashes -r "$RECORD/jiter.lock")
    pip "${args[@]}" --dry-run > "$RECORD/pip-dry-run.txt" 2>&1 || stop "pip would not install it; see $RECORD/pip-dry-run.txt. Nothing was changed"
    pip "${args[@]}" > "$RECORD/pip-install.txt" 2>&1 || stop "pip failed; see $RECORD/pip-install.txt. The station is still r0187"
    inventory after
    "$PY" - "$RECORD" "$VERSION" <<'PY' || stop "the check after installation failed. The station is still r0187, which does not use jiter: leave everything as it is and report"
import json, sys
from pathlib import Path
folder, version = Path(sys.argv[1]), sys.argv[2]
def packages(name): return {p["name"].lower(): p["version"] for p in json.loads((folder / name).read_text())}
for kind in ("packages", "packages-local"):
    before, after = packages(kind + "-before.json"), packages(kind + "-after.json")
    assert after.pop("jiter", None) == version and before == after, f"unexpected changes in {kind}"
def findings(name): return set((folder / name).read_text().splitlines()) - {"", "No broken requirements found."}
new = findings("pip-check-after.txt") - findings("pip-check-before.txt")
assert not new, new
import jiter
raw = b'{"a": [0.1, -120.0, 5e-324]}'
assert jiter.from_json(raw, allow_inf_nan=False, cache_mode="none", partial_mode=False) == json.loads(raw)
PY
    [ "$(jiter_state)" = verified ] || stop "the installed files are not those of the wheel"
    echo installed > "$RECORD/package"
    ok "jiter $VERSION is installed; no other package changed and there is no new dependency finding"
}

advance() {
    [ -f "$RECORD/package" ] && [ "$(jiter_state)" = verified ] || stop "the package step is not complete"
    checks
    echo "sudo is needed for one thing, the restart of Gunicorn:"
    sudo -v || stop "no sudo; nothing was changed"
    local before_page after_page engine began
    before_page=$(page); [ "$before_page" = 200 ] || stop "the login page answers $before_page now; nothing was changed"
    services > "$RECORD/services-before.txt"; engine=$(one_service isadoraair-engine)
    # Again, directly before the change. From here the keyboard does not interrupt.
    checkout_at "$BASELINE"; no_other_update
    trap '' INT TERM HUP
    began=$(date +%s%N)
    repo -c core.hooksPath=/dev/null merge --quiet --ff-only --no-edit "$COMMIT" || stop "the checkout did not advance. If HEAD is still r0187 nothing changed; otherwise restart isadoraair-gunicorn and report"
    sudo systemctl restart isadoraair-gunicorn || { echo "RUN THIS NOW: sudo systemctl restart isadoraair-gunicorn" >&2; stop "the checkout is r0188, but Gunicorn did not restart"; }
    for _ in $(seq 60); do after_page=$(page); [ "$after_page" = 200 ] && break; sleep 0.5; done
    echo "pages were unavailable for at most $(( ($(date +%s%N) - began) / 1000000 )) ms" | tee "$RECORD/window.txt"
    [ "$after_page" = 200 ] || stop "the login page answers $after_page. Run: sudo systemctl restart isadoraair-gunicorn; then look at journalctl -u isadoraair-gunicorn"
    services > "$RECORD/services-after.txt"
    checkout_at "$COMMIT"
    [ "$(one_service isadoraair-engine)" = "$engine" ] || stop "the audio engine has another process than before; find out why"
    ok "r0188 is in service; the audio engine was not restarted"
    diff "$RECORD/services-before.txt" "$RECORD/services-after.txt" || true
}

confirm() {
    checkout_at "$COMMIT"; [ "$(jiter_state)" = verified ] || stop "jiter is not the installed wheel"
    django '
import sys
from pathlib import Path
from monitoring.services.release_status import installed_release_id
from updatecenter import planner
from library.services import hidden_track_detection as h
root = Path.cwd(); plan = planner.build_plan(root)
print("installed:", plan.installed_release_id, plan.installed_commit, "| Update Center:", plan.safety_status, "| target:", plan.target_release_id, "| schema:", plan.schema_health_status, "| jiter in use:", bool(h.jiter))
assert plan.installed_release_id == "r0188" == installed_release_id(plan.installed_commit) and h.jiter
assert plan.safety_status in (planner.SafetyStatus.UP_TO_DATE, planner.SafetyStatus.READY_TO_PLAN), plan.safety_detail
assert not plan.python_requirements_changed or plan.target_release_id != "r0188"
' || stop "the Update Center does not recognize the installation"
    ok "the Update Center recognizes r0188"
}

case $step in
    begin) checks; ok "everything is as authorized; continue with: package $RECORD";;
    package) package;;
    advance) advance;;
    confirm) confirm;;
    *) stop "unknown step $step";;
esac
