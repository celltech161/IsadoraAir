"""Weather observations in one form, whatever equipment or service they came from.

Shared by Django (admin, the gateway receiver, Weather Health) and by ``weather_ingest``, which runs in its own
virtualenv without Django, so this module is pure Python like ``wx_alert_state``.

A provider driver (``weather_ingest/lib/observation_providers.py``) turns its source's answer into one
``Observation``.  Everything after that -- announcements, RBDS text, diagnostics -- reads only this form and never
the source's own field names or units.  To add a station type: write a driver, add its key to ``PROVIDERS`` and its
``MAX_AGE_SECONDS``; nothing else changes.

Rules:

* A value that was not reported is absent.  It is never zero, and an absent value never hides another one.
* Units are fixed by the field name (``FIELDS``).  Drivers convert; readers do not.
* ``values`` holds only what the source reported (the GW3000 driver's smoothed wind is that station's reading, see
  ``weather/services.py``).  What this module calculates is in ``derived()``.
* ``observed_at`` decides whether an observation still describes current conditions.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

UNSELECTED = ""            # upgraded station whose operator has not chosen yet: see effective_provider()
NONE, GW3000, NWS = "none", "gw3000", "nws"
PROVIDERS = {
    GW3000: "Local weather station (Ecowitt GW3000 gateway)",
    NWS: "NWS observation station",
    NONE: "No observations",
}

#: How old an observation may be and still be called current.  The gateway reports several times a minute; an NWS
#: station reports hourly and its report reaches the API some minutes later.
MAX_AGE_SECONDS = {GW3000: 15 * 60, NWS: 90 * 60}
#: An enabled source without a usable observation for this long needs the operator.
PROLONGED_OUTAGE_SECONDS = 6 * 3600
#: A source clock this far ahead of ours is not believed.
MAX_CLOCK_LEAD_SECONDS = 10 * 60

GATEWAY_FILENAME = "latest_weather.json"
GATEWAY_REFUSED_FILENAME = "gateway_refused.json"
NWS_OBSERVATION_FILENAME = "nws_station_observation.json"
STATUS_FILENAME = "observation_status.json"
STATUS_SCHEMA = 1

#: field -> (lowest, highest) believable value.  The unit is part of the name.
FIELDS = {
    "temperature_f": (-90.0, 140.0),
    "dew_point_f": (-100.0, 100.0),
    "humidity_pct": (0.0, 100.0),
    "wind_direction_deg": (0.0, 360.0),
    "wind_speed_mph": (0.0, 250.0),
    "wind_gust_mph": (0.0, 250.0),
    "pressure_inhg": (25.0, 32.5),
    "rain_rate_in_per_hour": (0.0, 40.0),
    "rain_last_hour_in": (0.0, 20.0),
    "rain_today_in": (0.0, 60.0),
    "cloud_fraction": (0.0, 1.0),
}
TEXT_FIELDS = ("weather_text",)

_STATION_ID = re.compile(r"[A-Z0-9]{3,8}")


def normalize_station_id(raw):
    """``(id, problem)`` for an NWS observation station, e.g. "kstj" -> ("KSTJ", "")."""
    code = str(raw or "").strip().upper()
    if not code:
        return "", "Enter the NWS observation station, e.g. KSTJ."
    if not _STATION_ID.fullmatch(code):
        return "", f"{code[:20]!r} is not an NWS station identifier (3 to 8 letters and digits, e.g. KSTJ)."
    return code, ""


def effective_provider(configured, gateway_file_exists):
    """The source in use.  An upgraded station that has not chosen keeps what it had: its gateway if one has ever
    reported here, otherwise no observations."""
    if configured in PROVIDERS:
        return configured
    return GW3000 if gateway_file_exists else NONE


def number(raw):
    """A finite float, or None."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def clean_values(raw):
    """``(values, dropped)``: the believable values, and the names of fields that were present but not usable."""
    values, dropped = {}, []
    for name, (low, high) in FIELDS.items():
        if raw.get(name) is None:
            continue
        value = number(raw[name])
        if value is None or not low <= value <= high:
            dropped.append(name)
        else:
            values[name] = value
    for name in TEXT_FIELDS:
        text = raw.get(name)
        if isinstance(text, str) and text.strip():
            values[name] = " ".join(text.split())[:80]
    return values, dropped


def parse_time(raw):
    """A timezone-aware datetime from ISO 8601 text, or None."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.utcoffset() is not None else None


@dataclass(frozen=True)
class Observation:
    provider: str
    station_id: str
    station_name: str
    observed_at: datetime          # when the conditions were measured
    received_at: datetime          # when this station got them
    values: dict = field(default_factory=dict)
    dropped: tuple = ()            # reported fields that were not believable

    def get(self, name):
        return self.values.get(name)

    def age_seconds(self, now):
        return max(0.0, (now - self.observed_at).total_seconds())

    def is_current(self, now):
        if self.observed_at > now + timedelta(seconds=MAX_CLOCK_LEAD_SECONDS):
            return False
        return self.age_seconds(now) <= MAX_AGE_SECONDS[self.provider]

    def derived(self):
        """What is calculated from the reported values (absent when its inputs are)."""
        temperature, humidity = self.get("temperature_f"), self.get("humidity_pct")
        result = {"feels_like_f": feels_like_f(temperature, humidity, self.get("wind_speed_mph"))}
        if self.get("dew_point_f") is None:
            result["dew_point_f"] = dew_point_f(temperature, humidity)
        return {name: value for name, value in result.items() if value is not None}

    def to_dict(self):
        return {"provider": self.provider, "station_id": self.station_id, "station_name": self.station_name,
                "observed_at": self.observed_at.astimezone(timezone.utc).isoformat(),
                "received_at": self.received_at.astimezone(timezone.utc).isoformat(),
                "values": dict(self.values), "dropped": list(self.dropped)}

    @classmethod
    def from_dict(cls, raw):
        """The stored form back, or None when it is not one."""
        if not isinstance(raw, dict) or raw.get("provider") not in MAX_AGE_SECONDS:
            return None
        observed, received = parse_time(raw.get("observed_at")), parse_time(raw.get("received_at"))
        if observed is None or received is None or not isinstance(raw.get("values"), dict):
            return None
        values, _dropped = clean_values(raw["values"])
        dropped = raw.get("dropped") if isinstance(raw.get("dropped"), list) else []
        return cls(raw["provider"], str(raw.get("station_id") or ""), str(raw.get("station_name") or ""),
                   observed, received, values, tuple(str(name) for name in dropped))


#: While the fallback is enabled, the NWS station is asked as soon as the gateway is this late, so that a usable report
#: is already there when the gateway's last one stops being current.
STANDBY_AFTER_SECONDS = 450


def is_usable(observation, now):
    """Good enough to be preferred: current, and with a temperature."""
    return observation is not None and observation.is_current(now) and observation.get("temperature_f") is not None


def choose(primary, fallback, now):
    """The one observation every product uses: the primary source's if usable, else the fallback's if usable, else
    whatever is at least current (primary first), else None.  Always one whole observation, never a mixture."""
    current = [seen for seen in (primary, fallback) if seen is not None and seen.is_current(now)]
    return next((seen for seen in current if is_usable(seen, now)), current[0] if current else None)


# Calculations (unchanged from the KOGR scripts; one copy now serves every product, so they always agree).

def dew_point_f(temp_f, humidity):
    """Magnus formula; None without a temperature or a humidity above zero."""
    if temp_f is None or not humidity:
        return None
    temp_c = (temp_f - 32) * 5 / 9
    a, b = 17.625, 243.04
    alpha = ((a * temp_c) / (b + temp_c)) + math.log(humidity / 100)
    return (b * alpha) / (a - alpha) * 9 / 5 + 32


def feels_like_f(temp_f, humidity, wind_mph):
    """NWS apparent temperature: heat index from 80F, wind chill at or below 50F with at least 3 mph
    of wind, otherwise the air temperature.  None when the value it depends on was not reported."""
    if temp_f is None:
        return None
    if temp_f >= 80:
        if humidity is None:
            return None
        hum = humidity
        # NWS Rothfusz regression, with its low- and high-humidity corrections.
        hi = (-42.379 + 2.04901523 * temp_f + 10.14333127 * hum - 0.22475541 * temp_f * hum
              - 6.83783e-3 * temp_f ** 2 - 5.481717e-2 * hum ** 2 + 1.22874e-3 * temp_f ** 2 * hum
              + 8.5282e-4 * temp_f * hum ** 2 - 1.99e-6 * temp_f ** 2 * hum ** 2)
        if hum < 13 and temp_f <= 112:
            hi -= ((13 - hum) / 4.0) * math.sqrt((17 - abs(temp_f - 95)) / 17.0)
        elif hum > 85 and temp_f <= 87:
            hi += ((hum - 85) / 10.0) * ((87 - temp_f) / 5.0)
        return hi
    if temp_f <= 50:
        if wind_mph is None:
            return None
        if wind_mph >= 3:
            return 35.74 + 0.6215 * temp_f - 35.75 * wind_mph ** 0.16 + 0.4275 * temp_f * wind_mph ** 0.16
    return temp_f


_COMPASS = ("North", "Northeast", "East", "Southeast", "South", "Southwest", "West", "Northwest")


def compass(degrees):
    return _COMPASS[int((degrees + 22.5) / 45) % 8]


def wind_words(observation):
    """``(kind, direction, speed, gust)``: kind is "calm", "light", "variable", "from" or None (not reported).

    A station that reports no gust is judged by its sustained wind.  A wind with a speed but no direction is
    variable (METAR "VRB"), not from the north."""
    speed, gust, degrees = (observation.get(name) for name in
                            ("wind_speed_mph", "wind_gust_mph", "wind_direction_deg"))
    if speed is None:
        return None, None, None, None
    speed, gust = round(speed), round(gust) if gust is not None else None
    strongest = gust if gust is not None else speed             # in the whole numbers that are spoken
    if strongest < 1:
        return "calm", None, speed, gust
    if strongest < 3:
        return "light", None, speed, gust
    if degrees is None:
        return ("light" if strongest < 7 else "variable"), None, speed, gust
    return "from", compass(degrees), speed, gust
