# r0195 installation and acceptance: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0195_installation_kogr.md) and needs its own authorization.

> **Do not stop the analyzer or the backup timer.** The update holds them itself and brings them back. A unit that is stopped when the update begins stays stopped afterwards.
>
> **WRJE:** the analyzer may still have many older Tracks to do. The update waits only for the run that is under way, not for the whole queue.

Use the protected Update Center job from a clean, accepted r0194 at `8fa40891a18d068a68993ce2302d77c2dfbd6a97`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

The job restarts **Gunicorn only**. It applies one additive migration, `library.0121_integrity_census`, a new empty table. The protected updater stays at
generation 17, and the recovery payload is **not** refreshed. **The audio engine and the encoders are not restarted;** the program and the streams go on, and pages are unavailable for some seconds. There is nothing to install by hand.

Run every command as the station's own user, in one terminal.

## 1. Before

1. **No upload is in progress,** no CD rip, no import command and no reconciliation scan. A restart of Gunicorn ends an upload that is under way.
2. The current release: r0194, clean checkout. This must print the commit above and nothing more:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

3. The Update Center shows no notice about the recovery payload or about held work, and in its **Backup** panel the last successful backup is not older than a day.
   **Without a successful backup, stop.** The recovery payload is current; this must print `payload valid and current`:

```bash
cd /opt/isadoraair && ./venv/bin/python -B manage.py validate_runtime_recovery_payload --base-root /var/lib/isadoraair/runtime-recovery --current --json --require-current-station-policy > /dev/null && echo "payload valid and current"
```

4. At least 2 GB are free:

```bash
df -h /opt/isadoraair /var/lib/isadoraair
```

5. Record the services:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0195-services-before.txt
```

6. Record the analyzer and the backup timer. **Only look; do not stop or start anything:**

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0195-units-before.txt
```

7. The Update Center must show one release, r0194 to r0195, the migration `library.0121_integrity_census` (additive), the restart of
   `isadoraair-gunicorn`, and nothing else: no restart of the engine or the encoders, no new updater generation, no manual step. Its **Plan
   fingerprint** must be the authorized one. If anything differs, stop.

## 2. Install

Start the job in the Update Center.

- Checking the release history takes some seconds at most.
- If an analysis or a backup is under way, the page says what it waits for, how long it has waited, and offers **Cancel update** until the first change. It waits at most 75 minutes. **Do not stop that work.**

When the page comes back after the restart, reload it once (Ctrl+Shift+R).

## 3. Verify the update

1. The job says **Succeeded**, and there is no notice about held work or the recovery payload.
2. The exact release. The first two lines are the authorized commit and tree, then comes no line from `status`, and the last is the authorized manifest SHA-256:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0195.json
```

3. The migration. This must print `[X] 0121_integrity_census`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

4. Gunicorn restarted; the audio engine and the encoders did not:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0195-services-after.txt; diff ~/r0195-services-before.txt ~/r0195-services-after.txt
```

   Only **Gunicorn** has a new `MainPID` and `InvocationID`. **Those of the engine and of the encoders are unchanged**, and so are those of the others.
5. The analyzer and the backup timer are back **by themselves**. This prints no difference:

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0195-units-after.txt; diff ~/r0195-units-before.txt ~/r0195-units-after.txt
```

6. The recovery payload is still current: the command of step 3 in part 1 prints `payload valid and current` again.
7. Service health: the console opens, Monitoring is OK, the program is on the air, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 4. The integrity evidence

**WRJE has a mechanical disk.** Everything below takes longer than at KOGR, and the program reads from the same disk. Do parts 4 and 5 at a quiet time, listen meanwhile, and look at
Monitoring. If the program or the pages suffer, press *Pause* on the census, wait for the scan to end, and report it. Slowness alone is no fault.

In **Library → Library reconciliation**, as an operator who may manage Tracks. Nothing here changes a Track.

1. *Files and duplicates*, **Run reconciliation**. Listen to the program meanwhile. Write down how long it took. The first scan reads every waveform file once. That can take up to 15 minutes more than usual; what is left is shown as *Waveform not read yet*, and the next scan reads it. That is accepted.
2. *Integrity evidence*: it names the time of this scan and lists about as many Tracks as the Library has. Write down the numbers of *Current*, *Outdated* and *Unknown*.
   **Many *Unknown* or *Older waveform* Tracks are expected** and are no sign of damaged audio. At this station they can be the larger part.
3. Choose a **Condition**, then a **Category**, then one of the three standings: the list and its numbers follow. Clear them again.
4. Press *Evidence* on one Track: it names each answer, its time and the decoder. They agree with its Track page.
5. *Media review*: the filter **Finding** has *FLAC verification: …*. If it lists a Track, open it: it plays, and it says what does not match. **Decide nothing for the sake of this test.**
   An empty list is good, too.

## 5. A small census

**No census of the whole Library is part of the acceptance, and none is wanted now.** This one reads about 15 files at most.

**If the analyzer still has older Tracks to do,** the census waits until they are done; the page goes on saying *Running, after any other work of the analyzer.* That is right. Then *Cancel the census*, and do
this part, checks 8 to 11 of part 6, when that queue is empty. The rest of the acceptance does not wait for it.

1. Choose one Category with about 20 to 100 music Tracks that nobody edits meanwhile. Put its **code** in place of `CODE` and record its Tracks. The command only reads:

```bash
cd /opt/isadoraair && CATEGORY="CODE" PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'import hashlib, os; from library.models import MediaReview, Track; from library.services import audio_identity as a; short = lambda v: hashlib.sha256(repr(v).encode()).hexdigest()[:12]; marks = [f.name for f in Track._meta.concrete_fields if f.name.startswith("cue_") or f.name in ("next_start_seconds", "intro_until_seconds", "sweep_start_seconds", "outro_starts_seconds", "hook_in_seconds", "hook_out_seconds")]; rows = Track.objects.filter(category__code=os.environ["CATEGORY"]).order_by("pk"); print("Tracks:", rows.count()); [print(t.pk, "ready", t.ready2air, "| decisions", short(list(MediaReview.objects.filter(track_id=t.pk).order_by("pk").values())), "| cue points", short([getattr(t, n) for n in marks]), "| file", short(a.stat_source(t.filepath)), "| waveform", short(a.stat_source(t.waveform_path))) for t in rows]' > ~/r0195-tracks-before.txt; head -3 ~/r0195-tracks-before.txt
```

   `Tracks:` must not be 0.
2. *Integrity evidence*: choose the same **Category**, nothing else. **Files at most 3**, **Minutes at most 10**, then **Start a census**. The page says *Running* and the numbers move, after any other work of the analyzer.
   It stops by itself: *Paused: its allowance is used.* Listen to the program meanwhile.
3. **Its priority.** Start this command first, then set **Files at most 5** and press **Continue** within a few seconds:

```bash
for i in $(seq 1 300); do for p in $(cat /sys/fs/cgroup/system.slice/isadoraair-analyze.service/cgroup.procs 2>/dev/null); do n=$(ps -o ni=,comm= -p $p) && case "$n" in *ffmpeg|*flac) echo "nice $n, disk $(ionice -p $p)";; esac; done; sleep 0.2; done | sort | uniq -c
```

   After a good minute it prints how often it saw each program. For the census that is **`nice 19`** and **`disk idle`**. Lines with another value belong to ordinary analyses that ran in the same minute; if there are only
   such lines, or none, repeat it with the next *Continue*.
4. While it runs, press **Pause**: *Paused.* The file being read is still finished; then the numbers stand still. **Continue**: they move again. If it pauses by itself first, use *Continue* once more.
5. **Cancel the census**: *Cancelled. Its answers are kept.* If it says *Finished.* already, there is nothing to cancel; go on.
6. **Nothing was changed.** The same record again, and the comparison. It must print nothing after `no difference expected:`

```bash
cd /opt/isadoraair && CATEGORY="CODE" PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'import hashlib, os; from library.models import MediaReview, Track; from library.services import audio_identity as a; short = lambda v: hashlib.sha256(repr(v).encode()).hexdigest()[:12]; marks = [f.name for f in Track._meta.concrete_fields if f.name.startswith("cue_") or f.name in ("next_start_seconds", "intro_until_seconds", "sweep_start_seconds", "outro_starts_seconds", "hook_in_seconds", "hook_out_seconds")]; rows = Track.objects.filter(category__code=os.environ["CATEGORY"]).order_by("pk"); print("Tracks:", rows.count()); [print(t.pk, "ready", t.ready2air, "| decisions", short(list(MediaReview.objects.filter(track_id=t.pk).order_by("pk").values())), "| cue points", short([getattr(t, n) for n in marks]), "| file", short(a.stat_source(t.filepath)), "| waveform", short(a.stat_source(t.waveform_path))) for t in rows]' > ~/r0195-tracks-after.txt; head -3 ~/r0195-tracks-after.txt; echo "no difference expected:"; diff ~/r0195-tracks-before.txt ~/r0195-tracks-after.txt
```

   It compares Ready to Air, holds and other decisions, cue points, the audio file and the waveform file of each Track. A Track that somebody edited, or that was analyzed or replaced meanwhile, is a difference that does not come from the census.
7. **Answers are used again.** The same **Category**, **Condition** *Checked as it is now*, **Start a census**. It is finished at once or within a minute. *From before* is the number of all its Tracks, and *This allowance* says **0 files**: nothing was read.
8. **Ordinary work goes first.** When a file is uploaded anyway in the next days while a census is running, its analysis is not kept waiting longer than one file. **Do not upload only for this.** This shows what the analyzer did today and must contain no `Traceback`:

```bash
journalctl -u isadoraair-analyze --since today -o cat --no-pager | tail -n 30
```

If the census says *Paused: The low … priority …*, it has read nothing, as intended. Report the sentence.

**Later,** when the station has accepted the release: one Category at a time, at night, beginning with 50 files, and look at Media review in between.

## 6. Station acceptance

| # | Check | Accept when | Done |
|---|---|---|---|
| 1 | Release, tree, manifest, migration | the authorized values; `[X] 0121_integrity_census` | |
| 2 | Engine, encoders and the other services | same `MainPID` and `InvocationID` as before; only Gunicorn is new | |
| 3 | Analyzer and backup timer | as before the update, without anybody stopping or starting them | |
| 4 | Recovery payload | valid and current, not refreshed | |
| 5 | Program and streams | not interrupted by the update, the scan or the census | |
| 6 | Reconciliation scan | finished; duration and the three numbers are written down | |
| 7 | Filters, *Evidence*, *Media review* | as in part 4 | |
| 8 | Census | pauses by itself, continues, pauses and is cancelled when asked | |
| 9 | Its priority | `nice 19` and `disk idle` | |
| 10 | The Tracks | no difference before and after | |
| 11 | The second census | all *from before*, 0 files | |
| 12 | The next morning: the nightly backup | `Result=success` | |
| 13 | The next upload during a census | analyzed without a long wait | |

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

**The station is accepted when 1 to 12 are done;** 8 to 11 may follow later while the analyzer still has older Tracks to do. 13 follows when there is an occasion.

## 7. If something does not work

**Updates go forward only.** Do not check out r0194 by hand and do not reverse the migration. **Never delete `analyzer.hold`, `backup.hold` or `held-work.json`**, and do not start a held unit by force.

- **Analyzer Busy, Backup Busy or Cancelled before changes:** nothing was changed and everything is back as before. Start the update again when that work has ended.
- **Needs Attention:** the release is installed, but the unit named on the page did not start again. Look at it with `systemctl status`, start it, press **Recheck**.
- **Analyzer Held:** the update broke off in the middle. The analyzer and the backup stay held on purpose, also after a reboot. **Leave the hold** and report the job's message.
- **The program suffers during a census:** press **Pause**. The file being read is still finished. Report the time and the Category.
- **The census does not move:** other work of the analyzer goes first; the page says so. *Waiting: an update holds the analyzer* ends with the update.
- **"No Track matches":** run a reconciliation scan first.

If none of this fits, leave everything as it is and report the job's number, its message, and the output of:

```bash
sudo journalctl -u updater-bootstrapd -n 100 --no-pager
```
