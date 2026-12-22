# r0170 installation and post-install qualification

Use the protected Update Center job from a clean, accepted r0169 at `180aba156d4819e05b16e245bfcc89e4af35e71a`. Obtain the
published r0170 SHA and manifest digest from the authorized release record. The operator performs the install.
**Installing at WRJE needs its own authorization**; the same procedure applies there.

The job restarts Gunicorn and Monitoring. **It does not restart the audio engine, so playout is not interrupted.** The web
console drops for a few seconds. There are no migrations, so the Weather and ingest timers do not need to be paused.

**Do not create artificial alerts or provoke a publication failure for any step.**

## Before

1. r0169, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Choose a time with no Remote DJ connected, no upload or CD rip in progress, and away from the top of the hour, when
   the hourly ingests run. No ingest may be running (expect no output):

```bash
systemctl list-units 'syndicated-*' 'ogremote-*' 'wx-*' isadoraair-analyze.service --type=service --state=activating,running --no-legend
```

3. Record what must not change. Keep the output:

```bash
systemctl show isadoraair-engine isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p MainPID -p InvocationID
```

```bash
(cd /opt/isadoraair && env -u TRACK_ANALYSIS_BACKEND ./venv/bin/python manage.py shell -c '
from django.conf import settings
from library.models import Category
print("global analysis backend", settings.TRACK_ANALYSIS_BACKEND)
print("category overrides", sorted(Category.objects.filter(analysis_backend__isnull=False).values_list("code", "analysis_backend")))')
```

Expect `d4p` as the global backend at both stations.

4. Weather Health now. Note anything already degraded:

```bash
(cd /opt/isadoraair && ./venv/bin/python manage.py weather_diagnostics)
```

5. The Update Center must show one release, r0169 to r0170: restarts of Gunicorn and Monitoring only, and no migration,
   dependency, static, unit, nginx or protected-runtime work. If it shows anything else, stop.

## Install

Start the job in the Update Center and wait for it to finish.

## After

1. The checkout is the published r0170 commit and clean (command 1 above).
2. Gunicorn and Monitoring are active and were restarted by the job. The processes recorded in step 3 are unchanged; the
   engine's PID and InvocationID above all:

```bash
systemctl show isadoraair-gunicorn isadoraair-monitoring isadoraair-engine isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. No failed service, and the Update Center reports the protected updater as ready:

```bash
systemctl --failed --no-legend
```

4. The global analysis backend and the category overrides are as recorded.
5. Weather Health is as recorded before, or better. The web console and Monitoring pages load.
6. Playout and the next scheduled ingest are normal.

## Post-install qualification

| Check | Station | Accept when |
|---|---|---|
| **One complete natural reminder cycle** | WRJE (timed reminders on) | At the next Reminder-only advisory: the announcement is prepared, airs and is recorded, Weather Health stays OK throughout, and no warning or recovery message arrives |
| What the panel says meanwhile | WRJE | While it is prepared, the WxAlert Audio line in Weather Setup Status says "is being prepared" with the elapsed and allowed time |
| Next natural announced alert | KOGR | As above. KOGR has timed reminders off, so this can take a while |
| Ordinary deliveries | both | The next scheduled deliveries publish; no unexpected delivery message |

The release may be accepted before a natural alert occurs; the first two rows then stay open. The publication-report
changes show only in a genuine failure and are covered by tests.

Trailing RadioText characters are **not** part of this qualification.

## Recovery

Updates go forward only. If the job stops, follow what the Update Center reports; do not check out r0169 by hand. A fault
found afterwards is corrected by a new release. To stop Weather Health messages meanwhile, turn off warning notifications
for that check in Monitoring; do not disable the check.
