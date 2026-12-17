#!/usr/bin/env python3
"""Build isadoraair/data/nws_counties.json from the two authoritative NWS lists.

Development tool only: nothing in IsadoraAir runs it, and it needs only the standard library.  Download the sources
(docs/NWS_COUNTY_CATALOGUE.md has the commands), then:

    python3 weather_ingest/tools/build_nws_county_catalogue.py \\
        --zones zones-county.json --same SameCode.txt --acquired 2026-12-17

The same inputs always produce the same file.  ``--check`` compares instead of writing.

The county list, names and states come from the NWS API.  SAME = "0" + state FIPS + the three county digits; the
state FIPS numbers are derived from the NOAA Weather Radio SAME list and must be unambiguous, and every county in
both lists must agree.  Counties the (older) radio list does not contain are recorded in ``same_not_in_nwr_list``.
"""
import argparse
import collections
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from isadoraair.nws_counties import CATALOGUE_PATH, catalogue_checksum  # noqa: E402

ZONES_URL = "https://api.weather.gov/zones?type=county&include_geometry=false"
SAME_URL = "https://www.weather.gov/source/nwr/SameCode.txt"


def build(zones_bytes, same_bytes, acquired):
    same_names = {}
    for line in same_bytes.decode("utf-8").splitlines():
        if line.strip():
            code, name = line.strip().split(",", 1)
            same_names[code] = name
    fips = collections.defaultdict(set)
    for code, name in same_names.items():
        fips[name.rsplit(",", 1)[-1].strip()].add(code[1:3])
    ambiguous = {state: sorted(numbers) for state, numbers in fips.items() if len(numbers) != 1}
    if ambiguous:
        raise SystemExit(f"State FIPS numbers are ambiguous in the SAME list: {ambiguous}")

    document = json.loads(zones_bytes)
    if document.get("type") != "FeatureCollection" or (document.get("pagination") or {}).get("next"):
        raise SystemExit("The zones answer is not one complete FeatureCollection.")
    counties, unlisted = {}, []
    for feature in document["features"]:
        p = feature["properties"]
        code, name, state = p["id"], " ".join(p["name"].split()), p["state"]
        if not re.fullmatch(r"[A-Z]{2}C[0-9]{3}", code) or p["type"] != "county" or state != code[:2] or not name:
            raise SystemExit(f"Unexpected county record: {code} {p}")
        if code in counties:
            raise SystemExit(f"Duplicate county code: {code}")
        same = "0" + next(iter(fips[state])) + code[3:]
        counties[code] = [name, state, same]
        if same not in same_names:
            unlisted.append(code)
    counties = dict(sorted(counties.items()))
    return {
        "meta": {
            "title": "NWS counties and county equivalents",
            "source": "NOAA / National Weather Service",
            "source_files": [
                {"url": ZONES_URL, "sha256": hashlib.sha256(zones_bytes).hexdigest()},
                {"url": SAME_URL, "sha256": hashlib.sha256(same_bytes).hexdigest()},
            ],
            "acquired": acquired,
            "rights": "US Government work in the public domain (https://www.weather.gov/disclaimer). Derived by "
                      "IsadoraAir; not an official NWS product, and no NOAA/NWS endorsement is implied.",
            "count": len(counties),
            "counties_sha256": catalogue_checksum(counties),
            "same_not_in_nwr_list": sorted(unlisted),
        },
        "counties": counties,
    }


def render(data):
    lines = ",\n".join(f"  {json.dumps(code)}: {json.dumps(value, ensure_ascii=False)}"
                       for code, value in data["counties"].items())
    meta = json.dumps(data["meta"], indent=2, ensure_ascii=False).replace("\n", "\n ")
    return f'{{\n "meta": {meta},\n "counties": {{\n{lines}\n }}\n}}\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--zones", required=True, type=Path)
    parser.add_argument("--same", required=True, type=Path)
    parser.add_argument("--acquired", required=True, help="Download date, YYYY-MM-DD")
    parser.add_argument("--check", action="store_true", help="compare with the shipped file instead of writing")
    args = parser.parse_args()
    text = render(build(args.zones.read_bytes(), args.same.read_bytes(), args.acquired))
    if args.check:
        same = CATALOGUE_PATH.read_text(encoding="utf-8") == text
        print("identical" if same else "DIFFERENT")
        return 0 if same else 1
    old = json.loads(CATALOGUE_PATH.read_text())["counties"] if CATALOGUE_PATH.exists() else {}
    CATALOGUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CATALOGUE_PATH.write_text(text, encoding="utf-8")
    new = json.loads(text)["counties"]
    print(f"{len(new)} counties; added {sorted(set(new) - set(old))[:20]}; removed {sorted(set(old) - set(new))[:20]}; "
          f"changed {sorted(c for c in set(old) & set(new) if old[c] != new[c])[:20]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
