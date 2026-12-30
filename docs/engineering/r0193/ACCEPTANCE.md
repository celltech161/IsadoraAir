# r0193 — Station acceptance (draft for the release guide)

The update restarts Gunicorn and the audio engine. The engine restart interrupts the program for some seconds: choose a quiet moment.

## Before the update

1. **Decide whether to run the audio-gap diagnostics.** They are off by default and start only with a restart, so this update is the occasion. It is the operator's
   choice. If yes: Administration → Hardware → Audio Pipeline → tick *Enable audio-gap diagnostics* and save. Nothing changes until the restart.
   - Cost: about 6 % of one processor core; no disk writes.
   - The update does not restart the encoders. Their part (whether the encoder's clock advanced) needs `isadoraair-encoders` restarted too, which interrupts the
     streams. The other points work without it.
2. Note the installed release and that the last backup succeeded.

## After the update

1. The engine runs and the program is heard. If the diagnostics were chosen, this file grows:

   ```bash
   ls -l /run/isadoraair/audio_gap_diagnostics.jsonl
   ```

2. Start an Aircheck and record **at least one hour** of ordinary programming. Choose an hour that contains:

   | Hand-over | Listen for |
   |---|---|
   | a short announcement, then a jingle, then a song | no pause; the last word is complete |
   | a recording that ends abruptly, then anything | its last sound is complete, and the next follows at once |
   | song to song with a fade | sounds as before |
   | the change of the hour | one start, no pause |

3. In the engine log each of these has one `Trigger:` line before the next item's `Prepared` line, and no item starts twice.
4. Pauses under about 50 ms cannot be judged from an Aircheck; it is a compressed recording.
5. When a song's end still overlaps a short item, the item after it is heard about 0.4 s late. That is expected: both decks are in use.

Accept if no hand-over with a free deck has an audible pause or a cut ending. Nothing needs to be scheduled or changed for the test.

## If a gap is heard

Do this first; the ring holds less than five minutes. **Restart nothing before it.**

```bash
D=~/audio-gap-$(date +%Y%m%d-%H%M%S); mkdir -p "$D" && cp -p /run/isadoraair/audio_gap_diagnostics.jsonl* /run/isadoraair/post_stereotool_audio.json "$D"/; ls -l "$D"
```

Then note the time to the second, FM or stream, and what was heard. Keep the Aircheck. To read the ring (while it still holds the time):

```bash
cd /opt/isadoraair && venv/bin/python manage.py analyze_audio_gap "YYYY-MM-DD HH:MM:SS" --window 30
```

A stream is heard later than it is sent: search from two minutes before the time noted. "No transport-level discontinuity" does not mean that no gap was heard.

## Afterwards

To switch the diagnostics off, clear the tick; it takes effect with the next engine restart.
