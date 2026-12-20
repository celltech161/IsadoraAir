# iWeather: provisioning a station

What the Admin cannot do: directories, the Python environment, system units, limits. One tool shows the state and does
single, named steps. It complements the full restore (`deploy/restore/`) for a station that already runs.

```bash
sudo python3 /opt/isadoraair/deploy/provision_iweather.py
```

Without `--apply` it changes nothing. `--apply` does only the steps named with it, and stops at the first one that fails
or is refused. It never disables or deletes anything, and never enables a timer unless `--enable` names it.

| Step | Does |
|---|---|
| `--data-dir` | creates `WEATHER_DATA_DIR` if needed and gives it to the application's account, under the restore tooling's path rules |
| `--venv` | creates `weather_ingest/venv` if needed and installs `requirements.txt` (uses the internet) |
| `--station-file` | creates an empty `/etc/isadoraair/iweather.json`, root and service group only |
| `--units` | installs the `wx-*` services and timers that are missing |
| `--replace-units` | also replaces installed ones that run the wrong thing or differ in other ways; each earlier file is kept as `*.before-iweather`. A unit that differs **only** in a schedule, limits or its description is the station's own and is left alone (see below) |
| `--limits --cpu-quota N --nice N` | limits for the routine speech services of this station |
| `--music-bed-dir` | creates `/srv/isadoraair/carts/weather-beds/` for uploaded forecast music beds, owned by the service account (optional: the Admin creates it at the first upload). See [IWEATHER_MUSIC_BED.md](IWEATHER_MUSIC_BED.md) |
| `--enable LIST` | starts timers: `alerts`, `beep`, `temperature`, `conditions`, `forecast`, and `conditions-day`, `forecast-day` (only the day-named timer; see "One timer for every hour") |

`--enable` refuses when the data directory, Python environment, speech launcher or units are not ready, and when the
product is not **On** in the Admin. The tool never disables a timer; turning a product off in the Admin is enough, but
also remove its category from the rotations. Speech itself is installed with `deploy/restore/70-tts.sh`; this tool only checks for
it.

The service account is the one `isadoraair-gunicorn.service` runs as. Another can be given with `--user`, never root.

## What each line of the report means

| State | Meaning |
|---|---|
| `ok` | as shipped |
| `missing` | not there; a named step makes it |
| `different` | a unit that **runs something other than this installation's** `weather_ingest`, an override file that does, or a unit that differs from the template in other settings (`ExecStart`, the account, the working directory...). Compare, then correct |
| `note` | information, or a **local choice**: a schedule (`OnCalendar`, `RandomizedDelaySec`, ...), limits (`CPUQuota`, `Nice`, ...) or a stale `Description`, in the unit or in a `*.d/*.conf` override. Never replaced; override files are never edited |

Whether the poller is needed for a physical weather station: it is not. A station with no gateway has nothing to
provision for one; the NWS observation and the NWS and AMBER alerts need only the data directory, the Python
environment and the poller timer.

## New installation

The restore stages install the environment, data directory and units. A new station starts with no observation source, all
products off, no spoken identity, and alerts waiting for confirmation. Then:

1. Admin: voices and schedule, identity, home county and alert areas, observation source, products.
2. Run the tool and correct what it reports.
3. Enable what the station uses, for example alerts only:

```bash
sudo python3 /opt/isadoraair/deploy/provision_iweather.py --apply --enable alerts
```

## Existing station

On a GW3000 station, save the gateway's passkey **before** installing Release B
([IWEATHER_OBSERVATIONS.md](IWEATHER_OBSERVATIONS.md), "The gateway's passkey").

Run the plan first and read every line that is not `ok`. `different` on a unit may be a deliberate local change: compare
before replacing. Typical repairs:

```bash
sudo python3 /opt/isadoraair/deploy/provision_iweather.py --apply --data-dir --venv --station-file --units
```

- **Units that run an old `weather-ingest` directory:** `--replace-units`. Enabled timers stay enabled and use the new
  service from their next run.
- **Files in the data directory that belong to another account:** the tool names them and does not change them.
- **The updater points at an old directory:** `render_values.weather_root` in the protected updater configuration must be
  `/opt/isadoraair/weather_ingest`. The tool reports it but never edits that file. The procedure is in
  [WEATHER_INGEST_MONOREPO.md](WEATHER_INGEST_MONOREPO.md).

The Update Center does not install or change `wx-*` units. After a release that changes their templates, use this tool.

The `Description=` lines of five shipped service templates still say "Piper TTS" although speech is chosen in the Admin
(Kokoro by default). They are left as they are on purpose: a template change in an ordinary release would be an
`UNKNOWN_MANAGED_UNIT` manual blocker for the Update Center. It is cosmetic and affects nothing. A station that wants the
wording changed edits the installed unit, or adds a `Description=` override, and the tool reports it as a note; a later
release that carries unit changes through the protected policy can correct the templates.

## One timer for every hour (WRJE)

`wx_forecast.py --voice auto` picks the announcer for the current hour from the Admin's schedule, so **one** day-named
timer per forecast can make the recording at every hour; the night-named timers are not needed. WRJE's arrangement keeps
both day-named timers enabled with an hourly override, and the night-named timers disabled:

```ini
# /etc/systemd/system/wx-forecast-1day-day.timer.d/10-hourly.conf   (and the same for wx-forecast-3day-day.timer.d)
[Timer]
OnCalendar=
OnCalendar=*-*-* *:00:00
RandomizedDelaySec=0
AccuracySec=1s
```

```bash
sudo systemctl daemon-reload
sudo python3 /opt/isadoraair/deploy/provision_iweather.py --apply --enable conditions-day,forecast-day
```

`--enable ...-day` starts only the day-named timers. The report shows the override file as a `note`, and
`--replace-units` leaves it and the timers alone. The empty `OnCalendar=` line clears the shipped schedule; without it
the hourly time is added to the shipped ones.

## Local maintenance the tool does not do

* **The updater's `render_values.weather_root`** (protected, root-owned): see
  [iweather_release_d/WRJE_UPDATER_WEATHER_ROOT.md](iweather_release_d/WRJE_UPDATER_WEATHER_ROOT.md). The report names it
  when it differs; the tool never edits it.
* **Old directories** (`/home/.../weather-ingest`), legacy scripts and the retired weather-alert monitor are never removed
  by this tool or by an update. They are kept for recovery until the operator decides otherwise; do not restore the
  retired alert monitor (it publishes a file the engine does not accept).

## CPU limits

Speech is most of iWeather's CPU use. Routine announcements never synthesize at the same time as one another: they take
turns, waiting at most two minutes. Alerts do not wait for them. Unchanged announcements are not rendered again.

Limits are per station and off by default. On WRJE's i5-4590, 22.6 seconds of audio took about 14.5 seconds unrestricted,
and about 28.4 seconds with:

```bash
sudo python3 /opt/isadoraair/deploy/provision_iweather.py --apply --limits --cpu-quota 150 --nice 10
```

They do not apply to alert polling and alert speech, nor to a routine announcement that the poller renders again because
an alert it mentions has changed. To remove them, delete `50-iweather-limits.conf` from each `wx-*.service.d` directory in
`/etc/systemd/system` and run `systemctl daemon-reload`.

## Closing the receiver to the internet

The gateway cannot log in, so `/wx/gw3000` is reachable without an account, by HTTP and through the HTTPS site. If the
web server can be reached from the internet, so can this address. The receiver refuses everything on a station that has
selected an NWS station or no observations. On a GW3000 station, set `allowed_networks` and `passkey`. The passkey is
easiest to copy before Release B is installed: see "The gateway's passkey" in
[IWEATHER_OBSERVATIONS.md](IWEATHER_OBSERVATIONS.md). These two settings are sufficient by themselves.

As a second barrier, nginx can refuse earlier. Put this block, with the gateway's own address, in **every** server block
that serves the application, before including `isadoraair-locations.conf`:

```nginx
location = /wx/gw3000 {
    allow 192.0.2.10;      # the gateway
    deny  all;
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

In the port 80 server it replaces the existing `location /wx/gw3000`. Check with `nginx -t` before reloading. Nothing
installs this rule automatically.
