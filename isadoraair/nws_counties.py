"""NWS alert areas: the shipped county and public-zone catalogues, validation and county -> SAME mapping.

Pure Python and offline on purpose, like ``isadoraair.wx_alert_state``: Django (admin, model, diagnostics) and
``weather_ingest`` (its own virtualenv, no Django) share this one implementation, and the admin never depends on a
live NWS request.  The data files ``isadoraair/data/nws_counties.json`` and ``nws_zones.json`` are built by
``weather_ingest/tools/build_nws_county_catalogue.py`` and ``build_nws_zone_catalogue.py``; see
``docs/NWS_COUNTY_CATALOGUE.md``.

An NWS county code (UGC) is a two-letter state, ``C`` and three digits, e.g. ``KSC143``.  A ``Z`` code names a public
forecast zone.  A station's alert areas are one home county followed by up to seven more counties or public zones,
in any states.  The home area must be a county: NWS answers a county query with both county-based and zone-based
alerts, but a zone query omits the county-based ones -- tornado and severe thunderstorm warnings and watches among
them.  An additional zone is for zone-based hazards (winter, heat, wind, fog) in a place the station serves.

NWS rejects a whole request that contains one malformed code, and answers a well-formed code that does not exist with
an ordinary empty result.  Validation against the catalogues is what prevents both.
"""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path

CATALOGUE_PATH = Path(__file__).resolve().parent / "data" / "nws_counties.json"
ZONE_CATALOGUE_PATH = Path(__file__).resolve().parent / "data" / "nws_zones.json"
MAX_AREAS = 8                     # the home county and up to seven more counties or zones

_UGC_RE = re.compile(r"^[A-Z]{2}[CZ][0-9]{3}$")
_SEPARATORS = re.compile(r"[,\s]+")


class CatalogueError(RuntimeError):
    """The shipped catalogue is missing, damaged or does not match its own checksum."""


def catalogue_checksum(counties):
    """SHA-256 of the canonical JSON form of a ``{code: [...]}`` mapping."""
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


@lru_cache(maxsize=1)
def zone_catalogue():
    """The verified public-zone catalogue: ``{"meta": ..., "zones": {code: [name, state]}}``."""
    try:
        data = json.loads(ZONE_CATALOGUE_PATH.read_text(encoding="utf-8"))
        zones, expected = data["zones"], data["meta"]["zones_sha256"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CatalogueError(f"NWS zone catalogue is unusable: {exc}") from exc
    if not isinstance(zones, dict) or not zones or catalogue_checksum(zones) != expected:
        raise CatalogueError("NWS zone catalogue does not match its recorded checksum")
    return data


def _counties():
    return catalogue()["counties"]


def _zones():
    return zone_catalogue()["zones"]


def is_known(code):
    """A catalogued county, or a catalogued public zone."""
    return code in _counties() or (is_forecast_zone(code) and code in _zones())


def label(code):
    """``"Buchanan, MO"`` (a county), ``"Buchanan, MO forecast zone"``, or None for an uncatalogued code."""
    entry = _counties().get(code)
    if entry:
        return f"{entry[0]}, {entry[1]}"
    try:
        entry = _zones().get(code) if is_forecast_zone(code) else None
    except CatalogueError:
        return None
    return f"{entry[0]}, {entry[1]} forecast zone" if entry else None


def describe(code):
    """``"MOC021 (Buchanan, MO)"``; an unknown code is returned as it is."""
    name = label(code)
    return f"{code} ({name})" if name else str(code)


STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "the District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky",
    "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire",
    "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont",
    "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
    "PR": "Puerto Rico", "GU": "Guam", "AS": "American Samoa", "VI": "the U.S. Virgin Islands",
    "MP": "the Northern Mariana Islands",
}
_OWN_KIND = re.compile(r"\b(City|Borough|Census Area|Municipality|District|Island|Islands)\b")


def _county_kind(name, state):
    """``(name, kind)`` for speech: "County", "Parish" (Louisiana) or None when the name says what it is (an
    independent city, an Alaska borough, a territory or a Puerto Rico municipio)."""
    if state in ("AK", "PR", "GU", "AS", "VI", "MP") or _OWN_KIND.search(name):
        return name, None
    return name, "Parish" if state == "LA" else "County"


def spoken_areas(codes):
    """How the areas are named on the air, in the given order: "Ottawa and Saline counties", "Buchanan County in
    Missouri and Doniphan County in Kansas", "the Coastal Volusia area".  Uncatalogued codes are left out; "" when
    nothing is left."""
    groups = {}                                       # state -> [(name, kind)], in order of first appearance
    for code in codes:
        entry = _counties().get(code)
        if entry:
            groups.setdefault(entry[1], []).append(_county_kind(entry[0], entry[1]))
            continue
        try:
            zone = _zones().get(code) if is_forecast_zone(code) else None
        except CatalogueError:
            zone = None
        if zone:
            groups.setdefault(zone[1], []).append((zone[0], "area"))
    phrases = []
    for state, items in groups.items():
        parts, pending = [], []                       # pending: consecutive names of one kind, said together

        def flush():
            if pending:
                kind = pending[0][1]
                names = [name for name, _kind in pending]
                plural = {"County": "counties", "Parish": "parishes"}[kind]
                parts.append(_join(names) + " " + (plural if len(names) > 1 else kind))
                pending.clear()
        for name, kind in items:
            if kind in ("County", "Parish"):
                if pending and pending[0][1] != kind:
                    flush()
                pending.append((name, kind))
            else:
                flush()
                parts.append(f"the {name} area" if kind == "area" else name)
        flush()
        phrases.append((state, _join(parts)))
    if len(phrases) == 1:
        return phrases[0][1]
    return _join([f"{text} in {STATE_NAMES.get(state, state)}" for state, text in phrases])


def _join(items):
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + (", and " if len(items) > 2 else " and ") + items[-1]


def same_code(code):
    """The six-digit SAME code of a county, or None when unknown."""
    entry = _counties().get(code)
    return entry[2] if entry else None


def is_forecast_zone(code):
    return bool(isinstance(code, str) and _UGC_RE.match(code) and code[2] == "Z")


def split_codes(text):
    """Codes from operator text: one per line and/or comma-separated, blanks ignored."""
    return [part for part in _SEPARATORS.split(text or "") if part]


def choices(zones=True):
    """``[(code, label), ...]`` for the admin selectors: every county, then every public zone, by state and name."""
    counties = sorted(((code, f"{name}, {state} -- county {code}") for code, (name, state, _same)
                       in _counties().items()), key=lambda item: (item[0][:2], item[1]))
    if not zones:
        return counties
    return counties + sorted(((code, f"{name}, {state} -- forecast zone {code}") for code, (name, state)
                              in _zones().items()), key=lambda item: (item[0][:2], item[1]))


def validate_areas(raw):
    """``(codes, problems)`` for an explicit area list: the home county first, then up to seven more areas.

    ``codes`` is trimmed, upper-case and without duplicates, in the given order.  The list is usable only when
    ``problems`` is empty; every caller (admin form, model, ingestion) applies the same rules."""
    if not isinstance(raw, (list, tuple)):
        return [], ["The alert areas must be a list of NWS county or zone codes."]
    codes, problems = [], []
    try:
        catalogue()
        zone_catalogue()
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
            problems.append(f"{code[:40]!r} is not an NWS county or zone code (two-letter state, C or Z, three "
                            "digits, e.g. KSC143).")
        elif not is_known(code):
            problems.append(f"{code} is not in the NWS {'zone' if code[2] == 'Z' else 'county'} list. NWS would "
                            "accept it without an error and return no alerts.")
        elif not codes and not problems and code[2] == "Z":
            problems.append(f"{code} is a forecast-zone code, so it cannot be the home area: zone lookups leave out "
                            "tornado and severe thunderstorm warnings and watches. Choose the home county; the zone "
                            "can be an additional area.")
        else:
            codes.append(code)
    if not codes and not problems:
        problems.append("At least the home county is required.")
    if len(codes) > MAX_AREAS:
        problems.append(f"At most {MAX_AREAS} areas are allowed: the home county and {MAX_AREAS - 1} more "
                        f"({len(codes)} given).")
    return codes, problems


def normalize_legacy_code(raw):
    """``(code, problem)`` for the single legacy ``nws_alert_zone`` value.

    Deliberately more tolerant than an explicit list: an existing forecast-zone or uncatalogued code keeps being
    polled exactly as before (diagnostics warn about it).  Only a value NWS would reject is unusable."""
    code = raw.strip().upper() if isinstance(raw, str) else ""
    if not _UGC_RE.match(code):
        return None, f"nws_alert_zone {raw!r} is not an NWS county or zone code (e.g. KSC143)."
    return code, None


def resolve_coverage(areas, legacy_zone):
    """``(codes, source, problems)``: what is monitored, the home area first.  ``areas`` None means the legacy single
    code.

    ``source`` is "areas" or "legacy".  An unusable explicit list is a problem, never a fallback to the legacy code
    and never an empty list: both would silently stop monitoring areas the operator selected."""
    if areas is None:
        code, problem = normalize_legacy_code(legacy_zone)
        return ([code] if code else []), "legacy", ([problem] if problem else [])
    codes, problems = validate_areas(areas)
    return ([] if problems else codes), "areas", problems
