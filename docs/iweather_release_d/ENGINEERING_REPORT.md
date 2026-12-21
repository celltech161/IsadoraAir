# iWeather Release D: engineering report

Native RBDS integration, operational refinements and project completion. Baseline: canonical main `8225731f23648f45627d9b5350d0ad04c3dea456` (r0168). Branch: `engineering/iweather-release-d`. The candidate commit and tree are given in the handoff message (a file cannot contain its own commit). No numbered release exists: nothing here was merged, published, installed at either station, or run against live station configuration. WRJE was not accessed.

iWeather stays a best-effort supplement. The station's independent EAS equipment remains responsible for emergency alerting; nothing here changes that.

## What was built

### D1 Native combined RBDS RadioText
- `isadoraair/wx_radiotext.py` (shared by the web application and RBDS) composes one text line from facts already on disk: the effective observation provider's reading (with the configured fallback locality), then NWS alerts from the existing alert snapshot, then AMBER-family alerts. No new fetching and no network from the RBDS service.
- Three modes on Weather Configuration: **Off**, **Existing separate messages** and **Combined**. **The migration defaults the mode to Off** (`rbds_weather_mode` default `off`). Off disables only the new combined iWeather RadioText source: it adds nothing to the rotation and rewrites nothing. The station's existing file-based RBDS messages (for example the split `rds_temp.txt` / `rds_wind.txt` messages) stay exactly as they were and keep working after the upgrade; if the operator wants them stopped they must be disabled separately in RBDS administration. An upgrade never changes the station's RBDS arrangement. (An earlier revision of this report called the default "B, existing split output"; that was wrong, the stored default is Off.)
- Rotation: the combined text takes part in the existing RBDS rotation as an ordinary message (source type `wx`), one slot per line, each with its own deadline.
- Alerts: home-area first, then severity; a critical alert overrides routine text. Test, cancelled and expired alerts never appear. The NWS master switch and the alert-area confirmation gate apply. Each alert type has a RadioText eligibility setting with non-surprising defaults (`WeatherAlertType.radiotext`, empty = the type's built-in default). AMBER-family text has its own operator switch and a deterministic priority.
- Outages: an unreadable source is "unknown", never "all clear"; text is dropped at its alert's expiry even between polls or with the poller stopped; a result never outlives its `expires_at`; stale data is never shown.
- Administration: mode selection; an "effective output" panel with a live preview and character count; degraded-source status; a Diagnostics fact `rbds_weather_radiotext` (degraded only, never critical) that names conflicting, obsolete or misconfigured RBDS messages (for example a split mode with no message reading `rds_temp.txt`).
- **Fit (corrective B1).** A line is never cut to 64 characters. Candidates are tried in order and the first whose *normalized* text (the text the RBDS path actually sends) fits is used: the full event with full place names, the same with compact place names (Saint/Mount/Fort/compass words, "and" to "&"), the first place with a count ("Prince of Wales-Hyder AK +2 counties"), the NWS identifiers ("AKC198"), then a count alone ("2 areas"), each tried with the event name, an approved abbreviation and a deeper one; last the event without places, then a generic "Weather Alert until ...". The hazard and its deadline are always present. Priority, per-segment deadlines and the rotation are unchanged. Reproduced first against the bundled catalogues: 49,946 of 49,950 generated lines (events x the 150 longest place names x 3 deadlines) were cut before the fix, 0 after (`weather_ingest/tests/test_radiotext_fit.py`).

### D2 Weather music bed upload
- A drop zone and an "Upload file…" button beside Browse Server on the music bed field, reusing the FX Cart components and endpoint conventions. Implemented in `weather/music_bed_files.py` and one admin endpoint.
- Validation: permission, CSRF, extension allow-list, sanitised name, size limit (`WEATHER_MUSIC_BED_MAX_BYTES`, 200 MB), `ffprobe` readable audio of at least 10 s, containment. Written to a hidden `.upload-*.part` file and then linked into place: an existing file is never overwritten (a " (n)" suffix is used), so a bed in use is safe.
- The path field is filled only after success; the operator still Saves.
- Storage: `/srv/isadoraair/carts/weather-beds/` (setting `WEATHER_MUSIC_BED_DIR`). Not a library Track and not registered anywhere. Chosen over a new top-level directory because `carts/` is already covered by `deploy/backup_isadoraair.sh`, the restore step `40-station-content.sh`, the root policy and the FX picker roots.
- Release C bed behaviour is unchanged.

### D3 Provenance false positives
- Reproduced end to end in a test first (the pre-fix run failed 4 tests and errored others). Root cause: Track Detail's Save PATCHes cue markers and then always POSTs `/api/tracks/<pk>/write-metadata/`; `_write_file_tags` called `audio.save()` unconditionally, and mutagen rewrites the FLAC container even when every value is identical. The whole-file SHA-256 changed (the decoded audio did not), so the provenance overlay reported needs-attention/mismatch.
- Fix, in two parts. (1) `library/views.py::_write_file_tags` saves only when a tag actually differs. (2) An authorised tag edit goes through `weather.provenance.authorized_tag_edit`: if the file matched its record immediately before the edit and the edit completed, the sidecar's SHA-256 is rebound and an entry `{at, by, previous_sha256}` is appended to `metadata_edits` (schema version stays 1; best effort). If the file did not match beforehand, nothing is rebound.
- Hash verification is not disabled anywhere. See the acceptance table in `QUALIFICATION.md`.

### D4 Provisioning, documents
- `deploy/provision_iweather.py`: classifies each comparison as same / cosmetic / station-local / other; reports systemd drop-ins (`*.d/*.conf`) so a station-local override is distinguished from a wrong service path; `--music-bed-dir`; `--enable conditions-day,forecast-day`; `--replace-units` never replaces a station-local schedule or limit difference.
- Documents: `docs/IWEATHER_RBDS_RADIOTEXT.md`, `docs/IWEATHER_MUSIC_BED.md`, `docs/IWEATHER_PROVISIONING.md` (updated: one day-named forecast timer with `--voice auto`, the WRJE hourly override), `docs/IWEATHER_OBSERVATIONS.md`, `docs/WEATHER_ALERT_COMBINED.md`; here: `KOGR_INSTALLATION_PLAN.md`, `WRJE_INSTALLATION_PLAN.md`, `WRJE_UPDATER_WEATHER_ROOT.md`.

## Decisions the reviewer should confirm

1. **`deploy/wx-*.service` templates were not edited.** The work order says correcting their outdated (Piper) descriptions is cosmetic and no blocker. In this repository an ordinary release that changes a managed unit file is classified `UNKNOWN_MANAGED_UNIT` (a manual blocker; see r0167's `4aa24a4`). Editing them would make Release D a manual-install release for a purely cosmetic gain. They were left alone; the provisioning report already classifies the description difference as cosmetic. Decide whether to accept this or to take the manual-blocker cost deliberately.
2. **Music bed directory** is `carts/weather-beds` (above), not a new `/srv` tree.
3. **Piper names** in code (`generate_wav_with_piper` and so on) are still used by the pipeline and were not renamed; the `weather_ingest/README` mention is historical.
4. **road_conditions**: its `flac_sha256`/`flac_mismatch` check self-heals by regeneration. With the no-op fix, an unchanged Save no longer touches the file; a genuine tag edit of a road report would still regenerate it. NONBLOCKING; no change made.
5. **WRJE updater `weather_root`** change is a documented operator-run SSH procedure only. Nothing in the repository touches the protected updater runtime. The procedure (corrective B2) was rewritten for the Phase D supervisor architecture that both stations run (protected runtime generation 16): it discovers the config and the active A/B slot from the supervisor, edits only `render_values.weather_root`, validates with the active slot's own `load_config`, restarts through `updater-bootstrapd.service` (not the legacy `isadoraair-updater` path or service, which is retired), and verifies readiness, trusted repository, runtime validity and an unchanged generation. It is not executed by the release.

## Corrective changes after independent review (2026-12-21)

| Finding | Resolution | Evidence |
|---|---|---|
| **B1** RadioText hard-truncated a long alert at 64 characters ("...until 9 P") | Fit by choice of wording, never by cutting (see D1 above) | `weather_ingest/tests/test_radiotext_fit.py` (13), existing RadioText suites |
| **B2** WRJE `weather_root` procedure used the legacy updater path and service | Rewritten for the Phase D supervisor and the active slot; no updater runtime change | `isadoraair/tests/test_wrje_updater_procedure.py` (11): the scripts embedded in the document are extracted and run against disposable files |
| **B3** Weather Health critical on 2026-12-21: "An alert is active but wx_alert.flac has never been generated" for a reminder-only Winter Weather Advisory | Health asks the coordinator's own decision (`isadoraair/wx_alert_decision.py`, shared, read-only) whether an announcement is *required*, instead of counting active alerts | `weather/tests/test_wx_alert_requirement.py` (35); reproduced first (3 failures on the unfixed code, critical `needs_attention`) |
| **B4** WxObs/WxForecast omitted a reminder-only alert that WxTemp spoke | `nws_alerts.forecast_lines`, one selection for rendering and for the outdated-audio check | `weather_ingest/tests/test_forecast_reminders.py` (22); reproduced first (WxObs lacked the reminder) |

### B3: how Weather Health now tells an active alert from an announcement that needs an artifact

An active alert is not an announcement. The verdict comes from the same function the coordinator uses (`desired_items`/`compose`, moved without behaviour change into the shared module) applied read-only to the same records, and is one of:

| Verdict | Meaning | `generated_artifact:wx_alert` |
|---|---|---|
| No alerts | nothing in effect | not applicable |
| None required | alerts in effect but none needs an announcement now: reminder-only (carried by the routine products), already announced, recorded at the baseline, timed reminders off, or the next timed reminder not yet due | not applicable (the summary says why) |
| Required, published | the coordinator's record, its content fingerprint and the file identity agree | ready if the file and a Ready-to-Air Track exist; otherwise needs attention |
| Required, not yet published | a new or changed alert, or a due timed reminder, with no matching published generation | **degraded** for one bounded, non-renewing allowance (one poll cycle, 300 s, plus one coordinator run, 330 s) measured from when the coordinator first found it required (`required_since`, below); **critical** beyond it, at once if the coordinator recorded a failure (synthesis, publication, audio identity, delivery nudge), and at once if the published file is missing or was replaced |
| Unknown | a source cannot be read, is stale or unconfirmed, or the coordinator's record is unreadable | degraded, never "no alerts" |

**Baseline (B3.1).** A source that could not be read at the first run is listed in `awaiting_baseline`; the coordinator records its alerts as already announced the first time it can be read. The policy lives in `wx_alert_decision.finish_baseline`: the coordinator calls it, and Health applies it to what it assesses, so a source that has just become readable with active alerts is "none required" in both, while the other source stays independent and a source still unreadable stays unknown.

**Allowance evidence (B3.2).** The NWS issue time was the wrong evidence (an old `sent` for a newly discovered alert gave none; AMBER has none). The coordinator now records `required_since` (additive, optional) the first pass that finds something required and not published, and clears it when a generation is published or nothing is required. It is kept, not renewed, through polls, retries and changes of content, so a refreshed snapshot or repeated polling cannot extend the window. Health reads it (`due_evidence: observed`); before any pass has recorded it, the newest poll that could have brought the alert is the onset (`polled`), and for a timed reminder its due time (`due`). No evidence, no allowance. Health itself writes nothing.

An older playable `wx_alert.flac` never satisfies a newly required announcement (the fingerprint must match). Provenance mismatch, a Track that is missing or not Ready to Air, and a failed delivery nudge stay critical. The allowance numbers come from the shipped poll timer and the coordinator timeout; a test pins them to their source. Diagnostics write, render, publish and acknowledge nothing (tested).

### B4: the Announce / Reminder matrix (approved)

All four are subject to the NWS master switch, coverage confirmation, validity (message and event ends, the 24 h ceiling) and announcement safety. Beep and RadioText eligibility are independent of both.

| Announce | Reminder | WxAlert | WxTemp | WxObs / WxForecast |
|---|---|---|---|---|
| off | off | nothing | nothing | nothing |
| off | on | no full announcement; a timed reminder only if timed reminders are on and due | short reminder | **short reminder** (new) |
| on | off | full announcement when new or changed; no timed reminder | no alert wording | current full description |
| on | on | full announcement, plus timed reminders when on and due | short reminder | full description while current; its stale-source reminder after its NWS message expires; never both for one alert |

Two segments of one event with different deadlines or areas keep their own lines; identical lines are spoken once; a sibling whose text was read once adds no reminder. A reminder newly in effect reaches a forecast at its next scheduled or manual render; no forecast is rendered per incoming advisory. A reminder that is no longer current (cancelled, expired, replaced by a description or the stale wording, source or type switched off) is removed by the existing bounded refresh (one poll plus a render; last-good audio and Health reporting unchanged). The `alert_words` record gains an optional `reminders` list; an older record reads as having none; there is no migration.

One expectation changed on purpose: after its NWS message expires, an announced-and-reminded alert's forecast wording is the stale-source reminder instead of silence (`test_nws_alert_outputs`).

## Proposed release contract (re-derived after the corrective changes)

| Item | Needed? |
|---|---|
| Schema | `weather.0014_weatherconfig_rbds_weather_radiotext` (three AddField: `rbds_weather_mode` default `off`, `rbds_amber_enabled` False, `WeatherAlertType.radiotext` nullable) and `rbds.0017_alter_rbdsmessage_source_type` (choices only). Both classified additive by `build_probe_payload` (`weather/tests/test_iweather_release_d_migrations.py`). |
| Static files | None (the new script is inline in an existing admin template). No `collectstatic`. |
| Python dependencies / system packages | None. |
| systemd units/timers, Nginx | None. |
| Protected updater runtime | None. |
| Audio engine | **Not required**, re-derived: the engine imports `weather.models` and `weather.publication` and `isadoraair/wx_alert_state.py`, none changed. The new `isadoraair/wx_alert_decision.py` is imported only by `weather/diagnostics.py` and `weather_ingest/wx_alert.py`; a test pins that no engine-side module imports it. The restart set is declared in the release manifest at release preparation, not derived from paths. |
| Restarts | Gunicorn (admin preview, `weather.diagnostics`), then Monitoring (Weather Health probe), then the RBDS service (`isadoraair.wx_radiotext` through `weather.rbds_source`), in updater order. A restart of the RBDS service briefly interrupts RDS output. The coordinator, pollers, `wx_forecast.py` and `current_temp.py` are one-shot units that start fresh code at their next run: nothing to restart, and an in-flight run finishes on the old code. |
| Backup/restore | `weather-beds` lives inside `carts/`, already backed up and restored. Nothing new to add. |

After install the mode is **Off**; operators choose Off / Existing separate messages / Combined on Weather Configuration. Existing RBDS messages are not changed, and are separately disabled in RBDS administration if wanted.

## Known limitations
- Qualified with recorded fixtures and simulated time; no live alert was injected anywhere. Natural acceptance (a real NWS or AMBER alert appearing in RadioText, a real urgent announcement and its beep, a forecast carrying a real reminder) can only happen after installation.
- Weather Health's allowance is measured from the coordinator's first pass that found the announcement required. A coordinator that cannot complete even that first write (it never starts, or dies before it) leaves only the poll time as evidence; while polls keep committing, such a stall is shown as being prepared for one window per poll rather than critical, unless it records an error. An unexpected exception inside a pass is now recorded (`last_error`, immediately critical); a lock timeout or an external kill before the first write is not recorded (the lock is held by another run). The B3 test suite pins the case that matters (a pass that found it required and then failed or hung) as critical after one window.
- The B1 fit is verified against the bundled catalogues and the 64-character limit of the normalized text; how a given receiver displays it is not.
- Real receiver display of the combined text (character handling, scroll behaviour) is not verified; the 64-character RadioText limit is enforced in code and tests.
- The browser check runs real Chromium against pages and endpoint replies rendered inside the test sandbox; Playwright cannot launch inside that sandbox. It does not exercise a live Django server.
- `R0158MigrationContractTests`, `R0159MigrationContractTests` and one `Gen7HeterogeneousProbeCompatibilityTests` test fail identically on the unmodified r0168 baseline (see QUALIFICATION.md). They were not touched (DEFERRED).

## iWeather project status
Release A (alerts, guarded publication), B (observations, provider/identity), C (unified alert administration, music bed) and D (native RBDS, upload, provenance, provisioning) complete the work order's scope. Remaining items are operational: the KOGR/WRJE installs and RBDS migrations (plans here), the WRJE updater `weather_root` maintenance, natural alert acceptance, and the legacy cleanup audit (keep Track 51519, archived scripts, legacy units and WRJE recovery material; nothing is removed by this release).
