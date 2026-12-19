# iWeather: observations, station identity and products

Operator documentation (iWeather Release B). Installing the host side is in
[IWEATHER_PROVISIONING.md](IWEATHER_PROVISIONING.md). NWS and AMBER alerts are in
[WEATHER_ALERT_COMBINED.md](WEATHER_ALERT_COMBINED.md).

iWeather is best-effort supplemental information. It is not EAS equipment and does not replace it.

Four functions are separate. A failure of one does not stop the others:

| Function | Source | Needs observations? |
|---|---|---|
| NWS alerts | api.weather.gov | no |
| Forecasts | api.weather.gov | no; current conditions are left out when there are none |
| Observations | the source you select | - |
| AMBER-family alerts | IPAWS | no |

## Choose the observation source

Admin, **Weather Configuration**, *Observation Source*.

| Choice | For | Considered current for |
|---|---|---|
| Local weather station (Ecowitt GW3000 gateway) | a station with its own equipment | 15 minutes |
| NWS observation station | a station without equipment near a reporting airport | 90 minutes |
| No observations | neither | - |

"No observations" is a complete configuration, not a fault. A station upgraded from an earlier release shows
"Not chosen yet": it keeps using its gateway if one has reported there, and has no observations otherwise. Choose a
source to make that explicit. There is never an automatic switch from one source to another.

A value the source did not report is left out of the announcement. It is never spoken as zero, and it does not
suppress the other values. When nothing current exists, the conditions are left out, the RadioText lines are emptied,
and the temperature announcement gives the forecast for the present part of the day instead.

### Ecowitt GW3000 (KOGR)

The gateway pushes its reports. Nothing polls it. In the gateway's own page (*Weather Services*, *Customized*):
protocol **Ecowitt**, server = this computer, path `/wx/gw3000`, port 80, interval as you like (16 to 60 seconds).

An upgraded station already works. To finish its migration:

1. Select the GW3000 as the observation source and save.
2. Recommended: restrict who may report, below.
3. Open Weather Health. *Observation Source* must say "current".

Wind is the highest sustained speed and gust of the last 10 minutes, with a weighted average direction. Pressure is the
gateway's relative pressure (`baromrelin`), so calibrate it on the gateway. The pressure trend needs three hours of
history from the same source.

### NWS station (reference: WRJE, KSTJ)

1. *Find or check an NWS station* lists the stations for your forecast grid, nearest first. That page contacts the NWS
   only when you press a button there. Saving the configuration never does.
2. Press *Use this station*, or type the identifier yourself. What you configured is never replaced by a discovery.
3. Select *NWS observation station* as the source and save.

iWeather asks for a new report at most every 9 minutes, and not while the stored one is under 20 minutes old. If the
newest report has no temperature, the last 12 reports are searched for a current one that does. During an outage the
last report stays in use until it is 90 minutes old. Recovery is automatic.

## The station-local private file

`/etc/isadoraair/iweather.json` is optional. It holds what must not be in Git, the database, the Admin or logs.
Template: `deploy/iweather-station.example.json`.

| Setting | Meaning |
|---|---|
| `gw3000.passkey` | Only reports carrying this PASSKEY are accepted. It is shown as "PASSKEY" or "Station ID" by the gateway's custom upload page. |
| `gw3000.allowed_networks` | Only these addresses or networks may report, e.g. the gateway's own address. |
| `nws.contact` | An e-mail or web address added to iWeather's identification to the NWS. The NWS asks for an identification; a contact is optional. |

Owner `root`, group = the application's account, mode `0640`. `deploy/provision_iweather.py --apply --station-file`
creates an empty one with those permissions. A change applies at once to the gateway receiver and at the next poll to
the NWS identification. No restart is needed.

**If the file exists but cannot be used, all gateway reports are refused** and Weather Health says which setting is
wrong. A typing mistake must not open the door. The values themselves are never shown.

**It is not in the ordinary backups.** Keep a copy where you keep the station's passwords. Without one, create it again:
the passkey and address can be read from the gateway, and the contact is your own.

Both restrictions apply however the request arrives, HTTP or HTTPS. See "Closing the receiver to the internet" in the
provisioning document for the additional nginx rule.

## How the station sounds

*Station and On-Air Identity* and *Forecast*:

| Setting | Blank means |
|---|---|
| Spoken station name, Spoken frequency | not said |
| Locality | "Currently it's ..." instead of "Currently in (locality) it's ..." |
| Good morning/afternoon/evening | off. It is chosen when the forecast is recorded, up to three hours before it airs. |
| Forecast introduction | none |
| Forecast signoff | "For (name) (frequency), (announcer's signoff)" |
| Current conditions in the three-day forecast | - |

The introduction and signoff may contain `{station_name}`, `{frequency}`, `{locality}`, `{announcer}`,
`{announcer_signoff}` and `{time_of_day}`. This is plain substitution. Anything else in braces is refused when you save.
*How it sounds* shows the saved result.

Write names and numbers as they are spoken: "ninety-eight point five". The station's time zone is set once for all of
IsadoraAir under Station Time, and announcers, schedules and greetings use it. Voices and hours are under *Announcer
Voices*.

KOGR's name, frequency and locality are filled in once, automatically, so its announcements do not change. No other
station receives them.

## Products

*Audio Products* turns each routine announcement on or off. "As before" appears only on an upgraded station that has
not chosen: its timers decide, as they did.

A product needs both: **On** here and its timer enabled on the computer. Turning one off stops new audio. The last audio
stays in the library, so also take the category out of your rotations.

If a run would say exactly what is already published, the published file is kept and only confirmed. It is rendered
again after three hours at the latest.

## Weather Health

| Observation Source says | Meaning | Do |
|---|---|---|
| uses no observations, as selected | intentional | nothing |
| no source has been chosen | upgraded station without a gateway | choose one |
| selected, but nothing has been received yet | not initialized | GW3000: check its upload page. NWS: wait one poll (5 minutes) |
| current | normal | nothing |
| current. The last attempt failed ... | temporary failure | nothing |
| no current observation for ... | stale; "needs attention" after 6 hours | read the reason given; check the gateway or the station's page at the NWS |
| station is not set correctly | configuration | correct the identifier |
| last refused gateway report: ... | the restrictions refuse the gateway | compare `iweather.json` with the gateway's passkey and address |

Products that are off are shown as disabled, never as unhealthy. E-mail is sent by the existing Weather Health check with
its usual cooldown, not once per poll.

On the computer, `journalctl -u wx-update-local-data.service -n 50` shows the last polls and
`observation_status.json` in the weather data directory holds the last attempt, last success and failed stage.

## Going back

- **Source or wording:** change it back in the Admin. Nothing is deleted when you change the source.
- **Release:** the earlier release ignores the new settings and continues with the gateway, whose files are still
  written. A station on an NWS source has no current conditions under the earlier release. The passkey is no longer
  stored, and the earlier release does not need it. The earlier release does not apply the restrictions of
  `iweather.json`.
