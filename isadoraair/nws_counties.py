"""NWS county codes: the shipped catalogue, validation and county -> SAME mapping.

Pure Python and offline on purpose, like ``isadoraair.wx_alert_state``: Django (admin, model, diagnostics) and
``weather_ingest`` (its own virtualenv, no Django) share this one implementation, and the admin never depends on a
live NWS request.  The data file ``isadoraair/data/nws_counties.json`` is built by
``weather_ingest/tools/build_nws_county_catalogue.py``; see ``docs/NWS_COUNTY_CATALOGUE.md``.

An NWS county code (UGC) is a two-letter state, ``C`` and three digits, e.g. ``KSC143``.  A ``Z`` code names a public
forecast zone.  Only county codes may be configured for a county list: NWS answers a county query with both
county-based and zone-based alerts, but a zone query omits the county-based ones -- tornado and severe thunderstorm
warnings and watches among them.

NWS rejects a whole request that contains one malformed code, and answers a well-formed code that does not exist with
an ordinary empty result.  Validation against the catalogue is what prevents both.
"""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path

CATALOGUE_PATH = Path(__file__).resolve().parent / "data" / "nws_counties.json"
MAX_COUNTIES = 50

_UGC_RE = re.compile(r"^[A-Z]{2}[CZ][0-9]{3}$")
_SEPARATORS = re.compile(r"[,\s]+")


class CatalogueError(RuntimeError):
    """The shipped catalogue is missing, damaged or does not match its own checksum."""


def catalogue_checksum(counties):
    """SHA-256 of the canonical JSON form of the ``counties`` mapping."""
    canonical = json.dumps(counties, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def catalogue():
    """The verified catalogue: ``{"meta": ..., "counties": {code: [name, state, same]}}``."""
    try:
        data = json.loads(CATALOGUE_PATH.read_text(encoding="utf-8"))
        counties, expected = data["counties"], data["meta"]["counties_sha256"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CatalogueError(f"NWS county catalogue is unusable: {exc}") from exc
    if not isinstance(counties, dict) or not counties or catalogue_checksum(counties) != expected:
        raise CatalogueError("NWS county catalogue does not match its recorded checksum")
    return data


def _counties():
    return catalogue()["counties"]


def is_known(code):
    return code in _counties()


def label(code):
    """``"Buchanan, MO"``, or None for a code that is not in the catalogue."""
    entry = _counties().get(code)
    return f"{entry[0]}, {entry[1]}" if entry else None


def describe(code):
    """``"MOC021 (Buchanan, MO)"``; an unknown code is returned as it is."""
    name = label(code)
    return f"{code} ({name})" if name else str(code)


def same_code(code):
    """The six-digit SAME code of a county, or None when unknown."""
    entry = _counties().get(code)
    return entry[2] if entry else None


def is_forecast_zone(code):
    return bool(isinstance(code, str) and _UGC_RE.match(code) and code[2] == "Z")


def split_codes(text):
    """Codes from operator text: one per line and/or comma-separated, blanks ignored."""
    return [part for part in _SEPARATORS.split(text or "") if part]


def validate_counties(raw):
    """``(codes, problems)`` for an explicit county list.

    ``codes`` is trimmed, upper-case and without duplicates, in the given order.  The list is usable only when
    ``problems`` is empty; every caller (admin form, model, ingestion) applies the same rules."""
    if not isinstance(raw, (list, tuple)):
        return [], ["The county list must be a list of NWS county codes."]
    codes, problems = [], []
    try:
        catalogue()
    except CatalogueError as exc:                  # nothing can be confirmed: unusable, never an empty list
        return [], [f"{exc}."]
    for item in raw:
        if not isinstance(item, str):
            problems.append(f"{str(item)[:40]!r} is not text.")
            continue
        code = item.strip().upper()
        if not code or code in codes:
            continue
        if not _UGC_RE.match(code):
            problems.append(f"{code[:40]!r} is not an NWS county code (two-letter state, C, three digits, "
                            "e.g. KSC143).")
        elif code[2] == "Z":
            problems.append(f"{code} is a forecast-zone code. Zone lookups leave out tornado and severe "
                            "thunderstorm warnings and watches, so use the county code (with a C) instead.")
        elif not is_known(code):
            problems.append(f"{code} is not in the NWS county list. NWS would accept it without an error and "
                            "return no alerts.")
        else:
            codes.append(code)
    if not codes and not problems:
        problems.append("At least one county is required.")
    if len(codes) > MAX_COUNTIES:
        problems.append(f"At most {MAX_COUNTIES} counties are allowed ({len(codes)} given).")
    return codes, problems


def normalize_legacy_code(raw):
    """``(code, problem)`` for the single legacy ``nws_alert_zone`` value.

    Deliberately more tolerant than an explicit list: an existing forecast-zone or uncatalogued code keeps being
    polled exactly as before (diagnostics warn about it).  Only a value NWS would reject is unusable."""
    code = raw.strip().upper() if isinstance(raw, str) else ""
    if not _UGC_RE.match(code):
        return None, f"nws_alert_zone {raw!r} is not an NWS county or zone code (e.g. KSC143)."
    return code, None


def resolve_coverage(counties, legacy_zone):
    """``(codes, source, problems)``: what is monitored.  ``counties`` None means the legacy single code.

    ``source`` is "counties" or "legacy".  An unusable explicit list is a problem, never a fallback to the legacy
    code and never an empty list: both would silently stop monitoring counties the operator selected."""
    if counties is None:
        code, problem = normalize_legacy_code(legacy_zone)
        return ([code] if code else []), "legacy", ([problem] if problem else [])
    codes, problems = validate_counties(counties)
    return ([] if problems else codes), "counties", problems
