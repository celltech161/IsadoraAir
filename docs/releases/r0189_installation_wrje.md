# r0189 installation and qualification: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0189_installation_kogr.md) and needs its own authorization.

Use the protected Update Center job from a clean, accepted r0188 at `bd919384bc43e353d199729983b5768871aeb9c2`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

The job applies one additive migration, `library.0119_upload_history`, and restarts **Gunicorn only**. The audio engine is not restarted and the program goes on;
pages are unavailable for some seconds. There is nothing to install by hand.

Run every command as the station's own user, in one terminal.

## 1. Before

1. **No upload is in progress.** Ask whoever imports music: nobody is uploading on the Import page, ripping a CD or running an import command, until this
   installation is finished. A restart of Gunicorn ends an upload that is under way. Then check. This only reads:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from datetime import timedelta; from django.utils import timezone; from library.models import CDRipJob, Track; print("CD rips open:", CDRipJob.objects.filter(state__in=["pending", "running"]).count(), "| Tracks added in the last 10 minutes:", Track.objects.filter(created_at__gt=timezone.now() - timedelta(minutes=10)).count())'
```

   Both should be 0. If not, find out what added them (a recurring delivery is harmless), or wait.

2. r0188, clean checkout. This must print the commit above and nothing more:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

3. The last backup succeeded (`Result=success`):

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

4. Record the services:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0189-services-before.txt
```

5. The Update Center must show one release, r0188 to r0189, the migration `library.0119_upload_history` (additive), the restart of `isadoraair-gunicorn`, and
   nothing else: no engine restart, no migration authorization, no manual step. Its **Plan fingerprint** must be the authorized one. If anything differs, stop.

6. Hold the background analyzer. Requests made meanwhile wait:

```bash
sudo systemctl stop isadoraair-analyze.path isadoraair-analyze.timer
```

7. **This does not stop an analysis that is running.** An analyzer that goes on through the update keeps using the older code. **Do not start the Update Center
   job until this prints `inactive`:**

```bash
systemctl is-active isadoraair-analyze.service
```

   `activating` means that it is still at work. A run hands over after about 10 minutes, plus the file it is on; repeat the command until then. **Do not stop the
   service.** If it prints `failed`, no run is in progress: read `journalctl -u isadoraair-analyze.service -n 50`, report what it says, clear it and ask again:

```bash
sudo systemctl reset-failed isadoraair-analyze.service
```

**From here on, whatever happens, finish with part 3.**

8. Record the Library. This only reads. **Keep the output:**

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from collections import Counter; from library.models import MediaReview as M, Track, TrackAnalysisJob as J; print(sorted(Counter(J.objects.values_list("state", flat=True)).items()), "tracks:", Track.objects.count(), "ready:", Track.objects.filter(ready2air=True).count(), "held:", sorted(M.objects.filter(current=True, decision="held").values_list("track_id", flat=True)))'
```

## 2. Install and verify

Immediately before starting the job, command 7 must still print `inactive`. Start the job in the Update Center. Then:

1. The exact release. The first two lines are the authorized commit and tree, then comes no line from `status`, and the last is the authorized manifest SHA-256:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0189.json
```

2. The migration. This must print `[X] 0119_upload_history`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

3. The services:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0189-services-after.txt; diff ~/r0189-services-before.txt ~/r0189-services-after.txt
```

   Only **Gunicorn** has a new `MainPID` and `InvocationID`. **The engine's `MainPID` and `InvocationID` are unchanged**, and so are the others'.

4. The hidden-track setting. This must print `detect hidden tracks in new imports: True`. In Django Admin > **Config > Upload Configuration** the box *Detect
   hidden tracks in new imports* is ticked:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from library.models import UploadConfig; print("detect hidden tracks in new imports:", UploadConfig.objects.values_list("hidden_track_detection", flat=True).first())'
```

   `None` means that the station has not saved an Upload Configuration yet; then the default, on, applies.

5. Command 8 of part 1 again: the same numbers and **the same held Tracks**. The update analyzes and holds nothing. (Work done meanwhile may change them.)
6. The console opens, the Update Center reports the protected updater as ready, the program is on the air, and this prints nothing:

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

Where the station has the 30-minute fallback timer, its drop-in stays in force: this prints `RandomizedDelayUSec=1min` and names `20-fallback.conf`:

```bash
systemctl show isadoraair-analyze.timer -p RandomizedDelayUSec -p DropInPaths
```

## 4. Station acceptance

Hard-reload each page once (Ctrl+Shift+R). **Use music that the station wants in the Library anyway,** chosen by the operator. Upload nothing only for this, and no
deliberately damaged file.

| # | Do | Accept when | Done |
|---|---|---|---|
| 1 | **Reports > Media Upload History** | it opens and is empty: earlier imports are not added | |
| 2 | **Import:** select all the new files in one go | each has its own line and a result | |
| 3 | Upload History. Note the session, go to another page, come back and reload | **one** session for that selection; "N selected" is the number of files; every file has an outcome, with a reason where it was not imported | |
| 4 | Watch for some minutes, reloading | files go from *Analyzing* to a condition and the session to *Complete*, without anything else being done | |
| 5 | Open Track Detail for several files, one of each condition that appears | the condition there is the one in the report | |
| 6 | Hidden track | a file that is flagged has a quiet gap and more audio where it says (the jump button); one you know to end normally is not flagged. None flagged is a valid result | |
| 7 | Search by artist or title, sort two columns, set **From** and **To** to today | the right files are listed; the counts follow the filters | |
| 8 | **Full report CSV** and **Music Adds CSV**, opened in a spreadsheet | columns and accents read correctly; the full report has every selected file; Music Adds has the imported music that is Ready to Air | |
| 9 | **Play** (pause, seek, *Last 20 s*) and **Review** on a file | it plays in the browser only; Review shows the decisions of Track Detail. Decide something only where a decision is really due | |
| 10 | Tick a **completed** session whose report you do not need and **Delete selected reports** | the report is gone; its Tracks are still in the Library, unchanged, and play | |
| 11 | Watch one hour of the program | the items follow each other normally; the engine's `MainPID` and `InvocationID` are as before | |
| 12 | At the end | no failed service, Monitoring OK, watcher and timer active | |

**What behaves differently:** Delete in the Library and on Track Detail now leaves a Track that is in use, with the reason, and deletes nothing while the engine is
stopped or its state cannot be read.

### More than 100 files at once

When a genuine batch of at least 101 files is at hand, below the batch limit (*Config > Upload Configuration*), upload it in one selection. Accept when the progress
goes to the end, there is **one** session with that number of files, each file once, every one with an outcome, the analyzer works through them and the program is
not disturbed. **No such batch:** leave this open and do it with the next one.

## 5. WRJE: preview a bulk delete of damaged files

The damaged files that WRJE already has are **not** in Upload History. Use Library Reconciliation. **This part only looks. It ends with Cancel.**

1. **Library Reconciliation** > tab **Media review**. In **Finding** choose *Confirmed damaged (any of the damage findings)*.
2. Open one or two Tracks, read what was found, and play them.
3. Tick a few Tracks, or click **Select all matching the filters**. Then click **Delete…**. It only checks them.
4. Read the preview: how many can be deleted and how many cannot, the reason for each one that is left alone, and the list of Tracks that would be deleted.
   A selected Track that is in a playlist, rotation, the log or a queue, on a deck or in a sound effects cart is among those left alone, with that reason.
5. **Click Cancel.** Do not type the number. Reload the page: the same Tracks are still listed.

**Deleting is not part of this installation.** It needs its own decision: the operator selects the Tracks, previews them again, types their number and confirms.
It cannot be undone; the files are gone unless a backup has them. **Hold…** is the way to keep a Track off the air while that is undecided.

## 6. Recovery

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0188 by hand and do not reverse the migration:
r0188 runs with the new tables present.

- **A file stays *Analyzing*:** look at its Track. The report follows at the analyzer's next run; a result it could not write is tried again and after the fifth
  failure reads *Unknown*, "Result not recorded in this report". Start no analysis of the whole Library.
- **Hidden-track notes are unwanted:** untick *Detect hidden tracks in new imports* in Upload Configuration. It applies to Tracks analyzed afterwards.
- **A fault in the release itself** is corrected by a following numbered release through the Update Center.
