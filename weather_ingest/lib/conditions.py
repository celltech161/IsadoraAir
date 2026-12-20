"""The spoken "current conditions" sentences, from whatever was reported.

With every value present the words are exactly KOGR's.  A missing value leaves out its own phrase and nothing else;
nothing is ever said about the data itself.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from isadoraair import wx_observations as wx            # noqa: E402

#: The sky is worked out by the five-minute poller; older than this it no longer describes the present.
SKY_MAX_AGE_SECONDS = 30 * 60


def place(identity, stand_in):
    """Where the reading is from, as it is spoken: "in Minneapolis", or "" when the station gave no locality.  A
    stand-in's reading (the NWS station used while the gateway is silent) is never given as the station's own."""
    if stand_in:
        locality = (identity.get("spoken_fallback_locality") or "").strip()
        return f"in {locality}" if locality else "at a nearby weather station"
    locality = (identity.get("spoken_locality") or "").strip()
    return f"in {locality}" if locality else ""


def read_sky(data_dir, observation, now):
    """``(sky wording or "", pressure trend or None)`` recorded by the poller for this observation's source.  Weather
    reported without a cloud cover is worded "with light snow"."""
    try:
        sky = json.loads((Path(data_dir) / "sky_condition.json").read_text(encoding="utf-8"))
        at = wx.parse_time(sky["time"])
    except (OSError, ValueError, KeyError, TypeError):
        return "", None
    if at is None or not 0 <= (now - at).total_seconds() + 60 <= SKY_MAX_AGE_SECONDS:
        return "", None
    if sky.get("observations", wx.GW3000) != observation.provider:
        return "", None                                 # recorded for the previous source
    condition = sky.get("condition")
    if not isinstance(condition, str):
        condition = ""
    elif condition.lower().startswith("unknown"):
        condition = condition[len("unknown "):] if condition.lower().startswith("unknown with ") else ""
    else:
        condition = condition.capitalize()
    return condition, sky.get("pressure_trend")


def rainfall_words(inches):
    hundredths = round(inches * 100)
    if inches >= 1:
        whole = int(inches)
        rest = hundredths - whole * 100
        unit = "inch" if whole == 1 else "inches"
        return f"{whole} and {rest} hundredths of an {unit}" if rest > 0 else f"{whole} {unit}"
    return f"{hundredths} hundredths of an inch"


def _outdoors(observation, sky, where):
    get, where = observation.get, f"Currently {where}" if where else "Currently"
    weather, sky = (sky, "") if sky.startswith("with ") else ("", sky)
    temperature, humidity = get("temperature_f"), get("humidity_pct")
    if temperature is not None:
        text = f"{where} it's {sky + ' and ' if sky else ''}{round(temperature)} degrees"
        text += f" {weather}" if weather else ""
        feels_like = observation.derived().get("feels_like_f")
        if feels_like is not None and round(feels_like) != round(temperature):
            text += f" but it feels like {round(feels_like)}"
    elif sky or weather:
        text = f"{where} it's {sky}" if sky else f"{where} conditions include {weather[len('with '):]}"
    elif humidity is not None:
        return f"{where} the humidity is {round(humidity)} percent."
    else:
        return ""
    return text + (f", with the humidity at {round(humidity)} percent." if humidity is not None else ".")


def _wind(observation):
    kind, direction, speed, gust = wx.wind_words(observation)
    if kind is None:
        return ""
    if kind == "calm":
        return "The wind is calm"
    if kind == "light":
        return "The wind is light and variable"
    text = f"The wind is from the {direction} at {speed}" if kind == "from" else f"The wind is variable at {speed}"
    return text + (f" gusting to {gust}" if gust is not None and gust != speed else "")


def _rain(observation):
    today, last_hour = observation.get("rain_today_in") or 0, observation.get("rain_last_hour_in") or 0
    if today >= 0.01:
        text = f"We've had {rainfall_words(today)} of rainfall since midnight."
        return text + (f" Of that, {rainfall_words(last_hour)} fell in the past hour." if last_hour >= 0.01 else "")
    if last_hour >= 0.01 and observation.get("rain_today_in") is None:
        return f"We've had {rainfall_words(last_hour)} of rainfall in the past hour."
    return ""


def describe(observation, sky, trend, where):
    """The whole section, or "" when nothing that can be said was reported."""
    wind, pressure, barometer = _wind(observation), observation.get("pressure_inhg"), ""
    if pressure is not None:
        barometer = f"the barometer is {round(pressure, 2)} inches" + (f" and {trend}" if trend else "")
    if wind and barometer:
        air = f"{wind}, and {barometer}."
    elif wind:
        air = f"{wind}."
    else:
        air = f"{barometer[0].upper()}{barometer[1:]}." if barometer else ""
    return " ".join(part for part in (_outdoors(observation, sky, where), air, _rain(observation)) if part)
