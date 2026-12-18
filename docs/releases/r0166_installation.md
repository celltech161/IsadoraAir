# r0166 installation, Weather coordination and acceptance

Use the protected Update Center job from a clean, accepted r0165 at
`d0308be9f4c155d087147a23ace07f59f1031424`. Obtain the published r0166 SHA and manifest digest from the
authorized release record. **The operator must coordinate Weather separately from Update Center.**
These Bash blocks apply to the reviewed KOGR inventory. On each other station, adapt and verify the inventory
under that station's own authorization. WRJE's native alert cutover is a separate procedure with its own
authorization ([WRJE runbook](../WRJE_IWEATHER_ALERT_CUTOVER.md)). Installing r0166 at WRJE does not by
itself retire its legacy alert writer. Keep this guide available outside the live checkout before starting.

## Prerequisites (before the window)

1. **Weather Health notifications (required).** The operator accepted that failed routine regeneration keeps
   last-good audio. That acceptance depends on Weather Health monitoring being enabled, with appropriate
   warning notifications configured and management email delivery working.
   - Confirm that the Monitoring check of kind `weather` is enabled, with `notify_on_warning` (and
     `notify_on_critical`) on.
   - Confirm that notifications are enabled and have recipients.
   - Confirm that the station's management email delivery works, using a recently delivered Monitoring
     notification or the station's usual mail check. Do not create a Weather fault to test it.

   KOGR satisfied this in a read-only check on 2026-12-18 (check 26 "Weather Health": enabled, warning and
   critical on; notifications enabled with a 60-minute cooldown; recipients present). Recheck it at the
   window. Any other station, including WRJE, must verify its own settings.

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py shell -c '
from monitoring.models import MonitorCheck, NotificationConfig
for c in MonitorCheck.objects.filter(kind="weather"):
    print("check", c.pk, c.name, "enabled", c.enabled, "warning", c.notify_on_warning, "critical", c.notify_on_critical)
n = NotificationConfig.load()
print("notifications", n.enabled, "cooldown_minutes", n.cooldown_minutes, "recipients", bool(n.recipients))
')
```

2. **Runtimes.** Run the read-only Weather diagnostics and require its voice and persona readiness facts to
   be ready. Confirm that the D4-P analysis runtime is importable in the application venv. r0166 adds no
   dependencies. NumPy is already pinned in `requirements.txt`, and the weather-ingest venv needs only the
   standard library and `requests`.

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py weather_diagnostics)
/opt/isadoraair/venv/bin/python -c 'import numpy; print("numpy", numpy.__version__)'
/opt/isadoraair/weather_ingest/venv/bin/python -c 'import requests; print("requests", requests.__version__)'
```

3. **Quiet window and coverage.**
   - Choose the shortest quiet interval with no active spoken alert awaiting delivery: the alert record must
     show `active` false, or a generation that has already aired.
   - Arrange independent EAS and weather monitoring, and the station's emergency coverage procedure, for the
     whole window. Pausing the pollers stops new detection, including updates and cancellations.
   - Preserve all source snapshots, generation records, receipts and playback evidence.

4. **Plan and playout.**
   - Confirm r0165 is accepted and Update Center shows an exact single-release plan: migrations
     `library.0110_category_analysis_backend` and `weather.0010_weatherconfig_iweather_alerts` (both
     additive); restarts Gunicorn, engine and Monitoring; no dependency, static, unit, nginx or protected
     runtime work.
   - Expect a short playout interruption. Check the Update Center engine restart assessment now and again at
     submission.
   - Confirm Studio and Remote Mic are off, and there is no active Remote DJ session, connection attempt,
     reconnect, occupied slot or pending cleanup.
   - Arrange an operator to verify transmitter audio and each Internet output.

## Capture while polling is active

Use one Bash shell throughout, as the station operator, with sudo for systemd changes. Stop at a failed check
and use the recovery section below. Save the printed capture directory. Inspect the effective commands, timer
calendars and drop-ins before proceeding. KOGR's inventory has nine timers: r0165's eight plus the WxAlert
beep timer, which this release also pauses.

```bash
wxdir=$(mktemp -d "$HOME/r0166-window.XXXXXXXX") || exit 1
printf 'Window capture %s\n' "$wxdir"
wxproducers=(wx-update-local-data.timer amber-alert-poll.timer wx-current-temp.timer
             wx-forecast-1day-day.timer wx-forecast-1day-night.timer
             wx-forecast-3day-day.timer wx-forecast-3day-night.timer wx-alert-beep.timer)
wxtimers=(isadoraair-analyze.timer "${wxproducers[@]}")
wxservices=("${wxtimers[@]/%.timer/.service}")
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
    systemctl --timestamp=us+utc show "${wxrefresh[@]}" -p Id -p ActiveState -p MainPID \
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
    print(code, "category analysis_backend", getattr(cat, "analysis_backend", "(field absent before r0166)") if cat else None)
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
print("nws_alert_zone", cfg.nws_alert_zone, "alert_sound_enabled", cfg.alert_sound_enabled,
      "trigger events", cfg.alert_sound_trigger_events)
for field in ("nws_alert_areas", "alert_confirmation_required", "alerts_confirmed_at", "timed_reminders_enabled",
              "timed_reminder_interval_minutes", "critical_override_enabled", "alert_types_seeded"):
    print(field, getattr(cfg, field, "(absent before r0166)"))
try:
    state, error = alerts.read_state(alerts.state_path(data), accept_legacy=True)    # r0166
except TypeError:
    state, error = alerts.read_state(alerts.state_path(data))                        # r0165
print("alert record", error or {k: state.get(k) for k in
      ("schema_version", "baseline", "active", "generation", "published_at", "delivered_at", "valid_until", "last_error")})
print("live alert", alerts.audio_identity(alerts.audio_path(Path(settings.LIBRARY_ROOT).resolve())))
')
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
- healthy services, a clean checkout at r0165 and an empty journal inventory;
- an alert record with nothing awaiting delivery.

Keep operational records private.

## Hold and drain

Exclude manual Weather jobs, service starts and retries from this point through the process checks. **During
the window nobody may run `manage.py publish_media --recover`, `manage.py analyze_tracks` or a reanalysis
of Weather media.** No mass reanalysis is part of this release. Drain and exclude all other work touching any
Weather destination, as in r0165. A syndicated job or private MITD batch limited to its own paths does not scan
Weather journals. If uncertain, defer the window. Do not change unrelated timers, selectors or the global
analysis backend.

Define both functions **before** the hold. Restore uses the saved active set only, analyzer first. The
persistent polling timers may catch up immediately. Preserve each timer's enablement throughout.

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

Authorize sudo in advance. Stop only the timer units, and let running services and their children finish.
Never kill a live publication.

```bash
sudo -v && wx_capture > "$wxdir/timers.check" &&
  diff -u "$wxdir/timers.before" "$wxdir/timers.check" &&
  sudo systemctl stop "${wxtimers[@]}" && wx_drain
```

Repeat `wx_drain` until there are no relevant queued jobs or processes:
- no coordinator (`wx_alert.py`) or regeneration children of the NWS poller;
- no publication subprocesses, recovery workers or journals.

Recheck that the alert record has nothing awaiting delivery, and recheck restart safety. Keep the hold short.

## Install and verify before resuming

Submit the approved plan through Update Center. Watch the job through:
1. source advance;
2. both additive migrations;
3. the three managed restarts (Gunicorn, engine, Monitoring);
4. successful postflight.

Do not start a second job or issue an out-of-band restart on an ambiguous result.

```bash
git -C /opt/isadoraair show -s --format='%H %T' HEAD
git --no-optional-locks -C /opt/isadoraair status --porcelain
sha256sum /opt/isadoraair/deploy/releases/r0166.json
(cd /opt/isadoraair && ./venv/bin/python manage.py showmigrations library weather | tail -n 6)
wx_processes > "$wxdir/processes.after" && cat "$wxdir/processes.before" "$wxdir/processes.after"
systemctl is-active "${wxrefresh[@]}"
journalctl --no-pager -u isadoraair-engine.service -u isadoraair-gunicorn.service -u isadoraair-monitoring.service --since '15 minutes ago'
wx_drain
wx_assets > "$wxdir/assets.installed" && cat "$wxdir/assets.installed"
```

**Units.** Require:
- all three units active;
- different nonzero MainPIDs and new InvocationIDs;
- `ExecMainStartTimestamp` values later than the protected job log's `milestone: source_advanced` entry;
- `service_restarted_isadoraair_gunicorn`, `…_engine` and `…_monitoring` in that order, then a successful
  postflight;
- `[X] 0110_category_analysis_backend` and `[X] 0010_weatherconfig_iweather_alerts`.

**Audio.**
- Confirm healthy web access and advancing Track playback.
- Listen independently to the transmitter program and each Internet stream.
- Check normal encoder delivery and fresh monitoring audio evidence.

**Weather settings.** Compare `assets.installed` with `assets.before`. On KOGR, expect:
- the existing `nws_alert_zone` (KSC143), with `nws_alert_areas` empty (single-county legacy coverage);
- `alert_confirmation_required` false, so automatic alerting stays enabled for an upgraded station;
- the beep enablement and trigger list unchanged;
- timed reminders off (KOGR keeps rotation reminders);
- every Weather category's `analysis_backend` empty until its first native publication, which sets D4-P;
- the global analysis backend unchanged;
- the alert record still the r0165 (legacy) record, which is expected until the first coordinator pass.

Resolve any remaining journal under the refreshed engine before resuming producers.

Only after these checks, restore the captured active set:

```bash
wx_restore
```

## Expected temporary alert behaviour

- **Before restore.** Nothing writes new alert state while the timers are paused. The refreshed engine reads
  only the new state schema. An unrefreshed older engine would refuse every new record.
- **Until the first NWS poll after restore** (up to 5 minutes, often at once through catch-up):
  - the FX cart beep and the alert wording in routine audio stay off;
  - `alert.txt` and `warn.txt` are no longer read;
  - both return from that poll's snapshot.
- **At the first coordinator pass** (inside the first NWS or AMBER poll):
  - the r0165 announcement record is upgraded silently;
  - alerts already in effect count as announced and are not re-read; the generation continues;
  - a genuinely new or materially changed alert after that pass is announced normally.
- **The first poll's routine refresh** can re-render temperature or forecast audio whose recorded alert words no
  longer match. Products without recorded alert words are left to their schedules.

## Verify the first complete NWS poll

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py weather_diagnostics)
systemctl show wx-update-local-data.service amber-alert-poll.service -p Result -p ExecMainStatus -p ExecMainExitTimestamp
wx_assets > "$wxdir/assets.firstpoll" && cat "$wxdir/assets.firstpoll"
```

Require all of the following:
- **Poll results.** The NWS and AMBER poll services exited successfully after the restore time.
- **Coverage.** `nws_alert_coverage` is ready ("Monitoring KSC143 (Ottawa, KS)." on KOGR), the last complete
  answer is fresh, and there is no local publication failure.
- **Snapshot.** `watch_warnings` is ready and agrees with independently checked current NWS alerts for the
  coverage.
- **Coordinator.** `wx_alert_state` is ready, the alert record is schema 2 with the upgrade baseline or a
  current generation, and `last_error` is empty.
- **Routine refresh.** `routine_alert_refresh` is not applicable or ready.
- **AMBER.** Its source is readable, or AMBER is deliberately disabled.
- **Alert types.** The alert type list is seeded with its existing beep triggers (`alert_types_seeded` true
  after the first configuration read).

Then check the analyzer and all producers on their next natural runs. A prior success timestamp does not
prove post-installation execution.

```bash
systemctl show "${wxservices[@]}" -p Id -p Result -p ExecMainStatus -p ExecMainStartTimestamp -p ExecMainExitTimestamp
systemctl list-timers --all --no-pager "${wxtimers[@]}"
wx_journals
```

## Abort, emergency coverage and forward-only recovery

- **Before installation**, with no job able to advance source and r0165 source and engine confirmed
  authoritative: abort by running `wx_restore` immediately, and verify that polling resumes.
- **After source advance but before all three refreshes**: finish the authorized restart sequence. Verify all
  refreshed processes and downstream playout before `wx_restore`. A running job with uncertain progress needs
  an operator decision before triggers are restored.
- **If the refresh cannot proceed safely**:
  - Keep Weather producers and global recovery excluded.
  - Activate independent monitoring and the station emergency coverage procedure.
  - Escalate to the operator for the safe-restart or station-recovery decision.
  - Do not run the r0165 engine against r0166 state.
  - A reboot can reactivate enabled timers. Maintain the exclusion across any interruption and recheck the
    effective units before proceeding.
- **Update Center only advances releases.** Recover on the installed release with the appropriate service
  refreshes and controlled repairs, or through a separately authorized forward corrective release or station
  recovery procedure. There is no supported downgrade. A source-only rollback is not a valid recovery: it
  would leave an old engine reading new schema and state, and a multi-area station would silently monitor
  only one county. Preserve unresolved evidence. Verify matching source and running processes before restoring
  previously active triggers.

## Acceptance records

### Stage A — deployment

Record:
- the exact installed identity, clean status and manifest digest;
- the successful job, migrations and refreshed process evidence;
- healthy downstream audio;
- restored timer states and schedules, and resumed polling and analysis;
- the first complete NWS poll verification above, and an empty journal inventory.

### Stage B — routine Weather and D4-P

Re-run `wx_assets` after each natural update. Expect KOGR's existing Tracks: temperature
`WxTemp/current_temp.flac` 37635, observations `WxObs/current_obs.flac` 37636 and forecast
`WxForecast/forecast.flac` 37637. Check:
- successful exit, stable Track ID and category, Ready to Air, expected voice and title;
- a higher marker revision, a trusted waveform and matching provenance;
- that the category's `analysis_backend` is `d4p` after its first native publication;
- that no other category or global setting changed.

### Stage C — spoken alerts

Keep this stage pending for a genuine eligible event. Never synthesize a test alert, alter a snapshot, reset
state or force an airing. At the first natural eligible alert, confirm:
- the hazard, areas, end time and protective wording;
- the canonical `WxAlert/wx_alert.flac` Track and committed audio identity;
- the occurrence's air-start (`played_at`) correlated with the generation;
- the record's `delivered_at`;
- no repeated full reading on routine updates;
- reminders only through KOGR's rotation;
- the beep only for an eligible type while the event is valid.

## Accepted operational limitations

- If routine regeneration fails, last-good temperature or forecast audio can keep obsolete warning wording.
  Weather Health reports the unresolved condition, and later polls retry. An operator may need to suppress
  only the affected recurring product until recovery, following the
  [suppression and recovery procedure](../WEATHER_ALERT_COMBINED.md#routine-audio-with-alert-words). This is why
  the Weather Health notification prerequisite is required.
- A regeneration that hangs to its 300-second limit can delay the next NWS poll. The current poll's urgent
  announcement is published first.
- Weather Health uses one combined notification check. A concurrent second degraded Weather fact does not
  produce a separate transition email.
- An enabled AMBER source with a missing or unreadable snapshot holds every NWS announcement. Keep AMBER
  operational or turn it off.
