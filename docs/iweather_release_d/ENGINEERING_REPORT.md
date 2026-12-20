# iWeather Release D: engineering report

Native RBDS integration, operational refinements and project completion. Baseline: canonical main `8225731f23648f45627d9b5350d0ad04c3dea456` (r0168). Branch: `engineering/iweather-release-d`. The candidate commit and tree are given in the handoff message (a file cannot contain its own commit). No numbered release exists: nothing here was merged, published, installed at either station, or run against live station configuration. WRJE was not accessed.

iWeather stays a best-effort supplement. The station's independent EAS equipment remains responsible for emergency alerting; nothing here changes that.

## What was built

### D1 Native combined RBDS RadioText
- `isadoraair/wx_radiotext.py` (shared by the web application and RBDS) composes one text line from facts already on disk: the effective observation provider's reading (with the configured fallback locality), then NWS alerts from the existing alert snapshot, then AMBER-family alerts. No new fetching and no network from the RBDS service.
- Three modes on Weather Configuration: **A Disabled**, **B Existing split output** (the current `rds_temp`/`rds_wind` messages; the default), **C Combined**. A fresh upgrade stays in B: no existing RBDS message is rewritten.
- Rotation: the combined text takes part in the existing RBDS rotation as an ordinary message (source type `wx`), one slot per line, each with its own deadline.
- Alerts: home-area first, then severity; a critical alert overrides routine text. Test, cancelled and expired alerts never appear. The NWS master switch and the alert-area confirmation gate apply. Each alert type has a RadioText eligibility setting with non-surprising defaults (`WeatherAlertType.radiotext`, empty = the type's built-in default). AMBER-family text has its own operator switch and a deterministic priority.
- Outages: an unreadable source is "unknown", never "all clear"; text is dropped at its alert's expiry even between polls or with the poller stopped; a result never outlives its `expires_at`; stale data is never shown.
- Administration: mode selection; an "effective output" panel with a live preview and character count; degraded-source status; a Diagnostics fact `rbds_weather_radiotext` (degraded only, never critical) that names conflicting, obsolete or misconfigured RBDS messages (for example a split mode with no message reading `rds_temp.txt`).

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
5. **WRJE updater `weather_root`** change is a documented operator-run SSH procedure only. Nothing in the repository touches the protected updater runtime.

## Proposed release contract (derived from the actual diff)

| Item | Needed? |
|---|---|
| Schema | `weather.0014_weatherconfig_rbds_weather_radiotext` (three AddField: `rbds_weather_mode` default `off`, `rbds_amber_enabled` False, `WeatherAlertType.radiotext` nullable) and `rbds.0017_alter_rbdsmessage_source_type` (choices only). Both classified additive by `build_probe_payload` (`weather/tests/test_iweather_release_d_migrations.py`). |
| Static files | None (the new script is inline in an existing admin template). No `collectstatic`. |
| Python dependencies / system packages | None. |
| systemd units/timers, Nginx | None. |
| Protected updater runtime | None. |
| Audio engine | Not required. |
| Restarts | Gunicorn, then Monitoring, then the RBDS service (updater order). A restart of the RBDS service briefly interrupts RDS output. Weather timers and pollers are not restarted. |
| Backup/restore | `weather-beds` lives inside `carts/`, already backed up and restored. Nothing new to add. |

After install, the station is still in mode B: operators choose A/B/C on Weather Configuration. Existing RBDS messages are not changed.

## Known limitations
- Qualified with recorded fixtures and simulated time; no live alert was injected anywhere. Natural acceptance (a real NWS or AMBER alert appearing in RadioText) can only happen after installation.
- Real receiver display of the combined text (character handling, scroll behaviour) is not verified; the 64-character RadioText limit is enforced in code and tests.
- The browser check runs real Chromium against pages and endpoint replies rendered inside the test sandbox; Playwright cannot launch inside that sandbox. It does not exercise a live Django server.
- `R0158MigrationContractTests` and `R0159MigrationContractTests` fail identically on the unmodified r0168 baseline (`InvalidMigrationPlan`: their baseline does not hold later apps at earlier states). They were not touched (DEFERRED).

## iWeather project status
Release A (alerts, guarded publication), B (observations, provider/identity), C (unified alert administration, music bed) and D (native RBDS, upload, provenance, provisioning) complete the work order's scope. Remaining items are operational: the KOGR/WRJE installs and RBDS migrations (plans here), the WRJE updater `weather_root` maintenance, natural alert acceptance, and the legacy cleanup audit (keep Track 51519, archived scripts, legacy units and WRJE recovery material; nothing is removed by this release).
