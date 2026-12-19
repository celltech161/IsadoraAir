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
| `--replace-units` | also replaces installed ones that differ; each earlier file is kept as `*.before-iweather` |
| `--limits --cpu-quota N --nice N` | limits for the routine speech services of this station |
| `--enable LIST` | starts timers: `alerts`, `beep`, `temperature`, `conditions`, `forecast` |

`--enable` refuses when the data directory, Python environment, speech launcher or units are not ready, and when the
product is not **On** in the Admin. The tool never disables a timer; turning a product off in the Admin is enough, but
also remove its category from the rotations. Speech itself is installed with `deploy/restore/70-tts.sh`; this tool only checks for
it.

The service account is the one `isadoraair-gunicorn.service` runs as. Another can be given with `--user`, never root.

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
