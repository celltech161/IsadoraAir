# iWeather Release D: independent review guide

| | |
|---|---|
| Branch | `engineering/iweather-release-d`, https://github.com/celltech161/IsadoraAir/tree/engineering/iweather-release-d |
| Start | canonical main `8225731f23648f45627d9b5350d0ad04c3dea456` (r0168) |
| Candidate | the branch head (commit and tree in the handoff message) |
| Compare | https://github.com/celltech161/IsadoraAir/compare/8225731f23648f45627d9b5350d0ad04c3dea456...engineering/iweather-release-d |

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
| head | Engineering report, review guide, qualification record |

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

## Review for
- `wx_radiotext.py`: expiry is applied at render time against the current clock, never to a cached value; unknown is never rendered as all-clear; critical override and home priority; Test/cancelled exclusion; per-segment deadlines.
- `rbds_manager.py`: the rotation line naming (`name\x00index`), that a wx message with no text is skipped (not blanked), and that nothing is fetched there.
- `forms.py`: a form that does not carry the new fields must keep the stored values (absent-field semantics), so a stale form post cannot reset the mode.
- `music_bed_files.py`: containment, no overwrite, partial file cleanup on failure, no Track registration, size limit applied while reading.
- `provenance.py::authorized_tag_edit`: rebinding happens only if the file matched immediately before, and only after a completed edit; unauthorised replacement and replacement-before-edit stay detected. Check there is no path that rebinds without the pre-edit match.
- `library/views.py::_write_file_tags`: the no-op comparison, including tag-name case and multi-value tags.
- `provision_iweather.py`: `--replace-units` cannot replace a station-local schedule/limit.

## Questions
1. Accept leaving `deploy/wx-*.service` descriptions unchanged (engineering report, decision 1)?
2. Is `carts/weather-beds` acceptable as the music bed home?
3. Is the proposed restart set (Gunicorn, Monitoring, RBDS; no engine) right?

## Review policy
Findings are BLOCKING (correct before release), NONBLOCKING (record, may ship) or DEFERRED (outside this release).
