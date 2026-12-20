# WRJE: correct the updater's weather root (operator procedure)

**Status:** prepared for the operator. It is not run by Claude, by the release, or by an update, and nothing in this
repository touches WRJE. It changes **one value** in the protected updater configuration and changes no updater code.

## Why

WRJE's `/etc/isadoraair/station.json` has `render_values.weather_root` = `/home/dustin/weather-ingest`. The correct
value, for a station that runs weather from the application checkout, is `/opt/isadoraair/weather_ingest`. The active
forecast services already run from the correct place; the value matters because the updater renders and validates the
`wx-*` units against it, and `deploy/provision_iweather.py` reports it as `different` until it is corrected.

Nothing about weather announcements depends on this edit being made at a particular time. Do it in a quiet period, not
during an installation or while an update is running.

## 0. Look first (changes nothing)

```bash
sudo python3 -B - <<'PY'
import json
d = json.load(open("/etc/isadoraair/station.json"))
print("weather_root =", d["render_values"]["weather_root"])
print("other render_values:", {k: v for k, v in d["render_values"].items() if k != "weather_root"})
PY
sudo python3 /opt/isadoraair/deploy/provision_iweather.py | grep -i updater
systemctl is-active isadoraair-updater.service
```

(Only the render values are printed; the file also holds database settings that must not be pasted anywhere.)
Stop here if an update is in progress (Update Center, `/updates/`) or if the value is already
`/opt/isadoraair/weather_ingest`.

## 1. Back up (root-protected)

```bash
sudo install -m 0600 -o root -g root /etc/isadoraair/station.json \
    /root/station.json.before-weather-root.$(date +%Y%m%d-%H%M%S)
sudo sha256sum /etc/isadoraair/station.json /root/station.json.before-weather-root.*
```

The two hashes of the newest copy must be equal. Keep the copy until the next successful update.

## 2. Edit only that value

The script changes exactly one key, refuses if anything else would differ, keeps the owner and mode, and replaces the
file atomically. It prints the old and new value of that key only.

```bash
sudo python3 -B - <<'PY'
import json, os, tempfile
PATH, NEW = "/etc/isadoraair/station.json", "/opt/isadoraair/weather_ingest"
raw = open(PATH, "rb").read()
data = json.loads(raw)
old = data["render_values"]["weather_root"]
if old == NEW:
    raise SystemExit("already correct; nothing changed")
changed = json.loads(raw)
changed["render_values"]["weather_root"] = NEW
rest = lambda d: {**d, "render_values": {k: v for k, v in d["render_values"].items() if k != "weather_root"}}
assert rest(changed) == rest(data), "something other than weather_root would change"
info = os.stat(PATH)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(PATH), prefix=".station.json.")
try:
    with os.fdopen(fd, "w") as out:
        json.dump(changed, out, indent=2); out.write("\n")
    os.chown(tmp, info.st_uid, info.st_gid); os.chmod(tmp, info.st_mode & 0o7777)
    os.replace(tmp, PATH)
except BaseException:
    os.unlink(tmp); raise
print("weather_root:", old, "->", NEW)
PY
sudo ls -l /etc/isadoraair/station.json
```

The file must still be `-rw------- root root`. If it is not, restore the backup (step 5) before doing anything else.

## 3. Validate with the installed updater's own validator

This is the loader the updater runs at start-up, against the installed copy of the protected runtime, and it prints no
secret:

```bash
sudo python3 -B - <<'PY'
import sys
sys.path.insert(0, "/usr/local/libexec/isadoraair-updater")
from pathlib import Path
from isadoraair_updater.config import load_config
config = load_config(Path("/etc/isadoraair/station.json"))
print("valid; weather_root =", config.render_values["weather_root"])
PY
```

It must print `valid; weather_root = /opt/isadoraair/weather_ingest`. Any error: restore the backup (step 5).

## 4. Make the updater read it and check readiness

The updater reads the file when it starts.

```bash
sudo systemctl restart isadoraair-updater.service
sleep 10; systemctl is-active isadoraair-updater.service
sudo journalctl -u isadoraair-updater.service --since "2 minutes ago" --no-pager | tail -n 20
```

Then open **Updates** in the Admin and confirm it reports the service ready and execution in the state it was in before
(armed or disarmed; this procedure does not change `update_execution_enabled`). Run the provisioning report again; the
`updater` line must be gone:

```bash
sudo python3 /opt/isadoraair/deploy/provision_iweather.py | grep -ci updater
```

(`0` is the expected answer.)

## 5. Recovery

Restore the copy and restart the updater:

```bash
sudo install -m 0600 -o root -g root /root/station.json.before-weather-root.<stamp> /etc/isadoraair/station.json
sudo systemctl restart isadoraair-updater.service
```

The station keeps working throughout: this value is read only by the updater, never by playout, Gunicorn or the weather
jobs. If `isadoraair-updater.service` will not start after a restart, restore the copy first, restart again, and report
the journal lines.
