# WRJE: installing iWeather Release D and moving RadioText (plan)

Prepared for the operator. Not done by the release, by Claude, or by an update. **WRJE is accessed only by the operator,
and each step needs its own authorization.** The release is installed only through the trusted Update Center, after it
has been published and accepted at KOGR.

## What WRJE has now

Buchanan MO (MOC021) home with Doniphan KS (KSC043) and Andrew MO (MOC003); NWS observation (KSTJ); persona Dedication
Dave; WxTemp every 15 minutes, WxObs and WxForecast hourly at :00 from one day-named timer each (the night-named timers
disabled); reminders every 15 minutes; beep every 5 minutes; music bed at -13 dB; native WxObs Track 52157; the legacy
Track 51519 retained; all 19 Weather slots reference WxObs position 2 after news; the legacy forecast and alert
services inactive. RadioText is an **interim static-only** arrangement.

## Before installing

1. Read [WRJE_UPDATER_WEATHER_ROOT.md](WRJE_UPDATER_WEATHER_ROOT.md) and decide when to do it. It is independent of this
   release and may be done before or after. It is written for WRJE's Phase D supervisor (protected runtime generation 16):
   it finds the active slot first and restarts only through `updater-bootstrapd.service`. It is the operator's, over SSH, and
   is not run by the release or by Claude.
2. Confirm the hourly override files exist on both day-named timers
   ([IWEATHER_PROVISIONING.md](../IWEATHER_PROVISIONING.md), "One timer for every hour"), and record `systemctl list-timers 'wx-*'`.
3. Keep EAS equipment and independent weather monitoring running throughout.

## Installation

The release's own requirement list applies: two additive migrations, then Gunicorn, Monitoring and RBDS restarts; no
audio-engine restart (re-derived after the corrections: no engine-side module changed), no systemd, nginx or dependency
change. An RBDS restart interrupts RDS output for a few seconds.

## After installation (no change yet)

WRJE is at **Off**. Off means only that the new combined iWeather RadioText source is off: the interim static messages (and any other existing RBDS message) are not changed by the upgrade and continue until you disable them in RBDS administration. Open Weather Configuration, **Weather RadioText (RBDS)**:

* the preview shows the conditions line for the NWS observation (KSTJ) with the fallback wording appropriate to a
  station with no gateway, and the alert sources' state;
* Weather Alert Types: read the RadioText defaults; WRJE's reminded types follow the same defaults;
* **AMBER:** WRJE's AMBER source and RadioText choice are the operator's: leave it off unless AMBER is configured and
  accepted there.

## Moving to native combined RadioText

1. RBDS, RT Rotation Messages: add *Weather* with Source Type iWeather, Display Seconds and position as desired.
2. Weather Configuration: Weather RadioText = **Combined**.
3. **Disable** the interim static weather message (keep it for rollback). Station ID and now-playing messages are not
   touched.
4. Watch two rotations. Conditions only update as the NWS observation does (it is up to 90 minutes old before it is
   dropped); with nothing current and no alert, the message is skipped rather than showing stale text.
5. **Do not restore the retired legacy weather-alert script or its RadioText writer.** Alert RadioText now comes only
   from the native snapshots, with each warning ending at its own time.

**Rollback:** disable the iWeather message, re-enable the static one, set the mode to Off. Immediate; no restart.

## What the corrections change at WRJE (after installation)

* Weather Health judges `generated_artifact:wx_alert` by whether an announcement is **required**, not whether an alert
  is active; with timed reminders on at WRJE (every 15 minutes) a due reminder is required and gets one bounded
  allowance (about ten minutes from the coordinator's first pass that found it required) before it is critical.
* WxObs and WxForecast (hourly) speak the short reminder of an alert whose type is reminded but not announced, at their
  next hourly render; an ended alert's reminder is removed by the bounded refresh.
* RadioText wording for long place names (WRJE's three counties) fits by abbreviation or count, never cut.

## Natural acceptance

At the first natural eligible warning for any of the three counties: the line shows the hazard, the place (the home
county first) and its end in the station's time zone; two warnings with different deadlines are separate lines; the
line ends by its own deadline even if a poll is late; the spoken announcement and beep are unaffected. Until then the
combined RadioText is accepted for conditions only.
