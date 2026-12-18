# WRJE: interim native alert cutover (proposed runbook)

**Status: proposal.** Nothing here is authorized yet. The WRJE cutover, every WRJE check and every change at WRJE
need separate operator authorization. This runbook was written without access to WRJE: every statement about WRJE
comes from the three scripts supplied for the iWeather Phase A reassessment and is marked **[verify]** where it must
be confirmed on the station first.

## Scope

Move WRJE's **spoken NWS alerts** to the native iWeather pipeline: eight counties in one request, the WxAlert
announcement with hazard, areas, end and instructions, timed reminders, and the FX cart beep. Nothing else changes.

**Unchanged, by design:**

* The hourly forecast: `fetch_weather.py`, its guarded publication to `Weather/wrje_weather_report.mp3`, **Track
  51519**, its `Weather` category, its rotations and its schedule. Do not edit, re-import, rename or re-categorize
  any of them. The native forecast products (`wx_forecast.py`, `current_temp.py`) stay off at WRJE.
* Edge TTS in the forecast script (the native alert audio uses the station's Kokoro voices).
* RBDS (combined RBDS is separate work; see decision R1).

## Why

The legacy alert monitor (`fetch_weather_alerts.py`, a persistent loop) is very probably not reaching air since r0137
(Phase A finding W1 **[verify]**): it rebuilds `WxAlert/wx_alert_insert.mp3` and nudges `insert_urgent`, but the engine
queues and opens only the canonical `WxAlert/wx_alert.flac`, and only while the coordinator's record authorizes it.
It also reads "no alerts" when NWS is unreachable (W2), speaks only "event for county" (W3), passes Test and Cancel
messages (W4) and sets `ready2air` itself, writing the engine command file directly (W5).

## Decisions for the operator

| | Decision | Recommendation |
|---|---|---|
| R1 | RBDS alert text in the interim. The legacy monitor also writes `/run/isadoraair/wx_alert_rt.txt` for a file RBDS message **[verify]**. Retiring it removes that text until combined RBDS; keeping it running keeps W2 (outage reads as "No weather alerts") and W5 (it can overwrite a pending engine command; native nudges are retried every poll) | Retire it, and point the RBDS message at static station text until combined RBDS, so an outage can never show an all-clear |
| R2 | Home county (spoken first, and first in the order) | Buchanan County, Missouri (`MOC021`, St. Joseph) |
| R3 | Timed reminder interval (WRJE has no Weather rotation slot that mentions alerts) | 30 minutes |
| R4 | Special Weather Statement as a full announcement (WRJE's audio list includes it) | Yes, announce + reminder; beep off |

## Preconditions (read-only, at WRJE, each separately authorized)

1. The installed release, and the engine journal for `WxAlert sync: nothing to queue` around the legacy monitor's
   nudges (confirms W1).
2. `systemctl list-timers --all` and `list-units --all`: which of `wx-update-local-data`, `amber-alert-poll`,
   `wx-alert-beep` exist, and how the legacy monitor runs (unit, cron or `@reboot`).
3. AMBER: either `amber-alert-poll` runs and `active_amber_alerts.json` is readable, or `AmberAlertConfig.enabled` is
   False. **An enabled AMBER source without a readable snapshot holds back every NWS alert as well** (Weather
   Diagnostics' `wx_alert_state` fact names it).
4. Track 51519: id, filepath, category, `ready2air`, and the rotations and clocks that reference it. Record them; they
   are compared after the cutover.
5. Weather Diagnostics: voice persona readiness (Kokoro voices for the alert slot) and the WxAlert category's FX cart
   beep settings. WRJE plays 48 kHz; weather speech is encoded at 44.1 kHz and resampled by the playout path as at
   KOGR **[verify]**.
6. No `latest_weather.json` is needed: alerts are polled whether or not local observations exist.

## Procedure (after the iWeather release is installed at WRJE by the operator)

1. Choose a quiet window with no active warning for the eight counties (check weather.gov). Keep an independent alert
   source monitored (EAS receiver, NOAA weather radio) until step 8.
2. Record the state of every weather timer and of the legacy monitor.
3. Weather settings: home county R2, then the additional areas `MOC087` Holt, `MOC003` Andrew, `MOC165` Platte,
   `KSC043` Doniphan, `KSC005` Atchison, `KSC103` Leavenworth, `KSC209` Wyandotte. An upgraded WRJE row has automatic
   alerts on; there is no confirmation step for an existing station.
4. Alert types: review the seeded list (WRJE's priority order: Tornado, Severe Thunderstorm, Flash Flood, winter and
   Freeze warnings, then watches, then Special Weather Statement); apply R4; mark Tornado Warning critical and turn on
   "Critical hazards first" if wanted. Turn on timed reminders with interval R3.
5. Beep: set the FX cart (WRJE's tone) and the interval; enable `wx-alert-beep.timer` if installed **[verify]**.
6. Stop and disable the legacy monitor (R1). Leave its files in place (rollback). Do not touch `fetch_weather.py` or
   Track 51519.
7. Enable `wx-update-local-data.timer` (and `amber-alert-poll.timer`, or confirm AMBER is off). The first poll records
   the alerts in effect as already announced; nothing airs until an alert is new or changes.
8. Acceptance (read-only):
   * Weather Diagnostics `nws_alert_coverage`: ready, the eight areas, a current last complete answer.
   * `watch_warnings` and `wx_alert_state`: ready; no `last_error`.
   * Compare the snapshot's alerts with weather.gov for the eight counties.
   * Track 51519: identical to precondition 4; the hourly forecast keeps airing on schedule.
   * First natural alert (never manufactured): the WxAlert occurrence's `played_at`, then `delivered_at` in the
     record; a timed reminder after the interval; the beep while the alert is in effect.
   Then end the independent monitoring.

## Rollback

Stop the NWS poller timer, re-enable the legacy monitor, restore the recorded timer states. The release itself stays
(the Update Center only moves forward). With the legacy monitor back, W1 to W5 apply again; keep independent
monitoring.

## Known limits of the interim state

* No alert block in the hourly forecast (unchanged script); alert reminders come from timed WxAlert reminders.
* RBDS per R1 until combined RBDS.
* Alert speech uses Kokoro; Edge TTS remains only in the forecast script.
