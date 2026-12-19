# iWeather Release B: station acceptance plans

For use after a release has been prepared, published and installed under separate authorization. Neither plan needs
severe weather. Do not create artificial alerts on the air.

Before either plan, record: installed release, Weather Health (all lines), enabled `wx-*` timers, the three native
Tracks or Track 51519 (ID, path, category, ready2air, length), and the selected settings.

## KOGR (GW3000, native products)

| # | Do | Accept when |
|---|---|---|
| K1 | Open Weather Configuration without saving | name, frequency and locality are KOGR's own; source "Not chosen yet"; products "As before" |
| K2 | Wait for one run of each product | same wording as before the update, Claira and Max by schedule, same signoff |
| K3 | Check Tracks 37635, 37636, 37637 | same IDs and paths, ready2air, waveform and markers present; D4-P only for WxTemp, WxObs, WxForecast |
| K4 | Select GW3000, set the three products On, save | Observation Source "current"; RadioText lines unchanged in form |
| K5 | Create `iweather.json` with the gateway's passkey and address | reports continue (age stays under a minute); no refusal shown |
| K6 | In a quiet hour, change one character of the passkey in the file for 20 minutes, then restore it | reports are refused and the reason is shown; after 15 minutes conditions are left out, RadioText is emptied, the temperature product gives the forecast; NWS alert polling keeps its 5-minute rhythm; all recovers by itself |
| K7 | Listen to a three-day forecast on a day with a "chance of" in one period only | precipitation is mentioned in that period only |
| K8 | Review one day of Weather Health e-mail | no message per poll; nothing for healthy or disabled features |
| K9 | Compare one day of `wx-*` journals with the day before | no failed runs; some runs "already says this; it stays" |

K6 stops live conditions for a short time: agree on the hour first. Roll back by restoring the file. For the release,
use the rollback of its installation document.

## WRJE (no equipment, KSTJ)

WRJE was not accessed for this work. Its forecast producer, Track 51519
(`Weather/wrje_weather_report.mp3`), its category, scheduling and rotations stay as they are. Native forecasts are a later
phase: keep **Three-day forecast** and **Current conditions and one-day forecast** off.

| # | Do | Accept when |
|---|---|---|
| W1 | Run `provision_iweather.py` without `--apply` | its list agrees with what is known of the station: environment, units, data directory, updater path |
| W2 | Apply `--data-dir --venv --station-file --units`, then run it again | every line `ok` or explained; **no** timer became enabled |
| W3 | Correct the updater's `weather_root` by its own procedure | the updater line is gone |
| W4 | In the Admin: choose "No observations" | Weather Health shows observations and the three products as disabled, not unhealthy |
| W5 | Follow `docs/WRJE_IWEATHER_ALERT_CUTOVER.md` for alerts and 15-minute reminders, then `--enable alerts` | polls succeed for all three counties with none active |
| W6 | Find KSTJ with *Find or check an NWS station*, use it, select the NWS source | the observation agrees with the station's page at the NWS; age under 90 minutes |
| W7 | Leave it for 24 hours | Observation Source stays current through missing fields and late reports; alert polls were never delayed |
| W8 | Set name, frequency, locality and Dedication Dave; read *How it sounds* | WRJE's words only |
| W9 | Only if the temperature product is wanted: set `--limits`, turn it On, `--enable temperature` | no engine underrun during a synthesis; compare CPU with the recorded Kokoro figures |
| W10 | Check Track 51519 | identical to the record made before W1 |

Stop at W5 if only alerts are wanted: W6 to W9 are independent. Undo a step by disabling its timer
(`systemctl disable --now NAME.timer`) or choosing "No observations".
