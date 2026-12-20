# KOGR: installing iWeather Release D and moving RadioText (plan)

Prepared for the operator. Nothing here is done by the release. KOGR is the production host; **installation is a
separate authorization**, and the Update Center install is the operator's. The RadioText migration is a separate,
later decision from the installation.

## What the installation does

* Two additive migrations: `weather.0014_weatherconfig_rbds_weather_radiotext` (three `AddField`: mode `off`, AMBER
  RadioText off, per-type RadioText blank) and `rbds.0017_alter_rbdsmessage_source_type` (choices only, no column change).
* Services: **Gunicorn** (admin, forms, upload, Track Detail), **Monitoring** (the new Weather check), **RBDS** (the new
  source). The **audio engine is not restarted**: no engine code changed.
* Nothing else: no dependency, system package, static file, nginx, unit template or protected-runtime change.
* No setting changes. After installation KOGR is at **Off**: its split temperature and wind messages keep working
  exactly as now (they read `rds_temp.txt` / `rds_wind.txt`, which are still written every poll).

## Preserve

Station ID/PS and now-playing messages; the two split messages until deliberately replaced; the Ecowitt GW3000 with
NWS (KSLN) fallback; Claira and Max; the passkey (station-local, never copied anywhere); the music bed settings, wording,
schedules, personas, categories and Tracks 37635, 37636 and 37637.

## After installation (no change yet)

1. Weather Configuration: the new **Weather RadioText (RBDS)** section shows *Arrangement: Off* and a preview of what
   Combined would send now. Compare it with the current RDS display and `rds_temp.txt` + `rds_wind.txt`.
2. Weather Setup Status: `rbds_weather_radiotext` is *not applicable* (or *ready*), never a warning.
3. Weather Alert Types: the RadioText column is blank for every type. Read the defaults in
   [IWEATHER_RBDS_RADIOTEXT.md](../IWEATHER_RBDS_RADIOTEXT.md) and decide whether any type needs *yes* or *no*; KOGR's
   Ottawa County KSC143 is the home county.
4. Optionally set the mode to **Existing separate messages**: it changes nothing on air and lets the diagnostic check
   the arrangement.

## Choose one

**A. Keep the split messages.** Do nothing more. Weather alerts are not on RadioText (as now).

**B. Move to Combined** (a deliberate step, in a quiet period, with an RDS monitor in view):

1. Decide the AMBER switch (off by default).
2. RBDS, RT Rotation Messages: add *Weather*, Source Type iWeather, Display Seconds equal to what the split pair
   takes together (or as the operator prefers), placed where the temperature message sits now.
3. Weather Configuration: Weather RadioText = **Combined**. The preview should match what the RDS display now shows for
   the iWeather slot.
4. Disable (do not delete) the *temperature* and *wind* file messages. Until you do, Weather Setup Status warns that
   conditions are sent twice.
5. Watch two full rotations: station ID and now-playing unchanged; the conditions line appears in its slot with the
   GW3000 values; with the GW3000 data stopped for 15 minutes the NWS fallback locality is used (if exercised in a
   window the operator chooses; do not stop the receiver for this alone).

**Rollback:** re-enable the two file messages, disable the iWeather message, set the mode to Existing separate messages.
It is immediate (seconds) and needs no restart.

## Natural acceptance

Alert RadioText can only be accepted by a **natural** eligible alert for Ottawa County: the line appears with the right
hazard, place and end time, the alert's spoken announcement is unaffected, and the line is gone at the stated end.
Until then Combined has been accepted for conditions only. Do not publish a fabricated alert to live infrastructure.
iWeather, and its RadioText, remain a supplement to the station's EAS equipment.
