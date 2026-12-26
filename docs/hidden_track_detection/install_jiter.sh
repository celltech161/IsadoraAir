#!/usr/bin/env bash
# install_jiter.sh APP_DIR EVIDENCE_DIR
# Installs exactly one hash-verified package, jiter 0.21.0, in the application's own venv. Run by the operator, as the venv's
# owner, in an authorized maintenance window: docs/hidden_track_detection/JITER_INSTALLATION.md. Restarts nothing.
set -euo pipefail
umask 022
app=${1:?application folder, e.g. /opt/isadoraair}; evidence=${2:?a new folder for the records, outside the application}
version=0.21.0
sha=60c07388a4a4222a42d8b3dc9f003ef051436f546a7674ab85163c9e771cea9e
py="$app/venv/bin/python"
stop() { echo "STOPPED: $1" >&2; exit 1; }
[ -x "$py" ] || stop "no $py"
[ "$(id -un)" = "$(stat -Lc %U "$app/venv")" ] || stop "run this as $(stat -Lc %U "$app/venv"), the owner of $app/venv"
case "$(realpath -m "$evidence")/" in "$(realpath "$app")"/*) stop "the records must be outside the application";; esac
[ ! -e "$evidence" ] || stop "$evidence exists; name a new folder"
mkdir -p "$evidence"
export PYTHONDONTWRITEBYTECODE=1
"$py" - <<'PY' || stop "this interpreter is not the one the wheel is for"
import platform, sys, sysconfig
assert sys.prefix != sys.base_prefix, "not a venv"
assert sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 14) and not sysconfig.get_config_var("Py_GIL_DISABLED")
assert platform.machine() == "x86_64" and platform.libc_ver()[0] == "glibc"
PY
pip() { "$py" -m pip --isolated --disable-pip-version-check "$@"; }
records() { pip list --format=json > "$evidence/packages-$1.json"; pip check > "$evidence/check-$1.txt" 2>&1 || true; }
records before
echo "jiter==$version --hash=sha256:$sha" > "$evidence/jiter.lock"
pip download --quiet --no-deps --only-binary=:all: --require-hashes -r "$evidence/jiter.lock" -d "$evidence" || stop "download or hash check failed; nothing was installed"
echo "$sha  $(echo "$evidence"/jiter-*.whl)" | sha256sum --check
pip install --no-index --find-links "$evidence" --no-deps --only-binary=:all: --require-hashes -r "$evidence/jiter.lock"
records after
"$py" - "$evidence" "$version" <<'PY' || stop "the check after installation failed; see JITER_INSTALLATION.md, Recovery"
import json, sys
from pathlib import Path
import jiter
folder, version = Path(sys.argv[1]), sys.argv[2]
packages = lambda name: {p["name"].lower(): p["version"] for p in json.loads((folder / name).read_text())}
before, after = packages("packages-before.json"), packages("packages-after.json")
assert after.pop("jiter") == version; before.pop("jiter", None)
assert before == after, "other packages changed"
new = set((folder / "check-after.txt").read_text().splitlines()) - set((folder / "check-before.txt").read_text().splitlines())
assert not {line for line in new if "jiter" in line}, new
assert Path(jiter.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
raw = b'{"a": [0.1, -120.0, 5e-324]}'
assert jiter.from_json(raw, allow_inf_nan=False, cache_mode="none", partial_mode=False) == json.loads(raw)
print("jiter", version, "installed in", sys.prefix, "and nothing else changed")
PY
