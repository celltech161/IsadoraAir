# r0194: proposed station acceptance

After the update (web, engine and encoder restart: the program and the streams each stop for some seconds; choose a quiet moment):

1. Monitoring shows **Capture Audio Gap** beside the release, if diagnostics are on. After 20 minutes the text beside it
   says 20 minutes. "Encoders: no telemetry" means that they were not restarted since diagnostics were switched
   on; it says nothing about the streams.
2. The history is in RAM and bounded:

   ```bash
   findmnt -T /run/isadoraair/audio-gap-history -no FSTYPE; du -sh /run/isadoraair/audio-gap-history
   ```

3. Press the button once, from a phone if possible. The capture is listed at once, and complete after about a minute.
   Add a note, download it, open `summary.txt`, delete it.
   **Then the streams, with diagnostics on and the encoders started since:** listen to the HD and to the SD stream for ten
   minutes each, in continuous music, and to FM for comparison. Any repeated skipping: switch diagnostics off, restart the
   encoders, report it. Press the button once while listening to a stream; it must not be audible.
4. Listen to an hour with short announcements, jingles and hour change, or compare an Aircheck: transitions are those of
   r0193.
5. Look at the silences that hour:

   ```bash
   tail -n 20 /var/lib/isadoraair/audio-gaps/silence-events.jsonl
   ```

   `within_item` lines in quiet music are expected.
6. During the next nightly backup, or by Run Backup Now, open some pages: none should say "briefly unavailable".
7. Leave automatic captures off until a week of history shows no false trigger; then decide.

With diagnostics off: no button, no history folder content, no silence log growth.
