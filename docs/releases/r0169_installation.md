# r0169 installation, qualification and station plans

Use the protected Update Center job from a clean, accepted r0168 at `8225731f23648f45627d9b5350d0ad04c3dea456`.
Obtain the published r0169 SHA and manifest digest from the authorized release record, and keep this guide available
outside the live checkout before starting. The Bash blocks apply to the reviewed KOGR inventory. On any other station,
adapt and verify the inventory under that station's own authorization. **Installing at WRJE, and correcting WRJE's
updater `weather_root`, are separate procedures, each with its own authorization**
([WRJE](#wrje-separate-authorization)). The operator performs the Update Center install; nothing here is run by the
release.

The job restarts Gunicorn, Monitoring and the RBDS service. **It does not restart the audio engine, so playout is not
interrupted;** the RBDS restart interrupts RDS text for a few seconds. The timer-driven Weather programs load their
code at each run, so they are paused around the job. Otherwise one could start after the source advance and before the
migrations, and ask the database for columns that do not exist yet, or finish a publication on code that differs from
the code that began it.

No step needs severe weather. **Do not create artificial alerts, alter a snapshot, reset alert state or force an
airing, and do not hold the acceptance open for a natural alert.** Acceptance that needs a natural event is conditional
([below](#natural-event-conditional-acceptance)).

## KOGR

### Prerequisites (before the window)

1. **Installed release.** r0168 at the commit above, clean checkout. r0168's temporary `PYTHONPATH` drop-ins must
   already be gone: none may be listed below. If one is, r0168's post-installation step was not completed; stop and
   finish it under r0168's procedure first.

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD
git --no-optional-locks -C /opt/isadoraair status --porcelain
ls /etc/systemd/system/wx-*.service.d/ 2>&1; ls /etc/systemd/system/wx-*.service.d/90-iweather-import-path.conf 2>&1 | grep -v 'No such file' || echo "no import-path drop-ins"
```

2. **Weather Health notifications** enabled with a recipient and working management email. The new Health states reach
   the operator only through them.

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py shell -c '
from monitoring.models import MonitorCheck, NotificationConfig
for c in MonitorCheck.objects.filter(kind="weather"):
    print("check", c.pk, c.name, "enabled", c.enabled, "warning", c.notify_on_warning, "critical", c.notify_on_critical)
n = NotificationConfig.load()
print("notifications", n.enabled, "cooldown_minutes", n.cooldown_minutes, "recipients", bool(n.recipients))
')
```

3. **Weather Health now.** Voice and persona readiness facts ready. Note anything already degraded.

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py weather_diagnostics)
```

4. **Quiet window, coverage and playout.**
   - No active spoken alert awaiting delivery: the alert record shows `active` false, or a generation already aired.
   - Independent EAS and weather monitoring, and the station's emergency coverage procedure, for the whole window.
     Pausing the pollers stops new detection, including updates and cancellations.
   - An operator to hear the transmitter audio and each Internet output, and to read the RDS display before, during
     and after (the RBDS restart blanks it briefly).

5. **Plan.** Update Center shows an exact single-release plan:
   - migrations `weather.0014_weatherconfig_rbds_weather_radiotext` and `rbds.0017_alter_rbdsmessage_source_type`
     (both additive);
   - restarts of Gunicorn, Monitoring and RBDS, and **no engine restart**;
   - no dependency, static, unit, nginx or protected-runtime work.

### Capture while polling is active

Use one Bash shell throughout, as the station operator, with sudo for systemd changes. Stop at a failed check and use
the [recovery section](#recovery). KOGR's inventory has nine timers.

```bash
wxdir=$(mktemp -d "$HOME/r0169-window.XXXXXXXX") || exit 1
printf 'Window capture %s\n' "$wxdir"
wxproducers=(wx-update-local-data.timer amber-alert-poll.timer wx-current-temp.timer
             wx-forecast-1day-day.timer wx-forecast-1day-night.timer
             wx-forecast-3day-day.timer wx-forecast-3day-night.timer wx-alert-beep.timer)
wxtimers=(isadoraair-analyze.timer "${wxproducers[@]}")
wxservices=("${wxtimers[@]/%.timer/.service}")
wxrefresh=(isadoraair-gunicorn.service isadoraair-monitoring.service isadoraair-rbds.service)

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
    systemctl --timestamp=us+utc show isadoraair-engine.service "${wxrefresh[@]}" -p Id -p ActiveState -p MainPID \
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
import json
from pathlib import Path
from django.conf import settings
from isadoraair import wx_alert_state as alerts
from library.models import Category, Track
from library.services import waveform_cache
from rbds.models import RBDSMessage
from weather import provenance
from weather.models import AmberAlertConfig, WeatherAlertType, WeatherConfig
data = Path(settings.WEATHER_DATA_DIR)
MARKERS = ("cue_in_seconds", "cue_out_seconds", "next_start_seconds", "intro_until_seconds", "sweep_start_seconds",
           "outro_starts_seconds", "hook_in_seconds", "hook_out_seconds")
for code in ("WxTemp", "WxObs", "WxForecast", "WxAlert"):
    cat = Category.objects.filter(code=code).first()
    print(code, "analysis_backend", getattr(cat, "analysis_backend", None),
          "next_start", getattr(cat, "next_start_threshold_db_override", None),
          "cue_in", getattr(cat, "cue_in_threshold_db_override", None))
    for t in Track.objects.filter(category__code=code):
        print(t.pk, t.filepath, t.ready2air, t.title, t.duration_seconds, waveform_cache.validate(t).status)
        print("  cue markers", [getattr(t, f) for f in MARKERS], "revision", t.cue_marker_revision,
              json.dumps(t.cue_marker_state, sort_keys=True))
    record, error = provenance.read_provenance(data, code)
    if error:
        print("  provenance", error)
    else:
        final = Path(record.get("final_path") or "")
        actual = provenance.sha256_of(final) if final.is_file() else None
        print("  provenance recorded", record.get("sha256"), "file", actual, "matches", actual == record.get("sha256"),
              "edits", len(record.get("metadata_edits") or []))
cfg = WeatherConfig.load()
for field in ("nws_alert_zone", "nws_alert_areas", "alert_sound_enabled", "timed_reminders_enabled",
              "observation_provider", "nws_observation_station", "observation_fallback_enabled",
              "spoken_station_name", "spoken_frequency", "spoken_locality", "temperature_product_enabled",
              "conditions_product_enabled", "forecast_product_enabled", "nws_alerts_enabled",
              "forecast_music_bed_enabled", "forecast_music_bed_path", "forecast_music_bed_gain_db",
              "rbds_weather_mode", "rbds_amber_enabled"):
    print(field, repr(getattr(cfg, field, "(absent before r0169)")))
for a in WeatherAlertType.objects.order_by("name"):
    print("alert type", a.name, "announce", a.announce, "reminder", a.reminder, "beep", a.beep,
          "radiotext", getattr(a, "radiotext", "(absent before r0169)"))
for m in RBDSMessage.objects.order_by("sort_order", "pk"):
    print("rbds", m.pk, repr(m.name), m.source_type, "enabled", m.enabled, "order", m.sort_order,
          "seconds", m.display_seconds, repr(m.file_path), repr(m.text))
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
wx_journals
wx_assets > "$wxdir/assets.before" && cat "$wxdir/assets.before"
```

Require all of the following before continuing:
- nine captured timers in their expected states;
- healthy services, a clean checkout at r0168 and an empty journal inventory;
- an alert record with nothing awaiting delivery;
- the WxTemp, WxObs and WxForecast Tracks Ready to Air, with their IDs, paths, **cue markers and provenance record
  recorded** (`matches True` for each Weather category that has a record; note any that do not **now**, so that the
  installation is not blamed for it);
- the RBDS messages recorded, with the split temperature and wind messages among them if the station has them.

Also record by eye what the RDS display shows, in order.

### Hold and drain

Exclude manual Weather jobs, service starts and retries from here through the process checks. **During the window
nobody may run `manage.py publish_media --recover`, `manage.py analyze_tracks` or a reanalysis of Weather media, and
nobody may press a Regenerate button or Save a Weather Track in Track Detail.** Exclude all other work touching any
Weather destination. If uncertain, defer the window.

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

Authorize sudo in advance. Stop only the timer units, and let running services and their children finish: a
publication in flight completes on the code that began it. Never kill a live publication.

```bash
sudo -v && wx_capture > "$wxdir/timers.check" &&
  diff -u "$wxdir/timers.before" "$wxdir/timers.check" &&
  sudo systemctl stop "${wxtimers[@]}" && wx_drain
```

Repeat `wx_drain` until there are no relevant jobs or processes and the journal inventory is empty. A service marked
failed shows as `Check`: look at its journal, run `sudo systemctl reset-failed <unit>`, and drain again. Recheck the
alert record. Keep the hold short.

### Install and verify

Submit the approved plan through Update Center. Watch the job through source advance, both additive migrations, the
three restarts (Gunicorn, Monitoring, RBDS) and a successful postflight. Do not start a second job or restart out of
band on an ambiguous result.

```bash
git -C /opt/isadoraair show -s --format='%H %T' HEAD
git --no-optional-locks -C /opt/isadoraair status --porcelain
sha256sum /opt/isadoraair/deploy/releases/r0169.json
(cd /opt/isadoraair && ./venv/bin/python manage.py showmigrations weather rbds | tail -n 8)
wx_processes > "$wxdir/processes.after" && cat "$wxdir/processes.before" "$wxdir/processes.after"
systemctl is-active isadoraair-engine.service "${wxrefresh[@]}"
journalctl --no-pager -u isadoraair-engine.service -u isadoraair-gunicorn.service -u isadoraair-monitoring.service -u isadoraair-rbds.service --since '15 minutes ago'
wx_drain
wx_assets > "$wxdir/assets.installed" && cat "$wxdir/assets.installed"
```

**Units.** Gunicorn, Monitoring and RBDS active, with new nonzero MainPIDs and InvocationIDs and start times after the
job's `milestone: source_advanced` entry. **The engine keeps its MainPID, InvocationID and start time unchanged.**
`[X] 0014_weatherconfig_rbds_weather_radiotext` and `[X] 0017_alter_rbdsmessage_source_type`.

**Audio.** Playout advanced through the whole window, uninterrupted; transmitter program and each Internet stream heard
independently. The RDS display returns within seconds and shows what it showed before.

**Settings and preservation.** Compare `assets.installed` against `assets.before`:

```bash
diff -u "$wxdir/assets.before" "$wxdir/assets.installed"
```

The **only** differences allowed: the `rbds_weather_mode` line now reads `'off'` and `rbds_amber_enabled` reads `False`
(they read "(absent before r0169)" before), and each alert type's `radiotext` reads `None`. Everything else is
identical: the Tracks, their paths, Ready to Air, **cue markers, marker revision and marker state**, the **provenance
records and their `matches` state**, the thresholds, every setting, the AMBER switch, the music bed settings, and **every
RBDS message exactly as before (the station's split messages enabled and unchanged)**. Nothing was written to those
rows by the migrations.

### Weather Health and the coordinator records

With the timers still paused:

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py weather_diagnostics)
```

Nothing new needs attention. `wx_alert_state` and `generated_artifact:wx_alert` read as before (not applicable when
nothing requires an announcement). In Admin, Weather Configuration, **Weather RadioText (RBDS)** shows *Off* and a
preview of what Combined would send now.

### Verify the first polls

Only now restore the timers:

```bash
wx_restore
```

After one poll of each kind (about five minutes):

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py weather_diagnostics)
systemctl show wx-update-local-data.service amber-alert-poll.service -p Result -p ExecMainStatus -p ExecMainExitTimestamp
systemctl list-timers --all --no-pager "${wxtimers[@]}"
for f in wx_alert_coordination_nws.json wx_alert_coordination_amber.json; do echo "$f"; sudo cat "/var/lib/isadoraair/weather/$f"; echo; done
wx_journals
```

Require both polls successful after the restore, no "needs attention" item, no routine refresh failure, and no alert
announcement repeated because of the update. **Both coordinator records exist with `"ok": true`** and
`"outcome": "ok"` (the AMBER poller writes its own file when it runs; if a poller is switched off, its file may be
absent, which is normal). A record with `"ok": false` is a real coordinator failure: read that poller's journal. Check
each speech timer's next natural run in its journal. If the Weather data directory is not
`/var/lib/isadoraair/weather`, use the station's.

### Weather timer and routine-product acceptance

At their next natural runs, each speech timer finishes `exit 0 success`, no traceback, ending in a delivery or "The
published audio already says this; it stays." Do not run a speech service by hand for this; wait for the timers.

### Optional: music bed upload and regeneration

Any later day, separate from the installation. In Admin, Weather Configuration, **Forecast Music Bed**: drop an audio
file on the zone or press **Upload file…**. A file is accepted if it decodes, is at least 10 seconds and is at most
200 MB; it lands in `/srv/isadoraair/carts/weather-beds/` and is never a Track. The path fills in; **Save**. Turn the
bed on if wanted. Then press **Regenerate Short Forecast** and, when it is done, **Regenerate Three-Day Forecast**: each
runs through to **Done** with a link to the Track. Listen on the Track page: the one-second lead-in, the balance and the
fade-out. Keep the current next-start thresholds until it has been auditioned.

After it, run the capture again (`wx_assets > "$wxdir/assets.generated"`) and compare with `assets.installed`:
- the same Track IDs and paths, Ready to Air, a trusted waveform, and the provenance record `matches True` (a
  regeneration writes a new recording **and** a new record);
- **cue markers**: a regenerated recording is new audio, so its unprotected markers may be recalculated by the
  analyzer; an operator-protected marker is kept, and a Track that was **not** regenerated must show no marker change at
  all. Any other difference is a failure;
- an uploaded file's name, size and duration are as chosen, and an upload that was refused (wrong type, too short, too
  large) left nothing behind in the folder.

### Optional: provenance and cue-marker preservation check

Open a Weather Track in Track Detail, change a cue marker, **Save**, and rerun the capture: the provenance record still
`matches True` with one new `metadata_edits` entry, and the file's other markers are as before. Saving with nothing
changed leaves the file byte-identical (`matches True`, no new entry). Use a Track the operator is willing to change
and put the marker back afterwards.

### Optional: moving RadioText from the split messages to Combined

A separate decision from the installation, in a quiet period, with an RDS monitor in view. After installation KOGR's
mode is **Off**: its split temperature and wind messages (`rds_temp.txt`, `rds_wind.txt`, still written every poll) are
unchanged, and **Off means only that the new combined iWeather source is off.**

1. Read the defaults in [IWEATHER_RBDS_RADIOTEXT.md](../IWEATHER_RBDS_RADIOTEXT.md). Weather Alert Types: the RadioText
   column is blank for every type (a built-in default applies: a Warning the station announces or reminds of); set
   *yes* or *no* where the station wants otherwise. KOGR's home county is Ottawa, KSC143.
2. **Existing separate messages** (optional first step): changes nothing on air and lets Weather Health check that the
   split messages are present.
3. To move to **Combined**: decide the AMBER switch (off by default). RBDS, RT Rotation Messages: add *Weather*, Source
   Type iWeather, Display Seconds equal to what the split pair takes together, in the temperature message's position.
   Weather Configuration: Weather RadioText = **Combined**; the preview should match what the RDS display shows for
   that slot.
4. **Disable (do not delete)** the temperature and wind file messages. Until then Weather Setup Status says conditions
   are sent twice.
5. Watch two full rotations: station ID and now-playing unchanged; the conditions line in its slot with the GW3000
   values.

**Rollback:** re-enable the two file messages, disable the iWeather message, set the mode to Existing separate messages
(or Off). It is immediate and needs no restart.

### Natural-event conditional acceptance

The installation, and everything above, is accepted without a natural alert. These items are accepted **if and when** an
eligible alert occurs, and are observed as ordinary operation (no simulation stands in for them, and none is requested):

| When it happens | Accept when |
|---|---|
| A new NWS warning that the station announces for its county | one announcement and its beep air once; Weather Health shows *degraded* for no more than about ten minutes before the file is published, then *ready*; no coordinator failure appears |
| A reminder-only advisory | no announcement; WxTemp speaks the short reminder; the next WxObs or WxForecast render includes it; Health reads *not applicable*, never "never been generated"; the reminder leaves a forecast when the advisory ends |
| An AMBER alert (if AMBER is on) | announced once; the AMBER switch off keeps it silent |
| Combined RadioText on (if chosen) | the line shows the hazard, place and end time, ends at its own deadline, and the spoken announcement is unaffected |
| A coordinator or poller failure | Health reads *needs attention* naming the newest run; it clears at the next successful run |

If none occurs for weeks, the station is accepted for conditions, routine products, music bed, provenance and RBDS only.

## WRJE (separate authorization)

WRJE was not accessed in preparing this release. These are plans, not authorizations. **WRJE is accessed only by its
operator, each part under its own authorization.** The release is installed only through the trusted Update Center, and
only after it has been published and accepted at KOGR. WRJE must be at r0168 first (installed under r0168's own
procedure); a station still at r0167 is not a supported source for r0169.

WRJE today: Buchanan MO (MOC021) home with Doniphan KS (KSC043) and Andrew MO (MOC003); NWS observation (KSTJ); persona
Dedication Dave; WxTemp every 15 minutes, WxObs and WxForecast hourly at :00 from one day-named timer each; reminders
every 15 minutes; beep every 5 minutes; native WxObs Track 52157; the legacy Track 51519 retained; its forecast and
alert legacy services inactive; RadioText an **interim static-only** arrangement.

**Until it is separately authorized, WRJE's existing forecast generator and Track 51519 stay exactly as they are and
keep airing.**

### WRJE part 1 — install r0169

Derive WRJE's own quiet window, timer inventory and settings capture from the KOGR blocks above (run them with WRJE's
timers; its `wx_assets` also covers Track 52157). Differences:

- The plan is the same: two additive migrations; Gunicorn, Monitoring and RBDS; **no engine restart**. An RBDS restart
  interrupts RDS output for a few seconds.
- Confirm the hourly override files exist on both day-named timers
  ([IWEATHER_PROVISIONING.md](../IWEATHER_PROVISIONING.md), "One timer for every hour"), and record
  `systemctl list-timers 'wx-*'` before and after; they must match.
- Keep EAS equipment and independent weather monitoring running throughout.
- After installation WRJE is at **Off**. Its interim static RadioText message, station ID and now-playing messages are
  unchanged. AMBER and its RadioText choice are WRJE's operator's: leave them off unless AMBER is configured and
  accepted there.
- Weather Health at WRJE judges `generated_artifact:wx_alert` by whether an announcement is **required**. With timed
  reminders on (every 15 minutes) a due reminder is required and gets one bounded allowance (about ten minutes from the
  coordinator's first pass that found it) before it is critical, or immediately if a coordinator run is recorded as
  failed in `wx_alert_coordination_nws.json` or `wx_alert_coordination_amber.json`.
- Verify cue markers and provenance (`matches True`) and the RBDS messages before and after, as at KOGR.

**Moving WRJE to Combined RadioText** (separately, later): RBDS, RT Rotation Messages, add *Weather* with Source Type
iWeather; Weather Configuration, Weather RadioText = **Combined**; **disable** the interim static message (keep it for
rollback); watch two rotations. Conditions follow the NWS observation (up to 90 minutes old before it is dropped); with
nothing current and no alert the message is skipped, not stale. **Do not restore the retired legacy weather-alert
script or its RadioText writer.** Rollback: disable the iWeather message, re-enable the static one, set the mode to Off.

**Native hourly WxObs forecast** (guarded D4-P publication to `WxObs/current_obs.flac`) is the part 2 of r0168's plan and
is not repeated here; this release changes nothing about it except the reminder wording.

### WRJE part 2 — correct the updater's `weather_root`

Independent of the install and of its order. Follow
[WRJE_UPDATER_WEATHER_ROOT.md](../iweather_release_d/WRJE_UPDATER_WEATHER_ROOT.md) exactly. In summary, it changes one
value in the root-owned station configuration, `render_values.weather_root`, from `/home/dustin/weather-ingest` to
`/opt/isadoraair/weather_ingest`, for the **Phase D protected updater** (runtime generation 16):

- it discovers the active A/B slot and generation from the supervisor's runtime state, never assumes them, and repeats
  the discovery afterwards to prove nothing moved;
- it validates with the active slot's own `isadoraair_updater.config.load_config`, the loader the worker runs;
- it restarts only through `updater-bootstrapd.service`, never the retired legacy `isadoraair-updater` service, which is
  masked and must not be started;
- it prints only the render values; no station file, job file or `updater-bootstrap.json` is pasted anywhere.

Do it in a quiet period, **not during an installation or while an update is running**. It changes no updater code, no
slot and no runtime generation, and nothing in this release touches WRJE.

## Recovery

- **Before the install job:** `wx_restore`. Nothing was changed.
- **After source advance but before the restarts finish:** finish the authorized restart sequence, then continue. Do
  not run the old code against the new schema.
- **If Weather Health or a poll reports a failure after the install:** keep the journals, leave the timers as they are
  and report it. The one-shot Weather programs and the engine are independent of the services restarted here.
- **The RBDS output stays blank after the restart:** check `systemctl status isadoraair-rbds`; a restart of that one
  service is within the authorized sequence. The split messages are untouched by the release.
- **Combined RadioText misbehaves:** set the mode to Existing separate messages or Off and re-enable the split
  messages; immediate, no restart.
- **Update Center only advances releases.** Recover on the installed release or through a separately authorized forward
  corrective release. There is no supported downgrade.
