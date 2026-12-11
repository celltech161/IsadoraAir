# r0156 installation · Aircheck maintenance hold and service lifecycle

Use this procedure for every r0156 installation. r0156 changes the recorder's
command contract to version 2 and adds Track deletion that depends on the
refreshed engine's claim checks. The web application, the engine and the
Aircheck recorder must therefore not accept Aircheck changes while they run
different releases. Update Center refreshes Gunicorn and the engine. An OS
operator restarts the recorder separately. Aircheck stays install-only and is
not in the automatic restart set.

The hold is enforced at nginx, the only network ingress to Gunicorn.
Gunicorn listens on `127.0.0.1:8000` only; Update Center's health check and
the protected updater use that loopback address directly. The hold therefore
cannot block them, and ordinary clients have no path around it.

Everything below runs on the station host as an administrator. Run each block
as written and stop at the first unexpected result.

## 0. Before the maintenance window

1. Monitoring identifies the installed release as **r0155** (commit
   `8e2112aa14baa14c93616a0e9d3006b2d4731f64`). r0156 accepts no other starting
   release. A station on an older release installs each release in order,
   following that release's own migration, hold and restart instructions.
2. Update Center shows r0156 with this plan, and only this plan:
   - **Migrations:** `library.0105_logitem_playback_reclaimed_at` (additive) and
     `authz.0011_aircheck_stop_any_capability`. Its RunPython operation is
     classified manual and is covered by the r0156 companion.
   - **Static files:** collectstatic.
   - **Restarts:** Gunicorn, then the engine.
   - **Unchanged:** no package, unit, nginx or protected-runtime change.

   If Update Center reports the manual operation as unauthorized, stop. The
   companion has not been published correctly. Do not approve the migration
   locally, apply it by hand or edit the companion.
3. A verified backup is current, storage has room, and the engine restart
   safeguard is expected to report **safe** at the chosen time.
4. Pick a window with no scheduled recording for at least 30 minutes, the
   program arm window, plus the expected length of the window (allow 30
   minutes). Tell operators that recording controls and Recording History file
   actions are paused during the window. Hold all schedule, Rotation, Playlist
   and log changes that could create or move an airing in that period.
5. Record the identities you will compare against later:

   ```bash
   ISA_USER=$(systemctl show -p User --value isadoraair-gunicorn)
   ISA_ROOT=$(systemctl show -p WorkingDirectory --value isadoraair-gunicorn)
   echo "user=$ISA_USER root=$ISA_ROOT"
   for u in isadoraair-gunicorn isadoraair-engine isadoraair-manual-aircheck isadoraair-encoders isadoraair-monitoring; do
     echo "$u $(systemctl show "$u" -p MainPID -p ActiveEnterTimestamp --value | tr '\n' ' ')"
   done | tee ~/r0156-before.txt
   pgrep -f 'gunicorn isadoraair.wsgi' | tee ~/r0156-gunicorn-before.txt
   ```

6. List every server block nginx serves:

   ```bash
   sudo nginx -T 2>/dev/null | grep -n -E '^\s*(server \{|listen|server_name|include snippets/isadoraair-locations.conf|proxy_pass)'
   ```

   On KOGR there are three servers, all in `/etc/nginx/sites-available/isadoraair`:
   - **port 80:** proxies only `/wx/gw3000` to Gunicorn and redirects
     everything else to HTTPS;
   - **443 `radio.oakgroveradio.com`;**
   - **443 `default_server`:** `isadoraair 192.168.1.125 oakgroveradio.dyndns.org
     oakgroveradio.com`.

   The `/ws/remote-dj/` location proxies to the engine's signaling port
   (`127.0.0.1:8001`), which carries no Aircheck commands.

   At another station, adjust the file list in step 1 below so that **every**
   server block that proxies to `127.0.0.1:8000` receives the hold. If a
   server block lives in another file, apply the same edit to that file too.

## 1. Enforce the hold

The hold has three parts:
- a request map (http context);
- a server-level refusal snippet;
- one `include` line added at the top of each server block.

```bash
sudo tee /etc/nginx/conf.d/isadoraair-aircheck-hold-map.conf >/dev/null <<'EOF'
# r0156 Aircheck maintenance hold (request map). Remove when the hold is lifted.
# $uri is nginx's decoded, normalized path (percent-encoding, "..", duplicate slashes resolved).
# Regular expressions are tried in order; the first match wins.
map "$request_method:$uri" $isadoraair_aircheck_hold {
    default                                   0;
    "~^[^:]*:/recording/file/"                1;  # Preview, Download and Verify (Verify is a GET), any method
    "~^(GET|HEAD):"                           0;  # other reads stay available (status, workspace, overview)
    "~^[^:]*:/api/aircheck/"                  1;  # manual recording commands
    "~^[^:]*:/api/recording/"                 1;  # rules, cancellation, Add to Library, Delete and Finish deletion
    "~^[^:]*:/recording/"                     1;
    "~^[^:]*:/admin/aircheck/"                1;  # Aircheck configuration, retry and requeue actions
    "~^[^:]*:/admin/authz/"                   1;  # new Aircheck role grants
    "~^[^:]*:/admin/auth/"                    1;
    "~^[^:]*:/admin/library/groupaccess/"     1;  # new Aircheck route grants
}
EOF
sudo tee /etc/nginx/snippets/isadoraair-aircheck-hold.conf >/dev/null <<'EOF'
# r0156 Aircheck maintenance hold (server context). Remove when the hold is lifted.
if ($isadoraair_aircheck_hold) {
    return 503 "Aircheck is paused for station maintenance. Try again after the update.\n";
}
EOF
SITE=/etc/nginx/sites-available/isadoraair       # edit the real file, not the sites-enabled symlink
sudo cp -p "$SITE" "$SITE.r0156-hold.orig"
sudo sed -i -E '/^\s*server\s*\{/a\    include snippets/isadoraair-aircheck-hold.conf;' "$SITE"
echo "servers: $(sudo grep -c -E '^\s*server\s*\{' "$SITE")  hold includes: $(sudo grep -c 'isadoraair-aircheck-hold.conf' "$SITE")"
sudo diff "$SITE.r0156-hold.orig" "$SITE"
sudo nginx -t && sudo systemctl reload nginx && date '+hold reloaded %F %T' | tee ~/r0156-hold-time.txt
```

The two counts must be equal. `diff` must show only the added include lines.
If `nginx -t` fails, nginx keeps serving the old configuration. Restore the
original with `sudo cp -p "$SITE.r0156-hold.orig" "$SITE"` and resolve the
failure before continuing.

### Verify the hold

```bash
U=00000000-0000-0000-0000-000000000000
code() { curl -k -s --path-as-is --max-time 10 -o /dev/null -w '%{http_code}' "$@"; }
for host in radio.oakgroveradio.com isadoraair oakgroveradio.dyndns.org oakgroveradio.com 192.168.1.125; do
  base="https://$host"; res=(--resolve "$host:443:127.0.0.1")
  [ "$host" = 192.168.1.125 ] && res=()
  echo "== $host"
  for r in "POST /api/aircheck/manual/command/" "POST /api/recording/rules/" "POST /api/recording/rules/1/" \
           "DELETE /api/recording/rules/1/" "POST /api/recording/cancel/" "POST /api/recording/file/$U/library/" \
           "POST /api/recording/file/$U/delete/" "GET /recording/file/$U/?verify=1" "GET /recording/file/$U/?%76erify=1" \
           "HEAD /recording/file/$U/" "POST //api//recording//cancel/" "POST /api/recording/%63ancel/" \
           "POST /api/x/../recording/cancel/" "POST /admin/aircheck/manualaircheckconfig/1/change/" \
           "POST /admin/aircheck/manualrecordingleg/" "POST /admin/authz/rolecapability/add/" \
           "POST /admin/library/groupaccess/add/" "post /api/aircheck/manual/command/"; do
    m=(-X "${r%% *}"); [ "${r%% *}" = HEAD ] && m=(-I)
    printf '  %-3s %s\n' "$(code "${res[@]}" "${m[@]}" "$base${r#* }")" "$r"
  done
  for r in "GET /api/aircheck/manual/status/" "GET /recording/" "GET /api/recording/overview/" "GET /login/" "GET /updates/"; do
    printf '  %-3s %s (expected: not 503)\n' "$(code "${res[@]}" -X "${r%% *}" "$base${r#* }")" "$r"
  done
done
echo "port 80: $(code -X POST 'http://127.0.0.1/wx/gw3000/..%2F..%2Fapi/aircheck/manual/command/')"
echo "health (loopback, bypasses nginx): $(code http://127.0.0.1:8000/healthz/)"
```

Expected results:
- **Every request in the first list returns `503`** for every host. A
  lowercase method may return `400` from nginx itself instead, which also never
  reaches Gunicorn.
- **The reads in the second list return anything except `503`.** That is
  `200`, `302`, `401` or `403`, depending on the sign-in.
- **On port 80** the request returns `503` (or `301`). The weather gateway
  path `/wx/gw3000` is not held; do not send test requests to it.
- **The health check returns `200`.** Use the station's configured
  `gunicorn_health_url` if it differs.

Also check in a browser that is already signed in:
- the Console cassette and the Recordings workspace still load;
- a recording command is refused;
- Verify, Preview and Download are refused.

Pages that were opened before the hold also hit nginx, so they are held too.

## 2. Drain in-flight requests and confirm quiescence

`systemctl reload` lets requests already accepted by the old nginx workers
finish, and those workers accept nothing new. Wait at least 95 seconds after
the reload: nginx's 60 s upstream read timeout plus Gunicorn's 30 s worker
timeout, plus margin. Then check that no Aircheck change completed late, and
that nginx holds no open request to Gunicorn:

```bash
T=$(date -d "$(sed 's/hold reloaded //' ~/r0156-hold-time.txt)" +%s); now=$(date +%s)
[ $((now - T)) -ge 95 ] || echo "WAIT $((95 - (now - T))) more seconds"
sudo awk -v t="$T" '
  { split($4, a, /[\[\/:]/); m = int((index("JanFebMarAprMayJunJulAugSepOctNovDec", a[3]) - 1) / 3) + 1
    ts = mktime(a[4] " " m " " a[2] " " a[5] " " a[6] " " a[7])
    held = $7 ~ /^\/recording\/file\// || ($6 !~ /^"(GET|HEAD)$/ && $7 ~ /^\/(api\/aircheck|api\/recording|recording|admin\/(aircheck|authz|auth|library\/groupaccess))\//)
    if (ts >= t && held && $9 != 503) print "LATE:", $0 }' /var/log/nginx/access.log
sudo ss -tnp state established '( dport = :8000 )' | grep -c nginx
```

The filter needs GNU awk or mawk 1.3.4 or later (for `mktime`). It reads
the raw request line, so a percent-encoded path is not matched; the
quiescence check below is the deciding check. These must print no `LATE:` line and `0` (or an occasional `1` from Update
Center's own polling that clears on a second run). A `LATE:` line is a
request that completed after the hold. Note what it did; the quiescence check
below must still pass.

Then run the read-only quiescence check. It changes nothing.

```bash
sudo -u "$ISA_USER" env -C "$ISA_ROOT" "$ISA_ROOT/venv/bin/python" manage.py shell <<'EOF'
import json
from datetime import timedelta
from django.utils import timezone
from aircheck.manual import protocol
from aircheck.models import ManualRecording, ManualRecordingLeg as L, RecordingOccurrence as O
from aircheck.scheduling.resolve import resolve

HOLD_MINUTES = 30                    # expected length of the window; 30 min program arm window is added below
now = timezone.now()
horizon = now + timedelta(minutes=30 + HOLD_MINUTES)
s = protocol.request({"action": "status"}, timeout=2)
durable = s.get("durable") or {}
upcoming = [(c.label, c.mode, c.nominal_start.isoformat()) for c in resolve(now, horizon) if not c.excluded_by]
legs = L.objects.exclude(publication__isnull=True).values_list("publication", flat=True)
facts = {
    "recorder_ready": s.get("ready"), "intent_active": s.get("intent_active"),
    "pending_finalization": bool(durable.get("pending_finalization")),
    "authority_uncertain": s.get("authority_uncertain"),
    "open_manual_recordings": ManualRecording.objects.filter(open=True).count(),
    "occurrences_waiting_active_ending": O.objects.filter(state__in=("waiting", "active", "ending")).count(),
    "occurrences_scheduled_before_horizon": O.objects.filter(state="scheduled", nominal_start__lt=horizon).count(),
    "legs_unsettled": L.objects.exclude(state__in=("published", "quarantined", "missing", "failed", "superseded")).count(),
    "legs_claimed": L.objects.filter(claim__isnull=False).count(),
    "legs_due_or_backoff": L.objects.filter(due__isnull=False).count(),
    "registration_pending_or_claimed": L.objects.filter(library_state__in=("pending", "claimed")).count(),
    "unfinished_deletions": sum(1 for p in legs if isinstance(p, dict) and isinstance(p.get("deletion"), dict)
                                and p["deletion"].get("file") in ("pending", "unlinking")),
    "eligible_recordings_before_horizon": upcoming,
}
facts["QUIESCENT"] = (facts["recorder_ready"] is True and not facts["intent_active"]
                      and not facts["pending_finalization"] and not facts["authority_uncertain"]
                      and not upcoming and all(facts[k] == 0 for k in (
                          "open_manual_recordings", "occurrences_waiting_active_ending",
                          "occurrences_scheduled_before_horizon", "legs_unsettled", "legs_claimed",
                          "legs_due_or_backoff", "registration_pending_or_claimed", "unfinished_deletions")))
print(json.dumps(facts, indent=1, default=str))
EOF
```

Continue only when `"QUIESCENT": true`. (The check expects an enabled,
running recorder. If Aircheck is disabled at the station, stop and review
the procedure before continuing.) Otherwise keep the hold and wait for
the work to finish. If a recording is due, wait until it has finished and
published. If neither will happen within the window, lift the hold (step 10)
and choose another time.

## 3. Apply the trusted release plan

In Update Center, confirm the plan is still the one in step 0. The engine
restart safeguard must report **safe**. Do not use the override to get past
a warning or a blocked assessment; wait or choose another time. Start the
r0156 installation, and let the job:
1. apply both migrations in the order the protected executor chooses
   (`authz.0011` under the companion's central authorization, then
   `library.0105`);
2. collect static files;
3. restart Gunicorn and then the engine.

Wait for the job to report success. If it fails, keep the hold and follow
the [Update Center recovery procedure](../UPDATE_CENTER.md#failure-retry-and-rollback).
Never move the checkout or apply a migration by hand.

## 4. Confirm the old Gunicorn workers have exited

```bash
echo "old pids still alive:"; for p in $(cat ~/r0156-gunicorn-before.txt); do kill -0 "$p" 2>/dev/null && echo "  $p"; done
pgrep -f 'gunicorn isadoraair.wsgi' | xargs -r ps -o pid,lstart,cmd -p
git -C "$ISA_ROOT" log -1 --format='checkout %H %s'
```

No old PID may still be alive, and every listed worker must have started
during the job. The checkout must be the r0156 release commit.

## 5. Engine refresh under the safety gate

Update Center restarted the engine only after the safeguard admitted it.
Confirm the job's record shows the assessment and the restart outcome, and
that the engine restart came after Gunicorn's:

```bash
journalctl -u isadoraair-gunicorn -u isadoraair-engine --since "-30 min" -o short-precise --no-pager | grep -E 'Started|Stopped|Stopping'
```

## 6. Engine identity and fresh queue/deck state

```bash
python3 - <<'EOF'
import json, time
s = json.load(open("/run/isadoraair/engine_state.json"))
print("runtime_commit", s.get("runtime_commit"))
print("session", s.get("engine_session_id"), "revision", s.get("state_revision"))
print("state age s", round(time.time() - (s.get("timestamp") or 0), 1), "log", s.get("date"), s.get("hour"), s.get("log_id"))
for k, v in (s.get("decks") or {}).items():
    print("deck", k, v and {x: v.get(x) for x in ("log_item_id", "title", "actually_playing")})
print("queue head", [(q.get("item_id"), q.get("title")) for q in (s.get("queue") or [])[:3]])
EOF
```

Expected:
- `runtime_commit` is the r0156 release commit;
- the session ID differs from before the job;
- the state is less than a few seconds old and advances on a second run;
- the log hour is current;
- the decks and queue reflect what is on air;
- Monitoring shows audio and no new engine alert.

## 7. Recheck quiescence

Run the step 2 quiescence check again. It must still print
`"QUIESCENT": true`. The recorder is still the r0155 process; the
contract-mismatch interlock keeps it from accepting commands from the new web
pages in any case.

## 8. Restart the Aircheck recorder (separately authorized OS-operator step)

```bash
old=$(systemctl show isadoraair-manual-aircheck -p MainPID --value)
sudo systemctl restart isadoraair-manual-aircheck.service
sleep 10
kill -0 "$old" 2>/dev/null && echo "OLD RECORDER $old STILL ALIVE" || echo "old recorder $old exited"
systemctl show isadoraair-manual-aircheck -p ActiveState -p MainPID -p ActiveEnterTimestamp --value
journalctl -u isadoraair-manual-aircheck --since "-1 min" --no-pager -o cat | tail -15
```

## 9. Verify recorder and scheduler readiness

```bash
sudo -u "$ISA_USER" env -C "$ISA_ROOT" "$ISA_ROOT/venv/bin/python" manage.py shell <<'EOF'
import json, time
from aircheck.manual import protocol
from aircheck.models import ManualAircheckConfig
a = protocol.request({"action": "status"}, timeout=2); time.sleep(5)
b = protocol.request({"action": "status"}, timeout=2)
cfg = ManualAircheckConfig.objects.filter(pk=1).values("enabled", "preset", "pre_roll", "post_roll",
                                                       "max_duration_minutes").first()
keys = ("command_contract", "state", "ready", "capture_ready", "capture_state", "geometry", "preset",
        "pre_roll_seconds", "post_roll_seconds", "duration_limit", "storage_issue", "reserve_ok",
        "configuration_issue", "encoder_issue", "unavailable", "cancellation_witness_issue",
        "authority_uncertain", "intent_active")
print(json.dumps({"admin": cfg, **{k: b.get(k) for k in keys}, "scheduler_then": a.get("scheduler"),
                  "scheduler_now": b.get("scheduler"),
                  "pending_finalization": bool((b.get("durable") or {}).get("pending_finalization"))},
                 indent=1, default=str))
EOF
```

All of the following must hold:

| Check | Required |
| --- | --- |
| `command_contract` | `2` |
| `ready`, `capture_ready` | `true`; `capture_state` `ready` |
| `geometry` | Stereo, at the station rate in Admin › Audio Pipeline (KOGR 44.1 kHz, WRJE 48 kHz) |
| `preset`, `pre_roll_seconds`, `post_roll_seconds`, `duration_limit.configured_minutes` | Equal to the Admin values printed under `admin` |
| `storage_issue`, `configuration_issue`, `encoder_issue`, `unavailable`, `cancellation_witness_issue` | `null` |
| `reserve_ok` | `true` |
| `authority_uncertain` | Absent or `null` is valid. `true` reports uncertainty and fails readiness. |
| `intent_active`, `pending_finalization` | `false` |
| Scheduler | `fault` `null`, `recorder_unreachable_since` `null`, `tick_age_seconds` below 5, `ticks` higher in `scheduler_now` than in `scheduler_then` |

Evaluate the complete status above. The absence of an authority warning alone
does not establish recorder or scheduler readiness.

Then check in the browser:
- Monitoring shows **r0156**, the recorder as ready and no Aircheck fault.
- The Recordings workspace lists the next scheduled recording with the
  intended handles.

If any check fails, keep the hold. Collect the recorder journal and the
output above, and resolve the failure before lifting the hold.

## 10. Lift the hold

Lift the hold only after steps 4–9 have all passed.

```bash
SITE=/etc/nginx/sites-available/isadoraair
sudo cp -p "$SITE.r0156-hold.orig" "$SITE"
sudo rm /etc/nginx/snippets/isadoraair-aircheck-hold.conf /etc/nginx/conf.d/isadoraair-aircheck-hold-map.conf
sudo grep -c 'isadoraair-aircheck-hold' "$SITE"                 # must print 0
sudo nginx -t && sudo systemctl reload nginx && date '+hold lifted %F %T'
sudo rm "$SITE.r0156-hold.orig"
```

Repeat the step 1 verification. The held requests must no longer return
`503`. Expect `401`, `403`, `404` or `405` depending on sign-in and the
placeholder ID, and the reads must be unchanged. Ask operators to reload
every open Console, Remote DJ and Recordings page so that they load the new
pages. Then resume schedule changes.

## Notes

- **What the hold does not cover.** Anyone with shell access on the station
  host can reach Gunicorn on loopback. Run nothing against it during the
  window apart from the commands above. Library Track deletion outside
  Aircheck is not held. It is unchanged in r0156 apart from deferred
  foreign-key behavior, which is safe; see the release notes.
- **Registered recording deletion.** Delete and Finish deletion are refused
  at nginx from step 1 until step 10. They therefore never run against the
  r0155 engine, including in the interval between Update Center's Gunicorn
  and engine restarts.
- **Never add the recorder to the automatic restart list** or change updater
  policy for this release.
