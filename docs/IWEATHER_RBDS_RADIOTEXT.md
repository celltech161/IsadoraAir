# iWeather: weather and public alerts on RBDS RadioText

iWeather is a best-effort supplement. It does not replace the station's own EAS equipment or independent weather
monitoring, and RadioText is not an alerting channel to rely on: a receiver shows it late, truncates it, or ignores it.

## What it does

An RBDS **RT Rotation Message** whose **Source Type** is *iWeather (conditions and public alerts)* shows

* the current conditions, normally; and
* in their place, one message per eligible public alert, while there are any.

It is built entirely from what is already on the computer: the same current observation every announcement uses
(GW3000, NWS or none, with the NWS fallback and its locality if the station has one) and the same two alert snapshots
the announcements use. The RBDS service makes no network request, and the weather pollers are not changed.

The message takes part in the ordinary RT rotation: its place in the order, its **Display Seconds** and its date range
are the RBDS message's own, and the now-playing message, static and file messages, URL messages, RT+, PS and Long PS
behave exactly as before. Nothing interrupts now-playing; an alert waits for its turn in the rotation like any other
message. Each alert line is its own slot of Display Seconds.

## Settings

Weather Configuration, **Weather RadioText (RBDS)**:

| Setting | Meaning |
|---|---|
| Weather RadioText | **Off (the default after an upgrade):** the new combined iWeather source sends nothing. It does **not** turn off, edit or hide any RBDS message the station already has: an existing file-based message (the split temperature and wind messages that read `rds_temp.txt` / `rds_wind.txt`, a static weather message) keeps working, and is stopped only by disabling it in RBDS administration. **Existing separate messages:** the station's own temperature and wind messages that read `rds_temp.txt` / `rds_wind.txt` (the arrangement before Release D); iWeather adds nothing, and only the diagnostic check looks at it. **Combined:** conditions, replaced by alerts while there are any. |
| AMBER-family alerts on RadioText | Also send AMBER, Blue and Missing Person alerts. Needs the AMBER switch under Alert Sources on. Spoken AMBER announcements do not depend on it. Off by default. |

The page shows what Combined would send **right now**, with character counts, the state of both alert sources, and the
check described below. The preview reads the same code the RBDS service runs; it is current, and it works while the
mode is still Off or Existing, so a station can look before it changes anything.

Which alert types qualify is the **RadioText** column of Weather Alert Types: blank follows the default, **yes** or **no**
decides for that type.

* Default: a *Warning* whose type is announced or reminded. Watches, advisories and statements are off unless set to yes.
* *Test* and *Administrative Message* never qualify, whatever is set.
* The NWS master switch, and the coverage confirmation of a newly installed station, apply: nothing is shown while
  alerts are switched off or the areas are still unconfirmed.

Nothing is changed by an upgrade. A station starts at **Off**, with every RadioText column blank, and no RBDS message is
added, edited or removed for it: the station's existing RBDS arrangement, including any file-based weather messages, is
untouched and stays operational. Choosing Combined later is a separate, deliberate step that includes disabling the old
messages yourself (see "Putting it on the air").

## What the text looks like

Conditions: `Salina: 61F | Wind NW 10 mph | Humidity 40%` (gusts, humidity and the sky are dropped, in that order, when
the line would not fit; a missing value is left out, never replaced by a zero). The place is the station's fallback
locality when that is 12 characters or fewer, otherwise the station's identifier.

An alert: `Tornado Warning: Buchanan MO until 2:30 PM`. Each line holds the whole hazard, its places and its end in the
station's time zone: "noon", "midnight", or a weekday (or a date) if the end is more than 12 hours away. The 64-character
limit is applied to the text exactly as RBDS will send it, and **a line is never cut**: wording is chosen until one fits,
in this order. The full place names; compact place names (Saint, Mount, Fort, compass words, "and" as "&"); the first
place with a count ("Prince of Wales-Hyder AK +2 counties"); the NWS area identifiers ("AKC198"); a count alone
("2 areas"); each tried with the hazard as named, then with an approved abbreviation ("T-Storm", "Warn", "Haz"). If even
that cannot fit, the hazard and its deadline remain and the places are left out ("Winter Weather Advisory until 3 PM").
The hazard and its deadline are never shortened to a fragment.

AMBER: `AMBER Alert (KBI) until 9 PM`, `Blue Alert`, `Missing Person Alert`.

## Order, and many alerts at once

Up to five alert lines are shown in one pass of the rotation, then a last line **"+N more alerts active"**.
Critical NWS alerts come first (when Critical hazards first is on), the home county first within each group; then
AMBER-family alerts; then the other NWS alerts, in the station's own order. An AMBER alert and a non-critical alert each
keep a reserved line while one exists, so a long list of critical warnings cannot starve them.

Two warnings of the same kind for different counties are one line when their wording and deadline agree; when their
deadlines differ they are separate lines, each ending at its own time.

## Outages and expiry

| Situation | RadioText |
|---|---|
| No alerts, observation current | conditions |
| Alert in effect | the alert line(s), no conditions |
| Alert ends, even between polls or with the poller stopped | that line is gone at its end time; nothing is waiting for a poll |
| Alert snapshot missing or unreadable | **unknown, not "no alerts"**: it contributes nothing, and the other source carries on |
| A poll failed or a county was missing from the answer | the alert stays until its own end; a failed retrieval is never taken as an all-clear |
| NWS alerts or AMBER switched off, or the type not eligible | that text is gone within seconds |
| Observation too old (GW3000 15 min, NWS 90 min) or none | no conditions; with no alert either, **the message is skipped** and the rotation moves on |
| Gateway down, NWS fallback available | conditions from the fallback, with its locality |
| Anything unexpected in this code | no weather text (never the last text) |

The answer is recomputed at least every five seconds and never kept past the moment it stops being true.

## Weather Health

The Weather diagnostics gain **rbds_weather_radiotext**. It is a *warning*, never a critical Health state, and it says:

* Combined is chosen but no enabled RBDS message has the iWeather source (nothing is sent);
* more than one enabled message has it (each repeats the same text);
* the separate temperature/wind messages are still enabled next to Combined (conditions are sent twice);
* an enabled iWeather message exists while Combined is not chosen (it sends nothing);
* Existing separate messages is chosen but nothing reads `rds_temp.txt`/`rds_wind.txt`.

The sources RadioText relies on report through their own existing checks (observation source, NWS and AMBER status).
Nothing here rewrites an RBDS message.

## Putting it on the air

1. Check the **preview** and the alert-type column.
2. RBDS, RT Rotation Messages: add a message named, say, *Weather*, Source Type iWeather, with the Display Seconds and
   position that suit the rotation. It needs no text.
3. Weather Configuration: choose **Combined**; decide the AMBER switch. A change reaches the air within seconds; no
   service is restarted.
4. If the separate temperature and wind messages were in use, **disable** them (do not delete them) in the same
   sitting. The Weather diagnostic warns while both are on.
5. Watch the RDS monitor for a full rotation.

To go back: re-enable the two separate messages, disable the iWeather message, and set the mode to Existing separate
messages or Off.

KOGR and WRJE follow their own plans: [iweather_release_d/KOGR_INSTALLATION_PLAN.md](iweather_release_d/KOGR_INSTALLATION_PLAN.md)
and [iweather_release_d/WRJE_INSTALLATION_PLAN.md](iweather_release_d/WRJE_INSTALLATION_PLAN.md).

## Limits

* RadioText is 64 characters, and a receiver may show it late, scrolled, or not at all. A warning only appears in its
  turn in the rotation; with many other messages that can be a minute or more.
* iWeather shows what NWS (and IPAWS, for AMBER) has published and the station's own settings allow. A county outside
  the alert areas, or a type that is not eligible, is not shown.
* There is no separate scheduler: a longer rotation means a later alert.
* The existing `rds_temp.txt` and `rds_wind.txt` files are still written every poll, so the Existing separate messages
  arrangement keeps working untouched.
