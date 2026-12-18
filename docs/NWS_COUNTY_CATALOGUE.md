# NWS county and zone catalogues

`isadoraair/data/nws_counties.json` lists the NWS county codes with county name, state and six-digit SAME code.
`isadoraair/data/nws_zones.json` lists the NWS public forecast zones with name and state. Together they validate
`WeatherConfig.nws_alert_areas` (a home county and up to seven more counties or zones), show names in the admin and in
spoken alerts, and tell the poller which configured areas an alert covers. Both are read from disk; nothing in
IsadoraAir downloads them.

## Source

| | |
|---|---|
| Counties, names, states | `https://api.weather.gov/zones?type=county&include_geometry=false` |
| SAME codes (state numbers and cross-check) | `https://www.weather.gov/source/nwr/SameCode.txt` |
| Acquired | 2026-12-17 |
| Counties | 3,269 |
| Integrity | SHA-256 of both source files and of the county table are in the file's `meta`. The table's checksum is verified on every load; a mismatch makes a county list unusable (reported), never empty. A station without a list does not need the catalogue to poll |

**Rights.** NWS information is in the public domain unless marked otherwise
([NWS disclaimer](https://www.weather.gov/disclaimer)) and may be redistributed. The file is derived by IsadoraAir and
is not an official NWS product; no NOAA or NWS endorsement is implied.

## SAME codes

SAME is `0` + state FIPS number + the county code's three digits. Every code was checked against the radio list, and
871 recorded alerts that name counties agreed without exception. 23 counties are missing in the radio list, which is
older (some Alaska areas, Micronesia, and Oglala Lakota, South Dakota); they are listed in `meta.same_not_in_nwr_list`.
Counties that no longer exist (Shannon, South Dakota) are not in the catalogue.

## Update

NWS changes counties rarely. To update:

```bash
mkdir nws-county-sources && cd nws-county-sources
```

```bash
curl -sS -A "weather-county-catalogue" -H "Accept: application/geo+json" -o zones-county.json "https://api.weather.gov/zones?type=county&include_geometry=false"
```

```bash
curl -sS -A "weather-county-catalogue" -o SameCode.txt "https://www.weather.gov/source/nwr/SameCode.txt"
```

Then, in the checkout, with the date of the download:

```bash
python3 weather_ingest/tools/build_nws_county_catalogue.py --zones PATH/zones-county.json --same PATH/SameCode.txt --acquired YYYY-MM-DD
```

The tool stops on incomplete or contradictory sources. The same sources always give the same file; `--check` compares
without writing. Review the difference: a removed county makes every saved list that contains it unusable until the
operator edits it. Then run `weather_ingest.tests.test_nws_areas`.

## Public forecast zones

| | |
|---|---|
| Source | `https://api.weather.gov/zones?type=public&include_geometry=false` |
| Acquired | 2026-12-17 |
| Zones | 4,080 |
| Integrity | SHA-256 of the source file and of the zone table in the file's `meta`, verified on every load like the county table |

A zone may be an additional area, never the home area: a forecast-zone query omits county-based alerts, among them
tornado and severe thunderstorm warnings and watches. A recorded combined request for a county and two zones
(`weather_ingest/tests/fixtures/nws/combined_county_zone_lookup.json`) confirms that one request answers the union of
its parts. To update, download the source the same way:

```bash
curl -sS -A "weather-zone-catalogue" -H "Accept: application/geo+json" -o zones-public.json "https://api.weather.gov/zones?type=public&include_geometry=false"
```

```bash
python3 weather_ingest/tools/build_nws_zone_catalogue.py --zones PATH/zones-public.json --acquired YYYY-MM-DD
```

`--check` compares without writing. A removed zone makes every saved list that contains it unusable until the operator
edits it. Then run `weather_ingest.tests.test_nws_areas`.
