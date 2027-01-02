# r0199 installation and acceptance: KOGR

This guide is for **KOGR only**. WRJE has [its own](r0199_installation_wrje.md) and needs its own authorization.

> **The audio engine and the encoders restart. The program stops for some seconds, and so does every internet stream.** Choose a quiet moment for both. Some players do not connect again by themselves.
>
> **Do not stop the analyzer or the backup timer.** The update holds them itself and brings them back. A unit that is stopped when the update begins stays stopped afterwards.
>
> **Leave the audio-gap diagnostics off.** They are not part of this installation; see part 8.

Use the protected Update Center job from a clean, accepted r0198 at `fec6808a1e87e203a87cc556d9eb4c382ae9168e`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

The job restarts **Gunicorn, the audio engine and the encoders**. The item on the air resumes near its position. It applies three additive migrations,
`library.0127_default_weight_two`, `library.0128_logitem_new_music_selection` and `library.0129_hybrid_promotion`; none changes a row. The protected updater stays at generation 17, and the recovery payload is **not** refreshed.
There is nothing to install by hand.

**Two commits:** The tip of `main` is the migration authorization. The station installs the commit before it, the release commit. That is right. The authorized commit is the release commit.

**What the update does not do:** it changes no Track's weight, no promotion setting and no enrollment, fills in no ISRC, and touches no sound card control. Do none of this as part of the installation either.

Run every command as the station's own user, in one terminal.

## 1. Before

1. **The moment:** away from the top of the hour, a long music Track on the air, no live show, no Remote DJ session, no urgent message or alert. **No upload is in progress,**
   no CD rip, no import command and no recording that must not be interrupted. The engine should be in **Auto**: a restart returns it to its startup mode.
2. The current release: r0198, clean checkout. This must print the commit above and nothing more:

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

5. **The audio-gap diagnostics are off.** Look in Django Admin, *Hardware*, *Audio Pipeline*: **Enable audio-gap diagnostics** is not ticked. Only look, and leave the page without saving. If it is ticked,
   stop and report: the engine and the encoders would start with it.
6. Record the services:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-encoders isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-spoken-render-worker isadoraair-manual-aircheck isadoraair-render isadoraair-validation -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0199-services-before.txt
```

7. Record the analyzer and the backup timer. **Only look; do not stop or start anything:**

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0199-units-before.txt
```

8. Record the promotion settings, the enrollments, and the weight, Ready to Air and ISRC of **every** Track. The command only reads. It shows how many Tracks have each weight, and the promotion mode:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'import collections, sys; from library.models import NewMusicTrack, RotationPolicy, RotationPolicyCategory, Track; policy = RotationPolicy.load_or_default(); print("setting", *[f"{f.name}={getattr(policy, f.attname)}" for f in policy._meta.concrete_fields if not f.primary_key], sep="\n setting "); [print("exception", *row) for row in RotationPolicyCategory.objects.order_by("category_id").values_list("category_id", "excluded", "target_spins", "max_share")]; [print("new music", *row) for row in NewMusicTrack.objects.order_by("pk").values_list("pk", "track_id", "origin", "started_at", "ended_at")]; rows = list(Track.objects.order_by("pk").values_list("pk", "ready2air", "rotation_weight", "isrc")); count = collections.Counter(row[2] for row in rows); [print("weight", w, "Tracks", count[w], file=sys.stderr) for w in range(6)]; print("promotion", policy.promotion, file=sys.stderr); [print(pk, "ready", ready, "weight", weight, "isrc", isrc) for pk, ready, weight, isrc in rows]' > ~/r0199-tracks-before.txt; wc -l ~/r0199-tracks-before.txt
```

9. The Update Center must show one release, r0198 to r0199, the three migrations above (additive), the restarts of `isadoraair-gunicorn`, `isadoraair-engine` and `isadoraair-encoders`, and nothing
   else: no new updater generation, no manual step. Its **Plan fingerprint** must be the authorized one. If anything differs, stop.

## 2. Install

Beside the plan the page says whether an engine restart is safe now. **If it says *Blocked* or *Unknown*, do not override it.** Look at the reason, and wait. Then start the job in the
Update Center.

- **If the job asks for an approval of a migration, do not approve it.** The authorization is published with the release; stop and report.
- If an analysis or a backup is under way, the page says what it waits for, how long it has waited, and offers **Cancel update** until the first change. It waits at most 75 minutes. **Do not
  stop that work.** The engine and the encoders restart only after that; if the moment is no longer a quiet one, cancel and start again later.

When the page comes back after the restart, reload it once (Ctrl+Shift+R).

## 3. Verify the update

1. **The program is on the air again**, and the Console shows the item and its position moving. The engine is in Auto.
2. **Every internet stream is connected again** within about two minutes. Listen to each for a minute now.
3. The job says **Succeeded**, and there is no notice about held work or the recovery payload.
4. The exact release. The first two lines are the authorized commit and tree, then comes no line from `status`, and the last is the authorized manifest SHA-256:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0199.json
```

5. The migrations. This must print three lines with `[X]`, for `0127`, `0128` and `0129`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -3)
```

6. Three services restarted, the others did not:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-encoders isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-spoken-render-worker isadoraair-manual-aircheck isadoraair-render isadoraair-validation -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0199-services-after.txt; diff ~/r0199-services-before.txt ~/r0199-services-after.txt
```

   Only **Gunicorn, the engine and the encoders** have a new `MainPID` and `InvocationID`, and all three are `active`.
7. The analyzer and the backup timer are back **by themselves**. This prints no difference:

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0199-units-after.txt; diff ~/r0199-units-before.txt ~/r0199-units-after.txt
```

8. The recovery payload is still current: the command of step 3 in part 1 prints `payload valid and current` again.
9. **Settings, enrollments, weights, Ready to Air and ISRC are unchanged.** Do this before anybody edits Tracks or settings. It must print nothing after `no difference expected:`

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'import collections, sys; from library.models import NewMusicTrack, RotationPolicy, RotationPolicyCategory, Track; policy = RotationPolicy.load_or_default(); print("setting", *[f"{f.name}={getattr(policy, f.attname)}" for f in policy._meta.concrete_fields if not f.primary_key], sep="\n setting "); [print("exception", *row) for row in RotationPolicyCategory.objects.order_by("category_id").values_list("category_id", "excluded", "target_spins", "max_share")]; [print("new music", *row) for row in NewMusicTrack.objects.order_by("pk").values_list("pk", "track_id", "origin", "started_at", "ended_at")]; rows = list(Track.objects.order_by("pk").values_list("pk", "ready2air", "rotation_weight", "isrc")); count = collections.Counter(row[2] for row in rows); [print("weight", w, "Tracks", count[w], file=sys.stderr) for w in range(6)]; print("promotion", policy.promotion, file=sys.stderr); [print(pk, "ready", ready, "weight", weight, "isrc", isrc) for pk, ready, weight, isrc in rows]' > ~/r0199-tracks-after.txt; echo "no difference expected:"; diff ~/r0199-tracks-before.txt ~/r0199-tracks-after.txt
```

   A Track or enrollment that came in meanwhile is one line with `>`. That is no fault. **The same line once with `<` and once with `>` is something that changed:** find out who changed it, or report it.
10. **Monitoring is OK,** also the checks of the encoders and the streams. None is *unknown* five minutes after the update. This prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 4. The encoders' status and the streams

The diagnostics are off in this part.

1. **The status report stays fresh.** It is renewed about every 60 seconds. This watches it for 15 minutes, reads only, and must print `FRESH` for each encoder group:

```bash
python3 - <<'PY'
import glob, json, time
MINUTES, worst = 15, {}
for _ in range(MINUTES * 12):
    for path in glob.glob("/run/isadoraair/liquidsoap_silence_*.json"):
        try: age = time.time() - json.load(open(path))["timestamp"]
        except (OSError, ValueError, KeyError): age = float("inf")
        worst[path] = max(worst.get(path, 0), age)
    time.sleep(5)
for path, age in worst.items() or [("no status file", float("inf"))]:
    print("FRESH" if age < 75 else "TOO OLD", "oldest %.0f s" % age, path)
PY
```

2. **Listen to every stream meanwhile,** ten minutes at least for HD and for SD, with continuous music and headphones. No skipping, and no repeated bits. FM is the reference: what is heard there as well does not come from the encoders.
3. **Extended observation.** Look at *AirTap Audio* and *Encoder Stream Health* in Monitoring, and run step 1 again, after an hour, in the evening, and on the next two days. Listen to each stream for some minutes each time. Both checks stay green.
4. This prints nothing, or each failure is followed by a line that says *is written again*:

```bash
journalctl -u isadoraair-encoders --since "-1 day" --no-pager | grep -E "telemetry: .*(could not be written|is written again)"
```

## 5. The Library, the Console and the hours

1. **A new Track gets weight 2.** Upload one test song that is not in the Library. In the Library's column *Wt* it has 2. Do not make it Ready to Air. Then delete the Track with its file.
2. **Track Detail,** *File Info*: the bitrate of an MP3 and of a FLAC file.
3. **Console, *Coming Up*:** *Wt.* shows each Track's weight. *New* is empty for hours that were built before the update, and while promotion is off. Otherwise it shows scales or a target where new music was preferred.
4. **Two or three hours that were built after the update** are full and land as usual. Listen to one change of the hour.
5. **Monitoring:** the next *Hour log selection needs attention*, if there is one, names the rotation, the slot, the category and the reason. Do not cause one for a test.

## 6. Promotion of new music

*Rotation Weights and New Music* in Django Admin shows the same settings as before; part 3, step 9 has compared them. *New Music Performance* lists the same Tracks. **Look, and change nothing.**

*Hybrid* is now one of the choices. **It is your decision, not part of the acceptance,** and not one for the first day. If you choose it later, it applies from the next hour that is built. *Off*, or the former choice, ends it in the same way.

## 7. ISRC

Nothing needs to be done. New imports read the code by themselves. **Filling older Tracks is a separate decision, on another day.** A preview reads tags only and changes nothing:

```bash
cd /opt/isadoraair && ionice -c3 nice ./venv/bin/python -B manage.py backfill_isrc --limit 300
```

Read [ISRC](../ISRC.md) before you ever add `--apply`. A conflict is never changed; you decide about it in Django Admin.

## 8. Audio-gap diagnostics: a separate decision, not part of the acceptance

**Leave them off** until parts 3 and 4 are accepted and you have decided to turn them on. It is a step of its own, on another day, and needs another restart of the engine and the encoders.

1. At a quiet moment, tick **Enable audio-gap diagnostics** in *Audio Pipeline* and save. Then restart both. The program and every stream stop for some seconds:

```bash
sudo systemctl restart isadoraair-engine isadoraair-encoders
```

2. Do part 4 again, all of it: step 1 after five minutes, after an hour, and on each of the next three days. **This is what could not be shown before the release.**
3. During each stream, press **Capture Audio Gap** once. Nothing is heard, and the capture is complete after about a minute.
4. **`TOO OLD`, an encoder check that is *unknown*, or a stream that skips:** download the capture, note the time, clear the tick, save, restart the encoders as in part 10, and report it.

## 9. Sound card controls, and the station acceptance

**Never try a control on a card that is on the air.** Open its page only to look: what the card does not confirm as writable is shown without a field. Save nothing there.

**The Scarlett Solo is a separate acceptance,** at another time, and not needed for this one. Only with a card that **no input or output of the station uses**, with no microphone and no loudspeaker connected:

- Change one harmless control at a time, for example *Direct Monitor*, save, and compare with `amixer -c CARD`, where CARD is that card's number in `/proc/asound/cards`. Then set it back.
- *Sync Status* is shown only.
- **48V phantom power last, and never with a microphone or another device connected.**
- If controls say that it could not be confirmed that they can be changed, change nothing else and send us the output of `amixer -c CARD contents`.

| # | Check | Accept when | Done |
|---|---|---|---|
| 1 | Release, tree, manifest, migrations | the authorized values; `[X]` for `0127`, `0128` and `0129` | |
| 2 | Program, Console | on the air, in Auto | |
| 3 | Gunicorn, the engine, the encoders; the others | new and `active`; the others as before | |
| 4 | Analyzer and backup timer; recovery payload | as before the update; valid and current | |
| 5 | Settings, enrollments, weights, Ready to Air, ISRC | nothing changed | |
| 6 | The encoders' status | `FRESH`; both checks green after an hour, and on the next two days | |
| 7 | Every internet stream | connected; no skip, no repeat | |
| 8 | A new Track | weight 2; deleted again | |
| 9 | Bitrate; *Wt.* and *New* | as in part 5 | |
| 10 | Two or three new hours | full, and they land | |
| 11 | Promotion mode; audio-gap diagnostics | as before the update; still off | |
| 12 | The next morning: the nightly backup | `Result=success`, with a time after the update | |

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

**The station is accepted when 1 to 12 are done.** Parts 7 and 8 and the Scarlett Solo are not part of it.

## 10. If something does not work

**Updates go forward only.** Do not check out r0198 by hand and do not reverse the migrations. **Never delete `analyzer.hold`, `backup.hold` or `held-work.json`**, and do not start a held unit by force.

- **Analyzer Busy, Backup Busy or Cancelled before changes:** nothing was changed and everything is back as before. Start the update again when that work has ended.
- **No program after the update:** look at `systemctl status isadoraair-engine`. If it is not running, or the position in the Console stands still:

```bash
sudo systemctl restart isadoraair-engine
```

- **A stream does not come back, or an encoder check is *unknown*:** look at Monitoring and `systemctl status isadoraair-encoders`. First save the log, then, at a quiet moment, restart the encoders. This interrupts every internet stream; FM goes on:

```bash
journalctl -u isadoraair-encoders --since "-2 hours" -o short-precise --no-pager > ~/encoders-$(date +%Y%m%d-%H%M%S).txt
```

```bash
sudo systemctl restart isadoraair-encoders
```

- **Needs Attention:** the release is installed, but the unit named on the page did not start again. Look at it with `systemctl status`, start it, press **Recheck**.
- **Analyzer Held:** the update broke off in the middle. The analyzer and the backup stay held on purpose, also after a reboot. **Leave the hold** and report the job's message.

If none of this fits, leave everything as it is and report the job's number, its message, and the output of:

```bash
sudo journalctl -u updater-bootstrapd -n 100 --no-pager; journalctl -u isadoraair-engine -u isadoraair-encoders -n 200 --no-pager
```
