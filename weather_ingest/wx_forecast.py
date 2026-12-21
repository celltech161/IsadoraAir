#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# WX Forecast Announcer
# ---------------------
# Generates a current-conditions snapshot plus an NWS-driven forecast,
# rendered as FLAC via the canonical shared IsadoraAir TTS CLI (see
# lib/voices.py) for broadcast.
#
# Ported from KOGR's own forecast script (delivered there via a Samba/webroot copy that NextKast polled
# as a remote URL stream). Delivered here via lib/delivery.py straight
# into the existing WxForecast/forecast.flac and WxObs/current_obs.flac
# categories instead -- see current_temp.py's header comment for why
# the old urgent_mix-append trick is no longer needed. All forecast
# fetch/cache/precip-merge/pronunciation logic below is unchanged --
# none of it was NextKast-specific.
#
# Two modes are supported via --mode:
#   3day -> 6 forecast periods, "next three days" framing
#   1day -> 2 forecast periods, "looking ahead" framing
#
# Voice selection via --voice is persona-agnostic:
#   auto             -> consult WeatherConfig.voice_schedule now
#   any other string -> resolve that WeatherVoicePersona slot explicitly
# Current checked-in systemd service templates use --voice auto. Their
# historical day/night filenames describe cadence only and have no
# persona semantics. See deploy/wx-forecast-*.service and paired timers.
#
# The forecast cache is shared across both modes: NWS is hit once per
# fetch, the full periods list is stored, and each mode slices at speak
# time. So a successful 1day fetch also satisfies a 3day fetch shortly
# after if NWS is briefly unreachable for the second call.
#
# Author: Justin Reed

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import requests
from datetime import datetime, timezone
from pathlib import Path

# The application root, from where this file is: the units run it with no PYTHONPATH and no Django, and nothing
# below may depend on which import happens to come first.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import conditions
import music_bed
from delivery import LIBRARY_ROOT, deliver
import nws_alerts
import observation_providers
import speech_audio
from notify import notify
import voices
from voices import VoiceResolutionError, resolve_voice, station_now
from wxconfig import load_weather_config, resolve_weather_data_dir

from isadoraair import wx_alert_state, wx_announcement, wx_products
from isadoraair.wx_station_config import PRODUCT as NWS_CLIENT

# ---------------- CONFIGURATION ----------------

BASE_DIR = Path(__file__).resolve().parent
CFG = load_weather_config()
DATA_DIR = resolve_weather_data_dir(CFG)

# Detailed watches/warnings JSON (description-only variant per entry) --
# used by the alert-append block below. wx_alert.py's fingerprint-driven
# urgent insert still consumes the "text" field of the same file with
# safety instructions included; the forecast uses "text_core" so
# listeners get the who/what/where/until-when clauses on every airing
# without the "Heat stroke is an emergency, call 9 1 1" tail repeating.
WATCHWARN_FILE = DATA_DIR / "active_watches_warnings.json"
# Detailed AMBER/BLU/MEP JSON written by amber_poll.py. Same shape as
# WATCHWARN_FILE: each entry has "text" (urgent-insert version) and
# "text_core" (forecast-append version). AMBER content typically
# keeps the phone-number tail in both variants -- that's the whole
# point of the alert, unlike weather safety instructions.
AMBER_FILE = DATA_DIR / "active_amber_alerts.json"

# Shared NWS forecast cache. Both modes write the FULL periods list (as
# JSON) to this file on a successful fetch, and read from it on fetch
# failure. The 1day mode slices to its 2 periods at speak time.
FORECAST_CACHE_FILE = DATA_DIR / "wx_forecast_cache.json"

FORECAST_URL = (
    f"https://api.weather.gov/gridpoints/{CFG['nws_forecast_office']}/"
    f"{CFG['nws_forecast_grid_x']},{CFG['nws_forecast_grid_y']}/forecast"
)

NWS_HEADERS = {
    "User-Agent": CFG.get("nws_user_agent") or NWS_CLIENT,
    "Accept": "application/geo+json"
}
NWS_TIMEOUT = 15

#: The station's own words (see isadoraair/wx_announcement.py); every part is optional.
IDENTITY = CFG.get("announcement") or {}

# ---------------- MODES ----------------

MODES = {
    "3day": {
        "periods": 6,
        "id3_prefix": "3-Day Forecast",
        "intro": "Looking ahead over the next three days:",
        "category_code": "WxForecast",
        "dest_filename": "forecast.flac",
        "product": "forecast",
        "identity": wx_products.FORECAST,
    },
    "1day": {
        "periods": 2,
        "id3_prefix": "Current Observation",
        "intro": "Looking ahead",
        "category_code": "WxObs",
        "dest_filename": "current_obs.flac",
        "product": "obs",
        "identity": wx_products.CONDITIONS,
    },
}

# ---------------- PRONUNCIATION REPLACEMENTS ----------------

PRONUNCIATION_MAP = {
    r"\bwind 0 to\b": "wend up to",
    r"\bwind\b": "wend",
    r"\bMinneapolis\b": "Minniapolis",
    r"\bsouthwest\b": "South-west",
    # Kokoro's phonemizer treats the "." in a decimal number like
    # "20.2 feet" as a sentence-end pause and silently drops the
    # "point" entirely, so the listener hears "twenty [pause] two feet"
    # instead of "twenty point two feet". Spelling it out prevents the
    # misparse. Anchored with a lookbehind/lookahead so it only fires
    # between two digit runs -- won't touch times like "4:36 PM" (uses
    # a colon anyway) or end-of-sentence periods.
    r"(?<=\d)\.(?=\d)": " point ",
}

# ---------------- UTILITY ----------------

def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}")

# ---------------- FORECAST ----------------

# Matches weather.diagnostics.FORECAST_CACHE_WARN_HOURS -- kept in sync
# manually since this script's isolated venv cannot import the Django
# app. Was a warn-only boundary before P1 2.4 Pass G (the cache was
# still returned and broadcast indefinitely past this age); now
# authoritative -- see get_periods()'s own docstring.
FORECAST_CACHE_STALE_HOURS = 6


class ForecastUnavailableError(Exception):
    """No usable forecast data exists this run: the live NWS fetch
    failed (or returned no periods) AND no cache is usable -- missing,
    malformed/empty, or older than FORECAST_CACHE_STALE_HOURS. Callers
    (main(), via build_announcement()) must abort the ENTIRE run
    without synthesizing or publishing anything, leaving whichever
    artifact this invocation targets (current_obs.flac or forecast.flac)
    exactly as it was."""


def get_periods():
    """Fetch the full NWS periods list (typically 14 periods) and cache
    it. On live-fetch failure (or an empty periods list from a 200
    response), falls back to the cached periods list ONLY if it is at
    most FORECAST_CACHE_STALE_HOURS old.

    P1 2.4 Pass G: a cache older than that boundary is now REFUSED
    outright (raises ForecastUnavailableError) rather than logged as a
    warning and broadcast indefinitely -- do not synthesize a new
    forecast announcement from forecast data this stale. The previous
    known-good broadcast artifact is left completely untouched by the
    caller in that case; see main().

    Returns (periods, source_kind, source_age_seconds, used_fallback)
    on success:
      source_kind          "live_nws" or "cached_fallback"
      source_age_seconds   0.0 for a live fetch; the cache file's age
                            in seconds for a fallback
      used_fallback        False for a live fetch, True for a cache
                            fallback -- Weather asset provenance
                            (P1 2.4 Pass G) records this verbatim.

    Raises ForecastUnavailableError when nothing usable is available."""
    try:
        r = requests.get(FORECAST_URL, headers=NWS_HEADERS, timeout=NWS_TIMEOUT)
        r.raise_for_status()
        data = r.json()
        periods = data.get("properties", {}).get("periods", []) or []
        if periods:
            try:
                with open(FORECAST_CACHE_FILE, "w") as f:
                    json.dump(periods, f)
                log(f"Forecast periods cached to {FORECAST_CACHE_FILE} ({len(periods)} periods)")
            except Exception as e:
                log(f"Could not write forecast cache: {e}")
            return periods, "live_nws", 0.0, False
        log("NWS returned no forecast periods; falling back to cache if usable.")
    except Exception as e:
        log(f"Forecast fetch failed: {e}")

    if os.path.exists(FORECAST_CACHE_FILE):
        try:
            age_sec = time.time() - os.path.getmtime(FORECAST_CACHE_FILE)
            age_hr = age_sec / 3600.0
            with open(FORECAST_CACHE_FILE, "r") as f:
                cached = json.load(f)
            if isinstance(cached, list) and cached:
                if age_hr > FORECAST_CACHE_STALE_HOURS:
                    log(
                        f"Cached forecast is {age_hr:.1f}h old, past the "
                        f"{FORECAST_CACHE_STALE_HOURS}h boundary -- refusing to use it. "
                        f"The previous broadcast artifact will be left untouched."
                    )
                    raise ForecastUnavailableError(
                        f"live fetch failed and cached forecast is {age_hr:.1f}h old "
                        f"(exceeds the {FORECAST_CACHE_STALE_HOURS}h boundary)"
                    )
                log(f"Using cached forecast from {FORECAST_CACHE_FILE} (age {age_hr:.1f}h)")
                return cached, "cached_fallback", age_sec, True
        except ForecastUnavailableError:
            raise
        except Exception as e2:
            log(f"Failed to read cached forecast: {e2}")
    raise ForecastUnavailableError("live fetch failed and no usable forecast cache exists")

#: Below this probability the NWS does not mention precipitation at all ("slight chance" starts at 15 percent).
PRECIP_MENTION_PERCENT = 15

#: The whole sentence must be a chance of plain rain or snow and at most one time: anything else it mentions (fog,
#: thunder, ice, wind, a percentage) keeps it.
_KIND = r"(?:rain showers|snow showers|rain|showers|snow|flurries|drizzle)"
_CLOCK = r"(?:noon|midnight|\d{1,2}(?::\d\d)?\s?[ap]m)"
_CHANCE_SENTENCE = re.compile(
    rf"(?:a )?(?:slight )?chance of {_KIND}(?: (?:and|or) {_KIND})?"
    rf"(?:,? (?:mainly )?(?:(?:before|after) {_CLOCK}|between {_CLOCK} and {_CLOCK}"
    r"|in the (?:morning|afternoon|evening)|overnight))?\.\s+", re.IGNORECASE)
_PRECIPITATION = re.compile(r"rain|shower|snow|flurr|drizzle|sleet|ice|precipitation|percent|%|thunder|storm",
                            re.IGNORECASE)


def drop_contradicted_precip(period):
    """The period's text, without a leading "A chance of rain ..." sentence that the same period's own probability of
    precipitation contradicts.

    On 2026-12-18 the NWS sent "A chance of rain after noon." at the start of the next eight periods, nights
    included, each with a probability of 0 or 1 percent.  Only that contradiction is removed: a period without a
    probability keeps its text, and so does one whose sentence says anything more than that, or whose other sentences
    mention precipitation or a percentage themselves."""
    text = period.get("detailedForecast") or ""
    probability = period.get("probabilityOfPrecipitation")
    probability = probability.get("value") if isinstance(probability, dict) else None
    if isinstance(probability, bool) or not isinstance(probability, (int, float)):
        return text
    if not 0 <= probability < PRECIP_MENTION_PERCENT:
        return text
    match = _CHANCE_SENTENCE.match(text)
    if match is None or not text[match.end():].strip() or _PRECIPITATION.search(text, match.end()):
        return text
    log(f"{period.get('name', '')}: left out {match[0].strip()!r}; the NWS gives a {probability:g} percent chance.")
    return text[match.end():]


def _stored_periods():
    if time.time() - os.path.getmtime(FORECAST_CACHE_FILE) > FORECAST_CACHE_STALE_HOURS * 3600:
        return []
    with open(FORECAST_CACHE_FILE) as f:
        return json.load(f)


def present_period_text():
    """The forecast for the part of the day it is now, or "".  The stored forecast is enough while it is usable; a
    station that makes no forecast announcements has none, so it is then asked for."""
    now = datetime.now(timezone.utc)
    for source in (_stored_periods, lambda: get_periods()[0]):
        try:
            for period in source():
                if datetime.fromisoformat(period["startTime"]) <= now < datetime.fromisoformat(period["endTime"]):
                    text = speak_forecast([period])
                    if text:
                        return speakable(text)
        except (ForecastUnavailableError, OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return ""


def speak_forecast(periods):
    """Render a list of NWS period dicts into a single broadcast-ready
       string. Applies the precip merger and mph normalization."""
    lines = []
    mph_replaced = False
    for p in periods:
        name = p.get("name", "")
        forecast = drop_contradicted_precip(p)
        if not forecast:
            continue
        try:
            forecast = merge_precip_clauses(name, forecast)
        except Exception as e:
            log(f"Precip merger error on '{name}', using original: {e}")
        def replace_mph(m):
            nonlocal mph_replaced
            if not mph_replaced:
                mph_replaced = True
                return " miles per hour"
            return ""
        forecast = re.sub(r"\s*mph\b", replace_mph, forecast)
        forecast = re.sub(r"\s{2,}", " ", forecast).strip()
        lines.append(f"{name}: {forecast}")
    return " ".join(lines)


# ---------------- Precipitation-clause merger ----------------
#
# Collapses runs of adjacent precipitation clauses in NWS forecast prose
# into a single readable summary. See PROJECT_NOTES.md / the original
# script for the full strategy writeup -- unchanged from the source.

_PRECIP_PATTERNS = [
    (r"\bshowers?\s+and\s+thunderstorms?\b", "rain", "showers and thunderstorms", 3),
    (r"\bthunderstorms?\b",                  "rain", "showers and thunderstorms", 3),
    (r"\brain\s+showers?\b",                 "rain", "rain showers",              2),
    (r"\bshowers?\b",                        "rain", "showers",                   1),
    (r"\brain\b",                            "rain", "rain",                      1),
    (r"\bsnow\s+showers?\b",                 "snow", "snow showers",              2),
    (r"\bsnow\b",                            "snow", "snow",                      1),
]

_LIKELIHOOD_PREFIXES = [
    ("a slight chance of",  1),
    ("slight chance of",    1),
    ("a chance of",         2),
    ("chance of",           2),
]

_TIME_RE = re.compile(r"(\d{1,2})\s*(am|pm)", re.IGNORECASE)

def _parse_hour(token):
    m = _TIME_RE.fullmatch(token.strip())
    if not m: return None
    h = int(m.group(1))
    ap = m.group(2).lower()
    if ap == "am": return 0 if h == 12 else h
    return 12 if h == 12 else h + 12

def _extract_window(clause):
    c = clause.lower()
    m = re.search(r"between\s+(\d{1,2}\s*[ap]m)\s+and\s+(\d{1,2}\s*[ap]m)", c)
    if m:
        s, e = _parse_hour(m.group(1)), _parse_hour(m.group(2))
        if s is None or e is None: return None
        return (s, e, "between")
    m = re.search(r"\bbefore\s+(\d{1,2}\s*[ap]m)", c)
    if m:
        e = _parse_hour(m.group(1))
        if e is None: return None
        return (None, e, "before")
    m = re.search(r"\bafter\s+(\d{1,2}\s*[ap]m)", c)
    if m:
        s = _parse_hour(m.group(1))
        if s is None: return None
        return (s, None, "after")
    if re.search(r"\b(this|tonight|tomorrow|morning|afternoon|evening|overnight)\b", c):
        return None
    return (None, None, "bare")

def _detect_precip(clause):
    best = None
    for pat, fam, label, rank in _PRECIP_PATTERNS:
        if re.search(pat, clause, re.IGNORECASE):
            if best is None or rank > best[2]:
                best = (fam, label, rank)
    return best

def _detect_likelihood_rank(clause):
    cl = clause.lower().strip().lstrip(", ")
    if re.search(r"\blikely\b", cl): return 4
    for phrase, rank in _LIKELIHOOD_PREFIXES:
        if cl.startswith(phrase): return rank
    return 3

def _windows_contiguous(a, b):
    if a is None or b is None: return False
    a_s, a_e, a_k = a
    b_s, b_e, b_k = b
    if a_k == "before"  and b_k == "between": return a_e == b_s
    if a_k == "between" and b_k == "between": return a_e == b_s
    if a_k == "between" and b_k == "after":   return a_e == b_s
    if a_k == "before"  and b_k == "after":   return a_e == b_s
    return False

def _merge_two_windows(a, b):
    a_s, _, _ = a
    _, b_e, _ = b
    new_s, new_e = a_s, b_e
    if new_s is None and new_e is None: return (None, None, "bare")
    if new_s is None: return (None, new_e, "before")
    if new_e is None: return (new_s, None, "after")
    return (new_s, new_e, "between")

def _format_hour(h):
    if h == 0: return "12am"
    if h == 12: return "12pm"
    if h < 12: return f"{h}am"
    return f"{h - 12}pm"

def _is_day_period(name):
    n = (name or "").lower()
    return ("night" not in n) and ("overnight" not in n) and ("tonight" not in n)

def _is_night_period(name):
    n = (name or "").lower()
    return ("night" in n) or ("overnight" in n) or ("tonight" in n)

_NATURAL_PHRASES = [
    ("this morning",   _is_day_period,    7, 11),
    ("this afternoon", _is_day_period,   13, 17),
    ("this evening",   _is_day_period,   19, 21),
]

def _try_natural_phrase(window, period_name):
    s, e, k = window
    if k != "between": return None
    if s is None or e is None: return None
    if (e - s) < 4: return None
    for phrase, filt, inner_s, inner_e in _NATURAL_PHRASES:
        if not filt(period_name): continue
        if s <= inner_s and e >= inner_e:
            return phrase
    return None

def _render_clause(precip_label, likelihood_rank, window, period_name):
    s, e, k = window
    if likelihood_rank == 1:   prefix, suffix = "a slight chance of ", ""
    elif likelihood_rank == 2: prefix, suffix = "a chance of ", ""
    elif likelihood_rank == 4: prefix, suffix = "", " likely"
    else:                      prefix, suffix = "", ""

    nat = _try_natural_phrase(window, period_name)
    if nat is not None:
        tail = " " + nat
    elif k == "between":
        tail = f" between {_format_hour(s)} and {_format_hour(e)}"
    elif k == "before":
        tail = f" before {_format_hour(e)}"
    elif k == "after":
        tail = f" after {_format_hour(s)}"
    else:
        tail = ""

    return f"{prefix}{precip_label}{suffix}{tail}"

def merge_precip_clauses(period_name, forecast_text):
    sentences = re.split(r"(?<=\.)\s+(?=[A-Z])", forecast_text.strip())
    if not sentences: return forecast_text

    first = sentences[0]
    rest = sentences[1:]

    if _detect_precip(first) is None:
        return forecast_text

    has_period = first.endswith(".")
    body = first[:-1] if has_period else first

    clause_texts = re.split(r",\s*then\s+", body)
    if len(clause_texts) < 2:
        return forecast_text

    clauses = []
    for t in clause_texts:
        text = t.strip()
        clauses.append({
            "text":       text,
            "window":     _extract_window(text),
            "precip":     _detect_precip(text),
            "likelihood": _detect_likelihood_rank(text),
        })

    out = []
    i = 0
    while i < len(clauses):
        cur = clauses[i]
        mergeable = (cur["window"] is not None and cur["precip"] is not None)
        if not mergeable:
            out.append(cur["text"])
            i += 1
            continue

        run_precip     = cur["precip"]
        run_likelihood = cur["likelihood"]
        run_window     = cur["window"]
        j = i + 1

        while j < len(clauses):
            nxt = clauses[j]
            if nxt["window"] is None or nxt["precip"] is None: break
            if run_precip[1] != nxt["precip"][1]: break
            if run_likelihood != nxt["likelihood"]: break

            if nxt["window"][2] == "bare":
                if j != len(clauses) - 1: break
                if run_window[0] is None: break
                run_window = (run_window[0], None, "after")
                j += 1
                break

            if not _windows_contiguous(run_window, nxt["window"]): break
            run_window = _merge_two_windows(run_window, nxt["window"])
            j += 1

        if j > i + 1:
            merged = _render_clause(run_precip[1], run_likelihood, run_window, period_name)
            if not out:
                merged = merged[0].upper() + merged[1:]
            out.append(merged)
            i = j
        else:
            out.append(cur["text"])
            i += 1

    new_first = ", then ".join(out)
    if has_period: new_first += "."
    return " ".join([new_first] + rest)

# ---------------- ANNOUNCEMENT BUILDER ----------------

def conditions_text():
    """``(the current conditions or "", their age)`` from the observation every product uses."""
    now = datetime.now(timezone.utc)
    observation = observation_providers.current_observation(CFG, DATA_DIR, now, log=log)
    if observation is None:
        return "", None
    sky, trend = conditions.read_sky(DATA_DIR, observation, now)
    log(f"Current conditions from {observation.station_id or observation.provider}, "
        f"observed {observation.observed_at.isoformat()}.")
    where = conditions.place(IDENTITY, observation_providers.is_fallback(CFG, observation))
    return (conditions.describe(observation, sky, trend, where),
            observation.age_seconds(now))


def build_announcement(mode, voice):
    one_day = mode["identity"] is wx_products.CONDITIONS
    current, age = "", None
    if one_day or IDENTITY.get("forecast_include_conditions", True):
        current, age = conditions_text()

    # Raises ForecastUnavailableError (propagated to main(), which
    # aborts the whole run without publishing anything) when no usable
    # forecast data exists this run -- see get_periods()'s docstring.
    # The one-day product is first of all the current conditions: it goes
    # out with those alone when the forecast is what is missing.
    try:
        periods, source_kind, source_age_seconds, used_fallback = get_periods()
    except ForecastUnavailableError as e:
        if not (one_day and current):
            raise
        log(f"No usable forecast ({e}); the current conditions are announced without it.")
        periods, source_kind, source_age_seconds, used_fallback = [], "derived_local", age, True

    hour = station_now(CFG).hour
    parts = [wx_announcement.opening(IDENTITY, voice, hour), current]
    forecast = speak_forecast(periods[: mode["periods"]])
    if forecast:
        parts.append(f"{mode['intro']} {forecast}")
    # Signoff goes LAST so the whole piece -- forecast + optional
    # NWS alert detail + optional AMBER content -- lands under a single
    # announcer bow-out instead of the signoff sitting mid-message.
    parts += [_build_alert_block(), _build_amber_block(), wx_announcement.closing(IDENTITY, voice, hour)]
    forecast_meta = {
        "source_kind": source_kind,
        "source_age_seconds": source_age_seconds,
        "used_fallback": used_fallback,
    }
    return " ".join(part for part in parts if part), forecast_meta


# Rotating connectors used to introduce each alert AFTER the first.
# Written as sentence-lead-ins (capital letter, trailing comma) so that
# after the previous alert's terminal period the flow reads:
#   "...heat stroke. And, A Flood Warning is in effect."
# The first alert doesn't get one -- the transition phrase already
# introduces it. If there are ever 4+ alerts, the sequence rotates.
_ALERT_CONNECTORS = ("And,", "Also,", "In addition,")


ALERT_LINES = []          # the alert descriptions the forecast being built speaks (recorded after delivery)
ALERT_REMINDERS = []      # and the short reminders of the alerts that have no description of their own
AMBER_LINES = []          # and its AMBER-family descriptions
AMBER_UNTIL = None        # when the first of those expires

def _build_alert_block():
    """Read active watches/warnings and format each alert's description -- or, for one with no description of its own
    (its type is reminded but not announced), its short reminder -- as a single string ready to append to the
    forecast body (nws_alerts.forecast_lines, the selection the outdated-audio check shares). Returns "" (no block,
    no transition phrase) if there are none. The snapshot outlives an NWS outage, so every entry's own end is
    applied here."""
    global ALERT_LINES, ALERT_REMINDERS
    ALERT_LINES, ALERT_REMINDERS = [], []
    if not nws_alerts.outputs_enabled(CFG) or not os.path.exists(WATCHWARN_FILE):
        return ""
    try:
        with open(WATCHWARN_FILE) as f:
            entries = json.load(f)
    except Exception as e:
        log(f"Could not read {WATCHWARN_FILE}: {e}")
        return ""

    chosen = []
    if isinstance(entries, list):
        chosen = nws_alerts.forecast_lines([e for e in entries if isinstance(e, dict)], datetime.now(timezone.utc))
    cores = [line for _what, line in chosen]
    ALERT_LINES = [line for what, line in chosen if what == nws_alerts.DESCRIPTION]
    ALERT_REMINDERS = [line for what, line in chosen if what == nws_alerts.REMINDER]

    if not cores:
        return ""

    # Full sentence ("the following alerts.") with a real terminal
    # period so Kokoro treats it as a genuine sentence break and
    # gives the listener a real beat before the first alert. A
    # trailing colon reads as a mid-sentence pause and rushes into
    # the first alert.
    pieces = ["The National Weather Service has issued the following alerts."]
    for i, core in enumerate(cores):
        if i == 0:
            pieces.append(core)
        else:
            connector = _ALERT_CONNECTORS[(i - 1) % len(_ALERT_CONNECTORS)]
            pieces.append(f"{connector} {core}")
    return " ".join(pieces)


def _build_amber_block():
    """Read active AMBER/BLU/MEP alerts and format them as an append-
    ready block. Runs after the NWS block so listeners hear the more
    common weather content first and the (rarer, higher-attention)
    AMBER content just before the signoff. Returns "" (no block) when
    there are no active alerts -- most days, this is the case. The
    snapshot outlives an IPAWS outage, so every entry's expiry is
    applied here."""
    global AMBER_LINES, AMBER_UNTIL
    AMBER_LINES, AMBER_UNTIL = [], None
    if CFG.get("amber_enabled") is False or not os.path.exists(AMBER_FILE):
        return ""
    try:
        with open(AMBER_FILE) as f:
            entries = json.load(f)
    except Exception as e:
        log(f"Could not read {AMBER_FILE}: {e}")
        return ""

    now = datetime.now(timezone.utc)
    cores = wx_alert_state.amber_forecast_lines(entries, now)
    AMBER_LINES, AMBER_UNTIL = list(cores), wx_alert_state.amber_forecast_until(entries, now)

    if not cores:
        return ""

    # Single vs plural lead-in reads naturally either way; AMBER is
    # the alert most listeners recognize by name, so we use that
    # word rather than "the following alerts" (which listeners might
    # confuse with the NWS block above).
    if len(cores) == 1:
        pieces = ["The following AMBER-family alert is currently active."]
    else:
        pieces = ["The following AMBER-family alerts are currently active."]
    for i, core in enumerate(cores):
        if i == 0:
            pieces.append(core)
        else:
            connector = _ALERT_CONNECTORS[(i - 1) % len(_ALERT_CONNECTORS)]
            pieces.append(f"{connector} {core}")
    return " ".join(pieces)

# ---------------- AUDIO GENERATION ----------------

def speakable(text):
    for pattern, repl in PRONUNCIATION_MAP.items():
        text = re.sub(pattern, repl, text, flags=re.IGNORECASE)
    return text


def generate_wav_with_piper(text, wav_path, voice):
    """Preserves the original name/signature for the caller below;
    synthesis itself is voices.synthesize()'s job, via the canonical
    shared TTS CLI -- see lib/voices.py."""
    text = speakable(text)

    ok = voices.synthesize(text, wav_path, voice)
    if ok:
        log(f"WAV file generated: {wav_path}")
    return ok

def convert_to_flac(wav_file, flac_file, id3_title, product, voice=None):
    """WAV -> calibrated 44.1 kHz stereo FLAC (gain + peak limiter + 1 s lead-in): see lib/speech_audio.py."""
    if not os.path.exists(wav_file):
        log(f"ERROR: Missing WAV file: {wav_file}")
        return False
    try:
        os.remove(flac_file)
    except FileNotFoundError:
        pass
    except OSError as e:
        log(f"Could not clear stale FLAC at {flac_file}: {e}")
    try:
        speech_audio.encode_flac(
            ["-i", wav_file], flac_file, speech_audio.gain_db_for(product, voice),
            {"artist": CFG.get("audio_artist") or "", "title": id3_title},
        )
        log(f"Converted WAV to FLAC (44.1 kHz, stereo, calibrated): {flac_file}")
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log(f"FFmpeg conversion failed: {e}")
        return False

def encode_recording(wav_file, flac_file, id3_title, product, voice, bed):
    """The finished recording: with the music bed when one is wanted and usable, else voice only.  Returns
    ``(ok, problem)``; ``problem`` says why a wanted bed was left out."""
    if bed is None:
        return convert_to_flac(wav_file, flac_file, id3_title, product, voice), None
    try:
        music_bed.mix_flac(wav_file, bed, flac_file, speech_audio.gain_db_for(product, voice),
                           {"artist": CFG.get("audio_artist") or "", "title": id3_title})
        log(f"Mixed voice and music bed into {flac_file}")
        return True, None
    except music_bed.MusicBedError as e:
        log(f"Music bed not used, rendering voice only: {e}")
        return convert_to_flac(wav_file, flac_file, id3_title, product, voice), str(e)

# ---------------- MAIN ----------------

def parse_args():
    parser = argparse.ArgumentParser(
        description="Generate the weather forecast announcement.",
    )
    parser.add_argument(
        "--mode",
        choices=sorted(MODES.keys()),
        required=True,
        help="Forecast length: 3day (6 periods) or 1day (2 periods).",
    )
    parser.add_argument(
        "--voice",
        required=True,
        help="Persona slot key, or auto to use WeatherConfig.voice_schedule for the current hour.",
    )
    parser.add_argument(
        "--manual",
        metavar="JOB",
        default="",
        help="An operator's regeneration from the admin: render even if unchanged and record progress as JOB.",
    )
    return parser.parse_args()


def progress_recorder(mode, job):
    """``report(state, message)`` for a manual regeneration; does nothing for a timer's run."""
    def report(state, message=""):
        if not job:
            return
        try:
            record = wx_products.read_regeneration(DATA_DIR, mode)
            if not record or record.get("job") != job:
                record = {"job": job, "requested_at": time.time()}
            wx_products.write_regeneration(
                DATA_DIR, mode, {**record, "state": state, "message": message[:300], "updated_at": time.time()})
        except OSError as e:
            log(f"Could not record the progress of the regeneration: {e}")
    return report


def main():
    """Returns True on success, False on any real synthesis-generation
    failure (voice resolution, unusable forecast data, canonical CLI,
    FLAC conversion, or delivery), or when the same forecast is still
    being rendered by another run."""
    args = parse_args()
    report = progress_recorder(args.mode, args.manual)
    wait = wx_products.MANUAL_WAIT_SECONDS if args.manual else wx_products.RENDER_WAIT_SECONDS
    try:
        with wx_products.render_lock(DATA_DIR, args.mode, wait) as held:
            if not held:
                log("Another run is still rendering this forecast; this one does nothing.")
                report(wx_products.FAILED, "This forecast was already being rendered, by its timer or another "
                                           "request. Try again shortly.")
                return False
            try:
                return _produce(args, report)
            except Exception as e:
                report(wx_products.FAILED, f"It stopped on an error: {e}")
                raise
    except wx_products.RenderLockUnavailable as e:
        log(f"Nothing rendered or published: {e}")
        notify(f"wx_forecast ({args.mode}) FAILED",
               f"Nothing was rendered or published, and the previous recording stays: {e}")
        report(wx_products.FAILED, f"Nothing was rendered; the previous recording stays: {e}")
        return False


def _produce(args, report):
    """One render and publication of forecast ``args.mode``, under its lock."""
    mode = MODES[args.mode]
    product = mode["identity"]
    if wx_products.switched_off(CFG, product):
        log(f"{product.label} is turned off in the Weather settings. Nothing to do.")
        nws_alerts.forget_alert_words(DATA_DIR, f"wx_forecast-{args.mode}")
        report(wx_products.FAILED, f"{product.label} is turned off under Audio Products.")
        return True
    report(wx_products.RENDERING, "Preparing the words and speaking them.")
    try:
        voice_key, voice = resolve_voice(CFG, args.voice)
    except VoiceResolutionError as e:
        log(f"Voice resolution failed: {e}")
        notify(f"wx_forecast ({args.mode}) FAILED", f"Voice resolution failed: {e}")
        report(wx_products.FAILED, f"No announcer voice is available: {e}")
        return False
    if args.voice == "auto":
        log(f"Voice auto-selected: {voice_key}")
    id3_title = f"{mode['id3_prefix']} ({voice['name']})"

    tmp_dir = f"/tmp/syndicated-wx-forecast-{args.mode}"
    output_wav = os.path.join(tmp_dir, f"{args.mode}.wav")
    output_flac = os.path.join(tmp_dir, f"{args.mode}.flac")

    try:
        log(f"=== WX Forecast Announcer Started (mode={args.mode} voice={voice_key}) ===")
        try:
            announcement, forecast_meta = build_announcement(mode, voice)
        except ForecastUnavailableError as e:
            log(f"Forecast unavailable: {e}")
            notify(
                f"wx_forecast ({args.mode}) FAILED",
                f"No usable forecast data this run ({e}). The previous "
                f"broadcast artifact has been left untouched -- nothing was "
                f"synthesized or published.",
            )
            report(wx_products.FAILED, f"No usable forecast data ({e}). The previous recording stays.")
            return False
        log(f"Announcement: {announcement}")

        def remember_alert_words():
            try:
                nws_alerts.record_alert_words(DATA_DIR, f"wx_forecast-{args.mode}", nws_alerts.DESCRIPTIONS,
                                              ALERT_LINES,
                                              ["wx_forecast.py", "--mode", args.mode, "--voice", args.voice],
                                              amber=AMBER_LINES, amber_until=AMBER_UNTIL, reminders=ALERT_REMINDERS)
            except Exception as e:  # the next poll then has nothing to compare: the audio stays until its next render
                log(f"Could not record the alert lines of the forecast: {e}")

        published = LIBRARY_ROOT / mode["category_code"] / mode["dest_filename"]
        bed = music_bed.configured(CFG)
        production = wx_products.bed_identity(bed) if bed else None
        if not args.manual and wx_products.confirm_unchanged(
                DATA_DIR, product, published, announcement, voice.get("logical_voice"), id3_title,
                production=production):
            log("The published audio already says this; it stays.")
            remember_alert_words()
            return True
        os.makedirs(tmp_dir, exist_ok=True)

        with wx_products.routine_speech_slot(DATA_DIR):
            synth_result = generate_wav_with_piper(announcement, output_wav, voice)
        if not synth_result:
            notify(
                f"wx_forecast ({args.mode}) FAILED",
                f"Synthesis failed ({synth_result.reason}).\nAnnouncement: {announcement}",
            )
            report(wx_products.FAILED, f"Speech synthesis failed ({synth_result.reason}). "
                                       "The previous recording stays.")
            return False

        report(wx_products.MIXING, "Mixing with the music bed." if bed else "Encoding.")
        encoded, bed_problem = encode_recording(output_wav, output_flac, id3_title, mode["product"], voice, bed)
        if not encoded:
            notify(f"wx_forecast ({args.mode}) FAILED", "FLAC conversion failed.")
            report(wx_products.FAILED, "The recording could not be encoded. The previous recording stays.")
            return False

        report(wx_products.PUBLISHING, "Publishing to the library.")
        try:
            dest = deliver(
                output_flac, mode["category_code"], mode["dest_filename"],
                producer="wx_forecast.py", voice=voice["name"],
                source_kind=forecast_meta["source_kind"],
                source_age_seconds=forecast_meta["source_age_seconds"],
                used_fallback=forecast_meta["used_fallback"],
            )
            log(f"Delivered and synced: {dest}")
        except Exception as e:
            log(f"Delivery failed: {e}")
            notify(f"wx_forecast ({args.mode}) FAILED", f"Delivery failed: {e}")
            report(wx_products.FAILED, f"Publication failed: {e}")
            return False
        remember_alert_words()
        try:
            if bed:
                wx_products.record_music_bed_status(DATA_DIR, args.mode, bed["path"], bed_problem)
            wx_products.record_published(DATA_DIR, product, dest, announcement, voice.get("logical_voice"), id3_title,
                                         production=wx_products.VOICE_ONLY_FALLBACK if bed_problem else production)
        except OSError as e:        # the next run then renders again
            log(f"Could not record what the published audio says: {e}")

        report(wx_products.DONE, f"Published as voice only: {bed_problem}" if bed_problem else
               ("Published with the music bed." if bed else "Published."))
        log("=== Completed successfully ===")
        return True

    finally:
        # tmp_dir is exclusive to this run (mode-specific) -- /tmp is
        # tmpfs (RAM-backed) on this box.
        shutil.rmtree(tmp_dir, ignore_errors=True)

if __name__ == "__main__":
    sys.exit(0 if main() else 1)
