# r0196 installation and acceptance: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0196_installation_kogr.md) and needs its own authorization.

> **Do not stop the analyzer or the backup timer.** The update holds them itself and brings them back. A unit that is stopped when the update begins stays stopped afterwards.
>
> **WRJE:** the analyzer may still have many older Tracks to do. The update waits only for the run that is under way, not for the whole queue.

> **Replaced audio must be approved again.** If `import_songs` finds other audio in the file of an existing Track, the Track loses Ready to Air until its new audio has been analyzed **and**
> somebody has accepted it in Media review. **Never import a re-encoded library, or a large part of one, in one go:** every such Track goes off the air until it is accepted.
> `--dry-run` does not announce it. Tags alone change nothing.

Use the protected Update Center job from a clean, accepted r0195 at `8b0f1f36dd8a1471c2c11b66e730fc52e993486e`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

The job restarts **Gunicorn only**. It applies two additive migrations, `library.0122_waveform_refresh` and `library.0123_registration_source`: three new columns with defaults or empty. The protected updater stays at
generation 17, and the recovery payload is **not** refreshed. **The audio engine and the encoders are not restarted;** the program and the streams go on, and pages are unavailable for some seconds. There is nothing to install by hand.

**Two commits:** The tip of `main` is the migration authorization. The station installs the commit before it, the release commit. That is right. The authorized commit is the release commit.

Run every command as the station's own user, in one terminal.

## 1. Before

1. **No upload is in progress,** no CD rip, no import command and no reconciliation scan, and no integrity census is running (press *Cancel the census*, or let it end). A restart of Gunicorn ends an upload that is under way.
2. The current release: r0195, clean checkout. This must print the commit above and nothing more:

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
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0196-services-before.txt
```

6. Record the analyzer and the backup timer. **Only look; do not stop or start anything:**

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0196-units-before.txt
```

7. The Update Center must show one release, r0195 to r0196, the migrations `library.0122_waveform_refresh` and `library.0123_registration_source` (additive), the restart of
   `isadoraair-gunicorn`, and nothing else: no restart of the engine or the encoders, no new updater generation, no manual step. Its **Plan
   fingerprint** must be the authorized one. If anything differs, stop.

## 2. Install

Start the job in the Update Center.

- **If the job asks for an approval of a migration, do not approve it.** The authorization is published with the release; stop and report.
- Checking the release history takes some seconds at most.
- If an analysis or a backup is under way, the page says what it waits for, how long it has waited, and offers **Cancel update** until the first change. It waits at most 75 minutes. **Do not stop that work.**

When the page comes back after the restart, reload it once (Ctrl+Shift+R).

## 3. Verify the update

1. The job says **Succeeded**, and there is no notice about held work or the recovery payload.
2. The exact release. The first two lines are the authorized commit and tree, then comes no line from `status`, and the last is the authorized manifest SHA-256:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0196.json
```

3. The migrations. This must print `[X] 0122_waveform_refresh` and `[X] 0123_registration_source`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -2)
```

4. Gunicorn restarted; the audio engine and the encoders did not:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0196-services-after.txt; diff ~/r0196-services-before.txt ~/r0196-services-after.txt
```

   Only **Gunicorn** has a new `MainPID` and `InvocationID`. **Those of the engine and of the encoders are unchanged**, and so are those of the others.
5. The analyzer and the backup timer are back **by themselves**. This prints no difference:

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0196-units-after.txt; diff ~/r0196-units-before.txt ~/r0196-units-after.txt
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

**WRJE has a mechanical disk.** Everything below takes longer than at KOGR, and the program reads from the same disk. Do parts 4 to 7 at a quiet time, listen meanwhile, and look at
Monitoring. If the program or the pages suffer, press *Pause* on the refresh, wait for the scan to end, and report it. Slowness alone is no fault.

**If the analyzer still has older Tracks to do,** the refresh of several Tracks, the import and the uploads of parts 4 to 7 may wait for it. That is right. Do those checks when the queue is empty; the rest of the
acceptance does not wait.

## 4. A scan, and what it says

In **Library → Library reconciliation**, as an operator who may manage Tracks.

1. *Files and duplicates*, **Run reconciliation**. Listen to the program meanwhile. The page names each phase, what is done of how much, and the time since the scan began. The numbers move every few seconds, above all while duplicates are hashed, which is where the page used to look frozen.
   While one very large file is read, the gigabytes move.
2. **An expired sign-in,** if you want to try it: during the scan, sign out in a second tab. The page keeps the last progress, says *Your sign-in has expired* and offers **Sign in again**. After
   signing in there, the first tab goes on by itself.
3. When it is finished, write down how long it took. The next two parts need this scan.

## 5. Refresh Waveform changes no cue point

**No refresh of the whole Library is part of the acceptance.** Three Tracks are enough.

1. *Integrity evidence*, **Condition** *Older waveform* (or any, if there is none). Choose three music Tracks that nobody edits meanwhile and that are not about to air, at least one of them with cue points that you know.
   Put their **numbers** in place of `11 22 33` and record them. The command only reads:

```bash
cd /opt/isadoraair && TRACKS="11 22 33" PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'import hashlib, os; from library.models import MediaReview, Track; from library.services import audio_identity as a; short = lambda v: hashlib.sha256(repr(v).encode()).hexdigest()[:12]; marks = [f.name for f in Track._meta.concrete_fields if f.name.startswith("cue_") or f.name in ("next_start_seconds", "intro_until_seconds", "sweep_start_seconds", "outro_starts_seconds", "hook_in_seconds", "hook_out_seconds")]; rows = Track.objects.filter(pk__in=os.environ["TRACKS"].split()).order_by("pk"); print("Tracks:", rows.count()); [print(t.pk, "ready", t.ready2air, "| decisions", short(list(MediaReview.objects.filter(track_id=t.pk).order_by("pk").values())), "| cue points", short([getattr(t, n) for n in marks]), "| details", short([t.title, t.artist_id, t.album_id, t.category_id, t.duration_seconds]), "| file", short(a.stat_source(t.filepath))) for t in rows]' > ~/r0196-tracks-before.txt; cat ~/r0196-tracks-before.txt
```

   `Tracks:` must be 3.
2. Open the first Track and press **Refresh Waveform**. After some seconds it says *Waveform refreshed … Cue points were not changed.*
3. In *Integrity evidence*, tick the other two. **Files at most 2**, **Minutes at most 10**, **Refresh the selected waveforms**. It goes after any other work of the analyzer. If one is left out, the page
   gives the reason, and that is accepted.
4. **Nothing else was changed.** The same three numbers, the same record, and the comparison. It must print nothing after `no difference expected:`

```bash
cd /opt/isadoraair && TRACKS="11 22 33" PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'import hashlib, os; from library.models import MediaReview, Track; from library.services import audio_identity as a; short = lambda v: hashlib.sha256(repr(v).encode()).hexdigest()[:12]; marks = [f.name for f in Track._meta.concrete_fields if f.name.startswith("cue_") or f.name in ("next_start_seconds", "intro_until_seconds", "sweep_start_seconds", "outro_starts_seconds", "hook_in_seconds", "hook_out_seconds")]; rows = Track.objects.filter(pk__in=os.environ["TRACKS"].split()).order_by("pk"); print("Tracks:", rows.count()); [print(t.pk, "ready", t.ready2air, "| decisions", short(list(MediaReview.objects.filter(track_id=t.pk).order_by("pk").values())), "| cue points", short([getattr(t, n) for n in marks]), "| details", short([t.title, t.artist_id, t.album_id, t.category_id, t.duration_seconds]), "| file", short(a.stat_source(t.filepath))) for t in rows]' > ~/r0196-tracks-after.txt; cat ~/r0196-tracks-after.txt; echo "no difference expected:"; diff ~/r0196-tracks-before.txt ~/r0196-tracks-after.txt
```

   It compares Ready to Air, holds and other decisions, all eight cue points and their locks, the details and the audio file. The waveform is not part of it; that is what was renewed.

**Later,** when the station has accepted the release: one Category at a time, at night, beginning with 50 files. Write down how long they took before you choose more. *Waveform contradicts Track* is not corrected by a refresh: listen, then use Reanalyze Track or replace the file.
An older waveform is no sign of damaged audio and needs no hurry.

## 6. An unregistered file

*Files and duplicates*, *Unregistered file*. Take one that you know. If there is none, or none is wanted, write "none" in the table.

1. **Import Track…**: the preview shows title, artist, format and the Category of the folder. Correct what is wrong. If the file is a WAV or AIFF, the preview says that its analysis converts it; keep a copy if the original matters.
2. **Import**. The entry disappears without a new scan. *Media Upload History* has it with the method *Library Reconciliation*.
3. Open the new Track: it is **not** Ready to Air. After its analysis it has a waveform and cue points, and the file has not moved. Listen, and approve it as usual, or leave it off.

## 7. Uploads: an ordinary one, and a WAV

1. **An ordinary upload.** Upload one song, FLAC or MP3, in the browser. It is analyzed within some minutes, as before, and is not Ready to Air until somebody approves it.
2. **The guarded conversion.** Make a 30-second WAV of a song. Put a real file in place of the path; the command only reads it:

```bash
ffmpeg -nostdin -v error -i "/path/of/a/song.flac" -t 30 -map_metadata -1 -c:a pcm_s16le ~/r0196-test.wav && ls -l ~/r0196-test.wav
```

   Upload `r0196-test.wav` in the browser. Within some minutes the **same Track** (the same number in the address) has the format *flac* and a waveform. Listen to it. It is **not** Ready to Air.
   Then delete this test Track in the Library with its file, and the WAV in your own folder:

```bash
rm ~/r0196-test.wav
```

**Do not run `import_songs` on existing Tracks, or `fix_unknown_artists --apply`, for the sake of a test.** Do not fill a disk or stop a service to test more.

## 8. Station acceptance

| # | Check | Accept when | Done |
|---|---|---|---|
| 1 | Release, tree, manifest, migrations | the authorized values; `[X]` for `0122` and `0123` | |
| 2 | Engine, encoders and the other services | same `MainPID` and `InvocationID` as before; only Gunicorn is new | |
| 3 | Analyzer and backup timer | as before the update, without anybody stopping or starting them | |
| 4 | Recovery payload | valid and current, not refreshed | |
| 5 | Program and streams | not interrupted by the update, the scan or the refresh | |
| 6 | Reconciliation scan | names its phases, the numbers move, finished; duration written down | |
| 7 | Refresh Waveform, one and two Tracks | refreshed, or a reason is given | |
| 8 | The three Tracks | no difference before and after | |
| 9 | Unregistered file | imported in place, not Ready to Air, in the history; or "none" | |
| 10 | Ordinary upload | analyzed, not Ready to Air | |
| 11 | WAV upload | same Track, now FLAC, with a waveform | |
| 12 | The rule for replaced audio | everybody who runs `import_songs` has read it | |
| 13 | The next morning: the nightly backup | `Result=success`, with a time after the update | |

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

This shows what the analyzer did today and must contain no `Traceback`:

```bash
journalctl -u isadoraair-analyze --since today -o cat --no-pager | tail -n 30
```

**The station is accepted when 1 to 13 are done;** 7 to 11 may follow later while the analyzer still has older Tracks to do.

## 9. If something does not work

**Updates go forward only.** Do not check out r0195 by hand and do not reverse the migrations. **Never delete `analyzer.hold`, `backup.hold` or `held-work.json`**, and do not start a held unit by force.

- **Analyzer Busy, Backup Busy or Cancelled before changes:** nothing was changed and everything is back as before. Start the update again when that work has ended.
- **Needs Attention:** the release is installed, but the unit named on the page did not start again. Look at it with `systemctl status`, start it, press **Recheck**.
- **Analyzer Held:** the update broke off in the middle. The analyzer and the backup stay held on purpose, also after a reboot. **Leave the hold** and report the job's message.
- **The program suffers during a refresh:** press **Pause**. The file being read is still finished. Report the time and the Tracks.
- **A refresh does not move:** other work of the analyzer goes first; the page says so. A Track that is on a deck waits, too. *Waiting: an update holds the analyzer* ends with the update.
- **A Track cannot be made Ready to Air because its file "holds other audio than this Track had":** that is the rule for replaced audio. If its analysis failed, press *Analyze this file now*. Then listen, and accept it in Media review.
- **Many Tracks lost Ready to Air after an import:** stop the import command (Ctrl+C; no Track is left half done). Do not switch them on by other means. Report how many; accept the ones the program needs first.
- **An upload stays a WAV:** its Track page says why. The file is untouched.

If none of this fits, leave everything as it is and report the job's number, its message, and the output of:

```bash
sudo journalctl -u updater-bootstrapd -n 100 --no-pager
```
