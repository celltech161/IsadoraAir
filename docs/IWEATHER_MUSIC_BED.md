# iWeather: the forecast music bed

The bed is one audio file under the one-day (WxObs) and three-day (WxForecast) forecasts. It starts one second before
the voice, plays under the speech at the configured gain (default -13 dB; 0 is the file's own level), and fades out over
three seconds after it. WxTemp, urgent WxAlert announcements and beeps never get one. If the file cannot be used the
forecast is voice only and Weather Setup Status says why.

## Choosing a file

Weather Configuration, **Forecast Music Bed**:

* **Upload** — drag an audio file onto the zone, or press **Upload file…**. MP3, MP2, FLAC, WAV, M4A, ALAC, OGG or AIFF;
  at least 10 seconds; up to 200 MB. The file is checked (it must decode as audio) and stored; the path then fills in.
  **It is saved only when you Save the page.** Nothing about the forecasts changes before that.
* **Browse Server** — pick a file already on the server (the FX Cart folder, which includes uploaded beds, or the music
  library).
* Or type a path. The enable box, gain and the Regenerate buttons are unchanged. After a change, **Regenerate** the
  recordings to hear it now; otherwise the next scheduled render does.

## Where uploads are kept

`/srv/isadoraair/carts/weather-beds/`, beside the FX Carts. This is deliberate:

* the station's content backup and restore already include `carts/` (`deploy/backup_isadoraair.sh`,
  `deploy/restore/40-station-content.sh`), so uploaded beds are backed up and restored with no change to either;
* it is outside the music library, so an upload is never a Track, never in a rotation, and the library importer (which
  converts and replaces WAV files in the library) never touches it;
* it is already a permitted folder for the pickers.

Setting `WEATHER_MUSIC_BED_DIR` moves it, but then a backup of the new place is the station's own responsibility.
`provision_iweather.py --music-bed-dir` creates the folder owned by the service account; otherwise the first upload does.

## Safety

* Only users who may change Weather Configuration can upload, and the admin's CSRF check applies.
* A file name is reduced to a safe name inside that folder (no paths, no hidden names, a supported extension). A name
  already in use is never overwritten: the new file becomes `name (1).ext`, so a bed that is selected is never replaced
  under a render.
* The upload is written under a hidden temporary name, checked, and only then given its name. A refused or failed upload
  leaves nothing behind, and no setting changes.
* A path still has to be inside the FX Cart folder or the music library to be saved, exactly as before.

## If the file disappears or is replaced

A selected file that is missing or unreadable gives voice-only recordings, a Weather Health warning, and no error to the
announcer. A file replaced at the same path is noticed at the next render (its size and times are part of the
recording's identity), so the next recording uses the new music. Uploaded files are never deleted by iWeather; remove an
unused one from the server by hand.
