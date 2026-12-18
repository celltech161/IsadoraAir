#!/usr/bin/env python3
"""Build isadoraair/data/nws_zones.json from the NWS list of public forecast zones.

Development tool only: nothing in IsadoraAir runs it, and it needs only the standard library.  Download the source
(docs/NWS_COUNTY_CATALOGUE.md has the command), then:

    python3 weather_ingest/tools/build_nws_zone_catalogue.py --zones zones-public.json --acquired 2026-12-17

The same input always produces the same file.  ``--check`` compares instead of writing.  Zones whose NWS expiration
date has passed on the acquisition date are left out.
"""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from isadoraair.nws_counties import ZONE_CATALOGUE_PATH, catalogue_checksum  # noqa: E402

ZONES_URL = "https://api.weather.gov/zones?type=public&include_geometry=false"


def build(zones_bytes, acquired):
    document = json.loads(zones_bytes)
    if document.get("type") != "FeatureCollection" or (document.get("pagination") or {}).get("next"):
        raise SystemExit("The zones answer is not one complete FeatureCollection.")
    zones, expired = {}, []
    for feature in document["features"]:
        p = feature["properties"]
        code, name, state = p["id"], " ".join((p.get("name") or "").split()), p.get("state")
        if not re.fullmatch(r"[A-Z]{2}Z[0-9]{3}", code) or p.get("type") != "public" or state != code[:2] or not name:
            raise SystemExit(f"Unexpected zone record: {code} {p}")
        if code in zones:
            raise SystemExit(f"Duplicate zone code: {code}")
        if (p.get("expirationDate") or "9999")[:10] < acquired:
            expired.append(code)
            continue
        zones[code] = [name, state]
    zones = dict(sorted(zones.items()))
    return {
        "meta": {
            "title": "NWS public forecast zones",
            "source": "NOAA / National Weather Service",
            "source_files": [{"url": ZONES_URL, "sha256": hashlib.sha256(zones_bytes).hexdigest()}],
            "acquired": acquired,
            "rights": "US Government work in the public domain (https://www.weather.gov/disclaimer). Derived by "
                      "IsadoraAir; not an official NWS product, and no NOAA/NWS endorsement is implied.",
            "count": len(zones),
            "zones_sha256": catalogue_checksum(zones),
            "expired_left_out": sorted(expired),
        },
        "zones": zones,
    }


def render(data):
    lines = ",\n".join(f"  {json.dumps(code)}: {json.dumps(value, ensure_ascii=False)}"
                       for code, value in data["zones"].items())
    meta = json.dumps(data["meta"], indent=2, ensure_ascii=False).replace("\n", "\n ")
    return f'{{\n "meta": {meta},\n "zones": {{\n{lines}\n }}\n}}\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--zones", required=True, type=Path)
    parser.add_argument("--acquired", required=True, help="Download date, YYYY-MM-DD")
    parser.add_argument("--check", action="store_true", help="compare with the shipped file instead of writing")
    args = parser.parse_args()
    text = render(build(args.zones.read_bytes(), args.acquired))
    if args.check:
        same = ZONE_CATALOGUE_PATH.read_text(encoding="utf-8") == text
        print("identical" if same else "DIFFERENT")
        return 0 if same else 1
    ZONE_CATALOGUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    ZONE_CATALOGUE_PATH.write_text(text, encoding="utf-8")
    print(f"{len(json.loads(text)['zones'])} zones")
    return 0


if __name__ == "__main__":
    sys.exit(main())
