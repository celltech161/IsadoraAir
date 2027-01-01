# r0198 installation and acceptance: WRJE

This guide is for **WRJE only**. KOGR has [its own](r0198_installation_kogr.md) and needs its own authorization.

> **The audio engine restarts. The program stops for some seconds.** Choose a quiet moment.
>
> **Do not stop the analyzer or the backup timer.** The update holds them itself and brings them back. A unit that is stopped when the update begins stays stopped afterwards.
>
> **WRJE:** the analyzer may still have many older Tracks to do. The update waits only for the run that is under way, not for the whole queue.

Use the protected Update Center job from a clean, accepted r0197 at `0d31ca65de570d09bd293d9f39b4279049383d7e`. The authorized release record gives four values: the
**commit**, its **tree**, the SHA-256 of the **manifest** and the **fingerprint** of the plan. Without all four, stop. The operator performs the install.

The job restarts **Gunicorn and the audio engine**. The item on the air resumes near its position. **The encoders are not restarted;** the streams stay connected. It applies one additive migration,
`library.0126_rotation_policy_new_music` (three new tables). The protected updater stays at generation 17, and the recovery payload is **not** refreshed. There is nothing to install by hand, and no
migration authorization is missing.

**From the next hour that is built, the new weights count.** Nothing else changes on the air: promotion of new music is off.

Run every command as the station's own user, in one terminal.

## 1. Before

1. **The moment:** away from the top of the hour, a long music Track on the air, no live show, no Remote DJ session, no urgent message or alert. **No upload is in progress,**
   no CD rip, no import command and no recording that must not be interrupted. The engine should be in **Auto**: a restart returns it to its startup mode.
2. The current release: r0197, clean checkout. This must print the commit above and nothing more:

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
   stop and report: the engine would start with it.
6. Record the services:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0198-services-before.txt
```

7. Record the analyzer and the backup timer. **Only look; do not stop or start anything:**

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0198-units-before.txt
```

8. Record the weight and Ready to Air of **every** Track. The command only reads, and shows how many Tracks have each weight. The Library is large; it takes some seconds.
   **Read these numbers, and decide now.** Only differences count. If many different weights are in use, the new ones change what you hear from the next hour on: a 5 counts for 6 instead of 2, compared with a 2.
   If you do not want that yet, press **Load the weighting from before r0198** (part 4) right after the update. Jingles and spoken items are weighted in the same way.

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'import collections, sys; from library.models import Track; rows = list(Track.objects.order_by("pk").values_list("pk", "ready2air", "rotation_weight")); count = collections.Counter((weight, ready) for _, ready, weight in rows); [print("weight", w, "Tracks", count[w, True] + count[w, False], "Ready to Air", count[w, True], file=sys.stderr) for w in range(6)]; [print(pk, "ready", ready, "weight", weight) for pk, ready, weight in rows]' > ~/r0198-tracks-before.txt; wc -l ~/r0198-tracks-before.txt
```

9. The Update Center must show one release, r0197 to r0198, the migration `library.0126_rotation_policy_new_music` (additive), the restarts of `isadoraair-gunicorn` and `isadoraair-engine`, and nothing
   else: no restart of the encoders, no new updater generation, no manual step. Its **Plan fingerprint** must be the authorized one. If anything differs, stop.

## 2. Install

Beside the plan the page says whether an engine restart is safe now. **If it says *Blocked* or *Unknown*, do not override it.** Look at the reason, and wait. Then start the job in the
Update Center.

- **If the job asks for an approval of a migration, do not approve it.** This release needs none; stop and report.
- If an analysis or a backup is under way, the page says what it waits for, how long it has waited, and offers **Cancel update** until the first change. It waits at most 75 minutes. **Do not
  stop that work.** The engine restarts only after that; if the moment is no longer a quiet one, cancel and start again later.

When the page comes back after the restart, reload it once (Ctrl+Shift+R).

## 3. Verify the update

1. **The program is on the air again**, and the Console shows the item and its position moving. The engine is in Auto.
2. The job says **Succeeded**, and there is no notice about held work or the recovery payload.
3. The exact release. The first two lines are the authorized commit and tree, then comes no line from `status`, and the last is the authorized manifest SHA-256:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD 'HEAD^{tree}' && git --no-optional-locks -C /opt/isadoraair status --porcelain && sha256sum /opt/isadoraair/deploy/releases/r0198.json
```

4. The migration. This must print `[X] 0126_rotation_policy_new_music`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

5. Gunicorn and the engine restarted, the others did not:

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-encoders isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID | tee ~/r0198-services-after.txt; diff ~/r0198-services-before.txt ~/r0198-services-after.txt
```

   Only **Gunicorn and the engine** have a new `MainPID` and `InvocationID`, and both are `active`. **Those of the encoders are unchanged.**
6. The analyzer and the backup timer are back **by themselves**. This prints no difference:

```bash
systemctl show isadoraair-analyze.path isadoraair-analyze.timer isadoraair-backup.timer -p Id -p ActiveState -p UnitFileState -p DropInPaths | tee ~/r0198-units-after.txt; diff ~/r0198-units-before.txt ~/r0198-units-after.txt
```

7. The recovery payload is still current: the command of step 3 in part 1 prints `payload valid and current` again.
8. **Monitoring is OK,** also the checks of the encoders and the streams, and all streams are connected. None is *unknown* five minutes after the update. This prints nothing:

```bash
systemctl --failed --no-legend
```

9. **Weights and Ready to Air are unchanged.** Do this before anybody edits Tracks. It must print nothing after `no difference expected:`

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'import collections, sys; from library.models import Track; rows = list(Track.objects.order_by("pk").values_list("pk", "ready2air", "rotation_weight")); count = collections.Counter((weight, ready) for _, ready, weight in rows); [print("weight", w, "Tracks", count[w, True] + count[w, False], "Ready to Air", count[w, True], file=sys.stderr) for w in range(6)]; [print(pk, "ready", ready, "weight", weight) for pk, ready, weight in rows]' > ~/r0198-tracks-after.txt; echo "no difference expected:"; diff ~/r0198-tracks-before.txt ~/r0198-tracks-after.txt
```

   A Track that came in meanwhile is one line with `>`. That is no fault. **The same number once with `<` and once with `>` is a Track that changed:** find out who changed it, or report it.

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 4. The settings

Django Admin, *Rotation Weights and New Music*. **Look, and change nothing:**

1. *Weight 0* to *Weight 5*: 0.25, 0.5, 1, 1.5, 3 and 6. *Never played* 3, *Long dormant* 2.
2. **Promotion is Off.** *New music* 6, *New for (days)* 30, *Target plays* 3, *Target period (days)* 30, *First play within (days)* 7, *Largest share for new music (%)* 20. There are no category exceptions.
3. At the bottom there are the buttons **Load the defaults (0.25 to 6)** and **Load the weighting from before r0198**. The second is the way back. **Do not press it for a test:** it saves at once. Press
   it if you decided so in part 1, step 8. Then the page shows 0.33 to 2 and *Never played* 2; that is right, too. Write it in the table of part 9.

## 5. The Library

**WRJE has a mechanical disk and a large Library.** None of these pages reads audio files; only the database works for them. They may take some seconds the first time. Slowness alone is no fault.

1. The list has the columns *Wt* and *Added*. Click *Wt* twice: lowest first, then highest first. Click *Added* twice: newest first, then oldest first.
2. Under *Weight*, tick 0 and 5: only Tracks with these weights are listed. Clear them.
3. Under *Added*, enter the first and the last day of a recent import: exactly the Tracks of these days are listed, both days included. Tick a weight as well: both filters count. Clear the weight.
4. **Bulk edit, with two Tracks.** Choose two Tracks with the same weight and **note it**. Tick them, choose **Set weight…** and another weight. A preview names both and the change; apply it, and the list shows the new weight.
   Then give them their former weight back in the same way.

## 6. New music

1. *Reports*, *New Music Performance*. It says that promotion is switched off. It is empty, or lists only what became Ready to Air for the first time since the update.
2. **Enroll a few older Tracks.** In the Library, filter by *Added* for a recent import, and add *Ready to air*. Tick **a small group that you choose, 5 to 20 Tracks,** one by one. Press **Promote as new…**, read the question, and confirm. It says how many are new music from now.
   - **Their 30 days begin now,** also while promotion is off. If you will switch it on only later, enroll just two or three now, and the others on that day. Enrolling a Track again begins again.
   - Nothing changes on the air through this alone.
3. *New Music Performance* lists them. For each one:
   - *New since* is today, with *made new by an operator* below it. *Added* is still the day of the import.
   - *Plays* is `0 of 3`: what it played before does not count. *First play* says when the first is due, seven days from now. *Upcoming* counts its items in approved hours.
   - *Category* is its primary category. The state is *Awaiting its debut*. There is no line *Preferred now in*, because promotion is off.
4. After one of them has aired, *Plays* is `1 of 3`.
5. *Reports*, *Category Health*. It may take some seconds here. Read the categories at the top. One that rotations name and that is empty leaves a slot unfilled each time. If it is empty on purpose, nothing needs to be done.

## 7. The hours that are built

Look at two or three hours in the log that were **built after the update**. Every music slot has music, and the hours land as usual. Listen to one change of the hour. If Monitoring says *Hour log selection needs attention*,
read the reason: *the category has no Tracks* is an empty category, which r0197 left empty, too.

## 8. Promotion: your decision, not part of the acceptance

**Nobody has to switch it on, and not on the first day.** When you want it: *Rotation Weights and New Music*, *Promotion*, choose *Weighted preference* or *Targeted exposure*, and save. It applies from the next hour that is built,
without a restart. Then:

- *New Music Performance* names under *Preferred now in* only categories that the Track belongs to, as its primary or an additional one.
- A category that you leave out under *Category exceptions* is not named any more.
- *New music has its share of … for now* means that the 20% are used up. The Track is still drawn like any other.
- In a category with few slots a day, three plays in 30 days can be out of reach for many new Tracks at once. Give it a target or a share of its own under *Category exceptions*.
- Watch it for a week. *Off* ends it for the hours that are built from then on.

## 9. Station acceptance

| # | Check | Accept when | Done |
|---|---|---|---|
| 1 | Release, tree, manifest, migration | the authorized values; `[X]` for `0126` | |
| 2 | Program, Console | on the air, in Auto | |
| 3 | Gunicorn and the engine; the others | new and `active`; the encoders and the others as before | |
| 4 | Monitoring and the streams | OK, none *unknown*, all connected | |
| 5 | Analyzer and backup timer; recovery payload | as before the update; valid and current | |
| 6 | Weights and Ready to Air of all Tracks | no Track changed | |
| 7 | The six weights, promotion | the defaults, or the former weighting by decision; **Off** | |
| 8 | The weighting from before r0198 | its button is there | |
| 9 | Library: two columns, two filters, sorting, bulk edit | as in part 5; the two Tracks have their former weight | |
| 10 | Enrolled Tracks | listed with today's date, `0 of 3`, and the right category | |
| 11 | Two or three new hours | full, and they land | |
| 12 | Audio-gap diagnostics | still off | |
| 13 | The next morning: the nightly backup | `Result=success`, with a time after the update | |

```bash
systemctl show isadoraair-backup.service -p Result -p ExecMainExitTimestamp
```

**The station is accepted when 1 to 13 are done.** Keep the diagnostics off afterwards, too, until the release that corrects the encoder's status report is installed.

## 10. If something does not work

**Updates go forward only.** Do not check out r0197 by hand and do not reverse the migration. **Never delete `analyzer.hold`, `backup.hold` or `held-work.json`**, and do not start a held unit by force.

- **Analyzer Busy, Backup Busy or Cancelled before changes:** nothing was changed and everything is back as before. Start the update again when that work has ended.
- **No program after the update:** look at `systemctl status isadoraair-engine`. If it is not running, or the position in the Console stands still:

```bash
sudo systemctl restart isadoraair-engine
```

- **Needs Attention:** the release is installed, but the unit named on the page did not start again. Look at it with `systemctl status`, start it, press **Recheck**.
- **Analyzer Held:** the update broke off in the middle. The analyzer and the backup stay held on purpose, also after a reboot. **Leave the hold** and report the job's message.
- **The music, or the jingles, sound wrong:** some Tracks come too often. Press **Load the weighting from before r0198**. It applies to the next hour that is built, without a restart.
- **Too much new music:** set *Promotion* to *Off*, or give the category a smaller share under *Category exceptions*. For one Track, press **End promotion** in the report.
- **An encoder or stream check is *unknown*:** look whether the audio-gap diagnostics are off. Restart nothing, and report it.

If none of this fits, leave everything as it is and report the job's number, its message, and the output of:

```bash
sudo journalctl -u updater-bootstrapd -n 100 --no-pager; journalctl -u isadoraair-engine -n 100 --no-pager
```
