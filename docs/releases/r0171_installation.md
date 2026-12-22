# r0171 installation and post-install smoke tests

Use the protected Update Center job from a clean, accepted r0170 at `ade513cdf9cd955bb83fc99297eae04cc35b7bf1`. Obtain the
published r0171 SHA and manifest digest from the authorized release record. The operator performs the install.
**Installing at WRJE needs its own authorization**; the same procedure applies there.

The job restarts nothing. **It does not restart the audio engine.** Gunicorn must be restarted by hand directly after the
job (corrected on 2026-12-22): each Gunicorn process serves pages only for the commit it was started with.

**Do not run `stage_flac_repair` as part of this procedure.** The smoke tests only read.

## Before

1. r0170, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. No ingest, analysis or upload is running (expect no output):

```bash
systemctl list-units 'syndicated-*' 'ogremote-*' 'wx-*' isadoraair-analyze.service --type=service --state=activating,running --no-legend
```

3. Record the service identities. Keep the output:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

4. The Update Center must show one release, r0170 to r0171, with no restart, migration, dependency, static, unit, nginx or
   protected-runtime work. If it shows anything else, stop.

## Install

Start the job in the Update Center. When it has finished, every page, the Update Center included, answers "IsadoraAir pages
are temporarily unavailable". That is expected. Restart Gunicorn, wait a few seconds and load the page again:

```bash
sudo systemctl restart isadoraair-gunicorn
```

If you cannot see whether the job has finished, wait until command 1 above shows the r0171 commit and no changed files.

## After

1. The checkout is the published r0171 commit and clean (command 1 above).
2. The output of command 3 is identical except for Gunicorn, which has a new PID and InvocationID.
3. No failed service, and the Update Center reports the protected updater as ready:

```bash
systemctl --failed --no-legend
```

4. Playout and the web console are normal.

## Smoke tests, at both stations

They change nothing and take at most about seven minutes. Run them away from the top of the hour, recordings and active
alerts. A file that is reported as damaged or unproven is **not** a failed test: it is a finding, and it does not change
whether the Track airs.

**A. One Track.** This picks a Ready-to-Air Track by itself, shows its result, and compares the file and its database row
before and after:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py shell -c '
import os
from django.core.management import call_command
from library.models import Track
track = Track.objects.filter(ready2air=True).order_by("-id").first()
state = lambda: (os.stat(track.filepath).st_mtime_ns, os.stat(track.filepath).st_size, Track.objects.filter(pk=track.pk).values().get())
before = state()
call_command("check_media_integrity", "--track", str(track.pk), "--minutes", "2")
print("UNCHANGED" if state() == before else "CHANGED: stop and report")')
```

Accept when a result is shown and the last line is `UNCHANGED`.

**B. A bounded category run.** Replace `CATEGORY` with the code of a music category:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py check_media_integrity --category CATEGORY --limit 10 --minutes 5)
```

Accept when it ends by itself with a count of at most 10 files and "Nothing was changed". Playout stays normal meanwhile.

**C. The limits hold.** This must be refused at once with an error about `--limit`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py check_media_integrity --category CATEGORY --limit 100000)
```

| | KOGR | WRJE |
|---|---|---|
| Expected speed | about half a second per file | about one second per file, more for long ones |
| Expected findings in B | mostly `complete` or `no loss found` | some MP3s with an incomplete last frame are likely |

## Recovery

Updates go forward only. If the job stops, follow what the Update Center reports; do not check out r0170 by hand. The
commands run only when an operator starts them, so a fault in one does not affect the station: stop using it until a later
release corrects it.
