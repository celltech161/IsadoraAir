# r0194 installation and acceptance: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0194_installation_kogr.md) and needs its own authorization.

> **The audio engine and the encoders restart. The program stops for some seconds, and so does every internet stream.** Choose a quiet moment for both.
>
> **Leave audio-gap diagnostics off until step 8 of part 1.** Under r0193 they make the streams skip as soon as the encoders restart.
>
> **Do not stop the analyzer or the backup timer.** The update holds them itself and brings them back. A unit that is stopped when the update begins stays stopped afterwards.
>
> **WRJE:** the analyzer may still have many older Tracks to do. The update waits only for the run that is under way, not for the whole queue.
>
> **If r0193 is not installed yet,** install it first, with its own guide, and **leave diagnostics off there**, whatever that guide says about them.

Use the protected Update Center job from a clean, accepted r0193 at `ed02d51238d867f421465b68495934276dc108ea`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

The job restarts **Gunicorn, the audio engine and the encoders**. The item on the air resumes near its position; stream listeners may have to connect again. It applies one
additive migration, `hardware.0014_audiopipeline_audio_gap_capture`. The protected updater stays at generation 17, and the recovery payload is **not** refreshed. There is nothing to install by hand.

Run every command as the station's own user, in one terminal.

## 1. Before

1. **The moment:** away from the top of the hour, a long music Track on the air, no live show, no Remote DJ session, no urgent message or alert, and few stream listeners. **No upload is in progress,**
   no CD rip, no import command and no recording that must not be interrupted. The engine should be in **Auto**: a restart returns it to its startup mode.
2. The current release: r0193, clean checkout. This must print the commit above and nothing more:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

3. The Update Center shows no notice about the recovery payload or about held work, and in its **Backup** panel the last successful backup is not older than a day.
   **Without a successful backup, stop.** The recovery payload is current; this must print `payload valid and current`:

```bash
cd /opt/isadoraair && ./venv/bin/python -B manage.py validate_runtime_recovery_payload --base-root /var/lib/isadoraair/runtime-recovery --current --json --require-current-station-policy > /dev/null && echo "payload valid and current"
```

4. Record the services:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0194-services-before.txt
```

5. Record the analyzer and the backup timer. **Only look; do not stop or start anything:**

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0194-units-before.txt
```

6. Is the faulty instrumentation running now? This only counts, and should print `0`:

```bash
grep -c 'source\.time()' /run/isadoraair/liquidsoap/encoders_airtap.liq
```

   `1` means that the streams can skip at this moment. The update ends that by itself.
7. The Update Center must show one release, r0193 to r0194, the migration `hardware.0014_audiopipeline_audio_gap_capture` (additive), the restarts of
   `isadoraair-gunicorn`, `isadoraair-engine` and `isadoraair-encoders`, and nothing else: no new updater generation, no manual step. Its **Plan fingerprint** must be the
   authorized one. If anything differs, stop.
8. **Audio-gap diagnostics. Optional here; it is your decision.** They can stay off; best wait until KOGR has accepted its streams with them on. Engine and encoders read the switch only when they start, so do this **last, directly before you start the job**: the update then
   starts both with the corrected instrumentation, and no second restart is needed. **Administration → Hardware → Audio Pipeline**, tick **Enable audio-gap diagnostics** and save.
   **Change nothing else on that page:** another sample rate or program gain restarts the engine at once. Then start the job without delay.
   **If the update is cancelled, refused or not started, clear the tick again at once.**

## 2. Install

Beside the plan the page says whether an engine restart is safe now. **If it says *Blocked* or *Unknown*, do not override it.** Look at the reason, and wait. Then start the job in the
Update Center.

- If an analysis or a backup is under way, the page says what it waits for, how long it has waited, and offers **Cancel update** until the first change. It waits at most 75 minutes. **Do not
  stop that work.** The engine restarts only after that; if the moment is no longer a quiet one, cancel, clear the tick of step 8, and start again later.

When the page comes back after the restart, reload it once (Ctrl+Shift+R).

## 3. Verify the update

1. **The program is on the air again**, and the Console shows the item and its position moving. The engine is in Auto. **Every stream is connected again** in Monitoring,
   and each can be heard.
2. The job says **Succeeded**, and there is no notice about held work or the recovery payload.
3. The exact release. The first two lines are the authorized commit and tree, then comes no line from `status`, and the last is the authorized manifest SHA-256:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0194.json
```

4. The migration. This must print `[X] 0014_audiopipeline_audio_gap_capture`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations hardware | tail -1)
```

5. Gunicorn, the engine and the encoders restarted, the others did not:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0194-services-after.txt; diff ~/r0194-services-before.txt ~/r0194-services-after.txt
```

   Only **Gunicorn, the engine and the encoders** have a new `MainPID` and `InvocationID`.
6. The analyzer and the backup timer are back **by themselves**. This prints no difference:

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0194-units-after.txt; diff ~/r0194-units-before.txt ~/r0194-units-after.txt
```

7. The recovery payload is still current: the command of step 3 in part 1 prints `payload valid and current` again.
8. The faulty query is gone. This must print `0`:

```bash
grep -c 'source\.time()' /run/isadoraair/liquidsoap/encoders_airtap.liq
```

9. Monitoring is OK, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 4. The audio-gap diagnostics, if switched on

1. At the top of **Monitoring**, beside the release, is the button **Capture Audio Gap**. The text beside it says how many minutes are on record and nothing about the
   encoders. "Encoders: no telemetry" or "old instrumentation" means that the encoders did not start with the switch on; see part 7.
2. **The corrected encoder telemetry.** This must print `probe 2`, an age of less than a second or two, and about as many seconds of audio as seconds of time:

```bash
python3 - <<'PY'
import json, time
read = lambda: json.load(open("/run/isadoraair/post_stereotool_audio.json"))
a = read(); time.sleep(20); b = read()
print("probe", b.get("probe"), "| age %.1f s" % (time.time() - b["timestamp"]),
      "| %.0f s of audio in %.0f s" % (b["source_time"] - a["source_time"], b["timestamp"] - a["timestamp"]))
PY
```

3. **The history lies in memory and is bounded.** The first line must say `tmpfs`; the size stays far below 32 MB, usually below 10 MB. After 20 minutes the text beside the
   button says 20 minutes:

```bash
findmnt -T /run/isadoraair/audio-gap-history -no FSTYPE; du -sh /run/isadoraair/audio-gap-history
```

4. **Automatic captures stay off.** On the Audio Pipeline page **Capture confirmed interruptions automatically** is not ticked. Leave it so until at least a week of ordinary
   operation has been looked at.

## 5. Station acceptance

**The streams first.** This is the part that only a station can show.

| # | Check | Accept when | Done |
|---|---|---|---|
| 1 | **HD stream, ten minutes at least**, continuous music, headphones | no skipping, no repeated bits | |
| 2 | **SD stream, ten minutes at least**, the same | no skipping, no repeated bits | |
| 3 | **FM** in between, the same programme | the reference: what is also heard there does not come from the encoders | |
| 4 | while listening to a stream: press **Capture Audio Gap** once | nothing is heard; the capture appears at once and is complete after about a minute | |

A stream is heard 10 to 60 seconds later than FM. If skipping is heard, go to part 6.

**Then captures,** with the one just made:

| # | Check | Accept when | Done |
|---|---|---|---|
| 5 | choose where it was heard, write a note, save | both are shown; the time is still that of the press | |
| 6 | **Details**, **Download**, open `summary.txt` in the zip | it covers the minutes before the press | |
| 7 | delete it | it leaves the list | |

**Then the program. Record at least one hour** of ordinary programming with **Aircheck** from the Console. If the recorder is not in use here, listen for that hour instead. **Nothing needs to be scheduled or changed for this;** choose an hour that
has these in it anyway. It must sound as under r0193:

| # | Hand-over | Accept when | Done |
|---|---|---|---|
| 8 | short announcement (temperature, time, legal ID), then jingle, then song | no pause; the last word is complete | |
| 9 | several short items in a row | no pause between them, each is heard once | |
| 10 | a recording that ends abruptly, then anything | its last sound is complete, the next follows at once | |
| 11 | song to song with a fade | sounds as before the update | |
| 12 | the change of the hour | one start, no pause, the right item | |

When the engine opened each item during the last hour. Nothing is started twice:

```bash
journalctl -u isadoraair-engine --since "-1 hour" -o short-precise --no-pager | grep -E 'Trigger:|Prepared claimed'
```

With diagnostics on, the silences of the hour, the newest last. Lines with `within_item` are quiet places in the music and are expected:

```bash
tail -n 20 /var/lib/isadoraair/audio-gaps/silence-events.jsonl
```

A short item under the long tail of an older one is followed about 0.4 s late. Both decks are in use; that is expected.

**Then the pages:**

| # | Check | Accept when | Done |
|---|---|---|---|
| 13 | run the command below, and open several pages while it runs | no page says "temporarily unavailable" | |
| 14 | **Run Backup Now** in the Update Center, and open several pages during its first minute | the same; the backup succeeds | |
| 15 | parts 3 and 4 of this guide | done as described | |
| 16 | the next morning: the nightly backup | `Result=success` | |

```bash
for i in $(seq 1 30); do git -C /opt/isadoraair status --porcelain; sleep 1; done
```

   It asks Git for the state of the installed release once a second, changes nothing of the release and prints nothing.

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

**The station is accepted when 1 to 16 are done.** With diagnostics off, 4 to 7 and part 4 do not apply; 1 to 3 still do, because the encoders restarted.

## 6. If an interruption or skipping is heard

**One interruption: restart nothing.** Press **Capture Audio Gap** at once, from any device. Then say where you heard it, and write down what it was like and how long before the click.
Keep the Aircheck. **Two interruptions of December 29, at 10:42 and 10:51 at KOGR, are unexplained; this release does not claim to correct them.** Another one like them is no
fault of the installation, but report it.

**A stream skips again and again while FM is clean:** keep the evidence, then switch diagnostics off.

1. Press **Capture Audio Gap**, choose the stream, save a note. If you can, record a minute of the stream.
2. Wait until the capture is complete, about a minute, and **download it**. Save the encoders' log:

```bash
journalctl -u isadoraair-encoders --since "-1 hour" -o short-precise --no-pager > ~/encoders-$(date +%Y%m%d-%H%M%S).txt
```

3. **Administration → Hardware → Audio Pipeline:** clear **Enable audio-gap diagnostics** and save. Then restart the encoders. This interrupts every internet stream for some seconds; FM goes on:

```bash
sudo systemctl restart isadoraair-encoders
```

4. Listen again, and report the incident, whether the skipping has stopped or not. **Leave diagnostics off** until it is answered. The button disappears; the captures stay in the list.

The engine goes on recording until its own next restart. That is harmless; do not restart it for this.

## 7. If something does not work

**Updates go forward only.** Do not check out r0193 by hand and do not reverse the migration. **Never delete `analyzer.hold`, `backup.hold` or `held-work.json`**, and do not start a held unit by force.

- **Analyzer Busy, Backup Busy or Cancelled before changes:** nothing was changed and everything is back as before. Start the update again when that work has ended.
- **No program after the update:** look at `systemctl status isadoraair-engine`. If it is not running, or the position in the Console stands still:

```bash
sudo systemctl restart isadoraair-engine
```

- **A stream does not come back:** look at Monitoring and `systemctl status isadoraair-encoders`. After two minutes, restart the encoders with the command of part 6.
- **"Encoders: no telemetry" with the switch on:** the streams may be perfectly well. If the switch was set only after the update, the button also needs a restart of the engine;
  leave both for the next quiet moment.
- **The button is refused:** the text beside it says why: storage full, or the disk almost full. Delete captures, or raise their limit on the Audio Pipeline page.
- **Needs Attention:** the release is installed, but the unit named on the page did not start again. Look at it with `systemctl status`, start it, press **Recheck**.
- **Analyzer Held:** the update broke off in the middle. The analyzer and the backup stay held on purpose, also after a reboot. **Leave the hold** and report the job's message.

If none of this fits, leave everything as it is and report the job's number, its message, and the output of:

```bash
sudo journalctl -u updater-bootstrapd -n 100 --no-pager; journalctl -u isadoraair-engine -u isadoraair-encoders -n 200 --no-pager
```
