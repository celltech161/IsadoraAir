# iWeather Release C: independent review guide

| | |
|---|---|
| Branch | `engineering/iweather-release-c`, https://github.com/celltech161/IsadoraAir/tree/engineering/iweather-release-c |
| Start | canonical main `b09efd1a7f7b5275f02c7fccc19070795ffe40e8` (r0167) |
| Candidate | the branch head. Its commit and tree are given in the handoff message, since a file cannot contain its own commit. |
| Compare | https://github.com/celltech161/IsadoraAir/compare/b09efd1a7f7b5275f02c7fccc19070795ffe40e8...engineering/iweather-release-c |

Only the head was qualified. The commits are ordered for reading; intermediate ones were not all tested alone.

## Commits

| Commit | Subject |
|---|---|
| `16c3ea0` | Unify Weather and AMBER alert administration |
| `6f1b994` | Let each alert source operate when the other cannot |
| `aa184d4` | Expire AMBER wording through an IPAWS outage and report the outage |
| `3ac5c49` | Add an optional music bed to the two forecast recordings |
| `9e69531` | Regenerate a forecast from the admin without blocking the web service |
| `873ba21` | Test the earlier release contracts with the two new migrations |
| `9be85a8` | Align the note under the regeneration buttons with the field |
| `cbd4a1c` | iWeather: Release C documents (the head first reviewed) |
| `4a28adf` | Honor switched-off and expired alerts everywhere; fail closed on the render lock |
| `5c512fc` | The weather jobs find the application from their own location |
| `ea6a080` | A routine product that is not being made needs attention |
| head | Documents for the corrections |

For targeted re-review: `git diff cbd4a1c...engineering/iweather-release-c`.

## Where to look

| File | Review for |
|---|---|
| `isadoraair/wx_alert_state.py` | **shared with the engine**: per-source state, disabled versus unknown, `playback_decision` while a source is unreadable, expiry |
| `weather_ingest/wx_alert.py` | `_disabled_sources`, `_retained`, `compose`, the per-source baseline, `coordinate`/`_decide` |
| `weather_ingest/amber_poll.py` | the fetch status record and URL redaction |
| `weather_ingest/lib/nws_alerts.py` | when AMBER wording makes a forecast stale |
| `weather_ingest/lib/music_bed.py` | the filter graph, looping, limits, failures |
| `weather_ingest/wx_forecast.py` | switches, expiry, the render lock, fallback to voice only, `--manual` |
| `isadoraair/wx_products.py` | reuse identity, voice-only fallback, render lock, progress records |
| `weather/forecast_regeneration.py` | the command and environment launched from the web service; stale detection |
| `weather/admin.py`, `weather/forms.py` | permissions (Weather versus AMBER change), absent fields meaning no change, the views |
| `library/templates/admin/library/includes/server_file_picker.html`, `library/services/fx_cart_browser.py` | the picker moved out of FX Carts without changing its behavior |
| `weather/diagnostics.py` | AMBER fetch trouble, the bed checks, the long-stale escalation |
| `library/services/wx_alert_playout.py` | the engine's read of the two switches |
| `weather_ingest/lib/conditions.py` and the three scripts that import the application | the application root |

Publication (`weather/publication.py`, `library/services/media_publication.py`), D4-P analysis, the engine's deck and
transition code, TTS and `speech_audio.py` are unchanged.

## Questions worth checking

1. Can an expired or cancelled alert reach air through the new "unreadable source" allowance? `valid_until` and each
   item's deadline are the bounds.
2. Can a switched-off source still be announced, reminded, beeped or worded?
3. Can two renders of one forecast publish over each other?
4. Can a voice-only fallback be mistaken for a current mixed recording?
5. Can any weather job still depend on import order, `PYTHONPATH` or a station path to start?
6. Can the escalation call a healthy schedule broken? Timer gaps are at most 2 h (one-day) and 3 h (three-day).

## Tests

```
production/tests/run_with_validation_service.sh <venv>/bin/python -B manage.py test weather --noinput
production/tests/run_with_validation_service.sh <venv>/bin/python -B manage.py test weather_ingest.tests --noinput
```

New: `weather/tests/test_release_c_admin.py`, `weather/tests/test_forecast_regeneration.py`,
`weather_ingest/tests/test_music_bed.py` (real FFmpeg),
`weather_ingest/tests/test_standalone_entry_points.py` (subprocesses, no Django or `PYTHONPATH`).

Results, performance, limitations, restarts, acceptance plans and open decisions are in
[ENGINEERING_REPORT.md](ENGINEERING_REPORT.md).
