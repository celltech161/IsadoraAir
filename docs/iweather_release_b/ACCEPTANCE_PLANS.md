# iWeather Release B: station acceptance plans

For use after a release has been prepared, published and installed under separate authorization. Neither plan needs
severe weather. Do not create artificial alerts on the air.

Before either plan, record: installed release, Weather Health (all lines), enabled `wx-*` timers, the three native
Tracks or Track 51519 (ID, path, category, ready2air, length), and the selected settings.

## KOGR (GW3000, native products)

| # | Do | Accept when |
|---|---|---|
| K0 | **Before the update:** check that Station Info has the call letters KOGR-LP. Save the gateway's passkey with the command in `docs/IWEATHER_OBSERVATIONS.md`, "The gateway's passkey" | the command reports the length of the saved passkey; `iweather.json` is mode 0640 |
| K1 | Open Weather Configuration without saving | name, frequency and locality are KOGR's own; source "Not chosen yet"; products "As before" |
| K2 | Wait for one run of each product | same wording as before the update, Claira and Max by schedule, same signoff |
| K3 | Check Tracks 37635, 37636, 37637 | same IDs and paths, ready2air, waveform and markers present; D4-P only for WxTemp, WxObs, WxForecast |
| K4 | Select GW3000, set the three products On, save | Observation Source "current"; RadioText lines unchanged in form |
| K5 | Add the gateway's fixed LAN address to `iweather.json` as `allowed_networks` | reports continue (age stays under a minute); no refusal shown |
| K6 | In a quiet hour, change one character of the passkey in the file for 20 minutes, then restore it | reports are refused and the reason is shown; after 15 minutes conditions are left out, RadioText is emptied, the temperature product gives the forecast (with the fallback of K10 on: NWS conditions with their own place instead); NWS alert polling keeps its 5-minute rhythm; all recovers by itself |
| K7 | Listen to a three-day forecast on a day with a "chance of" in one period only | precipitation is mentioned in that period only |
| K8 | Review one day of Weather Health e-mail | no message per poll; nothing for healthy or disabled features |
| K9 | Compare one day of `wx-*` journals with the day before | no failed runs; some runs "already says this; it stays" |
| K10 | Optional: set an NWS observation station and its locality, turn on the fallback, then repeat K6 | Weather Health goes from "stands by" to "in use instead of the gateway" to "recovered"; announcements and RadioText name the other place |

K6 stops live conditions for a short time: agree on the hour first. End it by restoring the file. Release recovery is
forward only: correct a fault on the installed release, or with a new release.

## WRJE (no equipment, KSTJ)

WRJE was not accessed for this work. Its native iWeather NWS alerts are **already installed and stay in service**: this
plan adds observations to a working station and must not repeat the alert cutover. What is said here about its state comes
from the operator; confirm it in W1.

Its forecast producer stays as it is. Track 51519 (`Weather/wrje_weather_report.mp3`) keeps its ID, path, category,
rotations and schedule. Its audio, file time and length change with each new forecast, which is normal. Native forecasts
are a later phase: keep **Three-day forecast** and **Current conditions and one-day forecast** off.

| # | Do | Accept when |
|---|---|---|
| W1 | Record: alert areas and their order, alert types, reminder interval, beep, enabled timers, last complete alert poll, Track 51519. Run `provision_iweather.py` without `--apply` | alerts are on and polled for every configured area; the tool's list agrees with what is known of the station |
| W2 | Only for lines that are not `ok` and matter here: apply the named step, then run the tool again | explained or `ok`; no timer changed between enabled and disabled; alert polls went on |
| W3 | Compare the alert settings and the first polls after the update with W1 | identical settings; polls succeed; no announcement repeated because of the update |
| W4 | In the Admin: choose "No observations" | Weather Health shows observations and the three products as disabled; the alert lines are unchanged |
| W5 | Find KSTJ with *Find or check an NWS station*, use it, select the NWS source | the observation agrees with the station's page at the NWS; age under 90 minutes |
| W6 | Leave it for 24 hours | Observation Source stays current through missing fields and late reports; alert polls were never delayed |
| W7 | Set name, frequency, locality and Dedication Dave; read *How it sounds* | WRJE's words only; nothing of KOGR's was filled in |
| W8 | Only if the temperature product is wanted: set `--limits`, turn it On, `--enable temperature` | no engine underrun during a synthesis; compare CPU with the recorded Kokoro figures |
| W9 | At the next natural alert or reminder | announced as before the update; with W8, the temperature announcement takes up the reminder |
| W10 | Check Track 51519 | same ID, path, category, rotations and schedule as in W1, ready to air, and a current forecast; a different length is expected |

W5 to W8 are optional. Undo a step with its setting: "No observations", or the product off and its category out of the
rotations. Do not disable the alert timer to undo observations: the two are independent. Release recovery is forward
only.
