#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# GW3000 Master Weather Data Updater
# ------------------------------------------------
# Reads latest_weather.json (written by IsadoraAir's weather Django app,
# ported from /home/jreed/wx_scripts/app.py), updates pressure
# history/trend, computes feels_like and dew_point, updates RDS files
# and alerts, and determines sky condition using NWS recent
# observations.
#
# Ported from /home/jreed/auto_dl_scripts's sibling
# /home/jreed/wx_scripts/update_local_wx_data.py (originally on the
# kogr-sc box). The meteorology/alert-text logic below is unchanged --
# it was never NextKast-specific. What changed:
#   - All paths use IsadoraAir's admin-editable WEATHER_DATA_DIR via
#     lib/wxconfig.py instead of /root/gw3000_receiver + /root/wxdata.
#   - Station location / NWS zone / grid / cloud stations come from
#     WeatherConfig (admin-editable) via lib/wxconfig.py instead of
#     hardcoded constants.
#   - The severe-alert trigger no longer runs wx_alert_statement.py
#     (which built an ogremote urgent_pa mix -- not ported, doesn't
#     exist on this box). It now runs wx_alert.py, which delivers a
#     fresh Piper clip straight into the WxAlert category and fires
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

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import nws_alerts
from wxconfig import load_weather_config, resolve_weather_data_dir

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
SMOOTHED_WIND_FILE = DATA_DIR / "smoothed_wind.json"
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
# iWeather: False only on a new station whose alert areas are not confirmed yet -- alerts are then polled and
# recorded, but no record carries spoken text, a reminder, a headline or the beep.
ALERTS_ENABLED = CFG.get("alerts_enabled", True) is not False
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
session.headers.update({"User-Agent": "OakGroveRadio-WX/1.0"})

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

def _load_pressure_history():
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
        except Exception:
            continue
        if t >= cutoff:
            out.append((t, p))
    return out

def update_pressure_history(current_pressure):
    now = datetime.now(timezone.utc)
    parsed = _load_pressure_history()
    history = [{"time": t.isoformat(), "pressure": p} for t, p in parsed]
    history.append({"time": now.isoformat(), "pressure": float(current_pressure)})
    safe_write_json(PRESSURE_HISTORY_FILE, history)
    if VERBOSE:
        log.info("Updated pressure history at %s", now.isoformat())

def get_pressure_trend(current_pressure):
    now = datetime.now(timezone.utc)
    parsed = _load_pressure_history()
    threshold = now - timedelta(hours=3)
    past = [(t, p) for (t, p) in parsed if t <= threshold]
    if not past:
        return "steady"
    delta = float(current_pressure) - past[0][1]
    if delta >= 0.09: return "rising rapidly"
    if delta >= 0.03: return "rising"
    if delta <= -0.09: return "falling rapidly"
    if delta <= -0.03: return "falling"
    return "steady"

# ---------------- THERMO & WIND ----------------

def calculate_dew_point(temp_f, humidity):
    try:
        t_c = (float(temp_f) - 32) * 5 / 9
        a, b = 17.625, 243.04
        alpha = ((a * t_c) / (b + t_c)) + math.log(float(humidity) / 100)
        dp_c = (b * alpha) / (a - alpha)
        return dp_c * 9 / 5 + 32
    except Exception:
        return None

def calculate_feels_like(temp_f, hum, wind):
    """Return NWS-spec apparent temperature: heat index above 80F,
    wind chill at/below 50F with wind >= 3 mph, otherwise the raw air
    temp. When HI comes out within rounding of the actual temp the
    caller's `round(feels_like) != round(temp_f)` gate cleanly
    suppresses the "feels like" phrase -- no need to gate here on
    humidity, and doing so silences valid HI at hot + mid-humidity
    conditions (e.g. 100F/37% RH would compute to ~107F but was
    previously suppressed by the arbitrary hum >= 40 threshold)."""
    try:
        temp_f = float(temp_f)
        hum = float(hum)
        wind = float(wind)
    except Exception:
        return round(temp_f, 1)
    if temp_f <= 50 and wind >= 3:
        wc = 35.74 + 0.6215 * temp_f - 35.75 * (wind ** 0.16) + 0.4275 * temp_f * (wind ** 0.16)
        return round(wc, 1)
    if temp_f >= 80:
        # NWS Rothfusz regression -- the base formula.
        hi = (-42.379 + 2.04901523 * temp_f + 10.14333127 * hum - 0.22475541 * temp_f * hum
              - 6.83783e-3 * temp_f ** 2 - 5.481717e-2 * hum ** 2 + 1.22874e-3 * temp_f ** 2 * hum
              + 8.5282e-4 * temp_f * hum ** 2 - 1.99e-6 * temp_f ** 2 * hum ** 2)
        # Low-humidity correction (dry heat overestimates otherwise).
        if hum < 13 and 80 <= temp_f <= 112:
            hi -= ((13 - hum) / 4.0) * math.sqrt((17 - abs(temp_f - 95)) / 17.0)
        # High-humidity correction (muggy at mid-80s underestimates).
        elif hum > 85 and 80 <= temp_f <= 87:
            hi += ((hum - 85) / 10.0) * ((87 - temp_f) / 5.0)
        return round(hi, 1)
    return round(temp_f, 1)

def wind_direction_to_compass(deg):
    try:
        deg = float(deg)
    except Exception:
        return "unknown"
    dirs = ['North', 'Northeast', 'East', 'Southeast', 'South', 'Southwest', 'West', 'Northwest']
    return dirs[int((deg + 22.5) / 45) % 8]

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

def refine_sky_with_precip(base_condition, wx_desc, rain_rate):
    desc = base_condition
    wx_desc = (wx_desc or "").lower()
    rain_rate = float(rain_rate or 0.0)
    if "thunder" in wx_desc or "storm" in wx_desc:
        return f"{base_condition} with storms in the area"
    if any(word in wx_desc for word in ["snow", "sleet", "freezing rain", "freezing drizzle"]):
        if "light" in wx_desc:
            return f"{base_condition} with light snow"
        elif "heavy" in wx_desc:
            return f"{base_condition} with heavy snow"
        else:
            return f"{base_condition} with snow"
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
    text = text.replace("by NWS Topeka KS", "")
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
    if not os.path.exists(DATA_FILE):
        log.info("Alert state changed; there are no local observations for a temperature announcement.")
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
    try:
        stale = nws_alerts.stale_routine_products(DATA_DIR, now or datetime.now(timezone.utc))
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
        remaining = dict(nws_alerts.stale_routine_products(DATA_DIR, now or datetime.now(timezone.utc)))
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
    headlines = nws_alerts.current_headlines(records, now)
    severe_active = nws_alerts.beep_active(records, now)   # Weather Alert Beep only -- see the alert types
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

def update_rds(data, trend):
    temp_f = float(data.get("tempf", 0))
    hum = float(data.get("humidity", 0))
    pres = float(data.get("baromrelin", 0))
    rain = float(data.get("dailyrainin", 0))

    try:
        with open(SMOOTHED_WIND_FILE, "r") as f:
            sw = json.load(f)
        wind = sw.get("speed", data.get("windspeedmph", 0))
        gust = sw.get("gust", data.get("windgustmph", 0))
        wdir = sw.get("dir", data.get("winddir", 0))
    except Exception:
        wind = data.get("windspeedmph", 0)
        gust = data.get("windgustmph", 0)
        wdir = data.get("winddir", 0)

    dew_point = calculate_dew_point(temp_f, hum)
    feels_like = calculate_feels_like(temp_f, hum, wind)

    data["feels_like"] = feels_like
    data["dew_point"] = round(dew_point, 1) if dew_point is not None else None

    symbol = {"rising rapidly": "++", "rising": "+", "falling": "-", "falling rapidly": "--"}.get(trend, " ")
    wtxt = wind_direction_to_compass(wdir)

    try:
        base = f"Temp: {round(temp_f)}F"
        feel = f" | Feels Like: {round(feels_like)}F" if round(feels_like) != round(temp_f) else ""
        humt = f" | Humidity: {round(hum)}%"
        extra = f" | Rain: {rain:.2f} in" if rain > 0 else f" | DewPt: {round(dew_point)}F"
        rds_temp_txt = f"{base}{feel}{humt}{extra}"

        wind_f = float(wind)
        gust_f = float(gust)
        if gust_f < 1:
            txt = "Wind: Calm"
        elif gust_f < 3:
            txt = "Wind: Light and Variable"
        else:
            wind_rounded = round(wind_f)
            gust_rounded = round(gust_f)
            gtxt = f", Gusts {gust_rounded}" if gust_rounded != wind_rounded else ""
            txt = f"Wind: {wtxt} at {wind_rounded}{gtxt}"
        rds_wind_txt = f"{txt} | Barometer: {pres:.2f} {symbol}"

        safe_write_text(RDS_FILE_1, rds_temp_txt)
        safe_write_text(RDS_FILE_2, rds_wind_txt)

        if VERBOSE:
            log.info("Updated RDS text files.")
    except Exception as e:
        log.error("Error writing RDS: %s", e)

    safe_write_json(PROCESSED_FILE, data)
    if VERBOSE:
        log.info("Updated processed weather file: %s", PROCESSED_FILE)

# ---------------- MAIN ----------------

def _load_local_observations():
    """(data, pressure trend) from the local weather station; None when there
    is no file. Raises when the file is unusable."""
    if not os.path.exists(DATA_FILE):
        log.error("No weather data found at %s", DATA_FILE)
        return None
    with open(DATA_FILE, "r") as f:
        data = json.load(f)
    pressure = float(data.get("baromrelin", 0))
    update_pressure_history(pressure)
    return data, get_pressure_trend(pressure)


def _main_body():
    # NWS alerts come from NWS alone: they are polled, reconciled and
    # coordinated whatever the state of the local observations. A damaged
    # observation file still fails the run, as before -- afterwards.
    local, failure = None, None
    try:
        local = _load_local_observations()
    except Exception as e:
        failure = e
    update_wx_alerts()
    if failure is not None:
        log.error("Local weather data in %s is unusable; NWS alerts were processed without it.", DATA_FILE)
        raise failure
    if local is None:
        return
    data, p_trend = local
    update_rds(data, p_trend)

    now = datetime.now(timezone.utc)
    is_daytime = sun_above_horizon(LAT, LON, now)

    force = ("--no-cache" in sys.argv) or (os.environ.get("WX_NO_CACHE") == "1")

    nws_data, nws_avg, nws_newest_age_min = get_nws_cloud_cover(force_refresh=force)

    if nws_avg is not None and (nws_newest_age_min is not None and nws_newest_age_min <= NWS_RECENT_MIN):
        blended_cover = nws_avg
        used_source = "NWS"
    else:
        blended_cover = nws_avg
        used_source = "NWS_FALLBACK"

    condition = describe_sky_condition(blended_cover, is_daytime)

    wx_desc = None
    for v in (nws_data or {}).values():
        if v.get("nws_text") and v["nws_text"].lower() != "unknown":
            wx_desc = v["nws_text"]
            break
    rain_rate = data.get("rainratein", 0)
    condition = refine_sky_with_precip(condition, wx_desc, rain_rate)

    sky_result = {
        "time": now.isoformat(),
        "source_used": used_source,
        "nws_newest_age_min": nws_newest_age_min,
        "nws_avg": nws_avg,
        "blended_cover": blended_cover,
        "condition": condition,
        "night_mode": not is_daytime,
        "pressure_trend": p_trend
    }
    safe_write_json(SKY_FILE, sky_result)

    if VERBOSE:
        if nws_data:
            log.info("NWS station cloud observations:")
            for code, info in nws_data.items():
                frac = info.get("fraction")
                nws_text = info.get("nws_text", "Unknown")
                amounts = info.get("amounts", [])
                obs_time = info.get("obs_time")
                if frac is not None:
                    derived_label = describe_sky_condition(frac, is_daytime)
                    if obs_time:
                        log.info("  %s: %.1f%% -> %s (NWS: %s; layers: %s; time: %s)",
                                 code, frac*100, derived_label, nws_text, amounts, obs_time)
                    else:
                        log.info("  %s: %.1f%% -> %s (NWS: %s; layers: %s)",
                                 code, frac*100, derived_label, nws_text, amounts)
                else:
                    log.info("  %s: No cloud data (NWS: %s; layers: %s; time: %s)",
                             code, nws_text, amounts, obs_time)
        if nws_avg is not None:
            log.info("NWS average cloud cover: %.1f%% (newest age: %s min)",
                     nws_avg*100, nws_newest_age_min)
        log.info("Blended sky condition: %s [source=%s]", condition, used_source)
        log.info("Processed weather data written to %s", PROCESSED_FILE)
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
