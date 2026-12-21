# WRJE: correct the updater's weather root (operator procedure)

**Status:** prepared for the operator. It is not run by Claude, by the release, or by an update, and nothing in this
repository touches WRJE. It changes **one value** in the root-owned station configuration and changes no updater code,
no runtime slot and no runtime generation. Revision 2: written for the Phase D architecture (see "What is
authoritative").

## Why

WRJE's `/etc/isadoraair/station.json` has `render_values.weather_root` = `/home/dustin/weather-ingest`. The correct
value, for a station that runs weather from the application checkout, is `/opt/isadoraair/weather_ingest`. The active
forecast services already run from the correct place; the value matters because the protected updater renders and
validates the `wx-*` units against it, and `deploy/provision_iweather.py` reports it as `different` until it is
corrected. Nothing about weather announcements depends on this edit being made at a particular time. Do it in a quiet
period, not during an installation or while an update is running.

## What is authoritative (and what is not)

Both stations use the Phase D protected updater (`docs/UPDATE_CENTER_PHASE_D.md`, `docs/SUPERVISOR_MAINTENANCE.md`):

* `updater-bootstrapd.service` runs the immutable **supervisor**. It starts the **active worker** from the active A/B
  slot (`<slots_root>/A` or `<slots_root>/B`, `slots_root` from `/etc/isadoraair/updater-bootstrap.json`) with
  `--config <worker-config>`, and the worker reads that file **only when it starts**. Which slot is active, and its
  generation, are recorded in the root-owned `runtime_state_path` named by the same bootstrap file.
* `/usr/local/libexec/isadoraair-updater` and `isadoraair-updater.service` are the **legacy** updater. After Phase D the
  legacy service is **masked and inactive**; its code is rollback-only material and is **not** what validates or
  consumes the configuration. Do not validate against it, restart it or start it (it shares a runtime directory with
  the supervisor and would collide with the live worker).
* The slot letter and generation are **discovered, never assumed**: they are read from the runtime state, and the same
  discovery is repeated afterwards to show that nothing moved. (At the time of writing the reviewed runtime is
  generation 16; the procedure compares before and after, it does not hard-code that number.)
* The worker's own configuration validator is `isadoraair_updater.config.load_config` **inside the active slot**. That is
  the loader the worker runs at start-up, so validating with it is validating with what will consume the file.

Only the render values are ever printed. The file also holds database settings; do not paste station files, job files or
`updater-bootstrap.json` anywhere.

## 0. Preconditions and "before" record (changes nothing)

Save the inspector once (root-only; it is a read-only tool that prints no secret). It discovers the supervisor's actual
paths from its unit, the active slot, generation, descriptor, activation and job state, the worker's readiness, and the
facts that must not change.

<!-- script: inspect -->
```bash
sudo install -m 0700 -o root -g root /dev/stdin /root/updater-weather-root-inspect.py <<'PY'
"""Read-only: discover the Phase D updater's state and write a sanitized record (no secrets) as root-only JSON.
usage: inspect.py <record.json> [--against <earlier-record.json>]"""
import hashlib, json, os, re, subprocess, sys
from pathlib import Path

TERMINAL = {"succeeded", "failed", "manual_intervention_required"}


def run(*command, timeout=30):
    done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout.strip(), done.stderr.strip()


def unit_facts(name):
    return {"active": run("systemctl", "is-active", name)[1], "enabled": run("systemctl", "is-enabled", name)[1]}


def flag(show, name):
    found = re.search(r"--%s\s+(\S+)" % re.escape(name), show)
    return found.group(1) if found else None


def jload(path):
    with open(path, "rb") as handle:
        return json.loads(handle.read())


def main(argv):
    record_path = Path(argv[0])
    against = Path(argv[argv.index("--against") + 1]) if "--against" in argv else None
    blockers, notes = [], []
    show = run("systemctl", "show", "-p", "ExecStart", "--value", "updater-bootstrapd.service")[1]
    bootstrap_config, worker_config = flag(show, "config"), flag(show, "worker-config")
    if not bootstrap_config or not worker_config:
        raise SystemExit("cannot discover the supervisor's --config and --worker-config from updater-bootstrapd.service")
    bootstrap = jload(bootstrap_config)
    slots_root, state_path = Path(bootstrap["slots_root"]), Path(bootstrap["runtime_state_path"])
    state = jload(state_path)
    active = state["active_slot"]
    slot_path = slots_root / active
    station_raw = Path(worker_config).read_bytes()
    station = json.loads(station_raw)
    info = os.stat(worker_config)

    record = {
        "worker_config": worker_config, "slot_path": str(slot_path), "slots_root": str(slots_root),
        "active_slot": active, "active_generation": state["active_generation"],
        "active_descriptor_sha256": state["active_descriptor_sha256"], "activation": state.get("activation"),
        "weather_root": station["render_values"]["weather_root"],
        "update_execution_enabled": station.get("update_execution_enabled"),
        "config_mode": oct(info.st_mode & 0o7777), "config_uid": info.st_uid, "config_gid": info.st_gid,
        "config_sha256": hashlib.sha256(station_raw).hexdigest(),
        "units": {name: unit_facts(name) for name in ("updater-bootstrapd.service", "isadoraair-updater.service")},
    }
    if record["activation"] is not None:
        blockers.append("a protected-runtime activation is in progress")
    if record["units"]["updater-bootstrapd.service"]["active"] != "active":
        blockers.append("updater-bootstrapd.service is not active")
    if record["units"]["isadoraair-updater.service"]["enabled"] != "masked":
        notes.append("the legacy isadoraair-updater.service is not masked (expected after Phase D); leave it alone")

    jobs_root = Path(station["jobs_root"])
    states = {}
    for path in sorted(jobs_root.glob("*.json")):
        try:
            states[path.stem] = jload(path).get("state")
        except (OSError, ValueError):
            states[path.stem] = "unreadable"
    record["jobs_not_finished"] = sorted(job for job, value in states.items() if value not in TERMINAL)
    if record["jobs_not_finished"]:
        blockers.append("an update job is not finished: " + ", ".join(record["jobs_not_finished"]))

    code, out, err = run("/usr/bin/python3", "-I", "-B", str(slot_path / "updaterctl.py"), "ping")
    try:
        ping = json.loads(out)
    except ValueError:
        ping = {}
    record["ping"] = {key: ping.get(key) for key in (
        "ok", "protected_runtime_valid", "config_valid", "trusted_repository_ready", "update_execution_enabled",
        "maintenance_busy", "runtime_version")}
    if code != 0 or not ping.get("ok"):
        blockers.append("the protected updater did not answer PING" + (": " + err[:200] if err else ""))
    else:
        for key in ("protected_runtime_valid", "config_valid", "trusted_repository_ready"):
            if ping.get(key) is not True:
                blockers.append(f"PING reports {key} = {ping.get(key)!r}")
        if ping.get("maintenance_busy"):
            blockers.append("the updater reports maintenance in progress")

    if against is not None:
        earlier = json.loads(against.read_text())
        same = ("active_slot", "active_generation", "active_descriptor_sha256", "update_execution_enabled", "config_mode",
                "config_uid", "config_gid", "slot_path", "worker_config")
        for key in same:
            if record[key] != earlier[key]:
                blockers.append(f"{key} changed: {earlier[key]!r} -> {record[key]!r}")
        record["compared_with"] = str(against)

    record["blockers"], record["notes"] = blockers, notes
    fd = os.open(record_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out_file:
        json.dump(record, out_file, indent=2, sort_keys=True)
        out_file.write("\n")
    print(json.dumps({k: record[k] for k in (
        "worker_config", "slot_path", "active_slot", "active_generation", "weather_root", "update_execution_enabled",
        "activation", "jobs_not_finished", "ping", "units", "blockers", "notes")}, indent=2, sort_keys=True))
    print("READY" if not blockers else "NOT READY")
    return 0 if not blockers else 1


sys.exit(main(sys.argv[1:]))
PY
sudo mkdir -p /root/weather-root-evidence && sudo chmod 0700 /root/weather-root-evidence
sudo /usr/bin/python3 -I -B /root/updater-weather-root-inspect.py /root/weather-root-evidence/before.json
sudo systemctl status updater-bootstrapd.service --no-pager | head -n 12
sudo python3 /opt/isadoraair/deploy/provision_iweather.py | grep -i "weather_root\|updater"
```

Stop here unless it printed `READY`. A blocker (an activation in progress, an unfinished update job, maintenance busy, an
unanswered PING, an unready runtime or trusted repository) means the updater is not in a state to restart safely: wait,
or investigate it as its own matter. Also stop if `weather_root` is already `/opt/isadoraair/weather_ingest`.
`before.json` is the record of the slot, generation, descriptor, execution switch and file mode that must be the same
afterwards.

## 1. Back up (root-protected)

The inspector wrote the discovered configuration path into `before.json`; take it from there so no historical path is
assumed.

```bash
CFG=$(sudo python3 -c 'import json;print(json.load(open("/root/weather-root-evidence/before.json"))["worker_config"])')
STAMP=$(date +%Y%m%d-%H%M%S)
sudo install -m 0600 -o root -g root "$CFG" /root/weather-root-evidence/station.json.$STAMP
sudo sha256sum "$CFG" /root/weather-root-evidence/station.json.$STAMP
```

The two hashes must be equal. Keep the copy until the next successful update.

## 2. Change only that value

The editor replaces the one quoted value of `render_values.weather_root` in the file's own text, so every other byte,
the key order and the formatting stay exactly as they are. It refuses unless there is exactly one match, re-parses the
result and compares everything else, keeps the owner and mode, and replaces the file atomically. It prints that one key
only.

<!-- script: edit -->
```bash
sudo /usr/bin/python3 -I -B - "$CFG" /opt/isadoraair/weather_ingest <<'PY'
import json, os, re, sys, tempfile

PATH, NEW = sys.argv[1], sys.argv[2]
raw = open(PATH, "rb").read()
data = json.loads(raw)
old = data["render_values"]["weather_root"]
if old == NEW:
    raise SystemExit("already correct; nothing changed")
text = raw.decode("utf-8")
pattern = re.compile(r'("weather_root"\s*:\s*)(' + re.escape(json.dumps(old)) + r')')
if len(pattern.findall(text)) != 1:
    raise SystemExit("weather_root does not appear exactly once in the expected form; edit it by hand instead")
changed_text = pattern.sub(lambda match: match.group(1) + json.dumps(NEW), text, count=1)
changed = json.loads(changed_text)
rest = lambda d: {**d, "render_values": {k: v for k, v in d["render_values"].items() if k != "weather_root"}}
assert changed["render_values"]["weather_root"] == NEW and rest(changed) == rest(data), "more than weather_root would change"
info = os.stat(PATH)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(PATH), prefix=".station.json.")
try:
    with os.fdopen(fd, "wb") as out:
        out.write(changed_text.encode("utf-8"))
        out.flush(); os.fsync(out.fileno())
    os.chown(tmp, info.st_uid, info.st_gid); os.chmod(tmp, info.st_mode & 0o7777)
    os.replace(tmp, PATH)
except BaseException:
    os.unlink(tmp); raise
print("weather_root:", old, "->", NEW)
PY
sudo ls -l "$CFG"
```

The file must still be `-rw------- root root` (or whatever it was in `before.json`). If not, or if the editor printed
anything unexpected, restore the backup (step 6) before anything else.

## 3. Validate with the active slot's own loader

This is the configuration loader of the **active protected runtime slot** (the slot the inspector discovered), with the
protection checks on. It prints no secret.

<!-- script: validate -->
```bash
sudo /usr/bin/python3 -I -B - "$CFG" <<'PY'
import json, sys
from pathlib import Path

CONFIG = sys.argv[1]
before = json.load(open("/root/weather-root-evidence/before.json"))
sys.path.insert(0, before["slot_path"])
from isadoraair_updater.config import load_config
config = load_config(Path(CONFIG))
assert str(config.render_values["weather_root"]) == "/opt/isadoraair/weather_ingest", config.render_values["weather_root"]
print("valid in slot", before["active_slot"], "; weather_root =", config.render_values["weather_root"])
PY
```

It must print `valid in slot <letter> ; weather_root = /opt/isadoraair/weather_ingest`. Any error: restore the backup
(step 6). Do not continue to step 4 with a file the active runtime does not accept.

## 4. Make the active worker read it (supervisor-managed)

The worker reads the file only at start, and only the supervisor starts it. Restarting the supervisor is the documented
way (`docs/SUPERVISOR_MAINTENANCE.md`, step 5): `SupervisorDaemon.start()` launches the active worker fresh from the
recorded active slot, so the slot, generation and descriptor are untouched. Do not restart or start
`isadoraair-updater.service`.

```bash
sudo systemctl restart updater-bootstrapd.service
sleep 15
systemctl is-active updater-bootstrapd.service
sudo journalctl -u updater-bootstrapd.service --since "3 minutes ago" --no-pager | tail -n 25
```

The unit must be `active`. The journal must show a clean start and "launched active worker"; any line with
`bounded restart`, `exhausted` or `owns the job store` is a failure (go to step 6).

## 5. Verify

```bash
sudo /usr/bin/python3 -I -B /root/updater-weather-root-inspect.py /root/weather-root-evidence/after.json \
    --against /root/weather-root-evidence/before.json
sudo python3 /opt/isadoraair/deploy/provision_iweather.py | grep -ci "weather_root"
```

The inspector must print `READY` with `weather_root` `/opt/isadoraair/weather_ingest`, the **same** `active_slot`,
`active_generation`, execution switch and file mode as before (it reports any difference as a blocker), the protected
runtime valid, the trusted repository ready, and no activation or unfinished job. The provisioning report must no longer
list `weather_root` (`0` is the expected count). Then open **Updates** in the Admin: it must show the updater ready and
execution in the state it had before (armed or disarmed; this procedure does not change `update_execution_enabled`).
Keep `before.json`, `after.json` and the backup.

## 6. Recovery

If any step fails after step 2, restore the copy and make the worker read it again:

```bash
sudo install -m 0600 -o root -g root /root/weather-root-evidence/station.json.<stamp> "$CFG"
sudo /usr/bin/python3 -I -B - "$CFG" <<'PY'
import json, sys
from pathlib import Path
before = json.load(open("/root/weather-root-evidence/before.json"))
sys.path.insert(0, before["slot_path"])
from isadoraair_updater.config import load_config
print("restored file is valid; weather_root =", load_config(Path(sys.argv[1])).render_values["weather_root"])
PY
sudo systemctl restart updater-bootstrapd.service
sleep 15
sudo /usr/bin/python3 -I -B /root/updater-weather-root-inspect.py /root/weather-root-evidence/recovered.json \
    --against /root/weather-root-evidence/before.json
```

Never edit `runtime-state.json`, a runtime slot or the supervisor's files, and never start the masked legacy unit, as a
repair. If the supervisor will not start after the original file is back, report the journal lines; do not improvise.
The station keeps working throughout: this value is read only by the updater, never by playout, Gunicorn or the weather
jobs. The one effect of the restart is that the updater socket is briefly unavailable (the Updates page says so and
recovers by itself).
