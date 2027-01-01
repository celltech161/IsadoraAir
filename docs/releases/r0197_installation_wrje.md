# r0197 installation and acceptance: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0197_installation_kogr.md) and needs its own authorization.

> **Do not stop the analyzer or the backup timer.** The update holds them itself and brings them back. A unit that is stopped when the update begins stays stopped afterwards.
>
> **WRJE:** the analyzer may still have many older Tracks to do. The update waits only for the run that is under way, not for the whole queue.

Use the protected Update Center job from a clean, accepted r0196 at `e8e01071fffa6e1eaa395e78b12ebcabfc1e7eb3`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

The job restarts **Gunicorn only**. It applies two additive migrations, `library.0124_analysis_backend_retired` (help texts) and `library.0125_deleted_track_file` (one new table). The protected updater stays at
generation 17, and the recovery payload is **not** refreshed. **The audio engine and the encoders are not restarted;** the program and the streams go on, and pages are unavailable for some seconds. There is nothing to install by hand.

The release commit is the tip of `main`. This time there is no migration authorization after it, and none is missing.

Run every command as the station's own user, in one terminal.

## 1. Before

1. **No upload is in progress,** no CD rip, no import command, no deletion and no reconciliation scan, and no integrity census is running (press *Cancel the census*, or let it end). A restart of Gunicorn ends an upload that is under way.
2. The current release: r0196, clean checkout. This must print the commit above and nothing more:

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
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0197-services-before.txt
```

6. Record the analyzer and the backup timer. **Only look; do not stop or start anything:**

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0197-units-before.txt
```

7. Record three music Tracks that nobody edits meanwhile and that are not about to air, at least one with cue points that somebody approved. One of them should have an *older waveform*, which most have here. Put their **numbers** in place of `11 22 33`.
   The command only reads, and `Tracks:` must be 3:

```bash
cd /opt/isadoraair && TRACKS="11 22 33" PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'import hashlib, os; from library.models import MediaReview, Track; from library.services import audio_identity as a; short = lambda v: hashlib.sha256(repr(v).encode()).hexdigest()[:12]; marks = [f.name for f in Track._meta.concrete_fields if f.name.startswith("cue_") or f.name in ("next_start_seconds", "intro_until_seconds", "sweep_start_seconds", "outro_starts_seconds", "hook_in_seconds", "hook_out_seconds")]; rows = Track.objects.filter(pk__in=os.environ["TRACKS"].split()).order_by("pk"); print("Tracks:", rows.count()); [print(t.pk, "ready", t.ready2air, "| decisions", short(list(MediaReview.objects.filter(track_id=t.pk).order_by("pk").values())), "| cue points", short([getattr(t, n) for n in marks]), "| details", short([t.title, t.artist_id, t.album_id, t.category_id, t.duration_seconds]), "| waveform", short(open(t.waveform_path, "rb").read()) if t.waveform_path else "none", "| file", short(a.stat_source(t.filepath))) for t in rows]' > ~/r0197-tracks-before.txt; cat ~/r0197-tracks-before.txt
```

8. The Update Center must show one release, r0196 to r0197, the migrations `library.0124_analysis_backend_retired` and `library.0125_deleted_track_file` (additive), the restart of
   `isadoraair-gunicorn`, and nothing else: no restart of the engine or the encoders, no new updater generation, no manual step. Its **Plan
   fingerprint** must be the authorized one. If anything differs, stop.

## 2. Install

Start the job in the Update Center.

- **If the job asks for an approval of a migration, do not approve it.** This release needs none; stop and report.
- Checking the release history takes some seconds at most.
- If an analysis or a backup is under way, the page says what it waits for, how long it has waited, and offers **Cancel update** until the first change. It waits at most 75 minutes. **Do not stop that work.**

When the page comes back after the restart, reload it once (Ctrl+Shift+R).

## 3. Verify the update

1. The job says **Succeeded**, and there is no notice about held work or the recovery payload.
2. The exact release. The first two lines are the authorized commit and tree, then comes no line from `status`, and the last is the authorized manifest SHA-256:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0197.json
```

3. The migrations. This must print `[X] 0124_analysis_backend_retired` and `[X] 0125_deleted_track_file`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -2)
```

4. Gunicorn restarted; the audio engine and the encoders did not:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0197-services-after.txt; diff ~/r0197-services-before.txt ~/r0197-services-after.txt
```

   Only **Gunicorn** has a new `MainPID` and `InvocationID`. **Those of the engine and of the encoders are unchanged**, and so are those of the others.
5. The analyzer and the backup timer are back **by themselves**. This prints no difference:

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0197-units-after.txt; diff ~/r0197-units-before.txt ~/r0197-units-after.txt
```

6. The recovery payload is still current: the command of step 3 in part 1 prints `payload valid and current` again.
7. Service health: the console opens, Monitoring is OK, the program is on the air, and this prints nothing:

```bash
systemctl --failed --no-legend
```

8. **What was there is unchanged.** The same three numbers as before. It must print nothing after `no difference expected:`

```bash
cd /opt/isadoraair && TRACKS="11 22 33" PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'import hashlib, os; from library.models import MediaReview, Track; from library.services import audio_identity as a; short = lambda v: hashlib.sha256(repr(v).encode()).hexdigest()[:12]; marks = [f.name for f in Track._meta.concrete_fields if f.name.startswith("cue_") or f.name in ("next_start_seconds", "intro_until_seconds", "sweep_start_seconds", "outro_starts_seconds", "hook_in_seconds", "hook_out_seconds")]; rows = Track.objects.filter(pk__in=os.environ["TRACKS"].split()).order_by("pk"); print("Tracks:", rows.count()); [print(t.pk, "ready", t.ready2air, "| decisions", short(list(MediaReview.objects.filter(track_id=t.pk).order_by("pk").values())), "| cue points", short([getattr(t, n) for n in marks]), "| details", short([t.title, t.artist_id, t.album_id, t.category_id, t.duration_seconds]), "| waveform", short(open(t.waveform_path, "rb").read()) if t.waveform_path else "none", "| file", short(a.stat_source(t.filepath))) for t in rows]' > ~/r0197-tracks-after.txt; cat ~/r0197-tracks-after.txt; echo "no difference expected:"; diff ~/r0197-tracks-before.txt ~/r0197-tracks-after.txt
```

   It compares Ready to Air, holds and acceptances, all eight cue points and their locks, the details, the waveform and the audio file. If somebody edited one of them meanwhile, say so.

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

**WRJE has a mechanical disk and a large Library.** Everything below takes longer than at KOGR, and the program reads from the same disk. Do parts 4 to 7 at a quiet time, listen meanwhile, and look at
Monitoring. Slowness alone is no fault.

- **If the analyzer still has older Tracks to do,** new test files wait their turn, and a file that is removed automatically goes between two files that the analyzer works on. Behind a very long recording that can take a quarter of an hour more.
- **The many *older waveforms* and *unknown* Tracks are no damage** and need nothing for this release. Their number does not go down because of it.
- **A Track with an older waveform whose file is missing** can leave an entry when it is deleted, because nobody can say which disk its file was on. Look whether the disk is mounted, then press **Dismiss** or **Keep the file**.

## 4. The test files, and the one analysis

**Only disposable audio is used.** Do not damage, move or delete an existing Track's file, do not unmount a disk, and do not stop a service for a test.

1. Make five short test files from any song of more than three minutes. Put its real path in place of the first one; the command only reads the song. The fifth file is damaged on purpose:

```bash
SONG="/path/of/a/song.flac"; for n in 1 2 3 4 5; do ffmpeg -nostdin -v error -ss $((n * 20)) -t 60 -i "$SONG" -map 0:a:0 -map_metadata -1 -metadata artist="r0197 test" -metadata title="r0197 test $n" -sample_fmt s16 -c:a flac ~/r0197-test-$n.flac; done; dd if=/dev/zero of="$HOME/r0197-test-5.flac" bs=1024 seek=500 count=64 conv=notrunc status=none; ls -l ~/r0197-test-*.flac
```

   Every file must be larger than 1 MB.
2. **The setting is gone.** Django Admin, *Analysis Configuration* and any *Category* no longer offer an analysis backend. A line `TRACK_ANALYSIS_BACKEND` in the `.env` file may stay; nothing reads it.
3. **An ordinary upload.** Upload `r0197-test-1.flac` in the browser. Within some minutes it has a waveform and cue points. It is not Ready to Air.
4. **Reanalyze Track** keeps what an operator has set: on this Track set *Next Start* by hand, approve it, and press *Reanalyze Track*. Next Start is unchanged afterwards.

## 5. `sync_track_file`

A good delivery is **Ready to Air at once**, as always. So choose a Category that **no clock, fill, rotation or playlist uses**. If there is none, leave this part and steps 3 to 5 of part 6 out, write "regular deliveries" in the table, and look the next day
whether the station's own deliveries are in the Library as usual.

1. Put the folder of that Category in place of the path:

```bash
CAT="/path/of/the/library/CATEGORY"; ls -d "$CAT"
```

2. **The normal way.** This must end with `refreshed analysis.` and names the new Track. It is Ready to Air, and it has a waveform and cue points:

```bash
cp ~/r0197-test-2.flac "$CAT/" && (cd /opt/isadoraair && ./venv/bin/python -B manage.py sync_track_file "$CAT/r0197-test-2.flac")
```

3. **While the analyzer is at work.** The analyzer usually has work here. If its status shows a run under way, go on at once. Otherwise, in *Library Reconciliation*, *Integrity evidence*, select 25 Tracks, **Files at most** 25, **Minutes at most** 10, **Refresh the selected waveforms**. Cue points do not change. Within some seconds:

```bash
cp ~/r0197-test-3.flac "$CAT/" && (cd /opt/isadoraair && ./venv/bin/python -B manage.py sync_track_file "$CAT/r0197-test-3.flac")
```

   It says `left its analysis to the background analyzer`, and the waveform comes when the analyzer gets to it. If it says `refreshed analysis.`, the analyzer was not at work in that moment. That is right, too; write "not seen". Do not force it.
4. **Damaged audio does not go on the air.** This must **fail** with `analysis failed`, and the Track that it names is **not** Ready to Air:

```bash
cp ~/r0197-test-5.flac "$CAT/" && (cd /opt/isadoraair && ./venv/bin/python -B manage.py sync_track_file "$CAT/r0197-test-5.flac")
```

5. **An acceptance is no approval for the air.** After the analyzer has looked at it, *Media review* lists this Track. Press **Accept as-is…**, leave **Switch Ready to Air on** unticked, and confirm. Then run the command for the same
   file again, **without copying it again**:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py sync_track_file "$CAT/r0197-test-5.flac")
```

   It fails again and says `an operator has accepted this recording, so the Track stays as it is`. The Track is still **not** Ready to Air, and Media review still says *Accepted as-is*.

## 6. Deleting Tracks

1. **A Track in use.** Put `r0197 test 1` into a playlist and press **Delete Track** on its page: refused, and the playlist is named. Take it out again.
2. **A clean deletion.** Now delete `r0197 test 1`. At least a minute must have passed since its last change. You are back in the Library. Neither the Track nor its file is there.
3. **A file that has just changed** is removed later, by itself. Run this, **reload** the page of `r0197 test 2`, and delete it within the same minute:

```bash
touch "$CAT/r0197-test-2.flac"
```

   The page stays and says that the file is still there and is removed automatically. *Library Reconciliation* lists it. After the next run of the analyzer, usually within half an hour, here later if it has a queue, it is gone from that list, and this finds no file:

```bash
ls "$CAT/r0197-test-2.flac"
```

4. **A file that was replaced in the meantime** is not touched. The same with `r0197 test 3`: run the first command, reload its page, delete it within the minute, and then run the second command at once:

```bash
touch "$CAT/r0197-test-3.flac"
```

```bash
cp ~/r0197-test-4.flac "$CAT/r0197-test-3.flac"
```

   After the next run of the analyzer, *Library Reconciliation* says that another file has taken its place. Nothing was removed. Press **Keep the file**; the entry goes away.
5. **A file with a second name** is not touched either. Register it, give it a second name, and **wait two minutes**:

```bash
cp ~/r0197-test-4.flac "$CAT/" && (cd /opt/isadoraair && ./venv/bin/python -B manage.py sync_track_file "$CAT/r0197-test-4.flac"); ln "$CAT/r0197-test-4.flac" "$CAT/r0197-test-4b.flac"
```

   Delete `r0197 test 4` on its page. The page says that the file was kept because it has more than one name. In *Library Reconciliation* press **Keep the file**, then remove the second name:

```bash
rm "$CAT/r0197-test-4b.flac"
```

6. Delete the damaged `r0197 test 5` on its page. Track and file are gone.

Files of Active Messages, spoken announcements and carts are protected in the same way. That was tested before the release; **do not try it with the station's own files.**

## 7. Unregistered files

Two files are left without a Track: `r0197-test-3.flac` and `r0197-test-4.flac`. A scan takes long here. Leave this part until one is run anyway, or remove the two files with the last command of this part.

1. *Library Reconciliation*, *Files and duplicates*, **Run reconciliation**.
2. Under *Unregistered file*, press **Delete File…** for `r0197-test-3.flac`. Read the name, and press **Delete this file permanently**. The entry disappears without a new scan.
3. Tick `r0197-test-4.flac`, and use **Delete Selected…**. *System Events* names both files and who deleted them.
4. **Other unregistered files** are not part of the acceptance. What earlier deletions left behind looks like any other unregistered file here. Delete nothing that you do not know; listen first.
5. At the end, remove what is left of the test. This must end with `nothing left`:

```bash
rm -f ~/r0197-test-[1-5].flac "$CAT"/r0197-test-[34].flac; ls "$CAT" | grep r0197-test || echo "nothing left"
```

## 8. Station acceptance

| # | Check | Accept when | Done |
|---|---|---|---|
| 1 | Release, tree, manifest, migrations | the authorized values; `[X]` for `0124` and `0125` | |
| 2 | Engine, encoders and the other services | same `MainPID` and `InvocationID` as before; only Gunicorn is new | |
| 3 | Analyzer and backup timer | as before the update, without anybody stopping or starting them | |
| 4 | Recovery payload | valid and current, not refreshed | |
| 5 | Program and streams | not interrupted by the update or the tests | |
| 6 | The three Tracks | no difference before and after the update | |
| 7 | One analysis | no setting any more; an upload is analyzed; an approved cue point stays | |
| 8 | `sync_track_file`, normal and while the analyzer works | both succeed; or "not seen", or "regular deliveries" | |
| 9 | Damaged audio, and accepted damaged audio | not Ready to Air, both times; the acceptance stays | |
| 10 | Track in a playlist | refused | |
| 11 | Clean deletion | Track and file gone | |
| 12 | File that had just changed | listed, then gone by itself | |
| 13 | Replaced file, file with a second name | kept; the entry ends with **Keep the file** | |
| 14 | Unregistered files | deleted, named in System Events | |
| 15 | The next morning: the nightly backup | `Result=success`, with a time after the update | |

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

This shows what the analyzer did today and must contain no `Traceback`:

```bash
journalctl -u isadoraair-analyze --since today -o cat --no-pager | tail -n 30
```

**The station is accepted when 1 to 15 are done;** 7 to 14 may follow later while the analyzer still has older Tracks to do, and 14 after the next scan that is run anyway. Report it: 2.29 Tier 1 is complete only when both stations have accepted.

## 9. If something does not work

**Updates go forward only.** Do not check out r0196 by hand and do not reverse the migrations. **Never delete `analyzer.hold`, `backup.hold` or `held-work.json`**, and do not start a held unit by force.

- **Analyzer Busy, Backup Busy or Cancelled before changes:** nothing was changed and everything is back as before. Start the update again when that work has ended.
- **Needs Attention:** the release is installed, but the unit named on the page did not start again. Look at it with `systemctl status`, start it, press **Recheck**.
- **Analyzer Held:** the update broke off in the middle. The analyzer and the backup stay held on purpose, also after a reboot. **Leave the hold** and report the job's message.
- **The program suffers during part 5:** press **Pause** on the refresh. The file being read is still finished.
- **A deletion says that the storage may not be mounted:** look at the disk first. Nothing is removed while that is uncertain, and it goes on by itself when the file is there again.
- **An entry stays at *tried again automatically* for more than two hours:** look whether the analyzer runs. After six tries the entry needs a decision, and System Events has a warning.
- **A file was kept that you want to be gone:** the entry gives the reason. End that reason (the cart, the second name), press **Keep the file**, and delete it as an unregistered file after the next scan.
- **A regular delivery is not Ready to Air:** open its Track. If Media review lists it, its audio does not decode; get the file again. If nothing is listed, the decoder could not work when it came: listen, and switch Ready to Air on.

If none of this fits, leave everything as it is and report the job's number, its message, and the output of:

```bash
sudo journalctl -u updater-bootstrapd -n 100 --no-pager
```
