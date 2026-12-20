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
source to make that explicit. iWeather never changes your selection. The only automatic substitute is the optional
fallback below, which is off unless you turn it on.

A value the source did not report is left out of the announcement. It is never spoken as zero, and it does not
suppress the other values. When nothing current exists, the conditions are left out and the RadioText lines are
emptied. The temperature announcement then gives, in this order, whatever is available:

1. the current temperature;
2. the forecast for the present part of the day (the stored one, or a new one if there is none);
3. "Current weather information is not available right now."

Alert reminders are added to each of them. An old temperature is not left on the air because nothing replaced it. If
speech or publication itself fails, the published audio stays, the failure is reported, and the next run tries again.

### Ecowitt GW3000 (KOGR)

The gateway pushes its reports. Nothing polls it. In the gateway's own page (*Weather Services*, *Customized*):
protocol **Ecowitt**, server = this computer, path `/wx/gw3000`, port 80, interval as you like (16 to 60 seconds).

An upgraded station already works. To finish its migration:

1. **Before the update:** save the gateway's passkey, see "The gateway's passkey" below.
2. Select the GW3000 as the observation source and save.
3. Recommended: restrict who may report, below.
4. Open Weather Health. *Observation Source* must say "current".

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

### The NWS station as a fallback for the gateway

Optional, off by default, and only for a station whose observation source is its GW3000. Set *NWS observation station*
to a nearby station, turn on *Use the NWS station while the gateway is silent*, and enter the *Locality of the fallback
station*.

- The gateway is preferred whenever it has a current report with a temperature.
- After 15 minutes without one, the NWS station's report is used, if that is current (90 minutes). The station is asked
  as soon as the gateway is 7.5 minutes late, so there is normally no gap.
- When the gateway reports again, it is used again from the next announcement and poll.
- All products and RadioText use the same source. Readings of the two are never mixed, and each has its own pressure
  history, so the pressure trend is left out until the source in use has three hours of it.
- If neither has a current report, the forecast and then the neutral sentence above apply.

While it is in use, the announcements name its place: "Currently in Salina it's ...", "In Salina, it's 43 degrees.", or
"at a nearby weather station" when the locality is blank. RadioText shows the locality, or the station's identifier if
the locality is longer than 12 characters: "KSLN: 43F | ...". NWS alerts do not depend on either source.

## The gateway's passkey

Every GW3000 sends a PASSKEY with each report. It is made by the gateway: there is nothing to choose, and no gateway
setting or firmware has to change. iWeather Release B can check it, but no longer stores it. Earlier releases stored it
in `latest_weather.json`, and the first report after the update overwrites that.

**So before installing Release B,** copy it on the station's own computer. This writes
`/etc/isadoraair/iweather.json` without showing the passkey, and does nothing if that file exists. The earlier release
ignores the file.

```bash
sudo python3 - <<'EOF'
import grp, json, os, pathlib, pwd, subprocess
REPORT = pathlib.Path("/var/lib/isadoraair/weather/latest_weather.json")      # WEATHER_DATA_DIR
TARGET = pathlib.Path("/etc/isadoraair/iweather.json")
key = json.loads(REPORT.read_text()).get("PASSKEY") or ""
if not key:
    raise SystemExit("There is no passkey in the stored report. Nothing was written.")
user = subprocess.run(["systemctl", "show", "-P", "User", "isadoraair-gunicorn.service"],
                      capture_output=True, text=True, check=True).stdout.strip()
group = pwd.getpwnam(user).pw_gid
handle = os.open(TARGET, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
os.fchown(handle, 0, group)
os.fchmod(handle, 0o640)
with os.fdopen(handle, "w") as out:
    json.dump({"gw3000": {"passkey": key}}, out, indent=2)
print(f"Saved a passkey of {len(key)} characters in {TARGET}, group {grp.getgrgid(group).gr_name}.")
EOF
```

**If Release B is already installed, or the station is new,** read it from the gateway's next report as it arrives at
this computer. This shows the passkey on the screen, so do it alone, and copy it into `iweather.json` by hand:

```bash
sudo timeout 120 tcpdump -l -i any -s 0 -A 'tcp dst port 80' 2>/dev/null | grep -m1 -o 'PASSKEY=[0-9A-Za-z]*'
```

Then add the gateway's LAN address as `allowed_networks`. Give the gateway a fixed address in the router first. The
address it uses now is the first field of:

```bash
sudo grep '/wx/gw3000' /var/log/nginx/access.log | tail -n 1
```

The passkey travels unencrypted on the local network and may be in older copies of the weather data directory. It
identifies the gateway; it is not a strong secret. That is why the address restriction is recommended with it, and the
nginx rule in the provisioning document as a second barrier.

## The station-local private file

`/etc/isadoraair/iweather.json` is optional. It holds what must not be in Git, the database, the Admin or logs.
Template: `deploy/iweather-station.example.json`.

| Setting | Meaning |
|---|---|
| `gw3000.passkey` | Only reports carrying this PASSKEY are accepted. The gateway makes it; see above. |
| `gw3000.allowed_networks` | Only these addresses or networks may report, e.g. the gateway's own address. |

Owner `root`, group = the application's account, mode `0640`. `deploy/provision_iweather.py --apply --station-file`
creates an empty one with those permissions. A change applies to the gateway receiver at once, without a restart.

**If the file exists but cannot be used, all gateway reports are refused** and Weather Health says which setting is
wrong. A typing mistake must not open the door. The values themselves are never shown.

**It is not in the ordinary backups.** Keep a copy where you keep the station's passwords. Without one, create it again:
both values can be obtained again as described above.

Both restrictions apply however the request arrives, HTTP or HTTPS. See "Closing the receiver to the internet" in the
provisioning document for the additional nginx rule.

## NWS contact

The NWS asks every client to identify itself. iWeather sends `IsadoraAir-iWeather/1.0`. *NWS contact e-mail* in Weather
Configuration (*Forecast*) adds an address to it, so that the NWS can write to the station instead of blocking it. It is
optional and blank by default. Use a public address of the station. It applies from the next poll.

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

KOGR's name, frequency and locality are filled in once, automatically, so its announcements do not change. That needs
both KOGR's call letters in Station Info and its home county and forecast grid. Any other station, and any that cannot be
told for certain, has neutral wording until its operator fills in the settings. Nothing is filled in where the operator
has already set any of the wording.

## Products

*Audio Products* turns each routine announcement on or off. "As before" appears only on an upgraded station that has
not chosen: its timers decide, as they did.

A product needs both: **On** here and its timer enabled on the computer.

> **Turning a product off does not take it off the air.** It only stops new audio. The last recording stays in the
> library, and rotations and playlists go on playing it, more and more out of date. Remove its category (`WxTemp`,
> `WxObs` or `WxForecast`) from every rotation and its track from every playlist. Saving the configuration names the
> rotations and playlists that still play it, and Weather Health repeats that until it is done.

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
| current. ... stands by | the fallback is on and not needed | nothing |
| current. It recovered ... ago after ... | an outage ended within the last day | nothing, unless it keeps happening |
| NWS station ... is in use ... instead of the gateway | the fallback works; the gateway does not | check the gateway |
| No observations from either source | gateway and fallback both fail; "needs attention" after 6 hours without the gateway | read both reasons given |
| no current observation for ... | stale; "needs attention" after 6 hours | read the reason given; check the gateway or the station's page at the NWS |
| station is not set correctly | configuration | correct the identifier |
| last refused gateway report: ... | the restrictions refuse the gateway | compare `iweather.json` with the gateway's passkey and address |

The temperature announcement's line says when it gives the forecast, and is degraded while it says that nothing is
available. Products that are off are shown as disabled, unless a rotation or playlist still plays their old audio. E-mail is sent by the existing Weather Health check with
its usual cooldown, not once per poll.

On the computer, `journalctl -u wx-update-local-data.service -n 50` shows the last polls and
`observation_status.json` in the weather data directory holds the last attempt, last success and failed stage.

## Going back

- **Source or wording:** change it back in the Admin. Nothing is deleted when you change the source.
- **Release:** releases only go forward. The Update Center does not return to an earlier one, and neither the checkout
  nor the migration may be reversed by hand. Correct a problem on the installed release: change the setting, turn the
  product off and take it out of the rotations, or disable its timer. If that is not enough, the correction is a new
  release.


## RadioText

The combined RadioText of [IWEATHER_RBDS_RADIOTEXT.md](IWEATHER_RBDS_RADIOTEXT.md) uses exactly this: the effective
provider's current observation, the fallback and its locality when the gateway cannot be used, and nothing when no
observation is current (the message is then skipped, or shows an alert). It adds no request and no value of its own.
