# r0179 installation, activation and rollback

Use the protected Update Center job from a clean, accepted r0178 at `ec23a58c6b09fd5b5e27787163b193155ac790dd`. Obtain the
published r0179 **release commit** and manifest digest from the authorized release record. The operator performs every step.
**Each station needs its own authorization.**

The job applies one migration, `library.0114_hour_refill_swap_and_arming`, and restarts Gunicorn and the **audio engine**:
**the program is interrupted briefly**, and the item on air resumes near its position. Refill behaves as before until part 3.

**Two commits:** the tip of `main` is the migration authorization. The station installs the commit before it, the release
commit. That is correct.

Run every command as the station's own user, in a quiet moment: not near the top of the hour, no microphone or Remote DJ in
use, no urgent announcement waiting, no recording that must not have a gap, no upload or CD rip.

## 1. Before

1. r0178, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. Record the refill policy the engine is using. **Keep the output.** At KOGR and WRJE, `mode` is `install`, `host_armed` is
   true and the five causes are true:

```bash
python3 -c "import json; print(json.dumps(json.load(open('/run/isadoraair/hour_refill_state.json'))['policy'], indent=1))"
```

4. The Update Center must show one release, r0178 to r0179, the migration `library.0114_hour_refill_swap_and_arming`, and the
   restarts of Gunicorn and the engine, and nothing else. If it shows anything else, stop. Its engine restart assessment
   must allow the restart.

## 2. Install and verify

Start the job in the Update Center and listen to the station. **If it reports a manual or unauthorized migration operation,
stop.** Do not approve it locally and do not run the migration by hand. Then check:

1. The checkout is the published r0179 release commit and clean (command 1 above).
2. This must print `[X] 0114_hour_refill_swap_and_arming`:

```bash
(cd /opt/isadoraair && ./venv/bin/python -B manage.py showmigrations library | tail -1)
```

3. The second command of part 1 again: **only Gunicorn and the engine** have a new PID and InvocationID.
4. The interrupted item resumed, the next transition is normal, and transmitter and Internet audio are heard.
5. The third command of part 1 again. **The mode, `host_armed` and the five causes are as before.** New lines:
   `install_armed` is true, `arming_source` is `legacy_env`, and `swap_cause` and `interrupted_cause` are false.
6. The Update Center reports the protected updater as ready, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

## 3. Move to Admin control and switch on the two causes

In Django Admin > **Hour Refill Policy**. No step needs a restart.

1. **Mode** must say **Live Installation**, decided by the station's `.env` file. If it does not, stop and compare with part 1.
2. Choose **Allow installation**. Save.
3. Check **Song Swap cause**. Save.
4. Check **Interrupted Playback Recovery cause**. Save.
5. Wait 15 seconds. This must print `install admin 7`: the engine is installing, Admin decided it, and all seven causes are on:

```bash
python3 -c "import json; p=json.load(open('/run/isadoraair/hour_refill_state.json'))['policy']; print(p['mode'], p['arming_source'], sum(v for k, v in p.items() if k.endswith('_cause')))"
```

`HOUR_REFILL_INSTALL_ARMED` in `.env` no longer decides anything and can stay as it is.

## 4. Acceptance

| # | Check | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Part 2 | every item as described | | |
| 2 | Part 3 | `install admin 7` | | |
| 3 | An ordinary hour, including the top of the hour | played as before | | |
| 4 | At the end | no failed service, no unexpected Monitoring warning, Update Center ready | | |

**Do not cut the power, stop the engine or shorten a live hour to test this.** A refill that happens later appears under Recent
committed installs on the policy page. The release does not wait for one.

## 5. Turning it off and rolling back

In Hour Refill Policy, without a restart:

| To | Do |
|---|---|
| stop adding songs, but keep reporting what would be added | check **Observation only**, or choose **Disallow installation** |
| stop everything | clear the **master switch** |
| stop one cause | clear its switch. An hour that already has such a cause gets no refill |
| go back to deciding it in `.env` | choose **Follow legacy configuration** |

**The legacy fallback:** Follow legacy configuration uses `HOUR_REFILL_INSTALL_ARMED` from the station's `.env`, which each service
reads when it starts. Both stations have it set to allow installation, so **choosing Follow legacy configuration does not turn
refill off there**. After editing `.env`, restart the engine and Gunicorn for the change to count.

**Updates go forward only.** If the job stops, follow what the Update Center reports. Do not check out r0178 by hand and **do not
reverse the migration**: it is refused once evidence of a new cause exists, and evidence must not be deleted. A fault that
remains with the master switch off needs a separately authorized corrective release.

If a separately authorized recovery ever does run r0178 code on this database, that code ignores the Installation setting and
both new causes, and goes by `.env` again. Set `.env` first, or clear the master switch, which r0178 also obeys.
