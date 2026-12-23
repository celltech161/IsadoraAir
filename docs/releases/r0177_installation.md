# r0177 installation, activation and qualification

Use the protected Update Center job from a clean, accepted r0176 at `460424329b2c7e884bbcb6e9d675d086e89a5d12`. Obtain the published
r0177 SHA and manifest digest from the authorized release record. The operator performs every step. **Each station needs its
own authorization to install, and another to switch Cue Out playout on.** WRJE comes after KOGR.

There is no migration. The job restarts Gunicorn and the **audio engine**: **the program is interrupted briefly**, and the
item on air resumes near its position. Cue Out playout is off afterwards.

Run every command as the station's own user, in a quiet moment: not near the top of the hour, no microphone or Remote DJ in
use, no urgent announcement waiting, no recording that must not have a gap, no upload or CD rip.

## 1. Before

1. r0176, clean checkout:

```bash
git --no-optional-locks -C /opt/isadoraair rev-parse HEAD && git --no-optional-locks -C /opt/isadoraair status --porcelain
```

2. Record the services. **Keep the output:**

```bash
systemctl show isadoraair-engine isadoraair-gunicorn isadoraair-monitoring isadoraair-rbds isadoraair-active-message-worker isadoraair-manual-aircheck -p Id -p ActiveState -p MainPID -p InvocationID
```

3. The switch must not be set yet. This must print `0`:

```bash
grep -c '^PLAYOUT_CUE_OUT_ENABLED' /opt/isadoraair/.env
```

4. The Update Center must show one release, r0176 to r0177, no migration, and the restarts of Gunicorn and the engine, and
   nothing else. If it shows anything else, stop. Its engine restart assessment must allow the restart.

## 2. Install and verify

Start the job in the Update Center and listen to the station. Then check:

1. The checkout is the published r0177 commit and clean (command 1 above).
2. The second command of part 1 again: **only Gunicorn and the engine** have a new PID and InvocationID.
3. The interrupted item resumed, the next transition is normal, and transmitter and Internet audio are heard.
4. The switch is off. This must print `False PLAYING`:

```bash
python3 -c "import json; d=json.load(open('/run/isadoraair/engine_state.json')); print(d['cue_out_playout'], d['transport'])"
```

5. The Update Center reports the protected updater as ready, and this prints nothing:

```bash
systemctl --failed --no-legend
```

If pages answer "IsadoraAir pages are temporarily unavailable" after the job has finished:

```bash
sudo systemctl restart isadoraair-gunicorn
```

**The installation is accepted when an ordinary hour, including the top of the hour, has played as before.**

## 3. Switch it on (separately authorized, KOGR first)

1. Choose three to five Tracks to listen to. This only reads, and lists analyzed Tracks with 5 to 60 seconds after Cue Out:

```bash
(cd /opt/isadoraair && PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from django.db.models import F; from library.models import Track; [print(t.pk, t.filename.rsplit(".", 1)[-1], round(t.cue_out_seconds, 1), "of", round(t.duration_seconds, 1)) for t in Track.objects.filter(ready2air=True, duration_seconds__gte=F("cue_out_seconds") + 5, duration_seconds__lte=F("cue_out_seconds") + 60).order_by("pk")]')
```

2. Again in a quiet moment, add the switch. This must print `1`:

```bash
printf 'PLAYOUT_CUE_OUT_ENABLED=True\n' >> /opt/isadoraair/.env && grep -c '^PLAYOUT_CUE_OUT_ENABLED=True$' /opt/isadoraair/.env
```

3. Restart the engine with its **Restart** button on the Monitoring page, which first checks for microphones and Remote DJ.
   The program is interrupted briefly.
4. The state command of part 2 must now print `True PLAYING`.

## 4. Qualification

Use Tracks chosen above, at least one FLAC. Follow each with an element **longer than 5 seconds**, then a song.

| # | Do | Accept when | KOGR | WRJE |
|---|---|---|---|---|
| 1 | Let three of them play into their element and song | nothing audible is lost; the element's end overlaps the song as usual; the first deck is free right after Cue Out | | |
| 2 | Run the two commands below | a `Cue Out at` line for each; one segment for each play, ended by `cue_out` | | |
| 3 | A Track without a Cue Out, and one with Lock to end | each plays to the end of its file | | |
| 4 | On a FLAC: seek to before Cue Out | ends at Cue Out | | |
| 5 | On a FLAC: seek well behind Cue Out | plays to the end of its file | | |
| 6 | Pause and resume a FLAC before Cue Out | ends at Cue Out | | |
| 7 | Manual, and let one reach Cue Out | the deck ends and nothing starts by itself; Start Next works | | |
| 8 | Skip and Start Next during such a Track | as before, one advance each | | |
| 9 | One natural top of the hour, weather or road announcement, and syndicated item | as before, complete | | |
| 10 | Leave it on for a day | no dead air, no cut ending, no unexpected Monitoring warning, no failed service | | |

Tests 9 and 10 need nothing artificial.

```bash
journalctl -u isadoraair-engine --since '1 hour ago' --no-pager | grep -E 'Cue Out at|to the end of its file'
```

```bash
(cd /opt/isadoraair && PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from django.utils import timezone as z; from library.models import PlayEventSegment; [print(z.localtime(s.ended_at).strftime("%H:%M:%S"), "play", s.play_event_id, "deck", s.deck_slot, round(s.confirmed_duration_seconds, 1), s.termination_reason) for s in reversed(PlayEventSegment.objects.filter(ended_at__isnull=False).order_by("-ended_at")[:20])]')
```

Do not reanalyze the whole library for this release.

## 5. Rollback

**To play every Track to the end of its file again**, remove the switch. This must print `0`:

```bash
sed -i '/^PLAYOUT_CUE_OUT_ENABLED=/d' /opt/isadoraair/.env; grep -c '^PLAYOUT_CUE_OUT_ENABLED' /opt/isadoraair/.env
```

Then restart the engine from the Monitoring page. The state command must print `False PLAYING`. No cue point, waveform or
file changes in either direction.

**Updates go forward only.** If the job stops, follow what the Update Center reports. Do not check out r0176 by hand. A fault
that remains with the switch off needs a separately authorized corrective release.
