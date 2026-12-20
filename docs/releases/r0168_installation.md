# r0168 installation, qualification and station plans

Use the protected Update Center job from a clean, accepted r0167 at `ac114c80dbb0c217e7bee571ce177e5c0ef4d876`.
Obtain the published r0168 SHA and manifest digest from the authorized release record, and keep this guide available
outside the live checkout before starting. The Bash blocks apply to the reviewed KOGR inventory. On any other station,
adapt and verify the inventory under that station's own authorization. **Installing at WRJE, and moving WRJE to native
forecasts, are separate procedures, each with its own authorization** ([WRJE](#wrje-separate-authorization)).

The job restarts Gunicorn, **the audio engine** and Monitoring: **playout is interrupted briefly.** The timer-driven
Weather programs load their code at each run, so they are paused around the job. Otherwise one could start after the
source advance and before the migration, and ask the database for columns that do not exist yet.

No step needs severe weather. **Do not create artificial alerts, alter a snapshot, reset alert state or force an
airing, and do not hold the acceptance open for a natural alert.**

## Temporary `PYTHONPATH` overrides (KOGR)

r0167's `current_temp.py` and `wx_forecast.py` cannot import the application when started by their units. KOGR runs
with a temporary drop-in on each of the five speech services:

| File | Content |
|---|---|
| `/etc/systemd/system/wx-current-temp.service.d/90-iweather-import-path.conf` | `[Service]`, `Environment=PYTHONPATH=/opt/isadoraair` |
| `/etc/systemd/system/wx-forecast-1day-day.service.d/90-iweather-import-path.conf` | the same |
| `/etc/systemd/system/wx-forecast-1day-night.service.d/90-iweather-import-path.conf` | the same |
| `/etc/systemd/system/wx-forecast-3day-day.service.d/90-iweather-import-path.conf` | the same |
| `/etc/systemd/system/wx-forecast-3day-night.service.d/90-iweather-import-path.conf` | the same |

**Leave them in place for the installation.** Until the source has advanced, r0167 needs them, and an abort must leave
a working station. **Remove them after the job has succeeded and before any native generation is tested**
([below](#remove-the-temporary-pythonpath-overrides)): with them in place a run does not exercise the fix. The Update
Center neither sees nor removes them.

This supersedes the order given in `docs/iweather_release_c/ENGINEERING_REPORT.md`, which was written before this
release was prepared.

## Prerequisites (before the window)

1. **Installed release.** r0167 at the commit above, clean checkout.

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD
git --no-optional-locks -C /opt/isadoraair status --porcelain
ls /etc/systemd/system/wx-*.service.d/
```

2. **Weather Health notifications** enabled with a recipient and working management email, as for r0167. Failed
   regeneration keeps last-good audio, and accepting that depends on this.

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py shell -c '
from monitoring.models import MonitorCheck, NotificationConfig
for c in MonitorCheck.objects.filter(kind="weather"):
    print("check", c.pk, c.name, "enabled", c.enabled, "warning", c.notify_on_warning, "critical", c.notify_on_critical)
n = NotificationConfig.load()
print("notifications", n.enabled, "cooldown_minutes", n.cooldown_minutes, "recipients", bool(n.recipients))
')
```

3. **Weather Health.** Voice and persona readiness facts ready. Note anything already degraded.

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py weather_diagnostics)
```

4. **Quiet window, coverage and playout.**
   - No active spoken alert awaiting delivery: the alert record shows `active` false, or a generation already aired.
   - Independent EAS and weather monitoring, and the station's emergency coverage procedure, for the whole window.
     Pausing the pollers stops new detection, including updates and cancellations.
   - Studio and Remote Mic off; no active Remote DJ session, connection attempt, reconnect, occupied slot or pending
     cleanup. Check the Update Center engine restart assessment now and again at submission.
   - An operator to verify transmitter audio and each Internet output.

5. **Plan.** Update Center shows an exact single-release plan:
   - migrations `weather.0012_weatherconfig_nws_alerts_enabled` and `weather.0013_weatherconfig_forecast_music_bed`
     (both additive, `AddField` only);
   - restarts of Gunicorn, engine and Monitoring;
   - no dependency, static, unit, nginx or protected-runtime work.

## Capture while polling is active

Use one Bash shell throughout, as the station operator, with sudo for systemd changes. Stop at a failed check and use
the recovery section. KOGR's inventory has nine timers.

```bash
wxdir=$(mktemp -d "$HOME/r0168-window.XXXXXXXX") || exit 1
printf 'Window capture %s\n' "$wxdir"
wxproducers=(wx-update-local-data.timer amber-alert-poll.timer wx-current-temp.timer
             wx-forecast-1day-day.timer wx-forecast-1day-night.timer
             wx-forecast-3day-day.timer wx-forecast-3day-night.timer wx-alert-beep.timer)
wxtimers=(isadoraair-analyze.timer "${wxproducers[@]}")
wxservices=("${wxtimers[@]/%.timer/.service}")
wxspeech=(wx-current-temp wx-forecast-1day-day wx-forecast-3day-day wx-forecast-1day-night wx-forecast-3day-night)
wxrefresh=(isadoraair-gunicorn.service isadoraair-engine.service isadoraair-monitoring.service)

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
    systemctl --timestamp=us+utc show "${wxrefresh[@]}" -p Id -p ActiveState -p MainPID -p InvocationID \
      -p ExecMainStartTimestamp -p ExecMainStartTimestampMonotonic -p WorkingDirectory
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
from pathlib import Path
from django.conf import settings
from isadoraair import wx_alert_state as alerts
from library.models import Category, Track
from library.services import waveform_cache
from weather.models import AmberAlertConfig, WeatherConfig
data = Path(settings.WEATHER_DATA_DIR)
for code in ("WxTemp", "WxObs", "WxForecast", "WxAlert"):
    cat = Category.objects.filter(code=code).first()
    print(code, "analysis_backend", getattr(cat, "analysis_backend", None),
          "next_start", getattr(cat, "next_start_threshold_db_override", None),
          "cue_in", getattr(cat, "cue_in_threshold_db_override", None))
    for t in Track.objects.filter(category__code=code):
        print(t.pk, t.filepath, t.ready2air, t.title, t.duration_seconds, waveform_cache.validate(t).status)
cfg = WeatherConfig.load()
for field in ("nws_alert_zone", "nws_alert_areas", "alert_sound_enabled", "timed_reminders_enabled",
              "observation_provider", "nws_observation_station", "observation_fallback_enabled",
              "spoken_station_name", "spoken_frequency", "spoken_locality", "temperature_product_enabled",
              "conditions_product_enabled", "forecast_product_enabled", "nws_alerts_enabled",
              "forecast_music_bed_enabled", "forecast_music_bed_path", "forecast_music_bed_gain_db"):
    print(field, repr(getattr(cfg, field, "(absent before r0168)")))
amber = AmberAlertConfig.objects.filter(pk=1).first()
print("amber enabled", amber.enabled if amber else "(no configuration)")
state, error = alerts.read_state(alerts.state_path(data))
print("alert record", error or {k: state.get(k) for k in
      ("baseline", "active", "generation", "published_at", "delivered_at", "valid_until", "last_error")})
')
}
wx_capture > "$wxdir/timers.before" && cat "$wxdir/timers.before"
wx_processes > "$wxdir/processes.before" && cat "$wxdir/processes.before"
systemctl cat "${wxtimers[@]}" "${wxservices[@]}" > "$wxdir/units.before" && cat "$wxdir/units.before"
tar -C /etc/systemd/system -cf "$wxdir/dropins.tar" $(cd /etc/systemd/system && ls wx-*.service.d/90-iweather-import-path.conf)
tar -tf "$wxdir/dropins.tar"
wx_journals
wx_assets > "$wxdir/assets.before" && cat "$wxdir/assets.before"
```

Require all of the following before continuing:
- nine captured timers in their expected states;
- healthy services, a clean checkout at r0167 and an empty journal inventory;
- an alert record with nothing awaiting delivery;
- the five drop-ins listed in the archive;
- the WxTemp, WxObs and WxForecast Tracks Ready to Air. Their IDs and paths must not change.

## Hold and drain

Exclude manual Weather jobs, service starts and retries from here through the process checks. **During the window
nobody may run `manage.py publish_media --recover`, `manage.py analyze_tracks` or a reanalysis of Weather media.**
Exclude all other work touching any Weather destination. If uncertain, defer the window.

Define both functions **before** the hold.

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

Authorize sudo in advance. Stop only the timer units, and let running services and their children finish. Never kill a
live publication.

```bash
sudo -v && wx_capture > "$wxdir/timers.check" &&
  diff -u "$wxdir/timers.before" "$wxdir/timers.check" &&
  sudo systemctl stop "${wxtimers[@]}" && wx_drain
```

Repeat `wx_drain` until there are no relevant jobs or processes. A service still marked failed, for instance a speech
service that has not run since its drop-in was added, shows as `Check`: run `sudo systemctl reset-failed <unit>` and
drain again. Recheck the alert record and restart safety. Keep the hold short.

## Install and verify

Submit the approved plan through Update Center. Watch the job through source advance, both additive migrations, the
three restarts (Gunicorn, engine, Monitoring) and a successful postflight. Do not start a second job or restart out of
band on an ambiguous result.

```bash
git -C /opt/isadoraair show -s --format='%H %T' HEAD
git --no-optional-locks -C /opt/isadoraair status --porcelain
sha256sum /opt/isadoraair/deploy/releases/r0168.json
(cd /opt/isadoraair && ./venv/bin/python manage.py showmigrations weather | tail -n 4)
wx_processes > "$wxdir/processes.after" && cat "$wxdir/processes.before" "$wxdir/processes.after"
systemctl is-active "${wxrefresh[@]}"
journalctl --no-pager -u isadoraair-engine.service -u isadoraair-gunicorn.service -u isadoraair-monitoring.service --since '15 minutes ago'
wx_drain
wx_assets > "$wxdir/assets.installed" && cat "$wxdir/assets.installed"
```

**Units.** All three active, with new nonzero MainPIDs and InvocationIDs and start times after the job's
`milestone: source_advanced` entry; `[X] 0012_weatherconfig_nws_alerts_enabled` and
`[X] 0013_weatherconfig_forecast_music_bed`.

**Audio.** Advancing Track playback; transmitter program and each Internet stream heard independently; encoder
delivery and monitoring audio evidence normal.

**Settings.** Against `assets.before`: every earlier value unchanged; `nws_alerts_enabled` True; the music bed off,
with an empty path and -13 dB; the AMBER switch as before; category thresholds and analysis backends unchanged.
`next_start` and `cue_in` are not changed by this release.

## Remove the temporary `PYTHONPATH` overrides

With the job successful and the Weather timers still paused:

```bash
sudo rm /etc/systemd/system/{wx-current-temp,wx-forecast-1day-day,wx-forecast-1day-night,wx-forecast-3day-day,wx-forecast-3day-night}.service.d/90-iweather-import-path.conf
```

```bash
sudo systemctl daemon-reload
```

```bash
for unit in "${wxspeech[@]}"; do echo "$unit: $(systemctl show -p Environment --value "$unit.service")"; done; systemctl show-environment | grep PYTHONPATH || echo "no PYTHONPATH in the manager environment"
```

No line may show `PYTHONPATH`. Other drop-ins, such as CPU limits, stay.

## Qualify native generation

Still with the timers paused. First every speech service, by its own unit:

```bash
for unit in "${wxspeech[@]}"; do sudo systemctl start "$unit.service"; echo "$unit exit $? $(systemctl show -p Result --value "$unit.service")"; done
```

```bash
journalctl --no-pager --since '10 minutes ago' -u wx-current-temp -u 'wx-forecast-*'
```

Require five `exit 0 success`, no traceback and no `ModuleNotFoundError`. Each run ends with a delivery or with "The
published audio already says this; it stays.", which is normal when a day and a night unit say the same thing.

Then the manual path, which renders even when nothing changed. In the Admin, Weather Configuration, **Forecast Music
Bed**, press **Regenerate Short Forecast** and, when it is done, **Regenerate Three-Day Forecast** (the bed stays off).
Each goes through rendering, mixing and publishing to **Done** with a link to the Track.

```bash
wx_assets > "$wxdir/assets.generated" && cat "$wxdir/assets.generated"
wx_journals
```

Require the same Track IDs and paths as before, Ready to Air, with a trusted waveform, the categories' analysis
backends unchanged, and an empty journal inventory. Listen to the three recordings on their Track pages.

Only then restore the timers:

```bash
wx_restore
```

## Verify the first polls

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py weather_diagnostics)
systemctl show wx-update-local-data.service amber-alert-poll.service -p Result -p ExecMainStatus -p ExecMainExitTimestamp
systemctl list-timers --all --no-pager "${wxtimers[@]}"
wx_journals
```

Require both polls successful after the restore, no "needs attention" item, no routine refresh failure, and no alert
announcement repeated because of the update. Check each speech timer's next natural run in its journal.

## Recovery

- **Before installation:** `wx_restore`. The drop-ins are still there, so r0167 works as before.
- **After source advance but before the restarts finish:** finish the authorized restart sequence, then continue. Do
  not run r0167 code against the new schema or an old engine against new alert state.
- **If a speech service fails without its drop-in:** put the drop-ins back, restore the timers, keep the journal and
  report it. The station is then as before with respect to imports.

```bash
sudo tar -C /etc/systemd/system -xf "$wxdir/dropins.tar" && sudo systemctl daemon-reload
```

- **Update Center only advances releases.** Recover on the installed release or through a separately authorized forward
  corrective release. There is no supported downgrade.

## Afterwards at KOGR (optional, any later day)

- **Music bed.** Choose a file, turn it on, regenerate the short forecast and listen: the one-second lead-in, the
  balance and the fade-out. Then hear it go into the next item. At the default next-start threshold that item starts as
  the speech ends; -44 dB on WxObs and WxForecast gives the fade-out about two seconds more. Keep the current
  thresholds until it has been auditioned.
- **Natural alerts** are observed as ordinary operation: announcement, reminders, beep, alert text and forecast wording.

## WRJE (separate authorization)

WRJE was not accessed in preparing this release. These are plans, not authorizations. The operator reports that the
WxObs, WxForecast and WxTemp categories are already configured there.

**Until the cutover below is separately authorized, WRJE's existing forecast generator and Track 51519
(`Weather/wrje_weather_report.mp3`) stay exactly as they are and keep airing.**

### Part 1 — install r0168

WRJE must be at r0167, with its own quiet window, restart assessment and timer inventory, derived from the KOGR blocks
above. Its alert pipeline stays in service and is not cut over again. Check `ls /etc/systemd/system/wx-*.service.d/`;
remove any `PYTHONPATH` override the same way, after the job. Native forecasts stay off: leave **Current conditions
and one-day forecast** and **Three-day forecast** off and their timers disabled. Record the settings and the first polls
before and after; they must match.

### Part 2 — native hourly WxObs forecast (Kokoro, KSTJ, guarded D4-P publication)

Publication goes to `WxObs/current_obs.flac`, a new Track. Native iWeather cannot publish into the `Weather` category
or replace Track 51519, and it has no Edge TTS voice. The forecast goes through the guarded Library publisher, which
analyzes it with D4-P before it replaces anything.

| # | Do | Accept when |
|---|---|---|
| N1 | Record the legacy generator (its unit or cron entry, script and times) and Track 51519: path, category, Ready to Air, length, and every rotation, clock, playlist and schedule that uses it or `Weather` | recorded and kept outside the live checkout |
| N2 | Check the categories | WxObs exists with the kind, next-start and cue-in settings wanted; analysis backend blank (the first publication sets D4-P) or D4-P; not yet in any rotation |
| N3 | Read `sudo python3 /opt/isadoraair/deploy/provision_iweather.py` **without** `--apply`, and `test -x /usr/bin/gnutimeout` | data directory, Python environment and speech are `ok`; the Regenerate button can run |
| N4 | Admin, Announcer Voices: a **Kokoro** station voice for each persona and the voice schedule; test them | every scheduled hour resolves to a tested Kokoro voice |
| N5 | Admin: select the NWS observation station source and **KSTJ** (*Find or check an NWS station*); set the station name, frequency, locality, introduction and signoff; read *How it sounds* | WRJE's words only; after the next poll the KSTJ observation is current |
| N6 | Turn on **Current conditions and one-day forecast** only. Leave the NWS and AMBER switches as they are and the music bed off | temperature and three-day products stay off; alert behaviour unchanged |
| N7 | Press **Regenerate Short Forecast** and listen on the Track page | "Done"; a Track in WxObs, Ready to Air, FLAC, trusted waveform; WxObs now D4-P; `Weather` and Track 51519 unchanged; nothing on air |
| N8 | Set the hourly timer, below. Leave it for a day before the cutover | one successful run each hour on the same Track; alert polls on time; no engine underrun |
| N9 | **Cutover, separately authorized:** replace Track 51519 / `Weather` in the recorded rotations and schedules with WxObs, then disable the legacy generator | WxObs airs where the old forecast did; the legacy job no longer runs |
| N10 | Keep the legacy script, its job definition, Track 51519 and its file | the rollback below works |

The shipped one-day timers run 16 hours of the day. For an hourly run use one of them with its calendar replaced, and
leave the other disabled. Choose the minute so the run finishes before the forecast airs (`*:50` for a forecast aired
at the top of the hour). Install missing units first, if N3 reports them
(`sudo python3 /opt/isadoraair/deploy/provision_iweather.py --apply --units`; it enables nothing).

```bash
sudo mkdir -p /etc/systemd/system/wx-forecast-1day-day.timer.d
```

```bash
printf '[Timer]\nOnCalendar=\nOnCalendar=*-*-* *:50:00\n' | sudo tee /etc/systemd/system/wx-forecast-1day-day.timer.d/50-hourly.conf
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now wx-forecast-1day-day.timer
```

```bash
systemctl list-timers --all --no-pager 'wx-forecast-*'
```

Notes for WRJE:
- Turn the product on only when the timer will follow soon. A switched-on forecast that is not regenerated is
  reported as needing attention five hours after its last publication.
- The forecast includes active NWS and AMBER wording according to the two switches. The legacy wording may differ.
- On its i5-4590, speech took about 14.5 seconds for 22.6 seconds of audio. If playout suffers, see "CPU limits" in
  [IWEATHER_PROVISIONING.md](../IWEATHER_PROVISIONING.md).

**Rollback of the cutover:** put Track 51519 back in the recorded places and enable the legacy generator; disable
`wx-forecast-1day-day.timer`; turn the product off and take WxObs out of the rotations.
