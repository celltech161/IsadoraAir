# iWeather Release B: independent review guide

| | |
|---|---|
| Branch | `engineering/iweather-release-b`, https://github.com/celltech161/IsadoraAir/tree/engineering/iweather-release-b |
| Start | r0166, `90c2a9bfa8ec35cefa49e17b12e9c9f73dff6ede`, tree `5355f1aee4a01bdf28304dc8a5a64e0c17cf09cf`; canonical main, no later release |
| Candidate | the branch head. Its commit and tree are given in the handoff message, since a file cannot contain its own commit. |
| Compare | https://github.com/celltech161/IsadoraAir/compare/90c2a9bfa8ec35cefa49e17b12e9c9f73dff6ede...engineering/iweather-release-b |

Only the head was qualified. The commits are ordered for reading; intermediate ones were not tested alone.

## Commits

| Commit | Subject |
|---|---|
| `ba90706` | iWeather: one form for observations, with GW3000 and NWS station drivers |
| `5c1df56` | iWeather: settings for the observation source, spoken identity and products |
| `b6f35f3` | iWeather: announcements from any source, or none, in the station's own words |
| `adce9d4` | iWeather: decide who may report to the gateway receiver |
| `4a95e84` | iWeather: Admin sections, NWS station lookup and source-aware Weather Health |
| `d841399` | iWeather: plan/apply provisioning for an existing station |
| `cdf497f` | iWeather: choose the wind wording from the rounded values, as KOGR's forecasts do |
| `b885926` | iWeather: Release B documents. **The candidate of the first review.** |
| next | iWeather: review corrections and the gateway's NWS fallback |
| head | iWeather: Release B documents after the review |

The corrections alone: https://github.com/celltech161/IsadoraAir/compare/b885926aaef7950c096c079b3a46f01f3e7cc5a6...engineering/iweather-release-b

## Where the corrections are

| Correction | Code | Tests |
|---|---|---|
| 1. Temperature fallback | `current_temp.py` `build_announcement`, `main`; `wx_forecast.py` `present_period_text` | `test_iweather_announcements.TemperatureProductTests` |
| 2. Observed weather wording | `update_local_wx_data.py` `sky_words`, `_wintry_words`; `conditions.py` `read_sky`, `_outdoors` | `test_iweather_poller.SkyWordingTests`, `ConditionsTests` |
| 3. Identity | `weather/identity.py` | `test_iweather_release_b.IdentityTests` |
| 4. Precipitation; alert refresh; rotations | `drop_contradicted_precip`; `_trigger_current_temp`; `weather/wx_rotations.py`, `_product_off`, `_warn_about_rotations` | `PrecipitationWordingTests`; `AlertTriggerTests`; `RotationReminderTests` |
| NWS contact | `weather/models.py`, `dump_weather_config.py`, `wx_station_config.user_agent` | `ContactTests`, `ClientIdentityTests` |
| PWS-to-NWS fallback | `wx_observations.choose`; `observation_providers.fallback_driver_for`, `current_observation`, `update_status`; `update_local_wx_data._observe`; `diagnostics._with_fallback` | `FallbackTests`, `test_the_nws_fallback_through_an_outage` |

## Where to look

| File | Review for |
|---|---|
| `isadoraair/wx_observations.py` | the common form; missing versus zero; freshness; the moved calculations |
| `weather_ingest/lib/observation_providers.py` | NWS units, quality flags, timeouts, retry limits, what is kept in an outage |
| `weather_ingest/update_local_wx_data.py` | from `rds_texts` to the end: alerts first, then observations, each failing alone |
| `weather_ingest/lib/conditions.py` | KOGR's sentence, and its parts when values are missing |
| `weather_ingest/wx_forecast.py` | `drop_contradicted_precip`, `build_announcement` |
| `weather_ingest/current_temp.py` | `build_announcement`, the fallback, `main` |
| `isadoraair/wx_products.py` | reuse of unchanged audio; the routine-speech turn |
| `isadoraair/wx_announcement.py` | placeholder substitution, and what is refused |
| `isadoraair/wx_station_config.py`, `weather/services.py`, `weather/views.py` | who may report; fail closed; no secret in messages or files |
| `weather/identity.py` | who receives KOGR's words |
| `weather/diagnostics.py` | `_check_observation_source`, `_product_use`, `_for_provider` |
| `deploy/provision_iweather.py` | runs as root: what each step touches, and refusals |

Reconciliation of alerts, the coordinator, publication and analysis code are unchanged. `lib/nws_alerts.py` gains one
function, `forget_alert_words`, used when a product is turned off. `clean_alert_text` removes any office name.

## Tests

Every run used the disposable database and sandbox runner, from the checkout:

```bash
production/tests/run_with_validation_service.sh "$PYTHON" -B manage.py test LABELS --noinput
```

| Labels | Result |
|---|---|
| **After the corrections:** `weather weather_ingest` | 1,024 run, OK |
| **After the corrections:** provisioning, updater manifest and migration probe, r0163/r0164/r0166 contracts, documents | 119 run, OK |
| At `b885926`: publication, analysis backend, alert playout, monitoring probe | 164 run, OK |
| At `b885926`: restore, backup, runtime requirements, TTS, unit templates, provisioning | 556 run, 5 skipped, 1 failure |

The one failure, `test_tts_service.DependencyAndHostIsolationTests.test_product_source_has_no_station_or_cpu_affinity_assumptions`,
is inherited: it is in the r0165 baseline record, and this branch changes nothing in `isadoraair/tts` or that test. It
objects to a voice name in `voice_catalog.py`. The groups marked `b885926` cover code the corrections do not touch.

`manage.py check` reports no issue and `makemigrations --check` no change. The complete suite was not run; it belongs to
the release candidate. Its r0166 baseline does not pass: 1,102 test IDs fail or error on r0166, all inherited from
r0165. None was touched or reclassified here.

**Wording comparison with r0166.** Both versions of the announcers were given the same 1,728 combinations of
temperature, humidity, wind, pressure, trend, sky and rain, with KOGR's identity. The temperature product was identical
in all of them. Both forecast products were identical in 1,656. The other 72 are one reading (-3.2 degrees, wind 15)
where r0166 rounded the apparent temperature twice and said one degree less than its own temperature product. Repeated
after the corrections, all 1,728 are identical to `b885926`. The script is not in the repository.

**Fixtures.** `observations/kstj_*.json`: public KSTJ reports. `nws_forecast_repeated_rain_20261218.json`: the public
forecast KOGR received. Neither contains station data or contacts.

**Changed expectations, on purpose**

- `test_diagnostics.py`, `test_flac_diagnostics.py`: classes about gateway files and products now set up a station that
  uses them, because a new station no longer does.
- `test_speech_paths.py`: the fixed "Oak Grove Radio" tag assertion is removed; the tag is a setting.
- `test_r0163_release.py`, `test_r0164_release.py`, `test_r0166_release.py`: `weather.0011` is listed as a later
  migration. Their historical assertions are kept.

## For release preparation

- **Migration:** `weather.0011_iweather_observations_identity`, additive, 16 `AddField`.
- **Restart:** `isadoraair-gunicorn`, then `isadoraair-monitoring` (it runs Weather Health). The engine has no change.
  The `wx-*` timers take the new code at their next run.
- **Static files, Python packages, system packages:** none.
- **Protected runtime, updater:** no change.
- **systemd:** five `wx-*.service` templates change in `Description=` only. These units are not among those the updater
  manages. Stations do not need the change.
- **During an update,** a weather timer that fires between checkout and migration can fail once; its next run succeeds.
- **Before the update at KOGR:** save the gateway's passkey (`docs/IWEATHER_OBSERVATIONS.md`, "The gateway's passkey").
- **Recovery:** forward only. The migration is not reversed and r0166 is not restored; a fault found after installation
  is corrected by settings, by turning a product off, or by a new release.
