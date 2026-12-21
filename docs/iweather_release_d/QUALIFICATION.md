# iWeather Release D: focused qualification

Run at the candidate with `production/tests/run_with_validation_service.sh` (disposable database, sandbox), niced and in concurrent parts. The full ~7,100-test suite is reserved for release preparation.

## Three kinds of evidence (kept apart)

**1. Recorded production evidence (2026-12-21, KOGR on r0168; observed by the operator, not produced here).** An active Winter Weather Advisory, `KTOP.WW.Y.0006`: announce off, remind on, beeps off, critical off; empty description and text; reminder and stale reminder present; the coordinator's record inactive with no alerts or items, sources AMBER ok / NWS ok, no error; no `WxAlert` file or Track; timed reminders not in use. Weather Health check 26 `generated_artifact:wx_alert` went critical ("An alert is active but wx_alert.flac has never been generated"). This evidence shows the false positive (B3) and that the forecasts omitted the reminder (B4); it shows the coordinator correctly announced nothing. It is **not** evidence of an urgent announcement, a beep, RadioText of an alert, or a forecast speaking a reminder.

**2. Simulated regression qualification (this branch).** Reconstructed, sanitized fixtures built from the evidence above (the advisory's fields, empty state, no file) and simulated time; nothing injected into live station data, nothing rendered, published or inserted. Results below.

**3. Outstanding natural-event acceptance (after installation, not claimed).** An urgent announcement and beep for a real warning; RadioText showing a real alert; a forecast airing a real reminder and dropping it when the advisory ends; Weather Health staying quiet through a real reminder-only advisory. See the installation plans.

## Final targeted correction (B3.1, B3.2)

Reproduced first: with the baseline step removed from the shared assessment, the three `FirstReadableSourceBaselineTests` cases for a previously unavailable NWS or AMBER source fail (critical or wrongly "required"), and pass with it. The allowance tests fail on the earlier c3643ab behaviour for a newly discovered AMBER alert and an NWS alert with an old issue time (no allowance, so critical during normal generation).

| Run | Result |
|---|---|
| `weather` (all 23 modules, two halves) | 342 + 258 = 600 OK (`test_wx_alert_requirement` now 50) |
| `weather_ingest` (all) + provisioning + WRJE procedure | 699 OK (`test_wx_alert_coordinator` now 72, incl. `RequiredSinceTests`) |
| `manage.py check`; `makemigrations --check --dry-run` | no issues; no changes (the new state field is a JSON key, not a model field) |
| `rbds`, update-center contract groups | not rerun: nothing they cover changed since the previous qualification (527 OK; 25 + 209 OK; inherited failures unchanged) |

Intentionally changed expectations: in `test_diagnostics` the "required but artifact missing" fixture now carries the coordinator's `required_since` (12 minutes ago), because the allowance is measured from it rather than from the NWS issue time; the `test_wx_alert_requirement` tests that used `sent` use `required_since` or the snapshot's poll time. No assertion about the outcome was weakened.

Remaining limitation: a coordinator that cannot complete its first write after something becomes required (a lock timeout or an external kill before it) leaves only the poll time as evidence; while polls keep committing, Health shows it as being prepared for one window per poll rather than critical. An unexpected exception inside a pass, and every explicit failure (synthesis, publication, audio identity, delivery nudge), is recorded and critical at once.

## Corrective findings: reproduced first, then fixed

| Finding | Reproduction before the fix | After |
|---|---|---|
| B1 RadioText cut at 64 | 49,946 of 49,950 generated lines (events x the 150 longest bundled place names x 3 deadlines) broken or cut | 0 broken (`test_radiotext_fit`, 13 tests; plus the existing RadioText suites) |
| B2 WRJE procedure | n/a (document); static check against the repository: the old text named `/usr/local/libexec/isadoraair-updater` and `isadoraair-updater.service` | the embedded scripts run against disposable files with stand-in `systemctl`/`updaterctl`, and the facts are checked against shipped source (11 tests) |
| B3 Health false positive | the KOGR fixture on the unfixed `weather/diagnostics.py`: 3 tests failed (`needs_attention` for a reminder-only advisory) | `test_wx_alert_requirement` (35) passes; scenarios: reminder-only (timed off), timed on not due / due / failed, upcoming, published and waiting, delivered, baseline, in progress, stalled, older file, missing file/Track/unready Track, provenance mismatch, failed nudge and recovery, independent NWS/AMBER, cancellation/expiry, read-only |
| B4 forecast omission | the KOGR advisory on the unfixed `nws_alerts`/`wx_forecast`: WxObs lacked the reminder | `test_forecast_reminders` (22): all four Announce/Reminder combinations, WxTemp, both forecast products, timed reminders, multiple alerts/segments, duplicates, cancellation/expiry/disablement, stale wording, AMBER, record compatibility, the bounded refresh |

## Results (focused; the full suite is reserved for release preparation)

Run at the candidate with `production/tests/run_with_validation_service.sh` (disposable database, sandbox), niced and in at most three concurrent parts.

| Run | Result |
|---|---|
| `weather` (23 modules, two halves) | 342 + 243 = 585 OK |
| `weather_ingest` (all 32 modules + the 2 new) + `isadoraair.tests.test_iweather_provisioning` + `test_wrje_updater_procedure` | 693 OK |
| `rbds` | 527 OK |
| `updatecenter` r0163, r0164, r0166, iweather migrations | 25 OK |
| `updatecenter` r0167, r0168, manifest, planner, probe, probe history, wire validation, manifest bridge | 209 OK |
| `updatecenter` r0154, probe integration, gen7 heterogeneous probe | 22 OK, 1 error (inherited, below) |
| `manage.py check`; `makemigrations --check --dry-run` | no issues; no changes |
| Not rerun (no change since the first Release D qualification): the browser check (no template or script changed), the library write-metadata/media suites, r0123/r0138-r0149 migration classes | see the first qualification below |

First Release D qualification (before the corrections, same method): weather 550, rbds 527, weather_ingest+provisioning+library 805, update-center groups 25 + 136 + 5 + 18 + 63, Chromium browser check passed.

### Inherited failures (identical on the unmodified r0168 baseline `8225731`; DEFERRED)
* `R0158MigrationContractTests` and `R0159MigrationContractTests` (`InvalidMigrationPlan`: the baseline does not hold later apps at earlier states).
* `Gen7HeterogeneousProbeCompatibilityTests.test_legacy_current_probe_accepted_then_real_target_probe_stops_at_manual_review` (`ValueError: Cannot query "Group object (1)": Must be "Group" instance` while migrating `authz` backwards): confirmed in a temporary worktree of `8225731`, since removed.
* A single invocation that mixes the r0163 contract class with the gen7 class makes r0163's migration-executor test fail with `InvalidMigrationPlan` (the failed gen7 setUp leaves the database mid-migration); each group passes in its own invocation, as above.

## Intentionally changed test expectations
* Earlier-release contract tests (r0163, r0164, r0166, r0167, r0168): the two new migrations are "later migrations", `rbds.0016` joins the r0167/r0168 baselines, plan-order assertions compare sorted refs. No behaviour expectation weakened.
* Provenance tests no longer rely on `serialized_rollback`.
* B3: `test_diagnostics`, `test_flac_diagnostics` and `test_nws_fetch_visibility` used placeholder alerts (no key, no expiration, no coordinator record) and a station whose alert areas were unconfirmed; the coordinator would never announce those, so the fixtures are now realistic records (a current warning, a coordinator record, confirmed alert areas). Every assertion about the outcome is kept; "ready" now requires a published record, as it must.
* B4: `test_nws_alert_outputs`: after the NWS message of an announced-and-reminded alert expires, the forecast says the stale-source reminder instead of nothing. The negative control "the forecast ignores the end" still detects its mutation.

## D3 acceptance table

| Case | Expected | Test |
|---|---|---|
| Normal publication | provenance matches | `test_provenance_tag_edits` |
| Authorised cue adjustment (Save PATCH + write-metadata) | no false error | yes |
| Authorised metadata edit | no false error; `metadata_edits` entry appended | yes |
| Unauthorised audio replacement | detected | yes |
| Replacement before an edit | not silently accepted | yes |
| Failed edit | evidence retained, no rebinding | yes |
| Regeneration | clean | yes |
| r0168-era sidecar (no `metadata_edits`) | still verifies | yes |

## Browser check (what it covers)
Weather Configuration: RadioText section, mode field, preview text and character count; music bed field with Browse Server and the new drop zone; a refused drop (reason shown, path unchanged); an accepted upload through the button (path filled, Save asked for); Browse Server opening; the Weather Alert Types Radiotext column; the RBDS message form's iWeather source. No page error, console error (other than the browser's own note of the deliberately refused upload) or failed static request. Screenshots were reviewed by hand.

Reproduce: render with `manage.py test weather.tests.render_release_d_artifact` in the runner, then `python -I docs/iweather_release_d/browser_check.py <log> <outdir>` with a Python that has Playwright.

## Not covered
Live alerts, real RBDS hardware display, a running station, WRJE.
