# r0167 installation, Weather coordination and acceptance

Use the protected Update Center job from a clean, accepted r0166 at `90c2a9bfa8ec35cefa49e17b12e9c9f73dff6ede`.
Obtain the published r0167 SHA and manifest digest from the authorized release record. Update Center installs the
release commit, `ac114c80dbb0c217e7bee571ce177e5c0ef4d876`, which introduced the manifest. This runbook was corrected
after that commit: **read it from GitHub `main`, not from the installed checkout**, whose copy is the earlier one.
**The operator must coordinate Weather separately from Update Center.** The Bash blocks apply to the reviewed KOGR inventory. On any
other station, adapt and verify the inventory under that station's own authorization. **Installing at WRJE is a
separate procedure with its own authorization** ([WRJE plan](#wrje-acceptance-plan-separate-authorization)). Keep this
guide available outside the live checkout before starting.

This release changes Weather source files, Weather settings and the Admin. It restarts Gunicorn and Monitoring only:
**the audio engine is not restarted and playout is not interrupted.** The timer-driven Weather programs load their
code afresh at each run, so they are paused around the job. Otherwise one could start after the source advance and
before the migration, and ask the database for columns that do not exist yet.

## Prerequisites (before the window)

1. **Preserve KOGR's GW3000 passkey (mandatory; the installation is not started without it).** The gateway makes the
   passkey and sends it with every report. r0166 stores it in `/var/lib/isadoraair/weather/latest_weather.json`.
   r0167 stops storing it, and the first accepted report after the update overwrites that copy. There is no other
   copy on the host, and no gateway setting has to change. Save it first, on the station's own computer. The command
   writes `/etc/isadoraair/iweather.json` without showing the passkey and does nothing if the file already exists.
   The r0166 software ignores the file.

   Read-only checks made 2026-12-18 (station time) before this release was prepared: the stored report holds a passkey (32
   characters) and `/etc/isadoraair/iweather.json` does not exist.

```bash
sudo python3 - <<'EOF'
import grp, json, os, pathlib, pwd, subprocess
REPORT = pathlib.Path("/var/lib/isadoraair/weather/latest_weather.json")      # WEATHER_DATA_DIR
TARGET = pathlib.Path("/etc/isadoraair/iweather.json")
key = json.loads(REPORT.read_text()).get("PASSKEY") or ""
if not key:
    raise SystemExit("There is no passkey in the stored report. Nothing was written.")
user = subprocess.run(["systemctl", "show", "-P", "User", "isadoraair-gunicorn.service"],
                      capture_output=True, text=True, check=True).stdout.strip()
group = pwd.getpwnam(user).pw_gid
handle = os.open(TARGET, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
os.fchown(handle, 0, group)
os.fchmod(handle, 0o640)
with os.fdopen(handle, "w") as out:
    json.dump({"gw3000": {"passkey": key}}, out, indent=2)
print(f"Saved a passkey of {len(key)} characters in {TARGET}, group {grp.getgrgid(group).gr_name}.")
EOF
```

   Then **prove the saved copy** against the gateway's current report. This prints facts, never the passkey. All
   four must hold: the file exists and is `root:<service group>` mode 0640; its passkey has the same length as the
   stored report's; they are equal; and the stored report is current (it is renewed every 16 to 60 seconds).

```bash
stat -c '%U:%G %a %s bytes %n' /etc/isadoraair/iweather.json
python3 - <<'EOF'
import json, pathlib, time
report = pathlib.Path("/var/lib/isadoraair/weather/latest_weather.json")
saved = json.loads(pathlib.Path("/etc/isadoraair/iweather.json").read_text())["gw3000"]["passkey"]
live = json.loads(report.read_text()).get("PASSKEY") or ""
print("saved length", len(saved), "| stored report length", len(live), "| equal", saved == live,
      "| report age seconds", round(time.time() - report.stat().st_mtime))
EOF
```

   Keep a second copy of the passkey where the station's passwords are kept: the file is not in the ordinary backups.
   Do not add `allowed_networks` now. That is acceptance step K5, after the update.

   If the passkey cannot be saved and proven, **stop**: do not install. With the file missing the receiver would
   accept any sender, and the only copy of the passkey would be gone after the first report.

2. **Station identity.** KOGR's spoken name, frequency and place are filled in once, automatically, only when Station
   Info has the call letters `KOGR-LP` and Weather Configuration has KOGR's home county and forecast grid (both read
   2026-12-18). Recheck at the window, because nothing is filled in where wording has already been set. The filling in
   is done by `manage.py dump_weather_config` (every Weather job runs it) or by opening Weather Configuration in the
   Admin. Reading the configuration in a shell, as below, does not do it.

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py shell -c '
from library.models import StationInfo
from weather.models import WeatherConfig
print("call letters", [s.call_letters for s in StationInfo.objects.all()])
c = WeatherConfig.load()
print("home county", c.nws_alert_zone, "| grid", c.nws_forecast_office, c.nws_forecast_grid_x, c.nws_forecast_grid_y)
')
```

3. **Weather Health notifications (required, unchanged from r0166).** Failed routine regeneration keeps last-good
   audio, and that acceptance depends on Weather Health monitoring being enabled with warning notifications
   configured and management email delivery working.

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py shell -c '
from monitoring.models import MonitorCheck, NotificationConfig
for c in MonitorCheck.objects.filter(kind="weather"):
    print("check", c.pk, c.name, "enabled", c.enabled, "warning", c.notify_on_warning, "critical", c.notify_on_critical)
n = NotificationConfig.load()
print("notifications", n.enabled, "cooldown_minutes", n.cooldown_minutes, "recipients", bool(n.recipients))
')
```

4. **Runtimes.** r0167 adds no dependencies. Run the read-only Weather diagnostics and require its voice and persona
   readiness facts to be ready.

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py weather_diagnostics)
```

5. **Quiet window and coverage.**
   - Choose the shortest quiet interval with no active spoken alert awaiting delivery: the alert record must show
     `active` false, or a generation that has already aired.
   - Arrange independent EAS and weather monitoring, and the station's emergency coverage procedure, for the whole
     window. Pausing the pollers stops new detection, including updates and cancellations.
   - Preserve all source snapshots, generation records, receipts and playback evidence.

6. **Plan.** Confirm r0166 is accepted and Update Center shows an exact single-release plan:
   - migration `weather.0011_iweather_observations_identity` (additive, 16 `AddField`);
   - restarts of Gunicorn and Monitoring only: **if the plan lists the engine, stop and do not submit it**;
   - no dependency, static, unit, nginx or protected-runtime work.

   Expect a few seconds without the web interface and Admin while Gunicorn restarts. The gateway's reports in that
   interval are refused by the unreachable receiver and the next one (16 to 60 seconds later) is accepted. No playout
   interruption is expected. An operator still verifies transmitter audio and each Internet output afterwards.

## Capture while polling is active

Use one Bash shell throughout, as the station operator, with sudo for systemd changes. Stop at a failed check and use
the recovery section below. Save the printed capture directory. Inspect the effective commands, timer calendars and
drop-ins before proceeding. KOGR's inventory has nine timers: the analyzer, the NWS and AMBER pollers, the four
forecast and temperature timers, and the WxAlert beep timer. The analyzer is paused as in r0166 although this
release does not change it.

```bash
wxdir=$(mktemp -d "$HOME/r0167-window.XXXXXXXX") || exit 1
printf 'Window capture %s\n' "$wxdir"
wxproducers=(wx-update-local-data.timer amber-alert-poll.timer wx-current-temp.timer
             wx-forecast-1day-day.timer wx-forecast-1day-night.timer
             wx-forecast-3day-day.timer wx-forecast-3day-night.timer wx-alert-beep.timer)
wxtimers=(isadoraair-analyze.timer "${wxproducers[@]}")
wxservices=("${wxtimers[@]/%.timer/.service}")
wxrefresh=(isadoraair-gunicorn.service isadoraair-monitoring.service)
wxuntouched=(isadoraair-engine.service)

wx_capture() {
    local unit state enabled
    for unit in "${wxtimers[@]}"; do
        [[ $(systemctl show -p LoadState --value "$unit") == loaded ]] || return 1
        state=$(systemctl show -p ActiveState --value "$unit") || return 1
        enabled=$(systemctl show -p UnitFileState --value "$unit") || return 1
        [[ $state == active || $state == inactive ]] && [[ -n $enabled ]] || return 1
        printf '%s %s %s\n' "$unit" "$state" "$enabled"
    done
}
wx_processes() {
    systemctl --timestamp=us+utc show "${wxrefresh[@]}" "${wxuntouched[@]}" -p Id -p ActiveState -p MainPID \
      -p InvocationID -p ExecMainStartTimestamp -p ExecMainStartTimestampMonotonic -p WorkingDirectory
}
wx_journals() {
    local control=/srv/isadoraair/music/.media-publication
    if [[ -d $control ]]; then
        find "$control" -maxdepth 1 -name '*.json' -print
    else
        [[ -x /srv/isadoraair/music && ! -e $control ]]
    fi
}
wx_assets() {
    (cd /opt/isadoraair && ./venv/bin/python manage.py shell -c '
import json, time
from pathlib import Path
from django.conf import settings
from isadoraair import wx_alert_state as alerts
from library.models import Category, Track
from library.services import waveform_cache
from weather import provenance
from weather.models import WeatherConfig
data = Path(settings.WEATHER_DATA_DIR)
print("global analysis backend", settings.TRACK_ANALYSIS_BACKEND)
for code in ("WxTemp", "WxObs", "WxForecast", "WxAlert"):
    cat = Category.objects.filter(code=code).first()
    print(code, "category analysis_backend", getattr(cat, "analysis_backend", None) if cat else None)
    prov, error = provenance.read_provenance(data, code)
    print(code, "provenance", error or prov.get("generated_at"))
    for t in Track.objects.filter(category__code=code).select_related("category", "artist"):
        p = Path(t.filepath)
        match = bool(prov and p.is_file() and prov.get("final_path") == str(p)
                     and prov.get("sha256") == provenance.sha256_of(p))
        print(t.pk, p, t.category.code, t.ready2air, t.title, t.artist.name if t.artist else None,
              t.duration_seconds, t.cue_marker_revision, waveform_cache.validate(t).status,
              "provenance matches", match)
cfg = WeatherConfig.load()
print("nws_alert_zone", cfg.nws_alert_zone, "areas", cfg.nws_alert_areas, "alert_sound_enabled", cfg.alert_sound_enabled,
      "trigger events", cfg.alert_sound_trigger_events, "timed_reminders", cfg.timed_reminders_enabled)
for field in ("observation_provider", "nws_observation_station", "observation_fallback_enabled", "nws_contact_email",
              "spoken_station_name", "spoken_frequency", "spoken_locality", "spoken_fallback_locality",
              "time_of_day_greeting", "forecast_intro", "forecast_signoff", "forecast_include_conditions",
              "temperature_product_enabled", "conditions_product_enabled", "forecast_product_enabled",
              "identity_seeded"):
    print(field, repr(getattr(cfg, field, "(absent before r0167)")))
try:
    state, error = alerts.read_state(alerts.state_path(data), accept_legacy=True)
except TypeError:
    state, error = alerts.read_state(alerts.state_path(data))
print("alert record", error or {k: state.get(k) for k in
      ("schema_version", "baseline", "active", "generation", "published_at", "delivered_at", "valid_until", "last_error")})
print("live alert", alerts.audio_identity(alerts.audio_path(Path(settings.LIBRARY_ROOT).resolve())))
# Facts only. The passkey itself is never printed.
report = data / "latest_weather.json"
if report.is_file():
    stored = json.loads(report.read_text())
    print("gateway report age seconds", round(time.time() - report.stat().st_mtime),
          "| PASSKEY in stored report", bool(stored.get("PASSKEY")), "| processed_weather.json PASSKEY",
          bool(json.loads((data / "processed_weather.json").read_text()).get("PASSKEY"))
          if (data / "processed_weather.json").is_file() else "(no file)")
for name in ("observation_status.json", "gateway_refused.json", "nws_station_observation.json"):
    p = data / name
    print(name, "present, age seconds %d" % (time.time() - p.stat().st_mtime) if p.is_file() else "absent")
')
    stat -c 'iweather.json %U:%G %a %s bytes' /etc/isadoraair/iweather.json 2>&1
}
wx_capture > "$wxdir/timers.before" && cat "$wxdir/timers.before"
wx_processes > "$wxdir/processes.before" && cat "$wxdir/processes.before"
systemctl cat "${wxtimers[@]}" "${wxservices[@]}" > "$wxdir/units.before" && cat "$wxdir/units.before"
systemctl list-timers --all --no-pager "${wxtimers[@]}"
git -C /opt/isadoraair rev-parse HEAD
git --no-optional-locks -C /opt/isadoraair status --porcelain
wx_journals
wx_assets > "$wxdir/assets.before" && cat "$wxdir/assets.before"
```

Require all of the following before continuing:
- nine captured timers with the expected enabled states;
- healthy services, a clean checkout at r0166 and an empty journal inventory;
- an alert record with nothing awaiting delivery;
- `iweather.json` present as `root:<service group> 640`, and a gateway report younger than a minute;
- Weather Tracks 37635 (WxTemp), 37636 (WxObs) and 37637 (WxForecast) ready, and the alert record as it was.

Keep operational records private. The capture holds no passkey. If you keep `assets.before`, check it first.

## Hold and drain

Exclude manual Weather jobs, service starts and retries from this point through the process checks. **During the
window nobody may run `manage.py publish_media --recover`, `manage.py analyze_tracks` or a reanalysis of Weather
media.** Drain and exclude all other work touching any Weather destination. A syndicated job or private MITD batch
limited to its own paths does not touch Weather. If uncertain, defer the window. Do not change unrelated timers,
selectors or the global analysis backend.

One path is deliberately not paused, as in r0166: the road-conditions audio generator resolves the Weather voice
schedule through `WeatherConfig`. A run that starts in the few seconds between the source advance and the migration
fails once and is repeated by its next scheduled run. It publishes nothing Weather-related. Check its journal after
the window.

Define both functions **before** the hold. Restore uses the saved active set only, analyzer first. The persistent
polling timers may catch up immediately. Preserve each timer's enablement throughout.

```bash
wx_restore() {
    local unit state enabled
    [[ $(wc -l < "$wxdir/timers.before") == 9 ]] || return 1
    while read -r unit state enabled; do
        if [[ $state == active ]]; then
            sudo systemctl start "$unit" || return 1
        fi
    done < "$wxdir/timers.before"
    wx_capture > "$wxdir/timers.after" || return 1
    diff -u "$wxdir/timers.before" "$wxdir/timers.after" || return 1
    systemctl list-timers --all --no-pager "${wxtimers[@]}"
}
wx_drain() {
    local unit state pending jobs
    while :; do
        pending=0
        for unit in "${wxtimers[@]}"; do
            [[ $(systemctl show -p ActiveState --value "$unit") == inactive ]] || return 1
        done
        for unit in "${wxservices[@]}"; do
            state=$(systemctl show -p ActiveState --value "$unit") || return 1
            case "$state" in
                inactive) ;;
                active|activating|deactivating|reloading) echo "Waiting for $unit"; pending=1 ;;
                *) echo "Check $unit ($state)"; return 1 ;;
            esac
        done
        jobs=$(systemctl list-jobs --no-legend --no-pager) || return 1
        printf '%s\n' "$jobs"
        for unit in "${wxtimers[@]}" "${wxservices[@]}"; do
            if [[ $jobs == *"$unit"* ]]; then pending=1; fi
        done
        (( pending )) || break
        sleep 2
    done
    ps -eo pid,ppid,etime,args | grep -E '[u]pdate_local_wx_data\.py|[a]mber_(poll|alert)\.py|[w]x_(alert|alert_beep|forecast)\.py|[c]urrent_temp\.py|[p]ublish_weather_asset|[a]nalyze_tracks|[p]ublish_media|[r]emove_track_file|[g]et_mitd\.py|[r]ecover_all|[w]x_alert_delivery' || [[ $? == 1 ]]
    wx_journals
}
```

Authorize sudo in advance. Stop only the timer units, and let running services and their children finish. Never kill
a live publication.

```bash
sudo -v && wx_capture > "$wxdir/timers.check" &&
  diff -u "$wxdir/timers.before" "$wxdir/timers.check" &&
  sudo systemctl stop "${wxtimers[@]}" && wx_drain
```

Repeat `wx_drain` until there are no relevant queued jobs or processes. Recheck that the alert record has nothing
awaiting delivery. Keep the hold short.

## Install and verify before resuming

Submit the approved plan through Update Center. Watch the job through:
1. source advance;
2. the additive migration `weather.0011_iweather_observations_identity`;
3. the two managed restarts (Gunicorn, then Monitoring), and **no engine restart**;
4. successful postflight.

Do not start a second job or issue an out-of-band restart on an ambiguous result.

```bash
git -C /opt/isadoraair show -s --format='%H %T' HEAD
git --no-optional-locks -C /opt/isadoraair status --porcelain
sha256sum /opt/isadoraair/deploy/releases/r0167.json
(cd /opt/isadoraair && ./venv/bin/python manage.py showmigrations weather | tail -n 3)
wx_processes > "$wxdir/processes.after" && diff -u "$wxdir/processes.before" "$wxdir/processes.after"
systemctl is-active "${wxrefresh[@]}" "${wxuntouched[@]}"
journalctl --no-pager -u isadoraair-gunicorn.service -u isadoraair-monitoring.service --since '15 minutes ago'
journalctl --no-pager -u isadoraair-engine.service --since '15 minutes ago'
wx_drain
wx_assets > "$wxdir/assets.installed" && cat "$wxdir/assets.installed"
```

**Units.** Require:
- Gunicorn and Monitoring active, with different nonzero MainPIDs and new InvocationIDs;
- `ExecMainStartTimestamp` values later than the protected job log's `milestone: source_advanced` entry;
- `service_restarted_isadoraair_gunicorn` and `…_monitoring` in that order, then a successful postflight;
- the **engine's MainPID, InvocationID and start timestamp identical to `processes.before`**, and no engine
  milestone in the job log;
- `[X] 0011_iweather_observations_identity`.

**Audio.**
- Confirm healthy web access and uninterrupted, advancing Track playback.
- Listen independently to the transmitter program and each Internet stream.
- Check normal encoder delivery and fresh monitoring audio evidence.

**Gateway receiver and passkey.** Wait for the next gateway report (16 to 60 seconds after Gunicorn is up), then
compare `assets.installed` with `assets.before`. Require:
- the gateway report age under one minute and **no `gateway_refused.json`** (or none newer than the restart);
- the stored report `latest_weather.json` **no longer contains a PASSKEY** (`PASSKEY in stored report False`).
  `processed_weather.json` may still hold the copy r0166 wrote: only the weather job rewrites it, and that job is
  still paused. It is checked after the restore, not here;
- `iweather.json` unchanged (`root:<service group> 640`, same size);
- if a refusal is recorded, Weather Health names the reason: compare the file with the proven passkey of
  prerequisite 1 and correct only the file.

**Weather settings.** On KOGR, expect:
- `nws_alert_zone`, `nws_alert_areas`, the beep settings and timed reminders **unchanged** from `assets.before`;
- `observation_provider` empty (Not chosen yet), the three product settings empty (As before), the fallback off, the
  NWS contact empty and the NWS observation station empty;
- the spoken identity not yet filled in unless the Admin page has been opened (see **Station identity** below);
- each Weather category's `analysis_backend` and the global analysis backend unchanged;
- Tracks 37635, 37636 and 37637 with the same IDs and paths.

**Station identity (before the restore).** Fill it in now, so that it is checked before any product is rendered. An
ordinary configuration read does not do this. The command prints the whole configuration, so discard its output:

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py dump_weather_config > /dev/null) && wx_assets > "$wxdir/assets.seeded" && cat "$wxdir/assets.seeded"
```

Require `identity_seeded` true, `spoken_station_name` `Oak Grove Radio`, `spoken_frequency`
`ninety-eight point five`, `spoken_locality` `Minneapolis`, the greeting off, and no introduction or signoff. If the
three spoken values are empty, the station was not recognised and will not be filled in later: enter them in Weather
Configuration (Station and On-Air Identity), save, and check again before restoring the timers.

Resolve any remaining journal before resuming producers. Only after these checks, restore the captured active set:

```bash
wx_restore
```

## Expected temporary behaviour

- **Before restore.** Nothing writes new alert state or new routine audio while the timers are paused. The last
  published Weather audio stays in rotation.
- **After restore.** The persistent timers catch up. The first NWS poll after restore also writes
  `observation_status.json`. The poller handles alerts before observations. A KOGR gateway report is used as before.
- **Pressure trend.** It is spoken only when the source in use has three hours of history. Until then it is left
  out, not "steady".
- **Unchanged words.** A product whose words are unchanged is confirmed and not synthesized again for up to three
  hours. A run that "already says this; it stays" is normal.

## Verify the first polls and the first routine runs

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py weather_diagnostics)
systemctl show wx-update-local-data.service amber-alert-poll.service -p Result -p ExecMainStatus -p ExecMainExitTimestamp
wx_assets > "$wxdir/assets.firstpoll" && cat "$wxdir/assets.firstpoll"
stat -c '%y %n' /var/lib/isadoraair/weather/processed_weather.json
```

Require all of the following:
- **Poll results.** The NWS and AMBER poll services exited successfully after the restore time.
- **Processed report.** After the first successful `wx-update-local-data` run since the restore,
  `processed_weather.json` has been modified since the restore and holds no PASSKEY
  (`processed_weather.json PASSKEY False`). A run without a current gateway report does not rewrite the file: check
  again after a run that had one.
- **Coverage.** `nws_alert_coverage` is ready, the last complete answer is fresh and there is no local publication
  failure. Alert settings and the alert record agree with `assets.before`.
- **Observation Source.** The line reads as for a gateway station that has not chosen yet and receives reports
  ("current", or its not-chosen wording), with no refusal.
- **Local private file.** Weather Health reports it as in use for the gateway, and never shows a value.
- **Products.** No product shows a failed run. Nothing is reported as off but still in a rotation.

Then check every producer on its next natural run. A prior success timestamp does not prove post-installation
execution.

```bash
systemctl show "${wxservices[@]}" -p Id -p Result -p ExecMainStatus -p ExecMainStartTimestamp -p ExecMainExitTimestamp
systemctl list-timers --all --no-pager "${wxtimers[@]}"
wx_journals
```

## Abort, emergency coverage and forward-only recovery

- **Before installation**, with no job able to advance source and r0166 source confirmed authoritative: abort by
  running `wx_restore` immediately, and verify that polling resumes. The saved `iweather.json` is harmless under
  r0166 and may stay.
- **After source advance but before both refreshes**: finish the authorized restart sequence. Verify both refreshed
  processes before `wx_restore`. A running job with uncertain progress needs an operator decision before triggers are
  restored.
- **If the refresh cannot proceed safely**:
  - Keep Weather producers and global recovery excluded, and activate independent monitoring and the station
    emergency coverage procedure.
  - Do not run r0166 Weather programs against the migrated schema: the added columns are NOT NULL without database
    defaults, and a source-only rollback is not a valid recovery.
  - A reboot can reactivate enabled timers. Maintain the exclusion across any interruption and recheck the effective
    units before proceeding.
- **If the gateway's reports are refused after the update,** the cause is the saved file, not the release: correct
  the file (prerequisite 1). Removing it opens the receiver, so replace its passkey rather than deleting it.
- **Update Center only advances releases.** Recover on the installed release with the appropriate service refreshes
  and controlled repairs, or through a separately authorized forward corrective release. There is no supported
  downgrade. Preserve unresolved evidence. Verify matching source and running processes before restoring previously
  active triggers.

## KOGR acceptance plan

For use after the installation, in stages, under the operator's authorization. None needs severe weather. **Do not
create artificial alerts, alter a snapshot, reset state or force an airing.**

### Stage A — deployment (this runbook)

Record:
- the exact installed identity, clean status and manifest digest;
- the successful job, the migration and refreshed process evidence, including the **unchanged engine process**;
- healthy downstream audio and uninterrupted playout;
- restored timer states and schedules, resumed polling and analysis;
- the passkey requirement: the saved file present and accepted, reports accepted without a refusal, no PASSKEY in
  `latest_weather.json` after the first accepted report, and none in `processed_weather.json` after the first
  successful weather processing cycle following the restore;
- the first poll verification above, and an empty journal inventory.

### Stage B — existing operation, identity and Track preservation (natural runs only)

| # | Do | Accept when |
|---|---|---|
| K0 | Done before the window (prerequisite 1) | the saved passkey was proven and kept; `iweather.json` is `root:<service group> 640` |
| K1 | In the Admin open Weather Configuration **without saving** | name, frequency and locality are KOGR's own; Observation Source "Not chosen yet"; products "As before"; "How it sounds" shows KOGR's usual words |
| K2 | Wait for one run of each product | same wording as before the update, Claira and Max by schedule, same signoff; no failed run in the `wx-*` journals |
| K3 | Re-run `wx_assets` after each run | Tracks 37635, 37636 and 37637 keep their IDs, paths and category, are Ready to Air, with a higher marker revision, a trusted waveform, matching provenance and the category's analysis backend as before; D4-P only for WxTemp, WxObs and WxForecast; nothing else changed |
| K4 | Weather Health after a full day | one message per condition, none per poll; nothing for healthy or disabled features |

### Stage C — gateway restrictions and fallback (separate steps, each needs the operator)

| # | Do | Accept when |
|---|---|---|
| K5 | Select the GW3000 as the observation source, set the three products On, save. Then add the gateway's fixed LAN address to `iweather.json` as `gw3000.allowed_networks` | Observation Source "current"; RadioText lines unchanged in form; reports continue (age under a minute); no refusal shown |
| K6 | Optional, in a quiet hour agreed in advance: change one character of the passkey in the file for 20 minutes, then restore it | reports are refused and the reason is shown; after 15 minutes conditions are left out, RadioText is emptied and the temperature product gives the forecast (with the K7 fallback on, NWS conditions with their own place); NWS alert polling keeps its 5-minute rhythm; everything recovers by itself |
| K7 | Optional: set an NWS observation station and its locality, turn on the fallback, then repeat K6 | Weather Health goes "stands by", "in use instead of the gateway", "recovered"; announcements and RadioText name the other place |
| K8 | Listen to a three-day forecast on a day with a "chance of" in one period only | precipitation is mentioned in that period only |

K6 stops live conditions for a short time: agree the hour first and end it by restoring the file. Release recovery is
forward only. The nginx rule of the provisioning document is **not** part of this release.

## WRJE acceptance plan (separate authorization)

WRJE was not accessed in preparing this release. This section is a plan, not an installation authorization.
WRJE must be at r0166 with its native iWeather NWS alerts installed, and must have its own prerequisites,
window and hold, derived from the KOGR blocks above for its own timers. Its alert pipeline **stays in service** and is
not to be repeated or cut over.

Before anything, record: installed release, Weather Health (all lines), enabled `wx-*` timers, alert areas and their
order, alert types, reminder interval, beep, the last complete alert poll and **Track 51519**
(`Weather/wrje_weather_report.mp3`: ID, path, category, Ready to Air, rotations, schedule, length). Run
`sudo python3 /opt/isadoraair/deploy/provision_iweather.py` **without** `--apply`.

Native forecasts are a later phase: keep **Three-day forecast** and **Current conditions and one-day forecast** off,
and leave the existing hourly forecast producer as it is.

| # | Do | Accept when |
|---|---|---|
| W1 | Record the above and read the provisioning tool's plan | alerts are on and polled for every configured area; the tool's list agrees with what is known of the station |
| W2 | Only for lines that are not `ok` and matter here: apply the named step, then run the tool again | explained or `ok`; no timer changed between enabled and disabled; alert polls went on |
| W3 | After the update compare the alert settings and the first polls with W1 | identical settings; polls succeed; no announcement repeated because of the update |
| W4 | Admin: choose "No observations" | Weather Health shows observations and the three products as disabled; the alert lines are unchanged |
| W5 | Find KSTJ with *Find or check an NWS station*, use it, select the NWS source | the observation agrees with the station's page at the NWS; age under 90 minutes |
| W6 | Leave it for 24 hours | Observation Source stays current through missing fields and late reports; alert polls were never delayed |
| W7 | Set the station name, frequency and locality and Dedication Dave; read *How it sounds* | WRJE's words only; nothing of KOGR's was filled in |
| W8 | Only if the temperature product is wanted: set `--limits`, turn it On, `--enable temperature` | no engine underrun during synthesis; compare CPU with the recorded Kokoro figures |
| W9 | At the next natural alert or reminder | announced as before the update; with W8 the temperature announcement takes up the reminder |
| W10 | Check Track 51519 | same ID, path, category, rotations and schedule as in W1, Ready to Air, a current forecast; a different length is expected |

W5 to W8 are optional. Undo a step with its setting ("No observations", or the product off and its category out of
the rotations). Do not disable the alert timer to undo observations: the two are independent. Release recovery is
forward only.

## Accepted operational limitations

- The passkey is not a strong secret. It travels unencrypted on the local network. The address restriction (K5) and
  the optional nginx rule are the additional barriers.
- The nginx rule and the `amber-alert-poll` unit templates are outside this release.
- If routine regeneration fails, last-good temperature or forecast audio can keep obsolete wording. Weather Health
  reports it, and later polls retry
  ([procedure](../WEATHER_ALERT_COMBINED.md#routine-audio-with-alert-words)). This is why the Weather Health
  notification prerequisite is required.
- Speech failing while there is neither a temperature nor a forecast leaves the last published temperature on the
  air until a later run succeeds. It is reported.
- r0166's accepted limitations (a hung regeneration delaying the next NWS poll, one combined Weather Health
  notification, an enabled AMBER source with no readable snapshot holding NWS announcements) continue to apply.
