# iWeather Release B: engineering report

Observation providers, station identity and installation readiness. Engineering candidate on r0166. No release number is
assigned. Nothing here was installed, and no production configuration, database or service was changed. WRJE was not
accessed.

Companions: [REVIEW_GUIDE.md](REVIEW_GUIDE.md), [ACCEPTANCE_PLANS.md](ACCEPTANCE_PLANS.md),
[../IWEATHER_OBSERVATIONS.md](../IWEATHER_OBSERVATIONS.md), [../IWEATHER_PROVISIONING.md](../IWEATHER_PROVISIONING.md).

## Result

- A station selects the GW3000 gateway, an NWS station, or no observations. Forecasts and alerts work with any of them.
- KOGR needs no change after an update: same source, same products, same identity on the air.
- A new or other station never says KOGR's name, frequency or place.
- The forecast that repeated "A chance of rain after noon." was the NWS's own text. It is now corrected where the same
  forecast period contradicts it.
- Two exposures found in the audit are closed: the gateway's passkey is no longer stored, and the receiver can be
  restricted.

## Audit findings

**How the GW3000 supplies data.** It pushes an Ecowitt form post about every 16 seconds to Django, `POST /wx/gw3000`.
Nothing polls it. The receiver writes the latest report, a wind history and a smoothed wind. Units are US units. The
arrival time is the observation time. Wind is the 10-minute maximum, calibrated over a year at KOGR. Pressure is the
gateway's relative pressure. All of that behaviour is kept.

| Finding | Where it stood at r0166 | Now |
|---|---|---|
| The receiver took posts from anyone, over HTTP and through the HTTPS site | `weather/views.py`, `deploy/isadoraair.nginx`, `isadoraair-locations.conf` | refused unless the station uses a gateway; optional passkey and networks |
| The gateway's PASSKEY was written to `latest_weather.json` and `processed_weather.json` | `weather/services.py` | never stored |
| KOGR's contact address was in the NWS client identification of every installation | announcers, poller, discovery | product name, plus an optional station-local contact |
| "Weather data is incomplete or invalid." could go on the air when humidity or wind was missing | `current_temp.py` | removed; only the missing value is left out |
| A missing wind reading entered the history as zero | `weather/services.py` | not recorded |
| Old conditions stayed in announcements and RadioText after the gateway fell silent | announcers, poller | left out after 15 minutes |
| Station name, frequency and place were fixed text | `wx_forecast.py`, audio tags | settings |
| Announcer choice used the computer's time zone | `lib/voices.py` | Station Time |

Whether the receiver can be reached from the internet depends on the router, which was not examined or tested. The
configuration itself does not prevent it.

## Architecture

```
GW3000 post -> receiver -> stored report -> Gw3000Driver  \
api.weather.gov (5-minute poller) -------> NwsStationDriver > Observation -> announcers, RadioText, Weather Health
no observations -------------------------> (none)         /
```

`isadoraair/wx_observations.py` defines the one form. The field name fixes the unit, so drivers convert and readers do
not. An unreported value is absent, never zero. Values that failed the NWS's quality control, or that are not believable,
are dropped and named. Reported values are separate from `derived()` ones (dew point, feels-like). Source, station,
observation time and arrival time are kept.

A driver (`weather_ingest/lib/observation_providers.py`) has `refresh` for the poller and `read`, which never uses the
network. Another equipment type is one more driver and one more key. No library was added. Ecowitt libraries
such as `aioecowitt` bring their own listener, which would replace the working receiver, and METAR decoders are not
needed because the NWS API already answers with decoded values. This is a judgement from their purpose; none was trialled.

Alerts are processed before observations in every poll, so a slow station cannot delay them.

**Reused GW3000 code:** receiver path and files, wind smoothing, heat index, wind chill, dew point, pressure trend, sky
from the configured METAR stations, RadioText format. The working push path was adapted behind the interface, not
replaced. Duplicate copies of the calculations are now one.

## Settings

Migration `weather.0011` adds 13 columns and nothing else. The protected updater's classifier calls it additive. Unset
means "as before" on an upgraded station; a new station starts with no source, no identity and no products.

KOGR's words are filled in once, for a configuration that has KOGR's home county and forecast grid. The station-local
file `/etc/isadoraair/iweather.json` holds the passkey, allowed networks and NWS contact. It is outside Git, the
database, the Admin and ordinary backups. If it is damaged, the receiver refuses rather than opens.

## The repeated rain sentence

The stored NWS answer from KOGR, 2026-12-18 at 6 PM, has "A chance of rain after noon." at the start of eight consecutive
periods, nights included, with a probability of 0 or 1 percent in each. Association, reuse and assembly in iWeather were
correct. A leading "chance of" sentence is now dropped when all of these hold: the same period's probability is given and
under 15 percent, the text gives no percentage, and the sentence mentions no thunder, freezing rain, sleet, ice or
storm. Otherwise the NWS's text is kept. The recorded answer is the regression fixture.

## Weather Health

A new *Observation Source* line tells apart: not selected, intentionally none, not initialized, normal, temporary
failure, stale, invalid configuration. Outages become "needs attention" after 6 hours. Files and products a station does
not use are shown as disabled. E-mail and cooldown are the existing ones.

## Performance

- Unchanged words are not synthesized again for up to three hours.
- Routine products take turns. Alerts never wait for them.
- CPU limits are optional and per station, installed as systemd drop-ins. None is applied by default.
- An NWS station costs at most about six polls an hour, of one or two small requests each.

No synthesis or load was run for this work, because the engineering host is KOGR's production host. Worth measuring at
WRJE before its native products are used: speech of a three-day forecast under the limits while the analyzer runs, and
dedications requested at the same time. Dedications do not use the routine-speech turn.

## Intended differences at KOGR

1. After 15 minutes without a gateway report, conditions are left out, RadioText is emptied, and the temperature product
   gives the present part of the forecast.
2. The one-day product goes out with current conditions alone when no forecast is available. Before, it failed.
3. The pressure trend is left out until there are three hours of history. Before, it said "steady".
4. The temperature, forecast and RadioText now use one calculation, so they always agree.
   They differ from r0166 only where it rounded the apparent temperature twice: in some forecasts it is one degree
   different, and equal to the temperature announcement.
   RadioText now uses the rounded wind like the spoken text, so a gust between 2.5 and 3 mph shows its direction instead
   of "Light and Variable".
5. An alert whose only text is its headline loses any "by NWS (office)" ending, not only Topeka's.

## Limitations

- The temperature product's fallback needs a stored forecast. A station with no observations that makes no forecast
  product has none, so it should leave the temperature product off.
- Dedicated gain values exist for KOGR's voices only. Other voices use the existing fallback.
- The `amber-alert-poll` units have no template in this repository, so provisioning does not cover them (Release C).
- A routine product that the poller renders again for changed alert words is not under the CPU limits.
- `wx-*` units are not managed by the Update Center. Their new descriptions reach a station only through the
  provisioning tool; the change is cosmetic.
- NWS stations usually report no gust or rain, and a report without a direction is spoken as variable wind.
- The Admin pages were checked through the test client, not in a browser.

No BLOCKING issue is known. All of the above are NONBLOCKING. DEFERRED: more PWS brands, automatic failover, native WRJE
forecasts, AMBER provisioning.

## Decisions for the operator

1. **Temperature product without a temperature:** it gives the forecast for the present part of the day. The
   alternative is silence of the product, which would leave the old temperature on the air.
2. **KOGR's receiver:** set the passkey and the gateway's address, and consider the nginx rule in the provisioning
   document.
3. **NWS contact:** whether each station wants to give one.
4. **The passkey** was readable in the weather data directory and in anything copied from it. It only identifies the
   gateway to services it reports to. If it is also used for an Ecowitt account, consider whether that matters.
