# KOGR's download scripts after r0187

This is **not part of the r0187 installation**. The scripts are another repository (syndicated-ingest) with their own review, publication and authorization. WRJE has other scripts.

**Order:** r0187 first, the scripts second. The new scripts need r0187; on an older IsadoraAir every delivery would be refused with "these scripts need r0187", and the
previous audio would stay. The scripts of today work with r0187, so there is no hurry between the two.

## 1. Before

1. [r0187 is installed and accepted](r0187_installation_kogr.md), and the authorization names the exact commit of the scripts. It has been published to `main` of their repository.
2. The live scripts are clean and at `c3f97d81651e93d98dffab17b7fa9146be1bd7b8`. If anything else is shown, stop:

```bash
git --no-optional-locks -C ~/syndicated-ingest status --short && git --no-optional-locks -C ~/syndicated-ingest rev-parse HEAD
```

3. Choose a time between two runs, for example a quarter past the hour outside the times below. This must show no download that is running (the Bluesky post does not matter):

```bash
systemctl list-units 'syndicated-*.service' --state=activating,active --no-legend
```

## 2. Install

```bash
git -C ~/syndicated-ingest pull --ff-only
```

Then command 2 of part 1 again: no changes, and the commit of the authorization. There is no service, timer, package or credential to change, and nothing to restart:
each run starts the script anew.

Do not start a script by hand to test it. A second run can publish an episode again.

## 3. First natural run of each script

What must be true for **every** line:

- the service ended well (command below), and its message, if it sends one, says SUCCESS, or *DELIVERED WITH FINDINGS* with the findings first;
- the Tracks have the new episode, a waveform and sensible cue points; Ready to Air, holds and categories are as before;
- "DELIVERED WITH FINDINGS" or "FAILED" is no fault of the installation by itself. Read the reason, and listen.

| When | Program | Service | Look also at | Done |
|---|---|---|---|---|
| Every day, 04:16 | BirdNote | `syndicated-birdnote-daily` | the day's file; on a finding the month is fetched again | |
| Mon to Fri 05:57 to 17:57, Sat 05:57 to 11:57, hourly | KIN | `syndicated-kin` | one ordinary hour, one at another sample rate, if there is one; no message about clean hours | |
| Mon to Fri, 08:01 | Academic Minute | `syndicated-academic-minute` | converted; rate and channels as the source | |
| Mon to Fri, 08:03 | Innovation Now | `syndicated-innovation-now` | converted; rate and channels as the source | |
| Mon to Fri, 08:06 | A Moment of Science | `syndicated-amos` | converted; rate and channels as the source | |
| Mon to Fri, 09:32 | Democracy Now | `syndicated-dnow` | converted; the long file is checked before the conversion | |
| Mon, 07:16 | Acoustic Café | `syndicated-acafe` | all segments and the promo | |
| Mon, 07:41 | Floyd | `syndicated-floyd` | all segments and the promo | |
| Mon, 07:51 | Grateful Dead Hour | `syndicated-gdead` | all parts; the state file names the new episode only after publication | |
| Mon, 14:21 | Travelers | `syndicated-travelers` | PRX engine: all segments | |
| Tue, 07:31 | Big Picture Science | `syndicated-bps` | all segments and the promo | |
| Wed, 07:31 | Anjunachill | `syndicated-anjunachill` | as downloaded | |
| Wed, 08:08 | Green Lady | `syndicated-gll-prx` | PRX engine: all segments and the promo | |
| Wed, 08:08 | Ask a Kansan | `syndicated-askakansan` | converted; rate and channels as the source | |
| Thu, 08:35 | Dreamscape | `syndicated-dreamscape` | as downloaded | |
| Thu, 13:11 | Folk Alley | `syndicated-folk-alley` | PRX engine: all segments | |
| Fri, 08:11 | Retro Cocktail Hour | `syndicated-rch` | all segments and the promo | |
| Fri, 12:31 | Enhanced Sessions | `syndicated-enhanced` | checked before the edit; FLAC as before | |
| Fri, 13:11 | Soulsations | `syndicated-soulsations` | PRX engine: all segments | |
| Fri, 17:01 | Strange Currency | `syndicated-strange-curr` | PRX engine: all segments | |
| Sat, 08:11 | FSN | `syndicated-fsn` | as downloaded | |
| Sat, 11:06 | Kansas News Service | `syndicated-kns` | the program has the week's stories; a bad story is left out and named | |
| Sat, 16:01 | The Local Show | `syndicated-warrior` | as downloaded, both hours | |
| Sat, 17:01 | Classic Hip-Hop | `syndicated-chhs` | PRX engine: all segments | |
| Sat, 18:01 | High Country Celtic | `syndicated-hccr` | PRX engine: all segments | |
| Sun, 16:01 | 105 Live | `syndicated-105live-prx` | PRX engine: all segments | |

Times are those of KOGR's timers on December 25, 2026. The scripts `105live/get_105live.py` and `gll/get_gll.py` were changed as well, but no timer runs them. `birdnote/dl_birdnote.py`, MITD, OGRemote,
weather and the other producers did not change.

How each service ended last, and when. A line without a time has not run since the server was started, so its "success" says nothing:

```bash
for s in $(systemctl list-unit-files 'syndicated-*.service' --no-legend | awk '{print $1}'); do echo "$s $(systemctl show "$s" -p Result --value) $(systemctl show "$s" -p ExecMainExitTimestamp --value)"; done
```

The end of one run's log, here KIN's:

```bash
journalctl -u syndicated-kin.service -n 40 --no-pager -o short-iso
```

Deliveries that had a finding. This only reads; "0" is the ordinary answer:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 <<'EOF'
from library.models import RecurringDelivery
rows = RecurringDelivery.objects.order_by("-pk")
print(rows.count(), "deliveries with a finding")
for r in rows[:20]:
    print(r.created_at.strftime("%m-%d %H:%M"), "UTC |", r.program, "|", r.get_state_display(), "| first copy:", r.first_text() or "-", "|", r.reason or "-")
EOF
```

## 4. Recovery

- **One program is refused although its audio is good:** the previous audio is in service. Listen to the refused file in Media review, and put it in place with **Replace file…** on
  Track Detail if necessary.
- **The new scripts themselves are at fault:** go back to the earlier ones. They work with r0187:

```bash
git -C ~/syndicated-ingest checkout c3f97d81651e93d98dffab17b7fa9146be1bd7b8
```

  This leaves the folder without a branch on purpose, so that nothing pulls the new scripts again. A corrected commit on `main` follows, then `git -C ~/syndicated-ingest switch main`
  and part 2 again.
- r0187 stays installed in either case.
