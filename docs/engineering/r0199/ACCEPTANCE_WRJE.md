# Acceptance at WRJE

For the operator, after the numbered release is installed from the Update Center. This is an engineering draft; the release will have its own installation guide
with the authorized commit, tree, manifest and plan. KOGR has [its own](ACCEPTANCE_KOGR.md).

The older computer and the mechanical disk make pages and reads slower. Slowness alone is no fault.

## 1. Before

* Choose a quiet moment. **The audio engine restarts** (the program stops for some seconds) **and so do the encoders** (the HD and SD streams drop and come
  back by themselves; players may have to reconnect). No live show, no Remote DJ, no upload, rip or import.
* The last backup succeeded and is not older than a day. Do not stop the analyzer or the backup timer; the update holds them itself.
* **Audio-gap diagnostics are off** (*Hardware*, *Audio Pipeline*), and stay off until part 3.
* Write down how many Tracks have each weight, and the promotion mode. This only reads:

```bash
cd /opt/isadoraair && PYTHONDONTWRITEBYTECODE=1 PGOPTIONS='-c default_transaction_read_only=on' ./venv/bin/python -B manage.py shell -v 0 -c 'from django.db.models import Count; from library.models import *; print(*Track.objects.values_list("rotation_weight").annotate(n=Count("pk")).order_by("rotation_weight"), RotationPolicy.load_or_default().promotion)' | tee ~/r0199-weights-before.txt
```

* One migration changes a default value, which the Update Center does not call additive by itself. The release comes with a reviewed authorization for it. If the
  Update Center still asks you to approve a migration by hand, do not; stop and report.

## 2. The update

1. The commit, tree and manifest are the authorized ones; `showmigrations library` ends with `[X]` for 0127, 0128 and 0129.
2. Gunicorn, the engine and the encoders have new process numbers. The other services have not.
3. **FM:** the program is on the air, the Console moves, the engine is in Auto.
4. **HD and SD:** both are connected within a minute or two. Listen to each for a few minutes.
5. Monitoring is OK. *AirTap Audio* and *Encoder Stream Health* are green within three minutes, and still green ten minutes later.
6. Run the command above again: the numbers are the same, except for Tracks that came in meanwhile, and so is the promotion mode.
7. An uploaded test song gets weight 2. Delete it again.

## 3. Audio-gap diagnostics, only if you decide to turn them on

They need another restart of the engine and the encoders, so this is a step of its own, on another day if you like.

1. Turn them on in *Audio Pipeline*, and restart both services at a quiet moment.
2. *AirTap Audio* and *Encoder Stream Health* are green after three minutes. Look again after 10 minutes, after an hour and on the next day. **Unknown would
   mean that the correction does not hold here:** turn diagnostics off, restart the encoders and report it with the time.
3. Listen to the HD and SD stream, one after the other, and press **Capture Audio Gap** during each. Neither may skip. The capture becomes complete.
4. This line should not appear in the encoder log, or be followed by one that says it works again:

```bash
journalctl -u isadoraair-encoders --since today --no-pager | grep -i "could not be written"
```

## 4. ISRC

1. Preview a few Tracks. It reads tags only, and changes nothing. On this disk, begin with 50, away from uploads and the nightly work, and go up if playout stays undisturbed:

```bash
cd /opt/isadoraair && ionice -c3 nice ./venv/bin/python -B manage.py backfill_isrc --limit 50
```

2. Read the counts and the conflicts. A conflict stays as it is; you decide about it in Django Admin.
3. **Filling them in is a separate decision.** The same command with `--apply` fills only empty codes. It can be repeated.
4. A new upload of a song that carries an ISRC shows it in Django Admin, Tracks.

## 5. Sound card controls

**Do not try this on the card that is on the air.** Open its page only to look: read-only entries have no field. With another card, change one harmless level, save, and compare with
`amixer -c CARD`. A control that the card refuses is named on the page. An entry noted as *could not be confirmed that it can be changed* is shown only;
if all are, tell us the card and the output of `amixer -c CARD contents`.

## 6. The pages

* **Console, Coming Up:** *Wt.* shows each Track's weight, *New* an icon only where new music was preferred. Hours that were built before the update have none.
  Look on a phone as well.
* **Track Detail,** File Info: the bitrate of an MP3, an M4A and a FLAC file. A file that is missing says so.
* **Monitoring:** the next *Hour log selection needs attention* names the rotation, slot, category and reason. Older events look as before.
* **Two or three hours** built after the update are full and land as usual.

## 7. New music

Note the mode before the update. The update changes neither the mode nor an enrollment. *New Music Performance* lists the same Tracks as before.

Hybrid is there to choose, and nobody has to. If you choose it, the next built hour uses it. After a day or two, *New* shows targets, and scales where nobody was owed a play; the report shows
*Target reached, weighted preference continues* for a Track that aired often enough. *Off*, or the former mode, ends it in the same way.

## 8. The next morning

The nightly backup succeeded, the Update Center shows no held work, and both encoder checks are still green.
