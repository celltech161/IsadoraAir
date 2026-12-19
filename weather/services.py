"""GW3000/Ecowitt weather-gateway ingestion + wind smoothing.

Ported from a Flask receiver + wind-smoother subprocess pair. Folded
into Django as plain function calls instead of a second web service +
a subprocess-per-POST: both are cheap, pure-Python, sub-millisecond
operations over small JSON files, so there's nothing here that
benefits from a separate process the way speech synthesis does.

Data files live under DATA_DIR (settings.WEATHER_DATA_DIR), read and
written by both this module (via the Django view, running as the
gunicorn user) and the in-tree weather_ingest jobs (running as the
same user in their dedicated environment) -- the same
shared-directory convention as syndicated-ingest/lib.
"""

import hmac
import ipaddress
import json
import math
import os
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path

from django.conf import settings

from isadoraair import wx_observations, wx_station_config

DATA_DIR = Path(getattr(settings, "WEATHER_DATA_DIR", "/var/lib/isadoraair/weather"))

LATEST_WEATHER_FILE = DATA_DIR / "latest_weather.json"
WIND_HISTORY_FILE = DATA_DIR / "wind_history.json"
SMOOTHED_WIND_FILE = DATA_DIR / "smoothed_wind.json"

WIND_HISTORY_WINDOW_MINUTES = 30

# Rolling-window wind smoothing. Sustained "speed" is the MAXIMUM over
# the window, not the mean -- a deliberate calibration choice for this
# sensor's specific (partially obstructed) site, validated empirically
# over ~1 year of observation on kogr-sc. Do NOT change to a mean
# without re-validating against on-site conditions; see
# wind_smoother.py's original comment for the full rationale, carried
# forward unchanged here.
SMOOTH_WINDOW_MINUTES = 10
SMOOTH_WEIGHT_WINDOW = 5

_wind_history_lock = threading.Lock()

DATA_DIR.mkdir(parents=True, exist_ok=True)


def safe_write_json(path, obj):
    """Atomic write: unique tmp path per (process, thread) -> os.replace.
    Prevents a reader from ever observing a truncated/partial file."""
    tmp_path = Path(f"{path}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp_path, "w") as f:
            json.dump(obj, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


#: A report is a few dozen short fields (under 1 KB).
MAX_REPORT_BYTES = 16 * 1024
MAX_REPORT_FIELDS = 200
#: Sent by the gateway to identify itself, never needed again: not stored.
SECRET_REPORT_FIELDS = frozenset({"passkey"})
REFUSAL_RECORD_INTERVAL = timedelta(minutes=1)


class GatewayRefused(Exception):
    """This report is not accepted. ``reason`` is a fixed phrase without anything from the request."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def check_gateway_request(payload, client_address):
    """Raise GatewayRefused unless this station takes reports from this sender.

    The station has to use a gateway (an upgraded station that has not chosen a source still does), and the sender
    has to satisfy the restrictions of the station-local file, when there are any. A file that cannot be used
    refuses: a typing mistake must not quietly open the door."""
    from .models import WeatherConfig

    provider = WeatherConfig.objects.filter(pk=1).values_list("observation_provider", flat=True).first()
    if provider not in (None, wx_observations.UNSELECTED, wx_observations.GW3000):
        raise GatewayRefused("this station does not use a gateway")
    local = wx_station_config.load(settings.IWEATHER_STATION_CONFIG)
    if local.state == wx_station_config.INVALID:
        raise GatewayRefused("the station-local iWeather file is not usable")
    if local.allowed_networks:
        try:
            address = ipaddress.ip_address(client_address or "")
        except ValueError:
            raise GatewayRefused("the sender's address is not known") from None
        if not any(address in network for network in local.allowed_networks):
            raise GatewayRefused("the sender is not in an allowed network")
    if local.passkey:
        sent = next((str(value) for name, value in payload.items() if name.lower() == "passkey"), "")
        if not hmac.compare_digest(sent.encode(), local.passkey.encode()):
            raise GatewayRefused("the passkey does not match")


def note_refusal(reason):
    """Keep the latest refusal for Weather Health, at most once a minute whatever is sent."""
    path, now = DATA_DIR / wx_observations.GATEWAY_REFUSED_FILENAME, datetime.now(timezone.utc)
    try:
        if now.timestamp() - path.stat().st_mtime < REFUSAL_RECORD_INTERVAL.total_seconds():
            return
    except OSError:
        pass
    try:
        safe_write_json(path, {"refused_at": now.isoformat(), "reason": reason})
    except OSError:
        pass


def record_gateway_payload(payload):
    """Write latest_weather.json and append to the rolling wind history.
    Returns the payload with its injected timestamp. Only plain values are
    kept, and never the gateway's passkey."""
    payload = {str(name): value for name, value in payload.items()
               if str(name).lower() not in SECRET_REPORT_FIELDS
               and (value is None or isinstance(value, (str, int, float)))}
    payload["timestamp"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    safe_write_json(LATEST_WEATHER_FILE, payload)
    _update_wind_history(payload)
    return payload


def _update_wind_history(payload):
    now = datetime.now(timezone.utc)
    values, _dropped = wx_observations.clean_values({
        "wind_direction_deg": payload.get("winddir"), "wind_speed_mph": payload.get("windspeedmph"),
        "wind_gust_mph": payload.get("windgustmph")})
    if "wind_speed_mph" not in values:
        return                      # no reading is not a calm: it must not enter the history as zero
    entry = {"time": now.isoformat(), "dir": values.get("wind_direction_deg"), "speed": values["wind_speed_mph"],
             "gust": values.get("wind_gust_mph")}

    # The lock spans the full read-filter-append-write cycle -- narrower
    # scope would reopen the race this exists to prevent (two concurrent
    # gateway POSTs both reading, each appending, second write clobbering
    # the first's append).
    with _wind_history_lock:
        history = []
        if WIND_HISTORY_FILE.exists():
            try:
                history = json.loads(WIND_HISTORY_FILE.read_text())
            except Exception:
                history = []

        cutoff = now - timedelta(minutes=WIND_HISTORY_WINDOW_MINUTES)
        filtered = []
        for h in history:
            try:
                t = datetime.fromisoformat(h["time"].replace("Z", "+00:00"))
                if t >= cutoff:
                    filtered.append(h)
            except Exception:
                continue

        filtered.append(entry)
        safe_write_json(WIND_HISTORY_FILE, filtered)


def _average_wind_direction(samples, weights):
    if not samples:
        return 0.0
    total_weight = sum(weights) if weights else 0.0
    if total_weight <= 0.0:
        weights = [1.0] * len(samples)
        total_weight = float(len(samples))
    sin_sum = cos_sum = 0.0
    for s, w in zip(samples, weights):
        rad = math.radians(s)
        sin_sum += math.sin(rad) * w
        cos_sum += math.cos(rad) * w
    return math.degrees(math.atan2(sin_sum / total_weight, cos_sum / total_weight)) % 360


def smooth_wind():
    """Recompute smoothed_wind.json from the current wind_history.json.
    Called synchronously right after every gateway POST -- cheap enough
    (a handful of JSON list entries) that there's no need for the
    background-thread dance the original Flask receiver used to avoid
    blocking the POST response."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=SMOOTH_WINDOW_MINUTES)

    try:
        history = json.loads(WIND_HISTORY_FILE.read_text())
    except Exception:
        history = []
    if not history:
        return None

    timed_samples = []
    for entry in history:
        try:
            t = datetime.fromisoformat(entry["time"].replace("Z", "+00:00"))
        except Exception:
            continue
        if t >= cutoff:
            timed_samples.append((t, entry))
    if not timed_samples:
        return None

    weights = []
    for t, _entry in timed_samples:
        age_min = (now - t).total_seconds() / 60.0
        if age_min <= SMOOTH_WEIGHT_WINDOW:
            weight = 1.0
        elif age_min <= SMOOTH_WINDOW_MINUTES:
            denom = SMOOTH_WINDOW_MINUTES - SMOOTH_WEIGHT_WINDOW
            weight = max(0.0, (SMOOTH_WINDOW_MINUTES - age_min) / denom) if denom > 0 else 0.0
        else:
            weight = 0.0
        weights.append(weight)

    samples = [entry for _t, entry in timed_samples]
    speeds = [float(s["speed"]) for s in samples if s.get("speed") is not None]
    gusts = [float(s["gust"]) for s in samples if s.get("gust") is not None]
    directed = [(float(s["dir"]), weight) for s, weight in zip(samples, weights) if s.get("dir") is not None]

    smoothed = {
        "time": now.isoformat().replace("+00:00", "Z"),
        "speed": round(max(speeds), 1) if speeds else None,
        "gust": round(max(gusts), 1) if gusts else None,
        "dir": round(_average_wind_direction([d for d, _w in directed], [w for _d, w in directed]), 1)
               if directed else None,
    }
    safe_write_json(SMOOTHED_WIND_FILE, smoothed)
    return smoothed
