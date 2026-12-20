# iWeather Release D: focused qualification

Run at the candidate with `production/tests/run_with_validation_service.sh` (disposable database, sandbox), niced and in concurrent parts. The full ~7,100-test suite is reserved for release preparation.

## Results

| Run | Result |
|---|---|
| `weather` (22 modules, run in two halves) | 313 + 237 = 550 tests OK |
| `rbds` | 527 OK |
| `weather_ingest` + `isadoraair.tests.test_iweather_provisioning` + library write-metadata/media suites (`test_authz_category_track_enforcement`, `test_library_bulk_edit_r0125`, `test_media_publication`, `test_fx_cart_browser`) | 805 OK |
| `updatecenter` r0163, r0164, r0166 (+ iweather migrations) | 25 OK |
| `updatecenter` r0167, r0168, probe, manifest, planner | 136 OK |
| `updatecenter` r0123, r0138-r0149, r0154 migration classes | 5 + 18 OK |
| `updatecenter` r0154, r0158, r0159, schema health, security contract, probe integration | 63 OK, 2 pre-existing errors (r0158/r0159 contract tests; identical on the unmodified r0168 baseline) |
| `manage.py check`; `makemigrations --check --dry-run` | no issues; no changes |
| Browser check (`browser_check.py`, real Chromium) | PASSED |

## Intentionally changed test expectations
Only the earlier-release contract tests (r0163, r0164, r0166, r0167, r0168): the two new migrations are listed as "later migrations", `rbds.0016` joins the r0167/r0168 baselines, and plan-order assertions compare sorted refs. No expectation about behaviour was weakened. The provenance tests no longer rely on `serialized_rollback` and stand in for the authorization layer.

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
