# r0165 installation, Weather coordination and acceptance

Use the protected Update Center job from a clean, accepted r0164 at
`af42bb9062288b5716bbbe23d78a5256a5c9805f`. Obtain the published r0165 SHA and manifest digest from the
authorized release record. **The operator must coordinate Weather separately from Update Center.**
These Bash blocks apply to the reviewed KOGR inventory. Adapt and verify the inventory on each other station
under its own authorization. Keep this guide available outside the live checkout before starting.

## Prepare while polling is active

Choose the shortest quiet interval with no active or pending announcement. Prepare independent NWS and AMBER
monitoring and the station's emergency coverage procedure before the window. Pausing the pollers stops new
detection, including updates and cancellations. Pausing only temperature and forecast audio jobs would leave
both pollers able to launch the combined coordinator. Preserve all source snapshots, generation records,
receipts and playback evidence.

Confirm normal checkpoint coverage, r0164 acceptance including migration `library.0109`, and an exact single
release plan. It must show Gunicorn then engine, no migrations, dependency work, static collection, units,
nginx or protected transition. Expect a short playout interruption. Check the existing Update Center engine
restart assessment now and again at submission. Confirm Studio and Remote Mic off, no active Remote DJ,
connection attempt, reconnect, occupied slot or pending cleanup. Resolve blocked, stale or unknown status
before this planned operation. Arrange an operator to verify transmitter audio and each Internet output.

Use the same Bash shell throughout. Run as the station operator with sudo for systemd mutations. Stop at a
failed check and use the interruption section below. Save the printed private capture directory for recovery.
Inspect the effective commands, timer calendars and drop-ins before proceeding. Investigate any extra trigger
or destination alias first. The FX cart beep timer does not publish these assets.

```bash
wxdir=$(mktemp -d "$HOME/r0165-window.XXXXXXXX") || exit 1
printf 'Window capture %s\n' "$wxdir"
wxproducers=(wx-update-local-data.timer amber-alert-poll.timer wx-current-temp.timer
             wx-forecast-1day-day.timer wx-forecast-1day-night.timer
             wx-forecast-3day-day.timer wx-forecast-3day-night.timer)
wxtimers=(isadoraair-analyze.timer "${wxproducers[@]}")
wxservices=("${wxtimers[@]/%.timer/.service}")
wxrefresh=(isadoraair-gunicorn.service isadoraair-engine.service)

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
wx_capture > "$wxdir/timers.before" && cat "$wxdir/timers.before"
wx_processes > "$wxdir/processes.before" && cat "$wxdir/processes.before"
systemctl cat "${wxtimers[@]}" "${wxservices[@]}" > "$wxdir/units.before" && cat "$wxdir/units.before"
systemctl list-timers --all --no-pager "${wxtimers[@]}"
git -C /opt/isadoraair rev-parse HEAD
git --no-optional-locks -C /opt/isadoraair status --porcelain
wx_journals
```

Require eight captured timers, the expected enabled states, healthy services, a clean checkout and empty journal
inventory. Record the routine and alert comparisons below in advance. Run this read-only check again for each
natural acceptance stage. Keep operational records private.

```bash
wx_assets() {
    (cd /opt/isadoraair && ./venv/bin/python manage.py shell -c '
from pathlib import Path
from django.conf import settings
from isadoraair import wx_alert_state as alerts
from library.models import Track
from library.services import waveform_cache
from weather import provenance
data = Path(settings.WEATHER_DATA_DIR)
for code in ("WxTemp", "WxObs", "WxForecast", "WxAlert"):
    prov, error = provenance.read_provenance(data, code)
    print(code, "provenance", error or prov.get("generated_at"))
    for t in Track.objects.filter(category__code=code).select_related("category", "artist"):
        p = Path(t.filepath)
        match = bool(prov and p.is_file() and prov.get("final_path") == str(p)
                     and prov.get("sha256") == provenance.sha256_of(p))
        print(t.pk, p, t.category.code, t.ready2air, t.title, t.artist.name if t.artist else None,
              t.duration_seconds, t.cue_marker_revision, waveform_cache.validate(t).status,
              "provenance matches", match)
state, error = alerts.read_state(alerts.state_path(data))
print("alert record", error or {k: state.get(k) for k in
      ("baseline", "active", "generation", "published_at", "fingerprint", "valid_until", "audio")})
print("live alert", alerts.audio_identity(alerts.audio_path(Path(settings.LIBRARY_ROOT).resolve())))
')
}
wx_assets > "$wxdir/assets.before" && cat "$wxdir/assets.before"
```

## Hold and drain

Exclude manual Weather jobs, service starts and retries from this point through the process checks. Prevent
other automation from launching these writers. **During the mixed-version interval nobody may run
`manage.py publish_media --recover` or `manage.py analyze_tracks`**, including filtered analysis. Both scan
journals globally. Exclude direct `recover_all()` calls and scripts wrapping those commands. Ordinary
`publish_media --item` batches, in-process recurring publishers and retries can settle their own destination
journals. `remove_track_file` can also settle a recall. Drain and exclude all such work touching any Weather
destination, including an alias or one member of a mixed batch. Confirm all other jobs use disjoint paths.
A syndicated job or private MITD batch limited to its own paths does not scan Weather journals. If uncertain,
defer the window until those jobs finish. Do not change unrelated timers or selectors.

Define both functions **before** the hold. Restore uses the saved active set only, with the analyzer first.
The persistent polling timers may immediately catch up. Preserve each timer's enablement throughout.

```bash
wx_restore() {
    local unit state enabled
    [[ $(wc -l < "$wxdir/timers.before") == 8 ]] || return 1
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
    ps -eo pid,ppid,etime,args | grep -E '[u]pdate_local_wx_data\.py|[a]mber_(poll|alert)\.py|[w]x_(alert|forecast)\.py|[c]urrent_temp\.py|[p]ublish_weather_asset|[a]nalyze_tracks|[p]ublish_media|[r]emove_track_file|[g]et_mitd\.py|[r]ecover_all' || [[ $? == 1 ]]
    wx_journals
}
```

Authorize sudo in advance. Stop only the timer units. Let all running services and their children finish.
If stopping partly fails, inspect the capture and use the pre-install abort path. Never kill a live publication.

```bash
sudo -v && wx_capture > "$wxdir/timers.check" &&
  diff -u "$wxdir/timers.before" "$wxdir/timers.check" &&
  sudo systemctl stop "${wxtimers[@]}" && wx_drain
```

Inspect the output. Repeat `wx_drain` until there are no relevant queued jobs, processes, orphan coordinators,
publication subprocesses, recovery workers or journals. Investigate any unrelated matches by command and path.
Recheck the alert state and restart safety. Keep the hold as short as possible.

## Install and verify before resuming

Submit the approved plan through Update Center. Watch the job through source advance, both managed restarts
and successful postflight. Do not start a second job or issue an out-of-band restart on an ambiguous result.
Use the published release SHA and digest from the approved plan and the protected job log's actual location.

```bash
git -C /opt/isadoraair show -s --format='%H %T' HEAD
git --no-optional-locks -C /opt/isadoraair status --porcelain
sha256sum /opt/isadoraair/deploy/releases/r0165.json
wx_processes > "$wxdir/processes.after" && cat "$wxdir/processes.before" "$wxdir/processes.after"
systemctl is-active isadoraair-gunicorn.service isadoraair-engine.service
journalctl --no-pager -u isadoraair-engine.service -u isadoraair-gunicorn.service --since '15 minutes ago'
wx_drain
```

Require both units active, different nonzero MainPIDs and new InvocationIDs. Compare the new UTC
`ExecMainStartTimestamp` values to the protected job log's UTC `milestone: source_advanced` entry. Both
starts must be later. Use the log for this job UUID in the configured updater `logs_root`. Check
`service_restarted_isadoraair_gunicorn` then `service_restarted_isadoraair_engine` and successful postflight.
The r0164 generic admission log line alone cannot prove the Weather change. Confirm the updated in-tree
producer entry points, healthy web access, advancing Track playback, and independently listen to transmitter
program and each Internet stream. Check normal encoder delivery and fresh monitoring audio evidence. Resolve
any remaining journal under the refreshed engine before producer resumption. An empty recovery response alone
can miss a lock-held journal.

Only after these checks, restore the captured active set.

```bash
wx_restore
```

Compare active/enabled states and next triggers, including analyzer and both persistent polls. Observe their
next natural runs and check successful service results and timestamps. For less frequent jobs, follow their
individual calendars. A prior success timestamp does not prove post-cutover execution.

```bash
systemctl show "${wxservices[@]}" -p Id -p Result -p ExecMainStatus -p ExecMainStartTimestamp -p ExecMainExitTimestamp
systemctl list-timers --all --no-pager "${wxtimers[@]}"
wx_journals
```

## Abort, emergency coverage and rollback

- **Before installation** with no job able to advance source and r0164 source and engine confirmed authoritative,
  abort by running `wx_restore` immediately. Verify resumed polling and catches of missed calendar events.
- **After installation, before engine refresh**, finish the authorized restart sequence. Verify both refreshed
  processes and downstream playout before `wx_restore`. A running job with uncertain progress requires an
  operator decision before restoring triggers.
- **If the refresh cannot proceed safely**, keep publishers and global recovery excluded. Activate independent
  monitoring and the station emergency coverage procedure for timely NWS/AMBER detection and authorized
  alternate announcement delivery. Escalate to the operator for the safe restart or station recovery decision.
  The r0164 engine still checks the sidecar and identity but can open a matching restored file mid-recovery or
  a confirmed generation whose cleanup left a journal. Never automatically resume guarded publishers on it.
  Preserve all source snapshots, receipts and alert state. A reboot can reactivate enabled timers, so maintain
  the exclusion across any interruption and recheck effective units before proceeding.
- For rollback, drain the same jobs again and retain the dual-fence engine until authorized recovery verifies
  every affected file, Track and waveform and clears its journal. Preserve unresolved evidence. Use a forward
  correction or separately authorized consistent source, database and runtime restore. Update Center only
  advances releases. Verify matching source and running processes before restoring previously active triggers.

## Three acceptance records

### Stage A — deployment

Record the exact installed identity and clean status, successful job, refreshed process evidence above, healthy
downstream audio, restored timer states, schedules and resumed polling and analysis. Require an empty journal
inventory. Stage A can complete while the natural evidence below is pending.

### Stage B — routine Weather

Re-run `wx_assets` after each natural update. Recheck KOGR's comparison IDs at deployment. Expect temperature
`WxTemp/current_temp.flac` 37635, 1-day observations `WxObs/current_obs.flac` 37636 and 3-day forecast
`WxForecast/forecast.flac` 37637. Check configured day/night jobs, successful exit, stable Track ID and
category, Ready to Air, expected voice and title, higher marker revision, trusted waveform and a fresh
matching provenance path and digest. Compare source kind, fallback status and generation time with each job.

### Stage C — spoken Weather/AMBER

Keep this stage pending for genuine eligible events. Never synthesize a test alert, alter a snapshot, reset
state or force an airing. The review found no canonical FLAC or WxAlert Track and a silent generation 0
baseline dating to November 14, 2026. Recheck immediately before installation.

1. **First publication.** If absent, record the newly created Track ID. Otherwise compare with the deployed
   baseline ID. Require exact `/srv/isadoraair/music/WxAlert/wx_alert.flac`, category `WxAlert`, Ready to Air,
   metadata, duration, marker revision, trusted waveform, the confirmed committed size and nanosecond mtime
   matching state and file, generation, current source fingerprint and earliest expiration.
2. **First airing.** Correlate the occurrence's `playback_claimed_at` with that generation's `published_at` and
   record the first-real-buffer `played_at` separately. A nudge, claim or queued occurrence alone is insufficient.
   Confirm one air-start across repeated nudges. Check any natural cancellations, expirations and supersessions
   against the current snapshots and admission evidence.
3. **Identity reuse.** On a second distinct natural publication verify the same Track ID, fresh committed audio
   identity, metadata, marker revision and waveform. Record this independently of the first creation and airing.

For invalid UTF-8, impossible timestamps or ambiguous coordinator diagnostics, follow the
[record preservation and investigation procedure](../WEATHER_ALERT_COMBINED.md#natural-acceptance-and-damaged-records).
