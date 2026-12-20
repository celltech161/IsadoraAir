# iWeather Release C: engineering report

iWeather supplements independent EAS equipment. It is not a replacement for certified EAS infrastructure.

## Result

Corrected candidate, ready for targeted re-review. Not merged, not numbered, not installed anywhere. No production
service, configuration or checkout was changed (journals, unit files, monitoring records and Weather diagnostics on
KOGR were read), and WRJE was not accessed.

| Item | Outcome |
|---|---|
| C1 Unified administration | Weather configuration now has both source switches and both statuses on one page. |
| C2 Independent sources | A source that cannot be read no longer blocks the other one. |
| C3 AMBER expiry and outage | Expiry is applied wherever AMBER wording is used; a failing IPAWS poll shows in Weather Health. |
| C4 Forecast music bed | Optional, off by default, the two forecast recordings only, one FFmpeg pass. |
| C5 Regeneration and reuse | Two buttons in the admin; reuse identity includes the bed. |
| R1 Release B import regression | The weather jobs find the application from their own location. |

Base: canonical main `b09efd1a7f7b5275f02c7fccc19070795ffe40e8` (r0167 published). The first version of these documents gave a
wrong full SHA here: the characters after `b09efd1` had not been read from git.

## Corrections after the review of `cbd4a1c`

| Item | Correction |
|---|---|
| B1 NWS switch | Temperature reminder, FX Cart beep, urgent announcement, routine forecast wording and the poller's text files all honor it, whatever snapshot is left on disk; the engine also refuses a published announcement from a switched-off source. Switching it off marks routine audio that carries alert words for re-rendering. |
| B2 AMBER expiry | The wording record keeps the earliest AMBER expiry. Past it, the recording is rendered again even if the snapshot is missing or malformed. Switching AMBER off does the same without needing IPAWS. |
| B3 Render lock | A lock that cannot be opened or taken stops the render, keeps the published recording and reports it. |
| AMBER Health | Absent, unreadable or future-dated poll status says it cannot be told; stale or failing says alerts are not being seen. |
| Music bed Health | One check and one status record each for WxObs and WxForecast. |

## Release B regression: the weather jobs could not start

`current_temp.py` and `wx_forecast.py` import `lib/conditions.py`, which imports `isadoraair`, before anything had
put the application root on the path. All five announcement units failed with `ModuleNotFoundError` from
2026-12-19 08:45 (127 failures in KOGR's journals by 2026-12-20). The test runner always has the root on the path,
so the tests passed. In this candidate, before the fix, the real admin regeneration failed the same way.

- **Fix:** `lib/conditions.py`, `current_temp.py`, `wx_forecast.py` and `update_local_wx_data.py` set the root from
  their own location. The last one worked only because of its import order.
- **Audit:** every script and library under `weather_ingest` is now loaded first and alone by the new test.
- **Test:** `weather_ingest/tests/test_standalone_entry_points.py` runs the jobs as their units do: a new interpreter,
  a virtualenv without Django, no `PYTHONPATH`, the unit's working directory, a copy of the application elsewhere.
  Django's commands and the speech command are stand-ins. It failed on the unfixed code.

### Health and notifications during the incident

- Old audio was "degraded". The diagnostics footer counts only "needs attention", so it said nothing needed attention.
- Weather Health went ok to warning at 2026-12-19 09:00, naming only the temperature recording, and stayed there
  until 10:01 the next day. Monitoring sends only on a change of status, so the forecasts going stale added nothing.
- Notifications were enabled, with one recipient, and no delivery failure was recorded, so one warning email was
  very likely sent. A successful send is not logged: check the inbox to confirm it.
- The jobs sent nothing themselves: the import fails before they can. No monitoring check watches their units.

**Changed:** a switched-on routine product two hours past its freshness threshold is now "needs attention", which
monitoring sends as critical (temperature 2 h 30 min, one-day forecast 5 h, three-day 6 h). The command also counts
degraded items. A product that is meant to be idle should be switched off in Weather Configuration.

Not changed, and still true: if Weather Health is already critical for another reason, or the notification cooldown
is set near two hours or more, the escalation may send no second email.

## Migrations and restarts

| | |
|---|---|
| `weather.0012_weatherconfig_nws_alerts_enabled` | adds `nws_alerts_enabled`, default on |
| `weather.0013_weatherconfig_forecast_music_bed` | adds the bed's switch (off), path (empty) and gain (-13 dB) |

Both only add columns. No stored value is rewritten, so disabled states and settings carry over.

**Restarts needed: `isadoraair-gunicorn`, `isadoraair-engine`, `isadoraair-monitoring`.**

- **Engine: required.** `isadoraair/wx_alert_state.py` decides at air time whether a published alert announcement may
  play, and the engine holds the old copy in memory. Left running, it would keep refusing a published announcement
  whenever either source cannot be read, which is what C2 removes. Schedule it like any engine restart: it
  interrupts audio briefly.
- Gunicorn: model, admin, forms and the new views. A manual regeneration in progress dies with a Gunicorn restart
  (it runs in Gunicorn's service group); the recording on disk is unaffected.
- Monitoring: it imports the changed Weather Health checks.
- The `weather_ingest` scripts are started fresh by their timers. No unit, timer, dependency or static file changed.

## Intentional behavior changes

1. A missing or malformed NWS or AMBER snapshot no longer stops announcements from the other source, and no longer
   makes the engine refuse the published announcement. Tests that asserted the old blocking rule were rewritten.
2. A source that is switched off counts as empty whatever its last snapshot file still holds. The alert coordinator
   applies this at its next run, after the next poll (the admin says within about 5 minutes), and records it for the
   engine.
3. A forecast drops AMBER wording that has expired, or that has no expiry. Before, it spoke whatever the last
   snapshot held.
4. A forecast recording that spoke AMBER wording is rendered again when that wording expires or changes.
5. Weather Health reports degraded when the AMBER poll has failed for 15 minutes or more, or has not run for longer
   than 15 minutes (or three polling intervals, if that is more).
6. A forecast that is already being rendered is not rendered a second time alongside it: a timer's run waits up to
   2 minutes for the lock, then does nothing.
7. A forecast is not rendered if the lock cannot be established, for instance with the data directory missing.
8. A switched-off NWS source removes NWS wording everywhere, even while NWS cannot be reached.
9. A switched-on routine product long past fresh is critical in monitoring, where it was a warning.

With the bed off, the forecast is encoded exactly as before and its reuse identity is unchanged.

## Source expiry and outage policy

| Situation | NWS | AMBER-family |
|---|---|---|
| Source answers with nothing | authoritative: alerts are withdrawn | the same |
| Source unreachable | poller keeps its last records, each to its own end | the same |
| Snapshot missing or malformed | adds nothing, withdraws nothing; already published items stand to their own deadline | the same |
| End time | the NWS validity times (description and reminder may end separately) | the CAP `expires` |
| No end time | excluded from announcements | excluded from announcements and forecasts |
| Source switched off | nothing announced, reminded, beeped or worded | the same, apart from no beep or alert text |

Trade-offs to accept:

- During an outage a cancellation cannot be seen. An alert may be repeated until its stated expiry.
- While a source's snapshot is unreadable, what already aired from it is not re-reminded. A pending, not yet aired
  item is kept until its deadline.
- When a source first appears, or first reappears with no announced history, what it holds sets its baseline.
- If re-rendering a forecast fails, the last good recording stays on air, which may still carry AMBER wording that has
  since expired. It is retried at the next poll and reported.
- The beep follows the NWS switch at its next run; current temperature at its next announcement.
- Switching NWS back on during an NWS outage restores alert words at the next successful poll, not before: records
  composed while it was off carry no text.
- No cross-poll identity ledger was added, and malformed CAP sequences were not formally verified.

## Music bed

| | |
|---|---|
| Applies to | WxObs (one-day, "short") and WxForecast (three-day). Nothing else, and not WRJE's legacy hourly. |
| Timing | bed at 0 s, voice at 1 s, fade over 3 s after the voice ends, end. 40 s of speech gives about 44 s. |
| Gain | -40 to +6 dB relative to the file (0 is unity), default -13. Voice keeps its per-voice calibration. |
| Short bed | repeated with a 2 s crossfade; at least 10 s long |
| Processing | one FFmpeg pass with the usual peak limiter on the final mix; 44.1 kHz stereo FLAC; no normalization |
| Failure | voice-only recording is published, Weather Health says why, and later runs try the bed again |
| Reuse | switch, gain, mixing version, and the file's size, mtime, ctime and inode. No content hashing. |

The bed lies under everything in those two recordings, including NWS or AMBER wording a forecast appends
(confirmed by the operator). Urgent announcements (WxAlert) are voice only.

`processors/usd239min.py` was read for its mixing approach and not modified.

## Cue markers and the outro

Measured with D4-P on the published mix (speech 39.6 s plus the 1 s lead-in; default next-start threshold -26 dB):

| Recording | Duration | Cue in | Next start |
|---|---|---|---|
| voice only | 40.58 s | 1.07 s | 40.38 s |
| mixed, long bed | 43.58 s | 0.52 s | 40.38 s |
| mixed, 15 s bed looped | 43.58 s | 0.00 s | 40.38 s |

Nothing is cut off: the engine starts the next item on the other deck and lets this one play to its end. But **at the
default threshold the next item starts as the speech ends**, so the 3 s outro is heard underneath it, not alone.

A Category's next-start threshold override moves this. With the long bed:

| Threshold | -32 dB | -38 dB | -44 dB | -50 dB |
|---|---|---|---|---|
| Next start (of 43.58 s) | 40.83 | 41.68 | 42.53 | 42.73 |

These depend on the bed's material and gain. The override applies at the next publication. This candidate changes no
Category setting. Operator decision: keep the current settings, audition a bed after installation, then consider
-44 dB.

## Manual regeneration

"Regenerate Short Forecast" and "Regenerate Three-Day Forecast" start `wx_forecast.py --manual` as a detached, niced
process with a 10 minute limit; no new worker or timer. It uses the saved settings, renders even if nothing changed,
takes the same render lock and guarded publication as the timers, and shows progress with a link to the Track page.
It refuses a product that is turned off or already rendering. It does not put anything on air, enable a product,
install a timer or change a rotation.

## Qualification

All on the isolated runner and its disposable database, on the corrected code.

| Run | Result |
|---|---|
| `weather` | 497 tests, OK |
| `weather_ingest.tests`, including the standalone tests | 609 tests, OK |
| Library publication, analysis, D4-P, cue markers, FX, alert playout, GStreamer, continuity; road conditions | 961 tests, OK |
| `monitoring` | 624 tests, 4 errors, see below |
| Update Center contracts (r0163 to r0167), planner, manifest, provisioning, runtime and env modules | 297 tests, 1 failure, see below |
| `makemigrations --check` | no changes |

The 4 monitoring errors (`test_validation_service_check`: a browser binary and `systemd-run` are not available inside
the sandbox) and the failure in `test_env_config` (a real systemd round trip) happen identically on unmodified
`b09efd1`. The full suite was not run; it is left for release preparation.

**One real regeneration, end to end**, in a throwaway copy: the admin POST (refused without its CSRF token), the
detached subprocess, Kokoro synthesis, mixing with a synthetic bed, guarded publication, D4-P, and the Track page.

| | Short | Three-day |
|---|---|---|
| States | queued, rendering, mixing, publishing, done | the same |
| Time | 8.4 s | 9.4 s |
| Result | 12.10 s, 44.1 kHz stereo FLAC, trusted waveform, Track page 200 | 15.84 s, the same |

The current-temperature and both forecast jobs then ran by their unit command lines with no `PYTHONPATH` and exited 0.
Differences from a station: the speech launcher and Kokoro runtime and model paths pointed into the copy, shim
virtualenv interpreters, a disposable database, a cached fictional forecast, no network.

The admin page was also rendered by the real Django admin and driven in headless Chromium with the server endpoints
stubbed: both switches and statuses, the bed section, the file picker and the regenerate button. No page errors.

## Performance

Encode and mix, niced, median of three, on this station's host (i7-8700). The speech is a published forecast with its
lead-in removed, converted to 24 kHz mono; the long bed is a 274 s library song (a copy).

| Speech | Output | Wall | CPU | Peak memory |
|---|---|---|---|---|
| 40 s | voice only | 0.10 s | 0.15 s | 58 MB |
| 40 s | mixed, long bed | 0.12 s | 0.24 s | 62 MB |
| 40 s | mixed, 15 s bed looped | 0.15 s | 0.29 s | 74 MB |
| 160 s | voice only | 0.26 s | 0.44 s | 58 MB |
| 160 s | mixed, long bed | 0.30 s | 0.78 s | 62 MB |
| 160 s | mixed, 15 s bed looped | 0.47 s | 0.95 s | 105 MB |

- Publication with D4-P analysis, in the test sandbox: 0.17-0.28 s at about 40 s of audio, 0.28-0.36 s at about 160 s.
  Production disk and database will differ somewhat.
- TTS, read from production journals of 2026-12-19 (not re-run): 10-12 s for the one-day forecast, 17-19 s for the
  three-day. Whole runs take about 12-25 s wall clock.
- So the bed adds well under a second to a run that speech synthesis dominates. Not measured on a 4-core i5.

## Known limitations

See the trade-offs above, plus:

- A failed bed leaves the reuse identity unsatisfied, so each scheduled run renders (and synthesizes) again until the
  bed is fixed or turned off.
- The first run after the upgrade has no record of AMBER wording in an existing recording; it is tracked from the
  next render.
- AMBER entries without an expiry are still counted in Weather Health although they are not spoken.

## KOGR acceptance plan

Operator installs through Update Center once released. No artificial alerts.

1. Both migrations applied; Gunicorn, Engine and Monitoring restarted; audio playing.
2. Weather configuration shows both switches On with sensible status for each; Weather Health has no new items.
3. Press each Regenerate button with the bed off; each finishes "Done" and its Track page shows the same Track.
4. Choose a bed, enable it, regenerate the short forecast, listen to the recording: intro, balance, outro.
5. Let it air once in rotation and listen to the transition into the next item; consider -44 dB.
6. Point the bed at a missing file path only if wanted as a test: regeneration should publish voice only and say why.
7. At the next real alert, confirm the announcement, reminders, beep and alert text as before.
8. Remove the temporary drop-ins, below.

### Removing the temporary `PYTHONPATH` drop-ins

While they are in place a station run does not exercise the import fix. So remove them once steps 1 to 7 are done,
and then check each job. Operator commands:

```bash
sudo rm /etc/systemd/system/{wx-current-temp,wx-forecast-1day-day,wx-forecast-1day-night,wx-forecast-3day-day,wx-forecast-3day-night}.service.d/90-iweather-import-path.conf
```

```bash
sudo systemctl daemon-reload
```

```bash
sudo systemctl start wx-current-temp wx-forecast-1day-day wx-forecast-3day-day
```

```bash
journalctl --since "-5 min" -u 'wx-current-temp' -u 'wx-forecast-*' --no-pager
```

Each run ends without a traceback. The night units run the same scripts; check them after their next timer. To back
out, put the two lines `[Service]` and `Environment=PYTHONPATH=/opt/isadoraair` back in each file and reload.

## WRJE acceptance plan

Separately authorized; not part of this work. WRJE runs the same r0167 code, so any announcement unit it runs from
these two scripts is likely failing now. It was not checked.

1. Same install and restart checks. The legacy hourly product is unaffected.
2. Confirm which alert sources are meant to be on; set the switches once and check they stay after a reboot.
3. Regenerate only products that are turned on there; enable nothing for the sake of the test.
4. The bed is optional; leave it off unless wanted.

## Decisions for the operator

1. **Which bed and gain.** Start at -13 dB and judge by ear.
2. **When to take the Engine restart.**
