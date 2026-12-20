"""NWS alert types: the seed list and the rules for a type the station's list does not contain.

Pure Python, shared by Django (``weather.alert_types`` seeds ``WeatherAlertType`` from it) and ``weather_ingest``
(which receives the station's list through ``dump_weather_config`` and applies ``policy``).

The seed preserves what each station did before the list existed: a Watch or Warning is announced and reminded
(the earlier KOGR rule), the beep follows the earlier trigger list with its case-insensitive substring match (an
empty list stays empty), and the order follows the earlier WRJE priority list, then warnings, watches, advisories
and statements.
"""
from __future__ import annotations

#: Every event name NWS lists at https://api.weather.gov/alerts/types (acquired 2026-12-17).
NWS_EVENT_TYPES = (
    '911 Telephone Outage', 'Administrative Message', 'Air Quality Alert', 'Air Stagnation Advisory',
    'Ashfall Advisory', 'Ashfall Warning', 'Avalanche Advisory', 'Avalanche Warning', 'Avalanche Watch',
    'Beach Hazards Statement', 'Blizzard Warning', 'Blowing Dust Advisory', 'Blowing Dust Warning', 'Blue Alert',
    'Brisk Wind Advisory', 'Child Abduction Emergency', 'Civil Danger Warning', 'Civil Emergency Message',
    'Coastal Flood Advisory', 'Coastal Flood Statement', 'Coastal Flood Warning', 'Coastal Flood Watch',
    'Cold Weather Advisory', 'Dense Fog Advisory', 'Dense Smoke Advisory', 'Dust Advisory', 'Dust Storm Warning',
    'Earthquake Warning', 'Evacuation Immediate', 'Extreme Heat Warning', 'Extreme Heat Watch',
    'Extreme Cold Warning', 'Extreme Cold Watch', 'Extreme Fire Danger', 'Extreme Wind Warning', 'Fire Warning',
    'Fire Weather Watch', 'Flash Flood Statement', 'Flash Flood Warning', 'Flash Flood Watch', 'Flood Advisory',
    'Flood Statement', 'Flood Warning', 'Flood Watch', 'Freeze Warning', 'Freeze Watch', 'Freezing Fog Advisory',
    'Freezing Spray Advisory', 'Frost Advisory', 'Gale Warning', 'Gale Watch', 'Hazardous Materials Warning',
    'Hazardous Seas Warning', 'Hazardous Seas Watch', 'Hazardous Weather Outlook', 'Heat Advisory',
    'Heavy Freezing Spray Warning', 'Heavy Freezing Spray Watch', 'High Surf Advisory', 'High Surf Warning',
    'High Wind Warning', 'High Wind Watch', 'Hurricane Force Wind Warning', 'Hurricane Force Wind Watch',
    'Hurricane Warning', 'Hurricane Watch', 'Hydrologic Outlook', 'Ice Storm Warning', 'Lake Effect Snow Warning',
    'Lake Wind Advisory', 'Lakeshore Flood Advisory', 'Lakeshore Flood Statement', 'Lakeshore Flood Warning',
    'Lakeshore Flood Watch', 'Law Enforcement Warning', 'Local Area Emergency', 'Low Water Advisory',
    'Marine Weather Statement', 'Nuclear Power Plant Warning', 'Radiological Hazard Warning', 'Red Flag Warning',
    'Rip Current Statement', 'Severe Thunderstorm Warning', 'Severe Thunderstorm Watch', 'Severe Weather Statement',
    'Shelter In Place Warning', 'Short Term Forecast', 'Small Craft Advisory', 'Snow Squall Warning',
    'Special Marine Warning', 'Special Weather Statement', 'Storm Surge Warning', 'Storm Surge Watch',
    'Storm Warning', 'Storm Watch', 'Test', 'Tornado Warning', 'Tornado Watch', 'Tropical Cyclone Local Statement',
    'Tropical Storm Warning', 'Tropical Storm Watch', 'Tsunami Advisory', 'Tsunami Warning', 'Tsunami Watch',
    'Typhoon Warning', 'Typhoon Watch', 'Volcano Warning', 'Wind Advisory', 'Winter Storm Warning',
    'Winter Storm Watch', 'Winter Weather Advisory',
)

#: Never configurable: status Test and administrative products are filtered out before any type rule applies.
EXCLUDED = frozenset({"Test", "Administrative Message"})

#: The earlier WRJE priority order, with the two other short-fuse warnings NWS issues for sudden danger.
SEED_PRIORITY = (
    "Tornado Warning", "Extreme Wind Warning", "Severe Thunderstorm Warning", "Flash Flood Warning",
    "Snow Squall Warning", "Winter Storm Warning", "Blizzard Warning", "Ice Storm Warning", "Freeze Warning",
    "Tornado Watch", "Severe Thunderstorm Watch", "Flash Flood Watch", "Flood Watch", "Winter Storm Watch",
    "Freeze Watch", "Special Weather Statement",
)

SEED_CRITICAL = frozenset({
    "Tornado Warning", "Extreme Wind Warning", "Severe Thunderstorm Warning", "Flash Flood Warning",
    "Snow Squall Warning",
})

_KIND_RANK = (("warning", 0), ("watch", 1), ("emergency", 1), ("advisory", 2), ("statement", 3))


def is_watch_or_warning(name):
    name = (name or "").strip()
    return name.endswith("Watch") or name.endswith("Warning")


def beeps(name, triggers):
    """The earlier beep rule: a case-insensitive substring match against the trigger list.  Malformed stored data
    matches nothing: a value that is not a list, an entry that is not text, and a blank entry (never "matches
    every event")."""
    if not isinstance(triggers, (list, tuple)):
        return False
    event = (name or "").lower()
    return any(isinstance(t, str) and t.strip() and t.strip().lower() in event for t in triggers)


def default_radiotext(name, announce, reminder):
    """Whether an event type is on RadioText when the station has not chosen: a Warning the station announces or
    reminds of.  A type it switched off for both stays off, and watches, advisories and statements are the
    operator's choice (RadioText is a few seconds of one line, not a second announcement channel)."""
    return bool(name) and name.endswith("Warning") and bool(announce or reminder)


def _seed_rank(name):
    if name in SEED_PRIORITY:
        return (0, SEED_PRIORITY.index(name), name)
    lowered = name.lower()
    kind = next((rank for word, rank in _KIND_RANK if word in lowered), 4)
    return (1 + kind, 0, name)


def seed_rows(beep_triggers):
    """``[{"name", "position", "announce", "reminder", "beep", "critical"}, ...]`` in priority order."""
    names = sorted((n for n in NWS_EVENT_TYPES if n not in EXCLUDED), key=_seed_rank)
    # Every type keeps its short reminder, as r0165's temperature announcement mentioned every alert in effect.
    return [{"name": name, "position": position, "announce": is_watch_or_warning(name),
             "reminder": True, "beep": beeps(name, beep_triggers),
             "critical": name in SEED_CRITICAL}
            for position, name in enumerate(names, start=1)]


def policy(name, types, beep_triggers=()):
    """``(rank, announce, reminder, beep, critical)`` for an event name.

    ``types`` is the station's list in order (dicts as ``dump_weather_config`` gives them).  A type the list does not
    contain (a new NWS type) ranks after every listed type and is handled by the earlier rules: announced when it is
    a Watch or Warning, always mentioned in reminders, beeping by the trigger list."""
    for rank, row in enumerate(types or ()):
        if row.get("name") == name:
            return rank, bool(row.get("announce")), bool(row.get("reminder")), bool(row.get("beep")), bool(
                row.get("critical"))
    kind, position, _name = _seed_rank(name or "")
    return (len(types or ()) + kind * 1000 + position, is_watch_or_warning(name), True,
            beeps(name, beep_triggers), False)
