# WRJE interim native alert cutover (proposed runbook)

Status: proposed operator procedure for an accepted Release A. The historical findings below incorporate the operator’s completed read-only inspection. All future WRJE installation and station changes require separate operator authorization.

## Confirmed installation history (completed operator inspection)

WRJE was inspected on r0165, commit d0308be9f4c155d087147a23ace07f59f1031424. The engine and the legacy alert monitor were running. The legacy producer targets WxAlert/wx_alert_insert.mp3; the engine selects WxAlert/wx_alert.flac and requires valid native announcement state. The alert media directory was empty during inspection. The 90-day journal search found no genuine alert insertion or refusal.

The legacy producer/engine incompatibility is established by the installed architecture and source. Historical refusal of a genuine alert remains unproven. W1 is complete; remove it from the preflight checklist. The supplied monitor also has the previously reviewed outage/all-clear, speech/filtering and direct publication/nudge limitations.

## Scope and proposed settings

Move spoken NWS alert production, timed reminders and the optional FX Cart beep to native iWeather. Retire the legacy alert monitor and its weather-alert RadioText writer. Use neutral station RadioText until separately approved native combined RBDS is available (it now is, from iWeather Release D: [IWEATHER_RBDS_RADIOTEXT.md](IWEATHER_RBDS_RADIOTEXT.md), [WRJE plan](iweather_release_d/WRJE_INSTALLATION_PLAN.md)).

Keep the legacy hourly forecast generator and its guarded delivery running on the existing operational schedule. Preserve Track 51519, Weather/wrje_weather_report.mp3, its category, path, rotations and schedule. Capture these read-only before any changes and compare afterward. Leave native current temperature and forecast timers off at WRJE until the later observation-provider integration.

Proposed home county is Buchanan, Missouri (MOC021). Add Holt (MOC087), Andrew (MOC003), Platte (MOC165), Doniphan, Kansas (KSC043), Atchison (KSC005), Leavenworth (KSC103), and Wyandotte (KSC209). Use 30-minute timed reminders; actual delivery starts the interval. Enable Special Weather Statement full announcements and reminders, with beep disabled for that type. Inspect and explicitly approve hazard priority, critical override if desired, beep cart and interval, station time zone, voice/persona and all final station configuration.

## Preconditions for the separately authorized cutover

- A separately accepted and installed Release A, using the trusted forward-only updater with its required service refreshes. Verify revision, migrations and runtime health as part of that installation procedure.
- Retain independent station EAS and independent weather monitoring throughout the installation, cutover, natural-event acceptance and any recovery. Choose a quiet window with no current warning requiring delivery.
- Discover actual local timers/services/legacy scheduling and record their active/enabled states. Include NWS update, AMBER where installed, native routine products, beep, analyzer and the legacy monitor. Account for timer-managed and locally scheduled services. Drain relevant running one-shots and their publication/coordinator children before changes; avoid replaying missed work unintentionally.
- Ensure AMBER is operational with a current, readable snapshot or deliberately disabled. An enabled unreadable/missing AMBER source can prevent all NWS WxAlert starts. If neither condition can be achieved, the narrow source-independence correction is a cutover prerequisite.
- Verify Weather voice/persona readiness, approved FX Cart, and the station's existing 48 kHz playout path. Qualify an appropriate large representative multi-warning render and station-load/timing before relying on natural events. No local observation feed is required for NWS alert retrieval.
- Weather Health monitoring must be enabled, with appropriate warning notifications configured and operational management email delivery available. This is a condition of the operator-accepted degraded routine-weather regeneration policy. WRJE's setting has not been verified: during the separately authorized preflight, confirm that WRJE's Weather Health check is enabled with warning (and critical) notifications, that notifications are enabled with recipients, and that management email delivery works, using a recently delivered Monitoring notification. Do not create a Weather fault to test it.
- Capture Track 51519 metadata, readiness, associated rotation/clocks and schedule. Record current hourly-forecast and RadioText behavior. This is an independent cutover preflight; completed W1 inspection is already evidence and need not be repeated.

## Cutover and acceptance

1. With the independent sources operating and the quiet window confirmed, capture relevant running configurations and timer states. Temporarily quiesce the native NWS/AMBER/coordinator, beep and affected producers, and analyzer during the trusted installation as applicable.
2. Confirm new engine, Gunicorn and Monitoring processes are healthy after the release installer applies its ordered restarts. Source and migration state must match running code.
3. Configure the eight areas with Buchanan first, review type eligibility/priority and enable timed reminders at 30 minutes. An upgraded singleton retains automatic-alert enablement. Explicitly verify coverage and deliberate policy before starting alerts.
4. Set the approved FX Cart and interval and the Special Weather Statement policy. Switch to neutral station RadioText; stop/disable the old alert monitor and remove its recurring launch paths from service, keeping any old files for diagnosis. Preserve the legacy forecast process and its Track.
5. Enable the intended native NWS and beep timers. Enable the AMBER poller only under the deliberate AMBER policy. Restore the recorded analyzer and other approved timers as appropriate; preserve the prior disabled state of the native routine-weather producers at WRJE. Verify the first complete poll and quiet baseline.
6. Compare current Weather Diagnostics coverage, fetch status, watch/warning records and coordinator state with independent current NWS data for all eight counties; confirm the snapshot reflects the actual home/priority settings and no processing errors. Check the preserved hourly forecast continues with Track 51519.
7. At the first natural eligible alert, confirm hazard, areas, deadline and protective wording, actual WxAlert occurrence air-start (played_at), subsequent delivery state (delivered_at), and the reminder interval measured from actual delivery. Check the beep only when the approved type is eligible and the event remains valid. Verify expiration and continued hourly forecast/radio operations. Keep independent EAS and weather monitoring running while awaiting and validating this event.

## Recovery

If initial cutover or qualification fails, maintain independent station EAS and weather monitoring. Record failure, source/announcement state and timer status. Quiesce native alert/beep production and wait for in-flight publication to settle before any approved adjustments; ensure obsolete pending announcements cannot begin and keep neutral RadioText. Preserve the forecast generator, Track 51519 and schedule. Restore each approved timer only after source, schema, engine and publication state are coherent; do not automatically restore the retired legacy alert writer.

The trusted Update Center advances releases forward. If installation has advanced, recover on the installed release with appropriate service refreshes and controlled repairs, or through a separately authorized forward corrective release/station recovery procedure. A source-only downgrade or an old engine alongside new schema/state is unsuitable.

Re-enabling the legacy alert monitor would reproduce the known MP3/canonical-FLAC/state incompatibility and the other legacy limitations. It is not an established spoken-alert restoration on r0165 or Release A. Any separately authorized temporary use of the legacy monitor would require assessing its actual operational limitations and preventing its direct command writes and misleading RadioText. Continue independent alert delivery/monitoring until native spoken-alert operation has been restored and verified.

## Accepted operational limitations

- If routine regeneration fails, last-good routine audio can retain obsolete warning wording. Weather Health reports the unresolved condition and later polls retry. Operators may need to suppress the affected recurring product until recovery. Native routine products stay off at WRJE during this interim; the legacy hourly forecast (Track 51519) is not refreshed by iWeather.
- A regeneration that hangs to its time limit can delay the next NWS poll; the current poll's urgent announcement is published first.
- Weather Health uses one combined notification check, so a failure that coincides with another degraded Weather fact does not produce a separate transition email.
- An enabled AMBER source with a missing or unreadable snapshot holds every NWS announcement.

GW3000, observation-provider integration, combined RBDS, AMBER administration, Edge TTS and software EAS remain separate phases.
