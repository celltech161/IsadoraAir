# iWeather Release D: independent review guide

| | |
|---|---|
| Branch | `engineering/iweather-release-d`, https://github.com/celltech161/IsadoraAir/tree/engineering/iweather-release-d |
| Start | canonical main `8225731f23648f45627d9b5350d0ad04c3dea456` (r0168) |
| Candidate | the branch head (commit and tree in the handoff message) |
| Compare (whole release) | https://github.com/celltech161/IsadoraAir/compare/8225731f23648f45627d9b5350d0ad04c3dea456...engineering/iweather-release-d |
| Compare (corrections only) | https://github.com/celltech161/IsadoraAir/compare/0d2858d0c4fbe7bc913adc1e12b2f58f6ece4ced...engineering/iweather-release-d |

Only the head was qualified.

## Commits

| Commit | Subject |
|---|---|
| `92f3e1c` | Native combined RadioText source for RBDS (source, models, migrations 0014/0017, RBDS slots) |
| `fe69a4d` | RadioText administration, alert eligibility and diagnostics |
| `50e19f8` | Upload a forecast music bed from Weather Configuration |
| `5618f77` | Provenance: Track Detail's tag write no longer reads as a replaced file |
| `eb2b3da` | Provisioning for station-local choices, and Release D operator documents |
| `8b508de` | Qualification: earlier release contracts, provenance test isolation, browser check |
| `0d2858d` | Engineering report, review guide, qualification record (the candidate first reviewed) |
| `b0811a2` | B1: RadioText never cuts a hazard or its deadline to fit 64 characters |
| `663548a` | B2: WRJE updater `weather_root` procedure for the Phase D supervisor and active slot |
| `fa8778b` | B3: Weather Health asks the coordinator's decision, not "is an alert active" |
| `38a2524` | B4: forecasts carry the short reminder of an alert with no description |
| `c3643ab` | Corrected documents and qualification record (reviewed) |
| head | B3.1/B3.2: first-readable baseline shared with Health; non-renewing `required_since` allowance |

## Requirement to code to tests

| Requirement | Code | Tests |
|---|---|---|
| D1 composition, priority, expiry, outages | `isadoraair/wx_radiotext.py` | `weather_ingest/tests/test_radiotext.py` (25) |
| D1 RBDS bridge, modes, rotation slots | `weather/rbds_source.py`, `rbds/services/rbds_manager.py`, `rbds/models.py` | `weather/tests/test_rbds_radiotext.py` (28) |
| D1 per-type eligibility defaults | `isadoraair/nws_alert_types.py` (`default_radiotext`), `weather/models.py` | both of the above |
| D1 admin, preview, mode form | `weather/admin.py`, `weather/forms.py` | `test_rbds_radiotext.py`, `test_release_c_admin`, `test_config_audit_admin`, `test_config_workflow` |
| D1 diagnostics | `weather/diagnostics.py::_check_rbds_weather_radiotext` | `test_rbds_radiotext.py` |
| D1 no auto-rewrite on upgrade; additive migrations | `weather/migrations/0014`, `rbds/migrations/0017` | `weather/tests/test_iweather_release_d_migrations.py`; r0163-r0168 contract tests |
| D2 upload | `weather/music_bed_files.py`, `weather/admin.py::music_bed_upload_view`, `change_form.html` | `weather/tests/test_music_bed_upload.py` (12); browser check |
| D3 provenance | `library/views.py`, `weather/provenance.py` | `weather/tests/test_provenance_tag_edits.py` (12) |
| D4 provisioning report | `deploy/provision_iweather.py` | `isadoraair/tests/test_iweather_provisioning.py` (17) |
| B1 RadioText fit | `isadoraair/wx_radiotext.py` (`_fit`, `place_options`, `_event_options`) | `weather_ingest/tests/test_radiotext_fit.py` (13) |
| B2 WRJE updater procedure | `docs/iweather_release_d/WRJE_UPDATER_WEATHER_ROOT.md` (embedded scripts) | `isadoraair/tests/test_wrje_updater_procedure.py` (11) |
| B3 / B3.1 / B3.2 Health applicability | `isadoraair/wx_alert_decision.py`, `weather/diagnostics.py` (`_assess_announcement`, `_check_wx_alert_artifact`), `weather_ingest/wx_alert.py` (delegates) | `weather/tests/test_wx_alert_requirement.py` (50); `weather_ingest/tests/test_wx_alert_coordinator.py` `RequiredSinceTests` (5); `test_diagnostics`, `test_flac_diagnostics`, `test_nws_fetch_visibility` (fixtures made realistic) |
| B4 forecast reminders | `weather_ingest/lib/nws_alerts.py` (`forecast_lines`, `routine_reminders`, `record_alert_words`, `stale_routine_products`), `weather_ingest/wx_forecast.py` | `weather_ingest/tests/test_forecast_reminders.py` (22); `test_nws_alert_outputs` (one expectation changed on purpose) |

## Review for
- `wx_radiotext.py`: expiry is applied at render time against the current clock, never to a cached value; unknown is never rendered as all-clear; critical override and home priority; Test/cancelled exclusion; per-segment deadlines.
- `rbds_manager.py`: the rotation line naming (`name\x00index`), that a wx message with no text is skipped (not blanked), and that nothing is fetched there.
- `forms.py`: a form that does not carry the new fields must keep the stored values (absent-field semantics), so a stale form post cannot reset the mode.
- `music_bed_files.py`: containment, no overwrite, partial file cleanup on failure, no Track registration, size limit applied while reading.
- `provenance.py::authorized_tag_edit`: rebinding happens only if the file matched immediately before, and only after a completed edit; unauthorised replacement and replacement-before-edit stay detected. Check there is no path that rebinds without the pre-edit match.
- `library/views.py::_write_file_tags`: the no-op comparison, including tag-name case and multi-value tags.
- `provision_iweather.py`: `--replace-units` cannot replace a station-local schedule/limit.
- B1: the fit measures the *normalized* text (`rbds.services.charset.normalize_text`) and returns it; no candidate is ever sliced; the hazard and deadline are in every candidate; priority/segment logic untouched.
- B2: nothing in the document names `/usr/local/libexec/isadoraair-updater` or restarts `isadoraair-updater.service`; the edit touches one value; recovery restores the backup and restarts through the supervisor; no secret is printed.
- B3: `wx_alert_decision.desired_items/compose` are the coordinator's old functions moved unchanged (the coordinator suite passes unmodified); `assess` writes nothing; a recorded `last_error` and a vanished published file are critical at once; the allowance is measured from the coordinator's `required_since` (recorded at the first pass that found it required, never renewed by polls, retries or changed content) and cannot apply without evidence of an onset; `finish_baseline` is shared by the coordinator and Health; an unknown source is never an all-clear; the engine does not import the module.
- B4: the selection never speaks a reminder and a description for one alert; the reminders list in the record is optional; a newly current reminder does not trigger a render; cancellation, expiry, source/type switch-off and replacement by a description do.

## Questions
1. Accept leaving `deploy/wx-*.service` descriptions unchanged (engineering report, decision 1)?
2. Is `carts/weather-beds` acceptable as the music bed home?
3. Is the proposed restart set (Gunicorn, Monitoring, RBDS; no engine) right? It was re-derived after the corrections (engineering report, release contract): the engine imports none of the changed modules.
4. B3: is one poll cycle plus one coordinator run (630 s) the right bounded allowance before a missing announcement is critical?
5. B4: is the forecast wording for a reminder-only alert acceptable as it reads on air ("The National Weather Service has issued the following alerts. A Winter Weather Advisory is in effect for ... until ...")?

## Review policy
Findings are BLOCKING (correct before release), NONBLOCKING (record, may ship) or DEFERRED (outside this release).
