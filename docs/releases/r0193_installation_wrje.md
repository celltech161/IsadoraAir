# r0193 installation and acceptance: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0193_installation_kogr.md) and needs its own authorization.

> **The audio engine restarts. The program stops for some seconds.** Choose a quiet moment.
>
> **Do not stop the analyzer or the backup timer.** The update holds them itself and brings them back. A unit that is stopped when the update begins stays stopped afterwards.
>
> **WRJE:** the analyzer may still have many older Tracks to do. The update waits only for the run that is under way, not for the whole queue.

Use the protected Update Center job from a clean, accepted r0192 at `25a527843f087d5ae4c0ec6413182fe2ca5be4af`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

The job restarts **Gunicorn and the audio engine**. The item on the air resumes near its position. There is no migration, the protected updater stays at generation 17, and
the recovery payload is **not** refreshed. There is nothing to install by hand.

Run every command as the station's own user, in one terminal.

## 1. Before

1. **The moment:** away from the top of the hour, a long music Track on the air, no live show, no Remote DJ session, no urgent message or alert. **No upload is in progress,**
   no CD rip, no import command and no recording that must not be interrupted. The engine should be in **Auto**: a restart returns it to its startup mode.
2. The current release: r0192, clean checkout. This must print the commit above and nothing more:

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
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0193-services-before.txt
```

5. Record the analyzer and the backup timer. **Only look; do not stop or start anything:**

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0193-units-before.txt
```

6. **The audio-gap diagnostics are optional here.** They are off unless somebody switched them on, and they start only with the engine, so this update is the occasion.
   They cost about 6 % of one processor core and write nothing to the disk. No unexplained interruption is known at this station, so they can stay off. Then skip part 4. If yes: **Administration → Hardware → Audio Pipeline**, tick **Enable audio-gap diagnostics**
   and save. **Change nothing else on that page:** another sample rate or program gain restarts the engine at once. Nothing happens until the update restarts the engine.
7. The Update Center must show one release, r0192 to r0193, the restarts of `isadoraair-gunicorn` and `isadoraair-engine`, and nothing else: no migration, no new updater generation, no
   manual step. Its **Plan fingerprint** must be the authorized one. If anything differs, stop.

## 2. Install

Beside the plan the page says whether an engine restart is safe now. **If it says *Blocked* or *Unknown*, do not override it.** Look at the reason, and wait. Then start the job in the
Update Center.

- If an analysis or a backup is under way, the page says what it waits for, how long it has waited, and offers **Cancel update** until the first change. It waits at most 75 minutes. **Do not
  stop that work.** The engine restarts only after that; if the moment is no longer a quiet one, cancel and start again later.

When the page comes back after the restart, reload it once (Ctrl+Shift+R).

## 3. Verify the update

1. **The program is on the air again**, and the Console shows the item and its position moving. The engine is in Auto.
2. The job says **Succeeded**, and there is no notice about held work or the recovery payload.
3. The exact release. The first two lines are the authorized commit and tree, then comes no line from `status`, and the last is the authorized manifest SHA-256:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0193.json
```

4. Gunicorn and the engine restarted, the others did not:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0193-services-after.txt; diff ~/r0193-services-before.txt ~/r0193-services-after.txt
```

   Only **Gunicorn and the engine** have a new `MainPID` and `InvocationID`.
5. The analyzer and the backup timer are back **by themselves**. This prints no difference:

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0193-units-after.txt; diff ~/r0193-units-before.txt ~/r0193-units-after.txt
```

6. The recovery payload is still current: the command of step 3 in part 1 prints `payload valid and current` again.
7. Monitoring is OK, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 4. The audio-gap diagnostics, if switched on

1. They run if the second line shows a later time than the first. This only looks:

```bash
stat -c '%y  %s bytes' /run/isadoraair/audio_gap_diagnostics.jsonl; sleep 3; stat -c '%y  %s bytes' /run/isadoraair/audio_gap_diagnostics.jsonl
```

2. What they see at this moment, also only looking. It must print a summary, not `No diagnostic samples in window`:

```bash
cd /opt/isadoraair && ./venv/bin/python -B manage.py analyze_audio_gap "$(date '+%F %T')" --window 10 --no-journal
```

3. **Optional: the encoders' part.** The engine, both loopbacks and StereoTool are covered already. Only the encoder's own clock needs the encoders restarted, too. **This interrupts every internet
   stream for some seconds and disconnects its listeners;** FM goes on. Do it only at a moment that suits the streams, and before the recording of part 5:

```bash
sudo systemctl restart isadoraair-encoders
```

   Then all streams are connected again in Monitoring, and this file has a time of a few seconds ago:

```bash
date; stat -c '%y' /run/isadoraair/post_stereotool_audio.json
```

## 5. Station acceptance

**Record at least one hour** of ordinary programming with **Aircheck** from the Console. If the recorder is not in use here, listen for that hour instead. **Nothing needs to be scheduled or changed for this;** choose an hour that has these in it anyway:

| # | Hand-over | Accept when | Done |
|---|---|---|---|
| 1 | short announcement (temperature, time, legal ID), then jingle, then song | no pause; the last word is complete | |
| 2 | several short items in a row | no pause between them, each is heard once | |
| 3 | a recording that ends abruptly, then anything | its last sound is complete, the next follows at once | |
| 4 | song to song with a fade | sounds as before the update | |
| 5 | the change of the hour | one start, no pause, the right item | |
| 6 | parts 3 and, if used, 4 of this guide | done as described | |
| 7 | the next morning: the nightly backup | `Result=success` | |

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

To find pauses in the recording, put its file name in the first line. It lists every silence of 0.1 s or longer; a quiet place inside a song is listed as well, so listen to each:

```bash
F="/path/to/the/recording"
nice ffmpeg -hide_banner -nostats -i "$F" -af silencedetect=noise=-50dB:d=0.1 -f null - 2>&1 | grep silence_
```

When the engine opened each item during the last hour. Nothing is started twice:

```bash
journalctl -u isadoraair-engine --since "-1 hour" -o short-precise --no-pager | grep -E 'Trigger:|Prepared claimed'
```

- A short item under the long tail of an older one is followed about 0.4 s late. Both decks are in use; that is expected.
- The recording is compressed and is made after both loopbacks. Pauses under about 50 ms cannot be judged from it.

**The station is accepted when 1 to 7 are done** and no hand-over with a free deck had an audible pause or a cut ending.

## 6. If an interruption is heard

**Restart nothing.** With the diagnostics on, save them first; they hold less than five minutes:

```bash
D=~/audio-gap-$(date +%Y%m%d-%H%M%S); mkdir -p "$D" && cp -p /run/isadoraair/audio_gap_diagnostics.jsonl* "$D"/; cp -p /run/isadoraair/post_stereotool_audio.json "$D"/; ls -l "$D"
```

Then note the time to the second, FM or stream, and what was heard, and keep the Aircheck. A stream is heard later than it is sent. The saved copy can be read at any time; put in the folder and the time:

```bash
D=~/audio-gap-FOLDER; T="YYYY-MM-DD HH:MM:SS"
cd /opt/isadoraair && ./venv/bin/python -B manage.py analyze_audio_gap "$T" --window 60 --path "$D/audio_gap_diagnostics.jsonl"
```

"No transport-level discontinuity" does not mean that nothing was heard. Without the diagnostics, the time, the Aircheck and the engine's log are the evidence.
**Two interruptions of December 29, at 10:42 and 10:51 at KOGR, are unexplained; this release does not claim to correct them.** Another one like them is no fault of the installation, but report it.

To switch the diagnostics off, clear the tick. It takes effect with the next restart of the engine; no restart is needed for it.

## 7. If something does not work

**Updates go forward only.** Do not check out r0192 by hand. **Never delete `analyzer.hold`, `backup.hold` or `held-work.json`**, and do not start a held unit by force.

- **Analyzer Busy, Backup Busy or Cancelled before changes:** nothing was changed and everything is back as before. Start the update again when that work has ended.
- **No program after the update:** look at `systemctl status isadoraair-engine`. If it is not running, or the position in the Console stands still:

```bash
sudo systemctl restart isadoraair-engine
```

- **Needs Attention:** the release is installed, but the unit named on the page did not start again. Look at it with `systemctl status`, start it, press **Recheck**.
- **Analyzer Held:** the update broke off in the middle. The analyzer and the backup stay held on purpose, also after a reboot. **Leave the hold** and report the job's message.

If none of this fits, leave everything as it is and report the job's number, its message, and the output of:

```bash
sudo journalctl -u updater-bootstrapd -n 100 --no-pager; journalctl -u isadoraair-engine -n 100 --no-pager
```
