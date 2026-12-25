# r0186 installation and qualification: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0186_installation_kogr.md) and needs its own authorization.

Use the protected Update Center job from a clean, accepted r0185 at `69760afc31a2eeafde3cb5cdbe487fcf8e00bb8a`. Obtain the published r0186 SHA and manifest digest from the
authorized release record. The operator performs the install.

The job applies one additive migration, `library.0117_media_remediation`, and restarts Gunicorn **and the audio engine**, so the program stops for a few
seconds and the item on air resumes near its position. There is nothing to install or restart by hand afterwards.

Run every command as the station's own user, away from the top of the hour, with no live show, upload, CD rip or Remote DJ session, and
no urgent message or alert on the air. A long music Track is a good moment.

## 1. Before

1. r0185, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. The Update Center must show one release, r0185 to r0186, the migration `library.0117_media_remediation`, the restarts of Gunicorn and
   the audio engine, and nothing else. It must not ask for a migration authorization. If it shows anything else, stop.

4. Hold the background analyzer. Requests made meanwhile wait:

```bash
sudo systemctl stop isadoraair-analyze.path isadoraair-analyze.timer
```

5. **This does not stop an analysis that is running.** An analyzer that goes on through the update keeps using the older code. Do not
   start the Update Center job until this prints `inactive`:

```bash
systemctl is-active isadoraair-analyze.service
```

   `activating` means that it is still running. With a long queue it finishes its file after about 10 minutes and ends; repeat the
   command until then. That is the best way.

6. **Only if it must be interrupted:**

```bash
sudo systemctl stop isadoraair-analyze.service
```

   Then repeat command 5. If it prints `failed`, the analyzer was stopped, too; clear that and look again:

```bash
sudo systemctl reset-failed isadoraair-analyze.service
```

   Nothing is lost: the queue is in the database, a waveform is replaced only when it is complete, and earlier ones stay. The one
   Track that was being analyzed stays `running` in the count below until the analyzer starts again.

7. With the analyzer inactive, count the jobs, the Tracks that are Ready to Air and the held Tracks. This only reads. **Keep the output:**

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from collections import Counter; from library.models import MediaReview as M, Track, TrackAnalysisJob as J; print(sorted(Counter(J.objects.values_list("state", flat=True)).items()), "ready:", Track.objects.filter(ready2air=True).count(), "held:", sorted(M.objects.filter(current=True, decision="held").values_list("track_id", flat=True)))'
```

   Print the switches of Hour Refill, too. **Keep the output:**

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from library.models import HourRefillPolicy as P; print(P.objects.values().first())'
```

**From here on, whatever happens, finish with both started again (part 3).**

## 2. Install and verify

Immediately before starting the job, command 5 must still print `inactive`. Start the job in the Update Center. Then check:

1. The checkout is the published r0186 commit and clean (command 1 above).
2. The migration. This must print `[X] 0117_media_remediation`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

3. Command 2 of part 1 again: **Gunicorn and the engine** have a new PID and InvocationID; Monitoring, RBDS, the Active Message worker and the Manual Aircheck
   recorder have the same ones as before.
4. The program is on the air again and the next item starts normally.
5. The counts of part 1 again: the same numbers, and **the same held Tracks**. The update holds nothing, whatever the findings say, and withdraws no
   approval. (Decisions and deliveries made meanwhile may change them.)
6. The policies. This only reads, and must print `approval: report`, `on hold: follow` and `operations: 0`, with the other switches of Hour Refill as before:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 <<'EOF'
from library.models import HourRefillPolicy, MediaAdmissionConfig, MediaRemediation
admission, refill = MediaAdmissionConfig.objects.first(), HourRefillPolicy.objects.values().first() or {}
print("approval:", admission.approval if admission else "report", "| on hold:", refill.get("capture_media_hold") or "follow", "| operations:", MediaRemediation.objects.count())
print(refill)
EOF
```

7. The web console opens, the Update Center reports the protected updater as ready, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 3. Start the watcher and the timer again

Always:

```bash
sudo systemctl start isadoraair-analyze.path isadoraair-analyze.timer
```

Both must print `active`:

```bash
systemctl is-active isadoraair-analyze.path isadoraair-analyze.timer
```

The 30-minute fallback timer's drop-in stays in force. This must still print `RandomizedDelayUSec=1min` and name `20-fallback.conf`:

```bash
systemctl show isadoraair-analyze.timer -p RandomizedDelayUSec -p DropInPaths
```

**If jobs were pending or running**, the queue must go on. Click **Reanalyze Track** on any healthy Track: that wakes the analyzer, which
then continues with the rest. Without it the timer does so within about 30 minutes. A Track that was interrupted is taken up again by
itself, and its attempt is counted once. After a few minutes run the count again: `running` belongs to a new Track, `pending` falls
and `completed` rises.

## 4. Qualification

Hard-reload each page once (Ctrl+Shift+R).

Use **one damaged MP3 that the operator chose**, and a clean MP3 copy of the same recording that the operator has obtained and listened to. The Track must not be on a
deck or about to play. **This is no campaign:** one Track now, the others later at the operator's own pace.

| # | Do | Accept when | Done |
|---|---|---|---|
| 1 | Django Admin > **Media repairs and replacements** | it opens and shows 0 originals. The Media review list has the same Tracks as before; none was held or withdrawn | |
| 2 | Django Admin > **Hour Refill Policy**: *On Hold cause* is *Follow Automatic skip*. Set it to **Off** and save; then set it back to *Follow* (or what the station wants) and save | the status there shows On Hold off while Automatic skip keeps its own setting, and afterwards the earlier state; no restart, and the other switches are unchanged | |
| 3 | Track Detail of the chosen Track: note title, artist, categories, play count and cue points, then **Hold** it | the hold is shown; Ready to Air is off | |
| 4 | **Replace file…**, upload the clean copy, and leave the page while it is prepared; come back | it goes on and reaches *Awaiting operator approval*, with duration, format, integrity and the differences. Note how long it took | |
| 5 | Listen to the prepared file, above all its ending, and compare the duration | it is the right recording and complete. If not: **Discard**, and nothing has changed | |
| 6 | **Replace the Track's file** | *Completed*. The details noted in 3 are as before, the waveform is new, **the hold is still there** and Ready to Air is off. Note how long it took | |
| 7 | The check of the kept originals, below | one original, `verified` | |
| 8 | Look at the cue points. Protected ones from the old audio are named and marked for review | each is set or approved again where needed | |
| 9 | **Release Hold** with Ready to Air switched on | the hold ends only now; the Track is Ready to Air | |
| 10 | Insert the Track in **Coming Up** and let it play | it plays the new file, ends as it should, and the next item follows | |
| 11 | Lossless repair, below | see below | |
| 12 | The counts of part 1, and the check of the policies of part 2 | *held* and *ready* differ only by your own decisions and ordinary work; *approval* is still `report` | |
| 13 | At the end | no failed service, Monitoring OK, the engine's PID and InvocationID as after the update, playout normal | |

**Leave *Media Review and Admission* at *Report only*.** *Require review* is a decision of the station for another day and no part of this installation.

**If the clean copy is refused:** it must be an MP3 like the present file and decode without errors from its first to its last byte. The page gives the reason.
Get another copy. MP3 files are never repaired or patched.

### Check of the kept originals

This only reads. It compares every kept original with its record, size and SHA-256, and must print `verified` for each:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' nice -n 19 ./venv/bin/python -B manage.py shell -v 0 <<'EOF'
import hashlib, os
from library.models import MediaRemediation
from library.services import media_remediation
for op in MediaRemediation.objects.filter(state="completed", original_deleted_at=None).exclude(original_name="").order_by("pk"):
    try:
        with os.fdopen(media_remediation._open_original(op), "rb") as kept:
            good = os.fstat(kept.fileno()).st_size == op.original_size and hashlib.file_digest(kept, "sha256").hexdigest() == op.original_sha256
    except OSError as error:
        good = None; print(error.strerror)
    print("operation", op.pk, "Track", op.track_id, "verified" if good else "NOT VERIFIED", "kept until", op.retain_until.date())
EOF
```

The same originals are in Django Admin > *Media repairs and replacements*, with checksum, operator, date and the space they use. Do not delete the one
of this test before you are content with the result; before the 90 days are over that is not possible anyway.

### Lossless FLAC repair, if there is a candidate

This lists FLAC Tracks whose integrity check found a lossless repair. It only reads:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 <<'EOF'
from library.models import TrackIntegrityCheck
rows = TrackIntegrityCheck.objects.filter(state="done", report__repairable=True).select_related("track").order_by("track_id")
print(rows.count(), "found"); [print(r.track_id, r.track.format, r.report.get("repair")) for r in rows[:10]]
EOF
```

**None found:** the test does not apply. Click the **Integrity** status of a FLAC you suspect, if you have one, and look again. Do not damage a file for it, and start no library-wide check.

If there is one: note its eight cue points and their locks, click the **Integrity** status once so that the answer is about the present file, choose
**Prepare repair**, read what would be removed, listen, and **Apply repair**. Accept when it is *Completed*, the eight cue points and locks are the
same, also those that are not set, the waveform is *Verified*, and Ready to Air and a hold are as before.

## 5. Recovery

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0185 by hand and
do not reverse the migration: that would delete the record of the kept originals.

- **An operation that is not applied yet:** Discard or Cancel. The Track is unchanged.
- **A wrong replacement:** Track Detail > technical details > **Prepare to put it back**, then apply. An original that is itself damaged cannot be put
  back this way; hold the Track or replace it with a better file.
- **An operation that was interrupted:** the next run of the analyzer finishes or undoes it. Until then the file is not loaded for air. Do not
  touch `.media-publication/` in the Library: it holds journals and originals.
- **An original shown as missing:** the new file is good and stays on the air. Look at Recent Events.
- **On Hold cause:** Django Admin > Hour Refill Policy. It counts from the next check, without a restart.
- **A fault in the release itself** is corrected by a following numbered release through the Update Center.
