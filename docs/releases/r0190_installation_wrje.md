# r0190 installation and qualification: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0190_installation_kogr.md) and needs its own authorization.

Use the protected Update Center job from a clean, accepted r0189 at `55638358111b6d80906ea1d93dc9ceb3ba0cceb6`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

The job applies one additive migration, `library.0120_track_split`, and restarts **Gunicorn only**. The audio engine is not restarted and the program goes on;
pages are unavailable for some seconds. There is nothing to install by hand.

Run every command as the station's own user, in one terminal.

**WRJE:** splitting was not measured on its hard disk; *Make the two parts* and Apply take longer there than the figures from testing. If WRJE analyzes no
category with D4-P (command A of part 4), splitting is not available yet: leave the split steps open and do **not** change the station's analysis setting for
this acceptance.

## 1. Before

1. **No upload is in progress.** Ask whoever imports music: nobody is uploading on the Import page, ripping a CD or running an import command, and nobody is
   repairing or replacing a file, until this installation is finished. A restart of Gunicorn ends an upload that is under way. Then check. This only reads:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from datetime import timedelta; from django.utils import timezone; from library.models import CDRipJob, MediaRemediation as M, Track; print("CD rips open:", CDRipJob.objects.filter(state__in=["pending", "running"]).count(), "| Tracks added in the last 10 minutes:", Track.objects.filter(created_at__gt=timezone.now() - timedelta(minutes=10)).count(), "| repairs or replacements open:", M.objects.filter(state__in=M.OPEN).count())'
```

   All three should be 0. If not, find out why (a recurring delivery is harmless), or wait.

2. The current release: r0189, clean checkout. This must print the commit above and nothing more:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

3. The last backup succeeded (`Result=success`):

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

4. Record the services and their invocation identities:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0190-services-before.txt
```

5. The Update Center must show one release, r0189 to r0190, the migration `library.0120_track_split` (additive), the restart of `isadoraair-gunicorn`, and
   nothing else: no engine restart, no migration authorization, no manual step. Its **Plan fingerprint** must be the authorized one. If anything differs, stop.

6. Stop the analyzer's watcher and timer. Requests made meanwhile wait:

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
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0190.json
```

2. The migration. This must print `[X] 0120_track_split`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

3. Gunicorn restarted and the audio engine did not:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0190-services-after.txt; diff ~/r0190-services-before.txt ~/r0190-services-after.txt
```

   Only **Gunicorn** has a new `MainPID` and `InvocationID`. **The engine's `MainPID` and `InvocationID` are unchanged**, and so are those of the Active Message
   worker, Manual Aircheck, Monitoring, RBDS and the encoders.

4. Command 8 of part 1 again: the same numbers and **the same held Tracks**. The update analyzes, splits and holds nothing. (Work done meanwhile may change them.)

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 3. Start the watcher and the timer again, and check health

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

Service health: the console opens, the Update Center reports the protected updater as ready, Monitoring is OK, the program is on the air, and this prints nothing:

```bash
systemctl --failed --no-legend
```

## 4. Station acceptance: one split

**A. Which categories can be split in.** This only reads:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from library.models import Category; from library.services import analysis_backend as b; print("categories analyzed with D4-P:", sorted(c.code for c in Category.objects.all() if b.resolve(c.analysis_backend) == "d4p"))'
```

**B. The operator chooses one FLAC Track that the station can do without** (16 or 24 bit, mono or stereo), in one of those categories, not on a deck and not about
   to air. One with a hidden track is best. Note its number. **Split only this one**; the second and third choice of which part keeps the Track are qualified in
   isolated tests and are not repeated here.

Hard-reload each page once (Ctrl+Shift+R).

| # | Do | Accept when | Done |
|---|---|---|---|
| 1 | **Reports > Media Upload History** | **From** is seven days before today and **To** is today. Change a date, then sort: the dates stay. Open the page again from Reports: the seven days are back | |
| 2 | Track Detail of the chosen Track: **Split Track…**, beside the player | the Split page opens with the waveform. With a hidden track, the two boundaries start at the quiet gap; without, set them yourself | |
| 3 | Adjust the boundaries, then **Play first part**, **Last 5 s of first**, **Play second part**, **First 5 s of second** | both portions sound as intended | |
| 4 | Give each part its own title (and artist, if it differs). Leave *First part keeps* the Track chosen. **Make the two parts** | while they are made and afterwards, the chosen Track still has its old title and length in the Library, and there is no new Track | |
| 5 | When both parts are shown: **Listen to this part** and **Listen to its last 5 s**, for each | each begins and ends where it should; each shows its own length, cue points and checks | |
| 6 | **Apply Split…**, then **Yes, apply** | *Split applied*, with a link to each part. The chosen Track has the first part's title; the new Track has the second's and is **not Ready to Air** | |

**C. The result.** This only reads:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from library.models import MediaRemediation as M, Track, UploadSession as S; from library.services import flac_split, media_remediation as mr, waveform_cache; done = M.objects.filter(kind="split", state="completed").order_by("-finished_at", "-pk"); fmt = lambda p: "%(sample_rate)s Hz, %(bits)s bit, %(channels)s channels, %(total_samples)s samples" % flac_split.streaminfo(p); print("completed splits:", done.count(), "| split sessions in Upload History:", S.objects.filter(source="split").count()); [print("split of Track", o.track_id, "| keeps:", o.result["keep"], "| Tracks:", o.result["tracks"], "| report and checks recorded:", o.result.get("followed"), "| kept original:", fmt(mr.original_of(o)) if o.original_name and mr.original_present(o) else "none") for o in done[:1]]; [print(part, "= Track", t.pk, t.title, "|", fmt(t.filepath), "| waveform verified:", waveform_cache.validate(t).trusted, "| Cue In", t.cue_in_seconds, "| Next Start", t.next_start_seconds, "| Cue Out", t.cue_out_seconds, "| Ready to Air:", t.ready2air) for o in done[:1] for part, pk in sorted(o.result["tracks"].items()) for t in Track.objects.filter(pk=pk)]; [print("report entry:", i.split_role, "Track", i.track_id, "| analysis:", i.analysis, "| condition:", i.condition, "| hidden track:", i.hidden_state) for s in S.objects.filter(source="split").order_by("-pk")[:1] for i in s.items.order_by("position")]'
```

| # | Check in what command C prints and on the pages | Accept when | Done |
|---|---|---|---|
| 7 | The first lines | 1 completed split (more only if the station split others), `keeps: a`, the chosen Track's number under `a` and a new one under `b` | |
| 8 | Format | the kept original and both parts have the **same sample rate, bits and channels** | |
| 9 | Waveforms and cue points | `waveform verified: True` for both, and each has its own Cue In and Next Start | |
| 10 | Track Detail of the chosen Track: **File Info > Technical details and review history > Kept originals (1)** | the whole recording is listed. **Do not put it back** | |
| 11 | **Reports > Media Upload History** | **one** split session with **two** entries, *Split: part that kept the Track* and *Split: new Track* | |
| 12 | The same two entries, after the analyzer has had time to work | each has a condition and a hidden-track result, and each Track Detail shows its integrity and on-air check. `report and checks recorded: True` | |
| 13 | **Music Adds CSV** | the chosen Track is **not** in it. The new Track is in it only if it is music and the operator has made it Ready to Air | |

14. **After a later analyzer run** (a new request wakes it; otherwise its timer, about 30 minutes) command C prints the same: no second split, no second session,
    no further Track. This tells when it last ran:

```bash
systemctl show isadoraair-analyze.service -p Result -p ExecMainStartTimestamp
```

15. Command 8 of part 1 again: **one Track more** than before the split.
16. Watch an hour of the program: the items follow each other normally, the engine's `MainPID` and `InvocationID` are as before, no service has failed.

## 5. If something does not work

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0189 by hand and do not reverse the
migration: r0189 runs with the new column present. A fault in the release itself is corrected by a following numbered release through the Update Center.

- **The page says the Track cannot be split,** or *Make the two parts* is greyed out: it says why. Choose another Track, or remove the reason. Do not change the station's
  analysis setting for this.
- **The parts are not made:** the page says why; the Library is unchanged.
- **Apply is refused:** nothing is applied and the parts stay prepared. The page says why. If it says that what uses the Track has changed, read what, tick the
  box and apply again.
- **Apply ends with no answer or a server error** (possible for a very large recording on a slow disk): reload the Split page. If the parts still wait there,
  nothing was applied: **Cancel this split**, make the parts again and apply.
- ***Split applied* with a note** that the report or checks are not recorded yet: the split is complete. The analyzer records them at a later run. Do not split
  again.
- **The split is not wanted after all:** on the Track that kept it, *Kept originals* > **Prepare to put it back**, then, when it is ready, **Replace the Track's
  file**. That restores the recording **on that Track only**. It is **not** an undo: the other Track stays, with any schedule entries and history it has gained.
  Delete it in the Library separately if it is not wanted.
