"""iWeather RadioText: the one combined weather and public-alert line source for RBDS.

Pure Python, like ``wx_alert_state`` and ``wx_observations``.  It decides *what the station may say now* from data
that is already on this machine -- the current observation and the two alert snapshots -- and never asks a network.
``weather.rbds_source`` supplies the station's settings and ``rbds.services.rbds_manager`` puts each line into the
ordinary RT rotation; nothing here schedules anything.

Rules:

* Every alert line carries its own end.  A line is dropped as soon as the end of its alert passes, whether or not
  any poller is still running: the caller recomputes before every transmission and ``Result.expires_at`` says when
  the answer it just gave stops being true.
* An alert is shown only while its snapshot entry is in effect (``valid_until``), is of a type the station allows on
  RadioText, and its source is switched on.  A snapshot that is missing or unreadable is *unknown*: it contributes
  nothing and never counts as "no alerts"; what is already known from the other source carries on.
* Nothing is cut to fit 64 characters.  A line is built from whole parts: when it is too long the wording is
  abbreviated, then the places are counted ("3 counties"), but the hazard and its end are always complete.
* An observation that is not current is not shown (``current_observation`` already refuses it).  Nothing is
  invented for a missing value.

Priority when more than ``MAX_ALERT_LINES`` alerts are eligible (see ``choose_alerts``): critical NWS alerts first,
home county first, then AMBER-family alerts, then the other NWS alerts, each group in the station's own order.  An
AMBER alert and a non-critical NWS alert each keep a reserved line while any exists, so a long list of critical
warnings can never hide them; the rest is counted in a last "N more alerts" line.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from isadoraair import nws_alert_types, nws_counties, wx_alert_state
from isadoraair import wx_observations as wx

MAX_LENGTH = 64
MAX_ALERT_LINES = 5            # alert lines in one rotation, not counting the "more alerts" line
SOURCES = ("nws", "amber")

#: Long words in event names, shortened only when a line would not fit.
_ABBREVIATIONS = (("Thunderstorm", "T-Storm"), ("Statement", "Stmt"), ("Hurricane Force", "Hurricane-Force"),
                  ("Advisory", "Advsry"))
_AMBER_LABELS = {"CAE": "AMBER Alert", "BLU": "Blue Alert", "MEP": "Missing Person Alert"}
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True)
class Result:
    """``lines`` in display order (possibly empty: nothing useful to say), and what the caller should know."""
    lines: tuple = ()
    expires_at: datetime | None = None          # recompute no later than this
    alerts: int = 0                             # alert lines among ``lines``
    conditions: bool = False                    # the line is current conditions
    sources: dict = field(default_factory=dict)  # nws / amber: "ok", "disabled", "missing", "malformed: ..."
    problems: tuple = ()                        # for the preview and Weather Health, never transmitted


# ---------------- times and places ----------------

def format_end(end, now, tz):
    """``"8:30 PM"``, ``"9 PM"``, ``"noon"``, ``"9 PM Sat"`` (later than 12 hours) or ``"9 PM Dec 28"`` (later than a week)
    in the station's time zone."""
    local, current = end.astimezone(tz), now.astimezone(tz)
    if local.hour == 12 and local.minute == 0:
        clock = "noon"
    elif local.hour == 0 and local.minute == 0:
        clock = "midnight"
    else:
        clock = f"{local.hour % 12 or 12}{local.strftime(':%M') if local.minute else ''} {local.strftime('%p')}"
    if end - now <= timedelta(hours=12):
        return clock
    if local.date() - current.date() <= timedelta(days=6):
        return f"{clock} {_WEEKDAYS[local.weekday()]}"
    return f"{clock} {_MONTHS[local.month - 1]} {local.day}"


def _place(code):
    """``(name, state)`` of a catalogued county or forecast zone, or None."""
    try:
        counties = nws_counties._counties()
        entry = counties.get(code)
        if entry is None and nws_counties.is_forecast_zone(code):
            entry = nws_counties._zones().get(code)
    except nws_counties.CatalogueError:
        return None
    if not entry:
        return None
    name = entry[0]
    for suffix in (" County", " Parish"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
    return name, entry[1]


def place_options(codes):
    """Ways to say where, from the whole list to a count.  Uncatalogued codes are counted, never dropped silently.
    The first code is the home area and is named first."""
    named = [p for p in (_place(code) for code in codes) if p]
    unnamed = len(codes) - len(named)
    if not codes or unnamed or not named:
        total = len(codes)
        return [f"{total} area{'s' if total != 1 else ''}"] if total else []
    groups = {}
    for name, state in named:
        groups.setdefault(state, []).append(name)
    grouped = " & ".join(f"{', '.join(names)} {state}" for state, names in groups.items())
    options = [grouped]
    if len(named) > 1:
        options.append(f"{named[0][0]} {named[0][1]} +{len(named) - 1} counties")
        options.append(f"{len(named)} counties")
    return options


def _abbreviate(event):
    for word, short in _ABBREVIATIONS:
        event = event.replace(word, short)
    return event


def _fit(candidates):
    """The first candidate that fits.  The last is always short enough for a whole hazard and end."""
    for text in candidates:
        if len(text) <= MAX_LENGTH:
            return text
    return candidates[-1][:MAX_LENGTH]       # unreachable for real event names; never longer than the limit


# ---------------- alert lines ----------------

def nws_line(entry, now, tz, codes=()):
    """``"Tornado Warning: Buchanan MO until 8:30 PM"`` for one in-effect NWS snapshot entry, or None."""
    event = " ".join(str(entry.get("event") or "").split())
    end = wx_alert_state.parse_ts(entry.get("ends")) or wx_alert_state.parse_ts(entry.get("expires"))
    if not event or end is None:
        return None
    areas = [c for c in (entry.get("areas") or ()) if isinstance(c, str)]
    areas.sort(key=lambda c: (not codes or c != codes[0], c))              # the home area first
    until = f" until {format_end(end, now, tz)}"
    candidates = []
    for name in dict.fromkeys((event, _abbreviate(event))):
        for where in place_options(areas) or [""]:
            candidates.append(f"{name}: {where}{until}" if where else f"{name}{until}")
    return _fit(candidates)


def amber_line(entry, now, tz):
    """``"AMBER Alert (KBI) until 9 PM"`` for one AMBER-family entry that has not expired, or None."""
    end = wx_alert_state.parse_ts(entry.get("expires"))
    if end is None or end <= now:
        return None
    code = str(entry.get("event_code") or "").upper()
    label = _AMBER_LABELS.get(code) or " ".join(str(entry.get("event") or "").split()) or "Public alert"
    sender = " ".join(str(entry.get("sender_name") or "").split())
    until = f" until {format_end(end, now, tz)}"
    candidates = ([f"{label} ({sender}){until}"] if sender else []) + [f"{label}{until}"]
    return _fit(candidates)


# ---------------- which alerts ----------------

def read_alert_sources(data_dir, now, *, nws_enabled, amber_enabled):
    """``(nws_entries, amber_entries, status)`` where each list holds only entries in effect at ``now`` and ``status``
    names each source's state (a disabled source contributes nothing, authoritatively)."""
    status, nws, amber = {}, [], []
    for source, enabled in (("nws", nws_enabled), ("amber", amber_enabled)):
        if not enabled:
            status[source] = wx_alert_state.DISABLED
            continue
        entries, state = wx_alert_state.read_snapshot(Path(data_dir) / wx_alert_state.SOURCE_FILES[source], source)
        status[source] = state
        if state != wx_alert_state.OK:
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            _detail, until = wx_alert_state._validity(source, entry)
            if until is None or until <= now:
                continue
            (nws if source == "nws" else amber).append(entry)
    return nws, amber, status


def type_allows(name, types):
    """Whether this station puts alerts of this type on RadioText.  ``types`` maps an event name to its settings dict
    (``radiotext`` True/False, or None for the default rule).  Test and administrative products never."""
    if not name or name in nws_alert_types.EXCLUDED:
        return False
    row = types.get(name)
    if row is None:
        return nws_alert_types.default_radiotext(name, nws_alert_types.is_watch_or_warning(name), True)
    if row.get("radiotext") is not None:
        return bool(row["radiotext"])
    return nws_alert_types.default_radiotext(name, row.get("announce"), row.get("reminder"))


def _nws_order(entry, critical_first):
    return (0 if critical_first and entry.get("critical") else 1, 0 if entry.get("home") else 1,
            entry.get("rank", 0) if isinstance(entry.get("rank"), (int, float)) else 0,
            str(entry.get("event") or ""), str(entry.get("key") or ""), ",".join(entry.get("ugc") or ()))


def choose_alerts(critical, amber, other):
    """The alert lines for one rotation and how many were left out.  Inputs are already in priority order within
    each group.  Critical first, then AMBER, then the rest -- but an AMBER alert and a non-critical NWS alert each
    keep a line, so a long list of critical warnings cannot hide them."""
    reserved_amber = 1 if amber else 0
    reserved_other = 1 if other else 0
    room_for_critical = max(0, MAX_ALERT_LINES - reserved_amber - reserved_other)
    chosen = list(critical[:room_for_critical])
    left_over = len(critical) - len(chosen)
    free = MAX_ALERT_LINES - len(chosen)
    amber_take = min(len(amber), max(reserved_amber, free - reserved_other))
    chosen += amber[:amber_take]
    free = MAX_ALERT_LINES - len(chosen)
    other_take = min(len(other), free)
    chosen += other[:other_take]
    left = left_over + (len(amber) - amber_take) + (len(other) - other_take)
    return chosen, left


# ---------------- current conditions ----------------

def _wind_options(observation):
    kind, direction, speed, gust = wx.wind_words(observation)
    if kind is None:
        return []
    if kind == "calm":
        return ["Wind Calm"]
    if kind == "light":
        return ["Wind Light/Variable"]
    base = f"Wind {direction} {speed} mph" if kind == "from" else f"Wind Variable {speed} mph"
    abbreviated = {"North": "N", "Northeast": "NE", "East": "E", "Southeast": "SE", "South": "S", "Southwest": "SW",
                   "West": "W", "Northwest": "NW"}
    if direction:
        base = base.replace(direction, abbreviated.get(direction, direction))
    if gust is not None and gust != speed:
        return [f"{base}, gusts {gust}", base]
    return [base]


def conditions_line(observation, *, place="", sky=""):
    """``"Minneapolis: Sunny, 61F | Wind NW 10 mph"`` from one current observation, or "" when nothing can be said.
    ``place`` names the place ("" for none; a stand-in station's reading carries its own place).  Missing readings are
    left out, never zero.  Longer wording gives way, whole parts at a time: the humidity, the gust, the sky."""
    temperature = observation.get("temperature_f")
    humidity = observation.get("humidity_pct")
    humidity_text = f"Humidity {round(humidity)}%" if humidity is not None else ""
    winds = _wind_options(observation) or [""]
    head = f"{place}: " if place else ""

    def build(sky_part, wind, humid):
        first = ", ".join(part for part in (sky_part, f"{round(temperature)}F" if temperature is not None else "")
                          if part)
        parts = [part for part in (first, wind, humidity_text if humid else "") if part]
        return head + " | ".join(parts) if parts else ""

    tries = [(sky, wind, humid) for humid in (True, False) for wind in winds]
    if sky:
        tries += [("", wind, False) for wind in winds]
    for sky_part, wind, humid in tries:
        text = build(sky_part, wind, humid)
        if text and len(text) <= MAX_LENGTH:
            return text
    return ""


# ---------------- the whole answer ----------------

def compose(*, now, tz, data_dir, nws_enabled, amber_enabled, types, critical_first, codes=(),
            observation=None, place="", sky=""):
    """The lines to transmit now: the eligible alerts when there are any, otherwise current conditions, otherwise
    nothing.  Pure: all inputs are values; ``data_dir`` holds the snapshots."""
    nws_entries, amber_entries, status = read_alert_sources(
        data_dir, now, nws_enabled=nws_enabled, amber_enabled=amber_enabled)
    nws_entries = [e for e in nws_entries if type_allows(str(e.get("event") or ""), types)]
    nws_entries.sort(key=lambda e: _nws_order(e, critical_first))
    problems = tuple(f"{source}: {state}" for source, state in status.items()
                     if state not in (wx_alert_state.OK, wx_alert_state.DISABLED))

    critical, other = [], []
    for entry in nws_entries:
        line = nws_line(entry, now, tz, codes)
        if line is not None:
            (critical if critical_first and entry.get("critical") else other).append((line, entry, "nws"))
    amber = [(line, entry, "amber") for entry in sorted(amber_entries, key=lambda e: (
        str(e.get("event") or ""), str(e.get("identifier") or "")))
        if (line := amber_line(entry, now, tz)) is not None]

    chosen, left = choose_alerts(critical, amber, other)
    if chosen:
        lines = list(dict.fromkeys(line for line, _entry, _source in chosen))     # the same words are shown once
        if left:
            lines.append(f"+{left} more alert{'s' if left != 1 else ''} active")
        ends = [wx_alert_state._validity(source, entry)[1] for _line, entry, source in chosen]
        return Result(tuple(lines), min(end for end in ends if end is not None), len(lines), False, status, problems)

    if observation is not None:
        text = conditions_line(observation, place=place, sky=sky)
        if text:
            limit = observation.observed_at + timedelta(seconds=wx.MAX_AGE_SECONDS[observation.provider])
            return Result((text,), limit, 0, True, status, problems)
    return Result((), None, 0, False, status, problems)
