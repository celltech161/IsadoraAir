# Recorded NWS answers for the alert tests

| File | Content |
|---|---|
| `two_state_winter_storm.json` | Two live messages of ONE Winter Storm Warning (Washington and Idaho), as `alerts/active` served them on 2026-12-17 |
| `recorded_answers.json` | Recorded answers for eleven counties whose events have one message each, with the snapshot and spoken fingerprint that r0165 (`d0308be`) produced from them |
| `kansas_city_winter_storm.json` | Five Kansas City office products of January 2026 for eight Kansas/Missouri counties. The wording, areas, times and event codes are real (Iowa Environmental Mesonet archive); they were converted to API features, so message ids and references are synthetic |

| `recorded_convective_warnings.json` | Every message of two real warnings as `api.weather.gov/alerts` served them on 2026-12-18 (fetch times inside): a Severe Thunderstorm Warning for two Delaware and two Maryland counties with its partial cancellation, and a confirmed Tornado Warning in Marion County, Tennessee, with its statements. Features are unchanged |
| `combined_county_zone_lookup.json` | One combined request for a county and two forecast zones, and the three single lookups (see `test_nws_areas`) |

Except where a file says otherwise, only the fields the software reads are kept. NWS products are in the public domain.
Tests never contact NWS.
