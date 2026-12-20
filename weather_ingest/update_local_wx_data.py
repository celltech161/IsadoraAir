#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# iWeather data updater (every five minutes)
# ------------------------------------------------
# Polls the station's selected observation source (lib/observation_providers.py:
# a GW3000 gateway, an NWS station, or none), updates pressure
# history/trend, feels_like and dew_point, the RDS files and the sky
# condition; and, independently of all that, the NWS alerts.
#
# Ported from KOGR's own update script. The meteorology/alert-text logic below is unchanged --
# it was never NextKast-specific. What changed:
#   - All paths use IsadoraAir's admin-editable WEATHER_DATA_DIR via
#     lib/wxconfig.py instead of /root/gw3000_receiver + /root/wxdata.
#   - Station location / NWS zone / grid / cloud stations come from
#     WeatherConfig (admin-editable) via lib/wxconfig.py instead of
#     hardcoded constants.
#   - The severe-alert trigger no longer runs wx_alert_statement.py
#     (which built an ogremote urgent_pa mix -- not ported, doesn't
#     exist on this box). It now runs wx_alert.py, which delivers a
#     fresh spoken clip straight into the WxAlert category and fires
#     engine.py's insert_urgent command so it plays at the very next
#     track boundary, live-verified working.
#
# Writes:
#   - DATA_DIR/processed_weather.json  (via update_rds)
#   - DATA_DIR/sky_condition.json
#   - DATA_DIR/rds_temp.txt
#   - DATA_DIR/rds_wind.txt
#
# Author: Justin Reed

import json
import hashlib
import logging
import os
import subprocess
import sys
import math
import requests
import re
import fcntl
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The application root, from where this file is: the units run it with no PYTHONPATH and no Django, and nothing
# below may depend on which import happens to come first.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import nws_alerts
import observation_providers
from wxconfig import load_weather_config, resolve_weather_data_dir

from isadoraair import wx_observations, wx_products
from isadoraair.wx_station_config import PRODUCT as NWS_CLIENT

# ---------------- LOGGING ----------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [wx_updater] %(message)s",
)
log = logging.getLogger(__name__)

# ---------------- CONFIG ----------------
CFG = load_weather_config()

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = resolve_weather_data_dir(CFG)

DATA_FILE = DATA_DIR / "latest_weather.json"
PROCESSED_FILE = DATA_DIR / "processed_weather.json"
PRESSURE_HISTORY_FILE = DATA_DIR / "pressure_history.json"
SKY_FILE = DATA_DIR / "sky_condition.json"
NWS_CACHE_FILE = DATA_DIR / "nws_obs_cache.json"

# RDS outputs -- consumed by an RBDSMessage row (source_type="file")
# once wired up in admin; see PROJECT_NOTES.md.
RDS_FILE_1 = DATA_DIR / "rds_temp.txt"
RDS_FILE_2 = DATA_DIR / "rds_wind.txt"

# Alerts
# What is monitored: (codes, where the setting came from, problems). A
# configuration with problems is a configuration FAILURE of the poll
# (recorded, previous snapshot kept) -- never an empty, successful answer.
ALERT_COVERAGE = nws_alerts.nws_counties.resolve_coverage(
    CFG.get("nws_alert_areas_configured"), CFG.get("nws_alert_zone"))
# False while the operator has NWS alerts switched off, or on a new station whose alert areas are not confirmed yet --
# alerts are then polled and recorded, but no record carries spoken text, a reminder, a headline or the beep.
ALERTS_ENABLED = nws_alerts.outputs_enabled(CFG)
# The station's alert types in priority order (see isadoraair/nws_alert_types.py for unlisted types).
ALERT_TYPES = CFG.get("alert_types") if isinstance(CFG.get("alert_types"), list) else []
CRITICAL_FIRST = CFG.get("critical_override_enabled") is True
try:
    STATION_TZ = ZoneInfo(CFG.get("station_timezone") or "")
except (ZoneInfoNotFoundError, ValueError):
    STATION_TZ = None                  # the system's local time
# Weather Alert Beep activation state (the repeating sonar/ping FX Cart
# fired via wx_alert_beep.py -> fire_fx_cart -- see ALERT_SOUND_TRIGGER_
# EVENTS below). Deliberately NOT the spoken WxAlert statement pipeline
# (WX_WATCHWARN_FILE/wx_alert.py below) -- the two are independent by
# design (r0053 amendment): an NWS event can qualify for one, the
# other, both, or neither.
ALERT_STATUS = DATA_DIR / "alert.txt"
ALERT_DESCRIPTION = DATA_DIR / "warn.txt"

# Alert change-detection. We fingerprint the cleaned alert text on each
# run; if it differs from the prior fingerprint, fire the current_temp
# announcer immediately so listeners hear the change at the next song
# boundary instead of waiting for the next regular hit. Triggers on ANY
# change: new alerts, escalations, de-escalations, expirations, full
# clears.
ALERT_FINGERPRINT_FILE = DATA_DIR / "alert_fingerprint.txt"
CURRENT_TEMP_SCRIPT = str(BASE_DIR / "current_temp.py")

# Structured Watch/Warning data: written on every SUCCESSFUL fetch cycle
# by update_wx_alerts() (a failed fetch leaves the previous snapshot in
# place -- a retrieval failure is not a cancellation). wx_alert.py, the
# combined Weather/AMBER coordinator, runs after EVERY cycle and alone
# decides whether the effective spoken content changed (see
# _run_alert_coordinator); the headline fingerprint above keeps driving
# only the current_temp.py trigger.
WX_WATCHWARN_FILE = DATA_DIR / "active_watches_warnings.json"
# Outcome of the most recent NWS alerts fetch (r0145): evidence ONLY, so the Weather Health diagnostics can say
# WHY a stale watch/warning snapshot is stale (the NWS API is failing) instead of just that it is. It never
# influences what is announced. weather/diagnostics.py reads the same file name (a test pins the two together).
NWS_ALERT_FETCH_STATUS_FILE = DATA_DIR / "nws_alert_fetch_status.json"
WX_ALERT_SCRIPT = str(BASE_DIR / "wx_alert.py")
# Covers the coordinator's own bounded lock wait plus one synthesis/publication.
COORDINATOR_TIMEOUT_SECONDS = 330

# Location
LAT = CFG["station_lat"]
LON = CFG["station_lon"]

SUN_ALT_THRESHOLD = CFG["sun_alt_threshold_deg"]

# Prefer NWS/METAR if the newest station report is within this many minutes
NWS_RECENT_MIN = 60

NWS_STATIONS = {
    code: f"https://api.weather.gov/stations/{code}/observations/latest"
    for code in CFG["nws_cloud_stations"]
}

# r0053 amendment: this used to be a hard-coded list. It now comes from
# WeatherConfig.alert_sound_trigger_events via dump_weather_config's
# JSON bridge (CFG) -- these four remain the fallback ONLY for a config
# JSON dumped by an older Django checkout that predates the field (so a
# mid-upgrade window never silently disables the beep), never a
# production behavior change. A configured EMPTY list is a deliberate,
# valid choice -- "no NWS event triggers the repeating beep" -- and is
# passed through as-is, never replaced by this fallback (see CFG.get()
# below: only a MISSING key falls back, not a present-but-empty one).
_LEGACY_ALERT_KEYWORDS_FALLBACK = [
    "Tornado Warning", "Severe Thunderstorm Warning",
    "Tornado Watch", "Severe Thunderstorm Watch",
]
ALERT_SOUND_TRIGGER_EVENTS = CFG.get("alert_sound_trigger_events", _LEGACY_ALERT_KEYWORDS_FALLBACK)


def event_triggers_alert_beep(event, configured_triggers):
    """The earlier Weather Alert Beep rule (case-insensitive substring match against
    WeatherConfig.alert_sound_trigger_events), now used only for an NWS alert type that is
    not in the station's Weather Alert Type list -- see isadoraair.nws_alert_types.beeps,
    which also ignores malformed stored entries."""
    return nws_alerts.nws_alert_types.beeps(event, configured_triggers)

VERBOSE = True

# Prevents overlapping cron runs of this script. Matters more now than it
# used to: update_wx_alerts() can block for several minutes waiting on
# the wx_alert.py coordinator (see _run_alert_coordinator), so a slow
# cycle could still be running when the next 5-minute cron tick fires.
# Without this, two overlapping instances could race on
# ALERT_FINGERPRINT_FILE (both read the same prior value before either
# writes) and both decide to trigger current_temp.py at once.
LOCKFILE = "/tmp/syndicated-wx-updater.lock"

def acquire_lock(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = open(path, "w")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        f.write(str(os.getpid()))
        f.flush()
        return f
    except BlockingIOError:
        f.close()
        raise RuntimeError("Another instance is already running.")

session = requests.Session()
# How this station identifies itself to the NWS: the product, and the operator's contact when one is set.
session.headers.update({"User-Agent": CFG.get("nws_user_agent") or NWS_CLIENT})

# ---------------- FILE UTILS ----------------

def write_json_atomic(path, obj):
    """Atomic write: stage to a unique tmp filename, fsync, then os.replace onto the destination -- the announcer
    scripts read processed_weather.json / warn.txt while building broadcast text, and this eliminates the window
    where they could see a half-written file. RAISES on any failure (after removing the staged file); the
    destination is then untouched, i.e. the previous content is preserved. Returning normally means the new
    content has been written AND renamed into place."""
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w") as f:
            json.dump(obj, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        raise


def safe_write_json(path, obj):
    """write_json_atomic() that logs and swallows a failure (every pre-r0145 caller's contract, unchanged).
    Returns True when the content was written and renamed into place, False when it was not -- callers that must
    know (the authoritative NWS snapshot) use the result or call write_json_atomic() directly; the destination's
    mere existence says nothing, it may be the previous content."""
    try:
        write_json_atomic(path, obj)
        return True
    except Exception as e:
        log.error("Error writing %s: %s", path, e)
        return False

def safe_write_text(path, text):
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception as e:
        log.error("Error writing %s: %s", path, e)
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass

# ---------------- SOLAR GEOMETRY ----------------

def sun_above_horizon(lat, lon, dt):
    doy = dt.timetuple().tm_yday
    timezone_offset_hours = lon / 15.0
    solar_time = dt + timedelta(hours=timezone_offset_hours)
    B = math.radians((360 / 365) * (doy - 81))
    eq_time = 9.87 * math.sin(2 * B) - 7.53 * math.cos(B) - 1.5 * math.sin(B)
    true_solar_minutes = (solar_time.hour * 60 + solar_time.minute + solar_time.second / 60 + eq_time)
    true_solar_time = (true_solar_minutes / 60.0) % 24
    hour_angle = (true_solar_time - 12.0) * 15.0
    decl = 23.44 * math.sin(math.radians(360 * (284 + doy) / 365))
    solar_alt = math.degrees(math.asin(
        math.sin(math.radians(lat)) * math.sin(math.radians(decl)) +
        math.cos(math.radians(lat)) * math.cos(math.radians(decl)) * math.cos(math.radians(hour_angle))
    ))
    if VERBOSE and sys.stdout.isatty():
        log.debug("[Solar] altitude=%.2f deg, threshold=%.1f deg", solar_alt, SUN_ALT_THRESHOLD)
    return solar_alt > SUN_ALT_THRESHOLD

# ---------------- PRESSURE HISTORY & TREND ----------------

def _load_pressure_history(source=None):
    """``[(time, pressure)]`` of the last six hours from one source, or ``[(time, pressure, source)]`` of all.
    Readings of different instruments are not comparable.  Entries written before the source was recorded came from
    the gateway."""
    if not os.path.exists(PRESSURE_HISTORY_FILE):
        return []
    try:
        with open(PRESSURE_HISTORY_FILE, "r") as f:
            raw = json.load(f)
    except Exception:
        return []
    if not isinstance(raw, list):
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(hours=6)
    out = []
    for h in raw:
        try:
            t = datetime.fromisoformat(h["time"]).replace(tzinfo=timezone.utc)
            p = float(h["pressure"])
            origin = h.get("source", wx_observations.GW3000)
            if source is not None and origin != source:
                continue
        except Exception:
            continue
        if t >= cutoff:
            out.append((t, p) if source is not None else (t, p, origin))
    return out

def update_pressure_history(current_pressure, source=wx_observations.GW3000):
    now = datetime.now(timezone.utc)
    history = [{"time": t.isoformat(), "pressure": p, "source": origin} for t, p, origin in _load_pressure_history()]
    history.append({"time": now.isoformat(), "pressure": float(current_pressure), "source": source})
    safe_write_json(PRESSURE_HISTORY_FILE, history)
    if VERBOSE:
        log.info("Updated pressure history at %s", now.isoformat())

def get_pressure_trend(current_pressure, source=wx_observations.GW3000):
    """The change over about three hours in words, or None while there is not that much history."""
    now = datetime.now(timezone.utc)
    threshold = now - timedelta(hours=3)
    past = [(t, p) for (t, p) in _load_pressure_history(source) if t <= threshold]
    if not past:
        return None
    delta = float(current_pressure) - past[0][1]
    if delta >= 0.09: return "rising rapidly"
    if delta >= 0.03: return "rising"
    if delta <= -0.09: return "falling rapidly"
    if delta <= -0.03: return "falling"
    return "steady"

# ---------------- SKY CONDITION ----------------

def describe_sky_condition(blended_cover, is_daytime=False):
    if blended_cover is None:
        return "Unknown"
    if blended_cover < 0.12:
        return "Sunny" if is_daytime else "Clear"
    elif blended_cover < 0.37:
        return "Mostly sunny" if is_daytime else "Mostly clear"
    elif blended_cover < 0.62:
        return "Partly cloudy"
    elif blended_cover < 0.87:
        return "Mostly cloudy"
    else:
        return "Cloudy"

_WINTRY = {"freezing rain": "freezing rain", "freezing drizzle": "freezing drizzle", "ice pellets": "sleet",
           "sleet": "sleet", "blowing snow": "blowing snow", "drifting snow": "drifting snow", "snow": "snow"}
_FALLING = re.compile(r"(?:\b(light|heavy) )?(" + "|".join([*_WINTRY, r"rain\b", r"drizzle\b"]) + ")")
#: Sky words the NWS uses in a report's text, for one that gives no cloud layers.
_SKY_WORDS = ("clear", "sunny", "fair", "mostly clear", "mostly sunny", "partly cloudy", "mostly cloudy", "cloudy",
              "overcast")


def _wintry_words(wx_desc):
    """"light snow", "freezing rain and sleet", "light rain and snow": what is reported, each kind as itself, or ""
    when nothing wintry is."""
    found = {}
    for intensity, kind in _FALLING.findall(wx_desc):
        found.setdefault(_WINTRY.get(kind, kind), intensity)
    if not set(found) & set(_WINTRY.values()):
        return ""
    return " and ".join(f"{intensity} {kind}".strip() for kind, intensity in found.items())


def sky_words(blended_cover, is_daytime, wx_desc, rain_rate):
    """The sky, with the weather in it.  Reported weather is kept when the cloud cover is not known ("Unknown with
    light snow"; conditions.read_sky words that case)."""
    base = describe_sky_condition(blended_cover, is_daytime)
    if blended_cover is None and (wx_desc or "").strip().lower() in _SKY_WORDS:
        base = wx_desc.strip().capitalize()
    return refine_sky_with_precip(base, wx_desc, rain_rate)


def refine_sky_with_precip(base_condition, wx_desc, rain_rate):
    desc = base_condition
    wx_desc = (wx_desc or "").lower()
    wintry = _wintry_words(wx_desc)
    rain_rate = float(rain_rate or 0.0)
    if "thunder" in wx_desc or "storm" in wx_desc:
        return f"{base_condition} with storms in the area" + (f" and {wintry}" if wintry else "")
    if wintry:
        return f"{base_condition} with {wintry}"
    if rain_rate > 0.05:
        if rain_rate > 0.3:
            return f"{base_condition} with steady rain"
        else:
            return f"{base_condition} with rain showers"
    elif any(word in wx_desc for word in ["rain", "showers"]):
        if "light" in wx_desc:
            return f"{base_condition} with light rain showers"
        elif "heavy" in wx_desc:
            return f"{base_condition} with heavy rain showers"
        else:
            return f"{base_condition} with rain showers"
    if any(word in wx_desc for word in ["fog", "mist", "haze", "drizzle"]):
        return f"{base_condition} with {wx_desc}"
    return desc

def get_nws_cloud_cover(force_refresh=False):
    now = datetime.now(timezone.utc)

    if not force_refresh and os.path.exists(NWS_CACHE_FILE):
        try:
            with open(NWS_CACHE_FILE, "r") as f:
                cache = json.load(f)
            ts = datetime.fromisoformat(cache.get("time"))
            age_min = max(0.0, (now - ts).total_seconds() / 60.0)
            if VERBOSE:
                log.info("NWS cache age: %.1f min (threshold 10.0 min)", age_min)
            if age_min < 10.0:
                if VERBOSE:
                    log.info("Using cached NWS observations.")
                results = cache.get("results", {})
                newest_age_min = compute_newest_station_age_min(results, now)
                return results, cache.get("average"), newest_age_min
        except Exception as e:
            log.warning("Cache read error, refetching NWS: %s", e)

    if VERBOSE:
        log.info("Refreshing NWS observations...")

    results = {}
    mapping = {
        "CLR": 0.0, "SKC": 0.0, "NSC": 0.0,
        "FEW": 0.15, "SCT": 0.40, "BKN": 0.70, "OVC": 1.00
    }

    newest_dt = None

    for code, url in NWS_STATIONS.items():
        try:
            r = session.get(url, timeout=8)
            if r.status_code == 200:
                props = r.json().get("properties", {})
                layers = props.get("cloudLayers", []) or []
                text_desc = props.get("textDescription", "Unknown")
                obs_time = props.get("timestamp")

                layer_amounts = [layer.get("amount") for layer in layers if layer.get("amount")]
                layer_fracs = [mapping[a] for a in layer_amounts if a in mapping]
                frac = max(layer_fracs) if layer_fracs else None

                obs_dt = None
                try:
                    if obs_time:
                        obs_dt = datetime.fromisoformat(obs_time.replace("Z", "+00:00"))
                        if newest_dt is None or obs_dt > newest_dt:
                            newest_dt = obs_dt
                except Exception:
                    obs_dt = None

                results[code] = {
                    "fraction": frac,
                    "nws_text": text_desc,
                    "amounts": layer_amounts,
                    "obs_time": obs_time
                }
            else:
                results[code] = {"fraction": None, "nws_text": f"HTTP {r.status_code}", "amounts": [], "obs_time": None}
        except Exception as e:
            log.error("Error fetching %s: %s", code, e)
            results[code] = {"fraction": None, "nws_text": "Error", "amounts": [], "obs_time": None}

    valid = [v["fraction"] for v in results.values() if v["fraction"] is not None]
    avg = sum(valid) / len(valid) if valid else None

    safe_write_json(NWS_CACHE_FILE, {"time": now.isoformat(), "results": results, "average": avg})

    newest_age_min = None
    if newest_dt:
        newest_age_min = max(0.0, (now - newest_dt).total_seconds() / 60.0)

    return results, avg, newest_age_min

def compute_newest_station_age_min(results, now_utc):
    newest_dt = None
    for info in (results or {}).values():
        obs_time = info.get("obs_time")
        try:
            if obs_time:
                dt = datetime.fromisoformat(obs_time.replace("Z", "+00:00"))
                if newest_dt is None or dt > newest_dt:
                    newest_dt = dt
        except Exception:
            pass
    if newest_dt is None:
        return None
    return max(0.0, (now_utc - newest_dt).total_seconds() / 60.0)

# ---------------- ALERTS ----------------

def normalize_times_for_tts(text):
    def _repl(m):
        hour = m.group(1)
        minute = m.group(2)
        ampm = m.group(3).upper()
        try:
            hour_int = int(hour)
            hour_str = str(hour_int)
        except Exception:
            hour_str = hour.lstrip("0") or hour
        if minute is None:
            return f"{hour_str} {ampm}"
        if minute == "00":
            return f"{hour_str} {ampm}"
        return f"{hour_str}:{minute} {ampm}"

    # NWS text writes "923 PM" and "1015 PM": hours and minutes without a colon.
    text = re.sub(r"\b(1[0-2]|0?[1-9])([0-5]\d)\s*(AM|PM)\b", r"\1:\2 \3", text, flags=re.IGNORECASE)
    pattern = r"\b(\d{1,2})(?::(\d{2}))?\s*(AM|PM)\b"
    out = re.sub(pattern, _repl, text, flags=re.IGNORECASE)
    return " ".join(out.split())

def _localize_until_phrase(text):
    today = datetime.now().date()
    tomorrow = today + timedelta(days=1)

    months = "January|February|March|April|May|June|July|August|September|October|November|December"
    pat = re.compile(
        rf"until\s+(?P<month>{months})\s+(?P<day>\d{{1,2}})\s+at\s+(?P<time>\d{{1,2}}:\d{{2}}\s*(?:AM|PM))",
        re.IGNORECASE,
    )

    month_lookup = {
        "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
        "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    }

    def _replacer(m):
        month_name = m.group("month").lower()
        day_str = m.group("day")
        time_str = m.group("time")
        try:
            month_num = month_lookup[month_name]
            day_num = int(day_str)
            year = today.year
            try_date = datetime(year, month_num, day_num).date()
            if (today - try_date).days > 30:
                try_date = datetime(year + 1, month_num, day_num).date()
        except (ValueError, KeyError):
            return m.group(0)

        if try_date == today:
            return f"until {time_str}"
        if try_date == tomorrow:
            return f"until tomorrow at {time_str}"
        return m.group(0)

    return pat.sub(_replacer, text)


def clean_alert_text(text):
    text = re.sub(r"\s*\bby NWS [A-Z][A-Za-z ./'-]*$", "", text.strip())       # the issuing office, whichever it is
    text = _localize_until_phrase(text)
    text = re.sub(r"\bissued\b.*?\buntil\b", r"is in effect until", text, flags=re.IGNORECASE)
    text = normalize_times_for_tts(text)
    text = " ".join(text.split())
    if not re.match(r"^(A|An|The)\b", text, re.IGNORECASE):
        text = "A " + text
    if not text.endswith("."):
        text += "."
    return text


_SPOKEN_TIME_ZONES = {
    "EST": "Eastern Standard Time", "EDT": "Eastern Daylight Time",
    "CST": "Central Standard Time", "CDT": "Central Daylight Time",
    "MST": "Mountain Standard Time", "MDT": "Mountain Daylight Time",
    "PST": "Pacific Standard Time", "PDT": "Pacific Daylight Time",
    "AKST": "Alaska Standard Time", "AKDT": "Alaska Daylight Time",
    "HST": "Hawaii Standard Time", "HDT": "Hawaii Daylight Time",
    "AST": "Atlantic Standard Time", "ChST": "Chamorro Standard Time",
    "SST": "Samoa Standard Time",
}
_TIME_ZONE_RE = re.compile(r"\b(?:" + "|".join(_SPOKEN_TIME_ZONES) + r")\b")


def _alert_fingerprint(alert_strings):
    if not alert_strings:
        return "NONE"
    joined = "|".join(sorted(s.strip() for s in alert_strings if s.strip()))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()

def _read_prior_fingerprint():
    if not os.path.exists(ALERT_FINGERPRINT_FILE):
        return None
    try:
        with open(ALERT_FINGERPRINT_FILE, "r") as f:
            return f.read().strip()
    except Exception as e:
        log.warning("Could not read prior alert fingerprint: %s", e)
        return None

# ---------------- WATCH/WARNING STATEMENT TEXT ----------------

_LETTERS = re.compile(r"[A-Za-z]")

def _looks_all_caps(text):
    letters = _LETTERS.findall(text)
    if len(letters) < 10:
        return False
    upper = sum(1 for c in letters if c.isupper())
    return upper / len(letters) > 0.8

def _sentence_case(text):
    if not _looks_all_caps(text):
        return text
    lowered = text.lower()
    pieces = re.split(r"([.!?]\s+)", lowered)
    out = []
    capitalize_next = True
    for piece in pieces:
        if capitalize_next and piece:
            piece = piece[0].upper() + piece[1:]
        out.append(piece)
        capitalize_next = bool(re.match(r"[.!?]\s+", piece))
    return "".join(out)

def _extract_nws_headline(props):
    params = props.get("parameters") or {}
    values = params.get("NWSheadline")
    if isinstance(values, list) and values and values[0]:
        return _sentence_case(values[0].strip())
    return None

# Where the storm is now: a bullet in a new warning ("* At 923 PM EST, ..."), the first paragraph of a statement that
# continues it ("At 942 PM EST, ...", no bullet).
_STORM_POSITION_RE = re.compile(
    r"(?:\*\s*|(?:^|\n\s*\n)\s*)(At\s+\d{1,2}:?\d{2}\s*[AP]M\b.*?)(?=\n\s*\n|\n\s*HAZARD\.\.\.|\Z)",
    re.IGNORECASE | re.DOTALL)


def _extract_storm_location_sentence(description):
    if not description:
        return None
    m = _STORM_POSITION_RE.search(description)
    if not m:
        return None
    body = " ".join(m.group(1).split())
    return body if body else None


def _without_storm_position(description):
    """The description without where the storm is now (it changes with every statement, the warning does not)."""
    return _STORM_POSITION_RE.sub("\n\n", description or "", count=1)

def _extract_hazard_source_impact(description):
    if not description:
        return None
    label_pattern = re.compile(r"\b(HAZARD|SOURCE|IMPACTS?)\.\.\.")
    matches = list(label_pattern.finditer(description))
    if not matches:
        return None
    raw = {}
    for i, m in enumerate(matches):
        label = "IMPACT" if m.group(1).startswith("IMPACT") else m.group(1)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(description)
        body = description[start:end]
        bullet_cut = re.search(r"\n\s*\*\s", body)
        if bullet_cut:
            body = body[:bullet_cut.start()]
        # Each is one paragraph; in a statement that continues a warning the town lists that follow have no bullet.
        paragraph_cut = re.search(r"\n\s*\n", body)
        if paragraph_cut:
            body = body[:paragraph_cut.start()]
        body = " ".join(body.split())
        if body:
            raw.setdefault(label, body)
    if not raw:
        return None
    pieces = []
    if "HAZARD" in raw:
        pieces.append("The hazard is %s" % _lowercase_first_if_safe(raw["HAZARD"]))
    if "SOURCE" in raw:
        pieces.append("This is based on %s" % _lowercase_first_if_safe(raw["SOURCE"]))
    if "IMPACT" in raw:
        pieces.append(raw["IMPACT"])
    if not pieces:
        return None
    return ". ".join(p.rstrip(".") for p in pieces) + "."

def _extract_convective_warning(description, event):
    hsi = _extract_hazard_source_impact(description)
    if not hsi:
        return None
    pieces = []
    if event:
        pieces.append("%s %s is in effect" % (_indefinite_article(event), event))
    loc = _extract_storm_location_sentence(description)
    if loc:
        pieces.append(loc)
    pieces.append(hsi.rstrip("."))
    return ". ".join(p.rstrip(".") for p in pieces) + "."


def _lowercase_first_if_safe(text):
    words = text.split(" ", 2)
    if len(words) < 2 or not words[0]:
        return text
    if words[1][:1].isupper():
        return text
    return words[0][0].lower() + words[0][1:] + text[len(words[0]):]
_VOWEL_SOUND_START = re.compile(r"^[AEIOU]", re.IGNORECASE)

def _indefinite_article(word):
    return "An" if _VOWEL_SOUND_START.match(word) else "A"

def _extract_bullets(description, event=""):
    if not description:
        return None
    blocks = re.split(r"\n\s*\n", description.strip())
    wanted = ("WHAT", "WHERE", "WHEN", "IMPACTS")
    raw = {}
    for block in blocks:
        block = block.strip()
        m = re.match(r"^\*\s*([A-Z]+)\.\.\.(.*)", block, re.DOTALL)
        if not m:
            continue
        label, body = m.group(1), m.group(2)
        if label not in wanted:
            continue
        body = " ".join(body.split())
        if body:
            raw[label] = body
    if not raw:
        return None

    pieces = []
    if event:
        pieces.append("%s %s is in effect" % (_indefinite_article(event), event))
    if "WHAT" in raw:
        pieces.append(raw["WHAT"])
    if "WHERE" in raw:
        pieces.append("This affects %s" % _lowercase_first_if_safe(raw["WHERE"]))
    if "WHEN" in raw:
        pieces.append("This is expected %s" % _lowercase_first_if_safe(raw["WHEN"]))
    if "IMPACTS" in raw:
        pieces.append(raw["IMPACTS"])
    return ". ".join(p.rstrip(".") for p in pieces) + "."

_REGION_HEADER_RE = re.compile(r"\n\s*IN\s+([A-Z][A-Z .'-]+?)\s*\n")

def _extract_watch_regions(description):
    if not description:
        return []
    seen = []
    for raw in _REGION_HEADER_RE.findall(description):
        region = " ".join(raw.split()).title()
        if region not in seen:
            seen.append(region)
    return seen

def _join_with_and(items):
    if len(items) == 1:
        return items[0]
    if len(items) == 2:
        return "%s and %s" % (items[0], items[1])
    return "%s, and %s" % (", ".join(items[:-1]), items[-1])

def _extract_narrative_lead(description, area_desc=""):
    if not description:
        return None
    text = " ".join(description.split())
    cut_match = re.search(r"\bFOR THE FOLLOWING AREAS\b", text, re.IGNORECASE)
    if cut_match:
        lead = _sentence_case(text[:cut_match.end()].strip())
        if not lead:
            return None
        lead = _ensure_terminal_punctuation(lead)
        regions = _extract_watch_regions(description)
        if regions:
            lead += " This affects %s." % _join_with_and(regions)
        elif area_desc:
            lead += " This affects %s." % area_desc
        return lead
    cut_match = re.search(r"\bTHIS (?:WATCH|WARNING) INCLUDES\b", text, re.IGNORECASE)
    if cut_match:
        text = text[:cut_match.start()].strip()
    if not text:
        return None
    return _sentence_case(text)

def _ensure_terminal_punctuation(text):
    text = text.rstrip()
    if text and text[-1] not in ".!?":
        text += "."
    return text

def _strip_web_boilerplate(text):
    sentences = re.split(r"(?<=[.!?])\s+", text)
    kept = [s for s in sentences if not re.search(r"www\.|\.gov\b|\.com\b|http", s, re.IGNORECASE)]
    return " ".join(kept).strip()

def build_watch_warning_text(props):
    """Returns {"text": <description+instruction>, "text_core": <description only>}
    or None if no usable content could be extracted.

    Two variants because two consumers need different verbosities:
    wx_alert.py uses `text` for its fingerprint-triggered urgent
    insert (full safety instructions included). wx_forecast.py uses
    `text_core` when it appends active alerts to the scheduled
    forecast -- listeners hear the same forecast rotation multiple
    times per day, and repeating the "Heat stroke is an emergency,
    call 9 1 1" tail every single time is fatiguing without adding
    new info (the safety tail is already in the urgent-insert clip).
    The description-only version keeps the who / what / where /
    until-when clauses that ARE genuinely useful on every airing."""
    description = props.get("description") or ""

    whats_happening = _extract_bullets(description, props.get("event", ""))
    if not whats_happening:
        whats_happening = _extract_convective_warning(description, props.get("event", ""))
    if not whats_happening:
        whats_happening = _extract_nws_headline(props)
    if not whats_happening:
        whats_happening = _extract_narrative_lead(description, props.get("areaDesc", ""))
    if not whats_happening:
        headline = props.get("headline")
        if headline:
            whats_happening = clean_alert_text(headline)

    if not whats_happening:
        return None

    def _tidy(s):
        s = _strip_web_boilerplate(s)
        s = re.sub(r"(\d+)\.0\b", r"\1", s)
        # NWS narrative times describe events in the source time zone.
        # Keep their meaning and pronounce the zone intelligibly for listeners.
        s = _TIME_ZONE_RE.sub(lambda match: _SPOKEN_TIME_ZONES[match.group()], s)
        s = re.sub(r"\s+([,.;:])", r"\1", s)
        s = normalize_times_for_tts(s)
        s = " ".join(s.split())
        return s

    core = _tidy(_ensure_terminal_punctuation(whats_happening))

    parts = [_ensure_terminal_punctuation(whats_happening)]
    instruction = props.get("instruction")
    if instruction:
        instruction = " ".join(instruction.split())
        if instruction:
            parts.append(_ensure_terminal_punctuation(instruction))
    full = _tidy(" ".join(parts))

    return {"text": full, "text_core": core}

def _trigger_current_temp():
    """Fire current_temp.py as a fire-and-forget subprocess so listeners
    get a fresh weather hit at the next WxTemp rotation slot, not on the
    next 15-minute cron tick. The script handles its own logging and
    uses a lockfile to serialize against any concurrent cron-driven run.

    stdout/stderr are inherited from THIS process (not discarded) so
    current_temp.py's own failure logging is actually observable
    (normally landing in the same journal/log destination this script's
    own output already goes to) -- this does not change the fire-and-
    forget/detached nature of the trigger at all: start_new_session=True
    still fully detaches the child (it survives this process exiting),
    inheriting a file descriptor is independent of session membership,
    and this process never waits on it either way."""
    if not os.path.exists(CURRENT_TEMP_SCRIPT):
        log.warning("Alert state changed but %s not found - skipping immediate broadcast trigger.",
                    CURRENT_TEMP_SCRIPT)
        return
    # Turned on, it is announced whatever its source (the forecast, without observations). Not chosen, as on an
    # upgraded station, it exists only where there are observations.
    chosen = (CFG.get("products") or {}).get(wx_products.TEMPERATURE.key)
    if chosen is False or (chosen is None and observation_providers.provider_key(
            CFG, Path(DATA_FILE).parent) == wx_observations.NONE):
        log.info("Alert state changed; this station has no temperature announcement.")
        return
    try:
        subprocess.Popen(
            [sys.executable, CURRENT_TEMP_SCRIPT, "--voice", "auto"],
            start_new_session=True,
        )
        log.info("Alert state changed - triggered current_temp.py for immediate broadcast.")
    except Exception as e:
        log.error("Failed to trigger current_temp.py: %s", e)


def _run_alert_coordinator():
    """Run wx_alert.py -- the combined Weather/AMBER spoken-alert
    coordinator -- and WAIT for it, on every cycle (success or failure of
    this cycle's own fetch). It is idempotent: unchanged effective content
    neither re-synthesizes nor queues another announcement, while a
    previously failed publication or engine nudge is retried, and known
    alert expirations keep applying during an upstream outage.

    check=False is intentional -- a coordinator failure must not raise
    here and disrupt this cycle's own ingestion; its exit status is
    logged so a real synthesis/publication failure stays observable."""
    if not os.path.exists(WX_ALERT_SCRIPT):
        log.warning("%s not found - combined alert state not synchronized.", WX_ALERT_SCRIPT)
        return
    try:
        result = subprocess.run([sys.executable, WX_ALERT_SCRIPT], check=False,
                                timeout=COORDINATOR_TIMEOUT_SECONDS)
        if result.returncode != 0:
            log.error(
                "wx_alert.py (alert coordinator) exited %d -- it retries next cycle; the "
                "previously published announcement state is unchanged.",
                result.returncode,
            )
    except subprocess.TimeoutExpired:
        log.error("wx_alert.py (alert coordinator) timed out after %ss.", COORDINATOR_TIMEOUT_SECONDS)
    except Exception as e:
        log.error("Failed to run wx_alert.py (alert coordinator): %s", e)

ROUTINE_RENDER_TIMEOUT_SECONDS = 300


def _record_routine_refresh(failures):
    try:
        nws_alerts.wx_alert_state.write_state(
            Path(DATA_DIR) / nws_alerts.wx_alert_state.ROUTINE_REFRESH_STATUS_FILENAME,
            {"failures": failures, "checked_at": datetime.now(timezone.utc).isoformat()},
        )
    except OSError as e:
        log.error("Could not record routine alert refresh status: %s", e)


def _refresh_routine_products(now=None):
    """Render again, at once, every routine product whose airing audio speaks alert lines that are no longer
    current (nws_alerts.stale_routine_products): bounded invalidation of rotation audio with alert words.  Each
    product takes its own lock and records its new lines after publication. A failed or still-stale product
    retains last-good media, is reported via Weather Health and is retried after the next poll.
    Returns the products for which a render was attempted."""
    status, _error = nws_alerts.wx_alert_state.read_state(
        Path(DATA_DIR) / nws_alerts.wx_alert_state.ROUTINE_REFRESH_STATUS_FILENAME)
    previous = (status or {}).get("failures")
    previous = previous if isinstance(previous, dict) else {}
    switches = {"nws_enabled": ALERTS_ENABLED, "amber_enabled": CFG.get("amber_enabled") is not False}
    try:
        stale = nws_alerts.stale_routine_products(DATA_DIR, now or datetime.now(timezone.utc), **switches)
    except Exception as e:
        log.error("Could not check routine audio for outdated alert words: %s", e)
        _record_routine_refresh({"check": str(e)})
        return set()
    attempted = dict(stale)
    failures = {}
    for product, argv in stale:
        log.info("Routine audio %s speaks alert lines that are no longer current; rendering it again.", product)
        try:
            result = subprocess.run([sys.executable, str(BASE_DIR / argv[0]), *argv[1:]], cwd=str(BASE_DIR),
                                    check=False, timeout=ROUTINE_RENDER_TIMEOUT_SECONDS,
                                    env={**os.environ, "ISADORAAIR_ROUTINE_REFRESH_MONITORED": "1"})
            if result.returncode != 0:
                log.error("Rendering %s again failed (exit %d); retried after the next poll.", product,
                          result.returncode)
                failures[product] = f"regeneration exited {result.returncode}"
        except subprocess.TimeoutExpired:
            log.error("Rendering %s again timed out after %ss.", product, ROUTINE_RENDER_TIMEOUT_SECONDS)
            failures[product] = "regeneration timed out"
        except Exception as e:
            log.error("Could not render %s again: %s", product, e)
            failures[product] = f"could not run regeneration: {e}"
    try:
        remaining = dict(nws_alerts.stale_routine_products(DATA_DIR, now or datetime.now(timezone.utc), **switches))
        # Zero exit can mean a producer was already running or publication's
        # alert-word record failed. Only current delivered words prove recovery.
        failures = {product: failures.get(product, "current alert wording has not yet been published")
                    for product in remaining if product in attempted}
        for product in (previous.keys() | attempted.keys()) - remaining.keys() - {"check"}:
            # A missing or unreadable delivery record cannot establish recovery.
            record_path = Path(DATA_DIR) / nws_alerts.ALERT_WORDS_DIRNAME / f"{product}.json"
            record, _error = nws_alerts.wx_alert_state.read_state(record_path)
            if not record or not isinstance(record.get("lines"), list):
                failures[product] = "no readable delivered alert-word record to confirm recovery"
    except Exception as e:
        failures["check"] = str(e)
    _record_routine_refresh(failures)
    return set(attempted)


def update_wx_alerts():
    """Refresh the NWS snapshots, then run the combined alert coordinator on
    EVERY cycle (also after a failed fetch, which keeps the previous
    snapshot), then renders again every routine product whose audio speaks
    alert lines that are no longer current, then -- only when the headline
    fingerprint changed and that did not already render it -- the
    current_temp.py blurb. The coordinator runs first so a new spoken
    alert is queued before current_temp's routine short blurb."""
    headlines_changed = _refresh_wx_alerts()
    _run_alert_coordinator()
    rendered = _refresh_routine_products()
    if headlines_changed and "current_temp" not in rendered:
        _trigger_current_temp()


#: Mirrors weather.freshness.CURRENT_DERIVED_FRESHNESS_SECONDS (this updater runs in its own venv, without
#: Django); a test pins the two together. A previous failure record older than this is not "the same run".
FETCH_STATUS_FRESH_SECONDS = 15 * 60

#: Failure kinds recorded in NWS_ALERT_FETCH_STATUS_FILE: the NWS side (HTTP status, network error, an
#: unreadable answer) versus this station's own processing/publication of an answer NWS did give. The module also
#: defines CONFIG (unusable or refused county list) and PARTIAL (an answer that can add alerts but clear none).
FETCH_FAILURE_UPSTREAM = nws_alerts.UPSTREAM
FETCH_FAILURE_LOCAL = nws_alerts.LOCAL


def _parse_aware_timestamp(value):
    """A timezone-aware datetime from an ISO-8601 string, or None (never raises)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None


def _previous_failure_start(kind, now):
    """The `failing_since` to carry forward into a new failure record of `kind`, or None.

    Carried only from a previous record that is a coherent, current run of the SAME kind of failure: ok False,
    that kind, timezone-aware `failing_since` <= `checked_at` <= now, and `checked_at` within
    FETCH_STATUS_FRESH_SECONDS. Anything else (unreadable, wrong types, naive or future timestamps, a start after
    the last check, a different kind, a record too old to be continuous) is not history: the caller starts a new
    run from the current attempt."""
    try:
        with open(NWS_ALERT_FETCH_STATUS_FILE, "r") as f:
            previous = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(previous, dict) or previous.get("ok") is not False or previous.get("kind") != kind:
        return None
    checked_at = _parse_aware_timestamp(previous.get("checked_at"))
    failing_since = _parse_aware_timestamp(previous.get("failing_since"))
    if checked_at is None or failing_since is None:
        return None
    if not (failing_since <= checked_at <= now) or (now - checked_at).total_seconds() > FETCH_STATUS_FRESH_SECONDS:
        return None
    return failing_since.astimezone(timezone.utc).isoformat()


def _last_complete_poll():
    """``last_complete`` of the previous record: which counties the last complete answer covered, and when."""
    try:
        with open(NWS_ALERT_FETCH_STATUS_FILE, "r") as f:
            last = json.load(f).get("last_complete")
        return last if isinstance(last, dict) else None
    except (OSError, ValueError, AttributeError):
        return None


def _record_alert_fetch(ok, kind=None, status_code=None, error=None):
    """Record the outcome of this cycle's NWS alerts fetch in NWS_ALERT_FETCH_STATUS_FILE.

    `ok` True means a complete answer was published as the snapshot (active_watches_warnings.json) this cycle --
    the caller records it only after the atomic write returned. A failure carries its `kind` (upstream, local,
    config or partial) so Weather Health never calls a local write failure an NWS outage. `failing_since` is the
    first failed attempt of the current unbroken run of the same kind (see _previous_failure_start), None after a
    success. `last_complete` is the last complete published answer: when, and for which areas.

    Evidence for diagnostics only; it must never break or delay the alert cycle, so every failure here is
    swallowed after a log line (safe_write_json logs its own)."""
    try:
        now = datetime.now(timezone.utc)
        failing_since = None
        if not ok:
            failing_since = _previous_failure_start(kind, now) or now.isoformat()
        safe_write_json(NWS_ALERT_FETCH_STATUS_FILE, {
            "ok": bool(ok),
            "kind": None if ok else kind,
            "checked_at": now.isoformat(),
            "status_code": status_code,
            "error": (str(error)[:200] if error else None),
            "failing_since": failing_since,
            "counties": ALERT_COVERAGE[0],
            "last_complete": ({"checked_at": now.isoformat(), "counties": ALERT_COVERAGE[0]} if ok
                              else _last_complete_poll()),
        })
    except Exception as e:  # evidence only
        log.warning("Could not record the NWS alerts fetch outcome: %s", e)


def _read_previous_snapshot():
    """``(entries, readable)`` of the snapshot in place; ``([], False)`` when there is none or it cannot be read
    (nothing is carried, and nothing is known about what is in effect)."""
    entries, status = nws_alerts.wx_alert_state.read_snapshot(WX_WATCHWARN_FILE, "nws")
    if status != nws_alerts.wx_alert_state.OK:
        if status != nws_alerts.wx_alert_state.MISSING:
            log.warning("The NWS alert snapshot is %s; nothing from it is carried.", status)
        return [], False
    return [e for e in entries if isinstance(e, dict)], True


def _refresh_wx_alerts():
    """Returns True when the reminder lines changed (after the first run), which only drives the current_temp.py
    trigger.

    A complete answer replaces the snapshot. An incomplete one (further pages, a message that cannot be fully
    understood) adds and updates alerts but ends none by leaving it out. A failed retrieval, an unusable
    setting or a failed write keeps the snapshot in place: it is not a cancellation, and every consumer applies
    each record's own validity when it reads."""
    codes, _source, problems = ALERT_COVERAGE
    now = datetime.now(timezone.utc)
    previous, readable = _read_previous_snapshot()
    try:
        if problems:
            raise nws_alerts.AlertFetchError("alert areas are not usable: " + " ".join(problems),
                                             kind=nws_alerts.CONFIG)
        body = nws_alerts.fetch_alerts(session.get, codes, log=log)
        features, incomplete = nws_alerts.parse_envelope(body)
    except nws_alerts.AlertFetchError as e:
        if e.status_code not in (None, 200):
            log.warning("NWS alerts API returned HTTP %s; keeping the previous watch/warning snapshot.",
                        e.status_code)
        else:
            log.error("NWS alerts not retrieved (%s: %s); keeping the previous watch/warning snapshot.", e.kind, e)
        _record_alert_fetch(False, e.kind, status_code=e.status_code, error=e)
        return _keep_alerts(previous, codes, now)
    except Exception as e:
        log.error("Alert update error: %s", e)
        _record_alert_fetch(False, FETCH_FAILURE_UPSTREAM, error=f"{type(e).__name__}: {e}")
        return _keep_alerts(previous, codes, now)

    try:
        records, issues = _reconcile_alerts(features, incomplete, codes, now, previous)
        if issues and not records and not readable:
            # Unknown before and unproven now: "no alerts" would be a claim this answer cannot make.
            log.warning("NWS answer incomplete and no readable earlier snapshot; nothing is published.")
            _record_alert_fetch(False, nws_alerts.PARTIAL, status_code=200, error=f"{len(issues)} problem(s): "
                                f"{issues[0]}")
            return False
        try:
            nws_alerts.write_snapshot(WX_WATCHWARN_FILE, records, write_json_atomic)
        except Exception as e:
            log.error("Error writing %s: %s", WX_WATCHWARN_FILE, e)
            raise RuntimeError(f"snapshot publication failed: {type(e).__name__}: {e}") from e
    except Exception as e:
        # NWS answered; this station could not process or publish it. Nothing
        # of the answer is in effect then: the previous snapshot stays.
        log.error("Alert update error: %s", e)
        _record_alert_fetch(False, FETCH_FAILURE_LOCAL, status_code=200, error=f"{type(e).__name__}: {e}")
        return _keep_alerts(previous, codes, now)
    if issues:
        for issue in issues[:20]:
            log.warning("NWS answer incomplete: %s", issue)
        _record_alert_fetch(False, nws_alerts.PARTIAL, status_code=200,
                            error=f"{len(issues)} problem(s): {issues[0]}")
    else:
        _record_alert_fetch(True, status_code=200)
    return _write_plain_outputs(records, now)


def _alert_policy(event):
    """``(rank, announce, reminder, beep, critical)`` for an NWS event name on this station."""
    return nws_alerts.nws_alert_types.policy(event, ALERT_TYPES, ALERT_SOUND_TRIGGER_EVENTS)


def _describe(message):
    """What a message of an announced type says (hazard, source, NWS geography and timing, instructions), without
    an opening sentence: _compose_entry adds the event, this station's areas and the end. False when it cannot
    speak for itself."""
    try:
        composed = build_watch_warning_text({**message.props, "event": ""})
    except Exception as e:
        log.warning("%s %s: text could not be read (%s)", message.event, message.id, type(e).__name__)
        composed = None
    if not composed or not composed["text"]:
        return False
    message.description, message.description_core = composed["text"], composed["text_core"]
    try:
        steady = build_watch_warning_text({**message.props, "event": "",
                                           "description": _without_storm_position(message.props.get("description"))})
    except Exception:
        steady = None
    body = " ".join(((steady or composed)["text"]).split()).lower()
    message.material_body = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return True


def _spoken_end(value, now):
    """"6:45 PM" when the end is within 12 hours (right whenever it is heard before then), else "6 AM Thursday" or
    "6 AM December 20"; "" without a usable time. In the station's time zone."""
    end = nws_alerts.wx_alert_state.parse_ts(value)
    if end is None:
        return ""
    local, current = end.astimezone(STATION_TZ), now.astimezone(STATION_TZ)
    if local.hour == 12 and local.minute == 0:
        clock = "noon"
    elif local.hour == 0 and local.minute == 0:
        clock = "midnight"
    else:
        clock = f"{local.hour % 12 or 12}{local.strftime(':%M') if local.minute else ''} {local.strftime('%p')}"
    if end - now <= timedelta(hours=12):
        return clock
    if local.date() - current.date() <= timedelta(days=6):
        return f"{clock} {local.strftime('%A')}"
    return f"{clock} {local.strftime('%B')} {local.day}"


def _opening(entry, now, verb="is in effect"):
    event = entry.get("event") or "Weather alert"
    areas = nws_alerts.nws_counties.spoken_areas(sorted(entry.get("areas") or (), key=lambda c: (
        not ALERT_COVERAGE[0] or c != ALERT_COVERAGE[0][0], c)))
    end = _spoken_end(entry.get("ends") or entry.get("expires"), now)
    return (f"{_indefinite_article(event)} {event} {verb}" + (f" for {areas}" if areas else "")
            + (f" until {end}" if end else "") + ".")


def _material(entry):
    """What makes a new full announcement worthwhile (the coordinator compares it): the hazard and its escalation,
    what NWS says and advises (``description``: the text without where the storm is now), the advertised end and the
    NWS areas. Message ids, send times, the storm's latest position and the station's own wording are not part of
    it."""
    return {"event": entry.get("event") or "", "description": entry.get("material_body") or "",
            "ends": entry.get("ends") or entry.get("expires"), "ugc": list(entry.get("ugc") or ())}


def _compose_entry(entry, now=None):
    """The spoken fields of one entry, from its areas and end; empty while the station's alerts are not enabled."""
    now = now or datetime.now(timezone.utc)
    enabled = ALERTS_ENABLED
    opening, again = _opening(entry, now), _opening(entry, now, verb="remains in effect")
    # After its message expired without a newer one: only what still holds, and where it comes from.
    stale = "According to the last update from the National Weather Service, " + again[0].lower() + again[1:]
    spoken = enabled and entry.get("announce") and entry.get("description")
    return {
        "home": bool(ALERT_COVERAGE[0]) and ALERT_COVERAGE[0][0] in (entry.get("areas") or ()),
        "text": f"{opening} {entry['description']}" if spoken else "",
        "text_core": f"{opening} {entry.get('description_core') or entry['description']}" if spoken else "",
        "headline": opening if enabled else "",
        "reminder": opening if enabled and entry.get("remind") else "",
        "reminder_stale": stale if enabled and entry.get("remind") else "",
        "beep": bool(enabled and entry.get("beeps")),
        "material": _material(entry),
    }


def _reconcile_alerts(features, incomplete, codes, now, previous):
    """``(records, issues)`` for one NWS answer; ``issues`` are the reasons the answer is incomplete (empty when
    its omissions are authoritative)."""
    issues = [incomplete] if incomplete else []
    messages = []
    for feature in features:
        message, problems = nws_alerts.parse_message(feature)
        if message is not None:
            if not message.ended and _alert_policy(message.event)[1] and not _describe(message):
                # Unable to speak for itself, it must not silence another.
                problems.append(f"{message.event} {message.id}: no usable text")
                message.evidence = False
            messages.append(message)
        issues.extend(problems)
    live, evidence, ambiguous = nws_alerts.reconcile(messages, now)
    issues.extend(i for i in ambiguous if i not in issues)

    current, known = [], nws_alerts.previous_keys(previous)
    for members in nws_alerts.group(live, known):
        message, areas = members[0]
        if message.deadline is None or message.deadline <= now:
            log.info("%s (%s) is not in effect (end: %s); omitted.", message.event, message.key or message.id,
                     message.deadline)
            continue
        if areas != message.ugc and nws_alerts.outside(areas, message.same, codes):
            log.info("%s (%s) no longer covers a configured area; omitted.", message.event,
                     message.key or message.id)
            continue
        part = _alert_segment(members, codes, now, previous, known, complete=not issues)
        if nws_alerts.in_effect(part, now):
            current.append(part)
        else:
            log.info("%s (%s): no complete answer has confirmed it for %s; omitted.", message.event,
                     message.key or message.id, nws_alerts.STALE_CEILING)
    if issues:
        current = nws_alerts.within(nws_alerts.merge_incomplete(previous, evidence, codes, now), codes, now) + current
    return _ordered(nws_alerts.entries(current, codes, lambda entry: _compose_entry(entry, now))), issues


def _evidence_time(members, now, previous, known, complete):
    """When this alert was last confirmed: now for a complete answer. In an incomplete one, only a message newer
    than what is already known refreshes it -- the same information listed again does not."""
    if complete:
        return now.isoformat()
    sent = max((m.sent for m, _areas in members if m.sent is not None), default=now)
    sent = min(sent, now)
    message = members[0][0]
    key = nws_alerts.spoken_key(message, known)
    for entry in (part for item in previous for part in nws_alerts.segments_of(item)):
        if (nws_alerts.is_record(entry) and entry.get("key") == key
                and entry.get("expires") == message.expires and entry.get("ends") == message.ends):
            seen = nws_alerts.wx_alert_state.parse_ts(entry.get("evidence_at"))
            if seen is not None and sent < seen <= now:
                sent = seen
    return sent.isoformat()


def _alert_segment(members, codes, now, previous, known, complete):
    """One segment with the station's policy for its type; the spoken fields are composed per entry."""
    message = members[0][0]
    rank, announce, remind, beeps, critical = _alert_policy(message.event)
    return nws_alerts.segment(
        members, codes, _evidence_time(members, now, previous, known, complete), known,
        rank=rank, critical=critical, announce=announce, remind=remind, beeps=beeps,
        description=(message.description or "") if announce else "",
        description_core=(message.description_core or "") if announce else "",
        material_body=(message.material_body or "") if announce else "",
    )


def _ordered(records):
    """Deterministic order, independent of the feed: the home area first (critical types anywhere first when
    configured), then the station's alert type order."""
    def order(entry):
        if not nws_alerts.is_record(entry):
            return (2, 0, 0, entry.get("event") or "", str(entry.get("key") or ""), entry.get("text") or "", "")
        first = 0 if CRITICAL_FIRST and entry.get("critical") else 1
        return (first, 0 if entry.get("home") else 1, entry.get("rank", 0), entry.get("event") or "",
                str(entry.get("key") or ""), entry.get("text") or "", ",".join(entry.get("ugc") or ()))
    return sorted(records, key=order)


def _keep_alerts(previous, codes, now):
    """A cycle without a usable answer: the snapshot stays (each record's own validity applies at every reader),
    except that an area the operator removed ends its alerts at once. Such a local change keeps the snapshot's
    time, which is how Weather Health dates the last answer."""
    try:
        segments = [part for item in previous for part in nws_alerts.segments_of(item)
                    if nws_alerts.in_effect(part, now)]
        left = nws_alerts.within(segments, codes, now)
        kept = _ordered(nws_alerts.entries(left, codes, lambda entry: _compose_entry(entry, now)))
        dropped = len(segments) - len(left)
        if dropped and os.path.exists(WX_WATCHWARN_FILE):
            times = os.stat(WX_WATCHWARN_FILE)
            nws_alerts.write_snapshot(WX_WATCHWARN_FILE, kept, write_json_atomic)
            os.utime(WX_WATCHWARN_FILE, ns=(times.st_atime_ns, times.st_mtime_ns))
            log.info("Removed %d alert segment(s) outside the configured areas.", dropped)
        return _write_plain_outputs(kept, now)
    except Exception as e:
        log.error("Could not apply the configured areas to the NWS alerts: %s", e)
        return False


def _write_plain_outputs(records, now):
    """warn.txt and alert.txt for older readers, derived from the snapshot. Returns whether the reminder lines
    changed."""
    # Switched off means no alert text or beep marker, even from records kept through a failed retrieval.
    headlines = nws_alerts.current_headlines(records, now) if ALERTS_ENABLED else []
    severe_active = ALERTS_ENABLED and nws_alerts.beep_active(records, now)   # Weather Alert Beep only
    safe_write_text(ALERT_DESCRIPTION, ", ".join(headlines) + "\n" if headlines else "")
    if severe_active:
        safe_write_text(ALERT_STATUS, "Alert Active\n")
    elif os.path.exists(ALERT_STATUS):
        try:
            os.remove(ALERT_STATUS)
        except OSError as e:
            log.error("Could not remove %s: %s", ALERT_STATUS, e)

    changed = False
    new_fp = _alert_fingerprint(headlines)
    prior_fp = _read_prior_fingerprint()
    if new_fp != prior_fp:
        try:
            safe_write_text(ALERT_FINGERPRINT_FILE, new_fp + "\n")
        except Exception as e:
            log.error("Could not write alert fingerprint: %s", e)
        changed = prior_fp is not None

    if VERBOSE:
        log.info("Updated alerts: %d total, severe active: %s", len(headlines), severe_active)
    return changed

# ---------------- RDS & PROCESSED WEATHER ----------------

def rds_texts(observation, trend, origin=""):
    """The two RadioText lines, from what was actually reported ("" when there is nothing to say).  ``origin`` names a
    stand-in station, whose readings are not the station's own: "KSLN: 43F | ..."."""
    get, derived = observation.get, observation.derived()
    parts = []
    if get("temperature_f") is not None:
        parts.append(f"{origin or 'Temp'}: {round(get('temperature_f'))}F")
        feels_like = derived.get("feels_like_f")
        if feels_like is not None and round(feels_like) != round(get("temperature_f")):
            parts.append(f"Feels Like: {round(feels_like)}F")
    if get("humidity_pct") is not None:
        parts.append(f"Humidity: {round(get('humidity_pct'))}%")
    dew_point = get("dew_point_f") if get("dew_point_f") is not None else derived.get("dew_point_f")
    if (get("rain_today_in") or 0) > 0:
        parts.append(f"Rain: {get('rain_today_in'):.2f} in")
    elif dew_point is not None:
        parts.append(f"DewPt: {round(dew_point)}F")
    temperature_line = " | ".join(parts)

    parts = []
    kind, direction, speed, gust = wx_observations.wind_words(observation)
    if kind == "calm":
        parts.append("Wind: Calm")
    elif kind == "light":
        parts.append("Wind: Light and Variable")
    elif kind is not None:
        gusts = f", Gusts {gust}" if gust is not None and gust != speed else ""
        parts.append(f"Wind: {direction or 'Variable'} at {speed}{gusts}")
    if get("pressure_inhg") is not None:
        symbol = {"rising rapidly": "++", "rising": "+", "falling": "-", "falling rapidly": "--"}.get(trend, " ")
        parts.append(f"Barometer: {get('pressure_inhg'):.2f} {symbol}")
    wind_line = " | ".join(parts)
    return temperature_line, f"{origin} {wind_line}" if origin and wind_line else wind_line


#: RadioText holds 64 characters: a longer place name gives way to the station's identifier.
RDS_PLACE_LENGTH = 12


def _rds_origin(observation):
    if not observation_providers.is_fallback(CFG, observation):
        return ""
    locality = ((CFG.get("announcement") or {}).get("spoken_fallback_locality") or "").strip()
    return locality if 0 < len(locality) <= RDS_PLACE_LENGTH else observation.station_id


def update_rds(observation, trend):
    """Write the RadioText files.  Without a current observation, text that is already there is emptied: it would
    otherwise go on describing old conditions as the present ones.  Files are not created for a station that has
    none."""
    texts = rds_texts(observation, trend, _rds_origin(observation)) if observation is not None else ("", "")
    for path, text in zip((RDS_FILE_1, RDS_FILE_2), texts):
        if text or (os.path.exists(path) and os.path.getsize(path)):
            safe_write_text(path, text)
    if VERBOSE and observation is not None:
        log.info("Updated RDS text files.")


def _write_processed_report(observation):
    """processed_weather.json: the gateway's report with what was calculated from it, as before.  Nothing in iWeather
    reads it any more; it stays for other readers and for a return to the previous release."""
    with open(DATA_FILE, "r") as f:
        data = json.load(f)
    data.pop("PASSKEY", None)
    derived = observation.derived()
    feels_like = derived.get("feels_like_f")
    data["feels_like"] = round(feels_like, 1) if feels_like is not None else None
    dew_point = derived.get("dew_point_f")
    data["dew_point"] = round(dew_point, 1) if dew_point is not None else None
    safe_write_json(PROCESSED_FILE, data)

# ---------------- MAIN ----------------

#: A sky report older than this says nothing about the sky now.
SKY_REPORT_MAX_AGE_MIN = 180


def _ask(driver, now):
    """``(observation or None, error or None)`` of one source.  After a failure the stored observation is returned: it
    stays in use until it is too old."""
    try:
        return driver.refresh(now), None
    except observation_providers.ObservationError as e:
        log.warning("Observations from the %s: %s", wx_observations.PROVIDERS[driver.key], e)
        try:
            return driver.read(now), e
        except observation_providers.ObservationError:
            return None, e


def _observe(now):
    """Poll the selected source, and the fallback station when that is enabled and the gateway is late.  Returns
    (observation in use or None, pressure trend, unexpected failure or None) and records the outcome for Weather
    Health.  A source that cannot be reached is an outage, not a failure of this run."""
    data_dir = Path(DATA_FILE).parent
    driver = observation_providers.driver_for(CFG, data_dir, get=session.get)
    if driver is None:
        return None, None, None
    primary, error = _ask(driver, now)
    failure = error if error is not None and driver.key == wx_observations.GW3000 else None

    standby = observation_providers.fallback_driver_for(CFG, data_dir, get=session.get)
    stand_in = standby_error = None
    if standby is not None and (not wx_observations.is_usable(primary, now)
                                or primary.age_seconds(now) > wx_observations.STANDBY_AFTER_SECONDS):
        stand_in, standby_error = _ask(standby, now)
    observation = wx_observations.choose(primary, stand_in, now)
    if observation_providers.is_fallback(CFG, observation):
        log.warning("The gateway has no usable observation; NWS station %s is used.", observation.station_id)
    try:
        observation_providers.update_status(data_dir, driver, now, primary, error, standby, standby_error, observation)
    except OSError as e:
        log.error("Could not record the observation status: %s", e)
    if observation is None:
        return None, None, failure
    trend, pressure = None, observation.get("pressure_inhg")
    if pressure is not None:
        source = observation.provider + (f":{observation.station_id}" if observation.station_id else "")
        update_pressure_history(pressure, source)
        trend = get_pressure_trend(pressure, source)
    return observation, trend, failure


def _main_body():
    # NWS alerts and observations are separate functions: neither waits for
    # the other's source or is stopped by the other's failure. Alerts go first,
    # so a slow observation source cannot delay them. A failure still fails
    # the run, after both were processed.
    failures = []
    try:
        update_wx_alerts()
    except Exception as e:
        log.exception("NWS alert processing failed; the observations are processed all the same.")
        failures.append(e)
    try:
        _process_observations()
    except Exception as e:
        log.error("The observations are unusable (%s); the NWS alerts were processed without them.", e)
        failures.append(e)
    if failures:
        raise failures[0]


def _process_observations():
    observation, p_trend, failure = _observe(datetime.now(timezone.utc))
    update_rds(observation, p_trend)
    if observation is not None:
        if observation.provider == wx_observations.GW3000:
            _write_processed_report(observation)
        _update_sky(observation, p_trend)
    if failure is not None:
        raise failure


def _update_sky(observation, p_trend):
    now = datetime.now(timezone.utc)
    is_daytime = sun_above_horizon(LAT, LON, now)

    nws_data, nws_avg, nws_newest_age_min = {}, None, None
    if observation.provider == wx_observations.NWS:
        # The station reports its own sky.
        used_source, blended_cover = "OBSERVATION", observation.get("cloud_fraction")
        wx_desc = observation.get("weather_text")
    else:
        force = ("--no-cache" in sys.argv) or (os.environ.get("WX_NO_CACHE") == "1")
        nws_data, nws_avg, nws_newest_age_min = get_nws_cloud_cover(force_refresh=force)
        recent = nws_newest_age_min is not None and nws_newest_age_min <= SKY_REPORT_MAX_AGE_MIN
        blended_cover = nws_avg if recent else None
        used_source = "NWS" if recent and nws_newest_age_min <= NWS_RECENT_MIN else "NWS_FALLBACK"
        wx_desc = None
        for v in (nws_data or {}).values():
            if v.get("obs_time") and v.get("nws_text") and v["nws_text"].lower() != "unknown":
                wx_desc = v["nws_text"]
                break
        if not recent:
            wx_desc = None

    condition = sky_words(blended_cover, is_daytime, wx_desc, observation.get("rain_rate_in_per_hour"))

    sky_result = {
        "time": now.isoformat(),
        "source_used": used_source,
        "observations": observation.provider,
        "nws_newest_age_min": nws_newest_age_min,
        "nws_avg": nws_avg,
        "blended_cover": blended_cover,
        "condition": condition,
        "night_mode": not is_daytime,
        "pressure_trend": p_trend
    }
    safe_write_json(SKY_FILE, sky_result)

    if VERBOSE:
        for code, info in (nws_data or {}).items():
            frac = info.get("fraction")
            cover = f"{frac * 100:.1f}% cloud" if frac is not None else "no cloud data"
            log.info("  %s: %s (NWS: %s; layers: %s; time: %s)", code, cover, info.get("nws_text", "Unknown"),
                     info.get("amounts", []), info.get("obs_time"))
        log.info("Sky condition: %s [source=%s]", condition, used_source)
        log.info("=== Cycle complete ===")

def main():
    try:
        lock = acquire_lock(LOCKFILE)
    except RuntimeError as e:
        log.warning(str(e))
        return
    try:
        _main_body()
    finally:
        try:
            lock.close()
        except Exception:
            pass
        try:
            os.unlink(LOCKFILE)
        except Exception:
            pass

if __name__ == "__main__":
    main()
