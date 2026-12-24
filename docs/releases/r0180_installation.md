# r0180 installation, activation and rollback

Use the protected Update Center job from a clean, accepted r0179 at `519671f2fd7d817e1c7217c8b21092f816c12a0b`. Obtain the
published r0180 commit and manifest digest from the authorized release record. The operator performs every step. **Each station
needs its own authorization.**

The job applies one additive migration, `library.0115_analysis_config_graduation`, and restarts Gunicorn, the **audio engine** and
the Active Message worker: **the program is interrupted briefly**, and the item on air resumes near its position. Analysis and
playout behave as before until part 5.

Run every command as the station's own user, in a quiet moment: not near the top of the hour, no microphone or Remote DJ in
use, no Active Message being prepared and no urgent announcement waiting, no recording that must not have a gap, no upload
or CD rip.

## 1. Before

1. r0179, clean checkout. The commit is one behind the tip of `main`; that is correct for r0179:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. Record the two `.env` settings. **Keep the output.** At KOGR and WRJE this prints `TRACK_ANALYSIS_BACKEND=d4p` and
   `PLAYOUT_CUE_OUT_ENABLED=True`:

```bash
grep -E '^(TRACK_ANALYSIS_BACKEND|PLAYOUT_CUE_OUT_ENABLED)=' /opt/isadoraair/.env
```

4. The Update Center must show one release, r0179 to r0180, the migration `library.0115_analysis_config_graduation`, and the
   restarts of Gunicorn, the engine and the Active Message worker, and nothing else. If it shows anything else, stop. Its
   engine restart assessment must allow the restart.

5. Hold the background analyzer. Requests made meanwhile wait:

```bash
sudo systemctl stop isadoraair-analyze.path isadoraair-analyze.timer
```

6. This must print `inactive`; if it prints `activating`, an analysis is still running, so repeat it:

```bash
systemctl is-active isadoraair-analyze.service
```

**From here on, whatever happens, finish with both started again (part 3).**

## 2. Install and verify

Start the job in the Update Center and listen to the station. Then check:

1. The checkout is the published r0180 commit and clean (command 1 above).
2. This must print `[X] 0115_analysis_config_graduation`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

3. The second command of part 1 again: **only Gunicorn, the engine and the Active Message worker** have a new PID and
   InvocationID.
4. The interrupted item resumed, the next transition is normal, and transmitter and Internet audio are heard.
5. This must print `True env`: Cue Out playout is on, as before, and the `.env` file decided it:

```bash
python3 -c "import json; s=json.load(open('/run/isadoraair/engine_state.json')); print(s['cue_out_playout'], s['cue_out_playout_source'])"
```

6. The Update Center reports the protected updater as ready, and this prints nothing:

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

## 4. The Aircheck recorder, when it is idle

Separately authorized, at any later time; part 5 need not wait for it. The conditions are those of
[MANUAL_AIRCHECK.md](../MANUAL_AIRCHECK.md#installing-the-release-d-corrections): no recording, no finalization or registration
pending, and none scheduled to start within 30 minutes. The Aircheck page must show it ready and idle immediately before:

```bash
sudo systemctl restart isadoraair-manual-aircheck.service
```

Afterwards the Aircheck page and Monitoring must show the recorder ready. Until then it analyzes by the `.env` file, which says the
same as part 5.

## 5. Move to Admin control

In Django Admin > **Analysis Configuration**. No step needs a restart, and none starts a bulk analysis.

1. **Track Analysis Backend** must say D4-P and **Cue Out Playout** must say enabled, both decided by the station's .env file. If
   not, stop and compare with part 1.
2. Choose **D4-P** and **Enabled**. Leave everything else on the page as it is. Save.
3. Both sections must now say decided by this page.
4. After the next Track has been loaded, this must print `True admin`, and the page's engine line says the same:

```bash
python3 -c "import json; s=json.load(open('/run/isadoraair/engine_state.json')); print(s['cue_out_playout'], s['cue_out_playout_source'])"
```

**Leave both `.env` lines in place.** A service that has not been restarted goes by them.

## 6. Acceptance

| # | Check | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Parts 2 and 3 | every item as described | | |
| 2 | Part 5 | D4-P and enabled, decided by this page; `True admin` | | |
| 3 | Reanalyze one song | completed with D4-P; cue points as before | | |
| 4 | A Track with a Cue Out airs naturally | it ends at its Cue Out, as before | | |
| 5 | The next natural Weather or syndicated delivery, and Active Message | published and aired as before | | |
| 6 | Part 4 | recorder ready after its restart | | |
| 7 | At the end | no failed service, no unexpected Monitoring warning, Update Center ready | | |

Checks 4 and 5 need no artificial messages or shortened hours; the release can be accepted before they occur. **Do not reanalyze the
whole library for this release.**

## 7. Turning it back and recovery

In Analysis Configuration, without a restart:

| To | Do |
|---|---|
| play every Track to the end of its file | choose **Disabled** under Cue Out Playout; a Track already on a deck ends as planned |
| analyze with the older method | choose **Legacy**; existing waveforms and cue points stay |
| go back to deciding it in `.env` | choose **Follow legacy configuration** |

**The legacy fallback:** both stations' `.env` files say D4-P and enabled, so **choosing Follow legacy configuration turns nothing off
there**. After editing `.env`, restart the engine, Gunicorn and the Active Message worker for the change to count.

**Updates go forward only.** If the job stops, do part 3 and follow what the Update Center reports. Do not check out r0179 by hand and
do not reverse the migration. A fault that remains with playout Disabled needs a separately authorized corrective release.

If a separately authorized recovery ever does run r0179 code on this database, that code ignores both choices and goes by
`.env` again. Set `.env` first.
