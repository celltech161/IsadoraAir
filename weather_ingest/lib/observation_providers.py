"""Observation drivers: each turns one source into ``isadoraair.wx_observations.Observation``.

A driver has two operations:

* ``refresh(now)`` -- the poller's, every five minutes.  It may use the network, within bounded timeouts, and keeps
  what it learned for ``read``.
* ``read(now)``    -- everybody's.  Local files only.  Returns the newest observation whatever its age, or None when
  there has never been one.

Both raise ``ObservationError`` with the stage that failed.  Whether an observation is still current is decided by
the observation itself (``is_current``), never by a driver.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from isadoraair import wx_observations as wx            # noqa: E402

CONFIGURATION, RETRIEVAL, PARSING, STORAGE = "configuration", "retrieval", "parsing", "storage"


class ObservationError(Exception):
    """``stage`` is where it failed; the message is safe to show (no address, credential or response text)."""

    def __init__(self, stage, message):
        super().__init__(message)
        self.stage = stage


def _read_json(path):
    """The file's content, or None when there is no file."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ObservationError(STORAGE, f"{Path(path).name} cannot be read ({type(exc).__name__}).") from exc


class Gw3000Driver:
    """An Ecowitt GW3000 gateway that posts to ``/wx/gw3000`` (weather/services.py stores its reports).

    The gateway reports US units.  Its sustained wind and gust are the station's smoothed values while those are
    current.  The report's time of arrival is the observation time: reports arrive every few seconds, and the
    gateway's own clock is not under this station's control."""

    key = wx.GW3000
    FIELDS = {
        "tempf": "temperature_f", "humidity": "humidity_pct", "winddir": "wind_direction_deg",
        "windspeedmph": "wind_speed_mph", "windgustmph": "wind_gust_mph", "baromrelin": "pressure_inhg",
        "rainratein": "rain_rate_in_per_hour", "hourlyrainin": "rain_last_hour_in", "dailyrainin": "rain_today_in",
    }

    def __init__(self, data_dir):
        self.report_path = Path(data_dir) / wx.GATEWAY_FILENAME
        self.wind_path = Path(data_dir) / "smoothed_wind.json"
        self.station_id = ""

    def refresh(self, now):
        return self.read(now)

    def read(self, now):
        report = _read_json(self.report_path)
        if report is None:
            return None
        if not isinstance(report, dict):
            raise ObservationError(PARSING, "The stored gateway report is not an object.")
        received = wx.parse_time(report.get("timestamp"))
        if received is None:
            raise ObservationError(PARSING, "The stored gateway report has no usable time.")
        raw = {name: report.get(source) for source, name in self.FIELDS.items()}
        raw.update(self._smoothed_wind(now))
        values, dropped = wx.clean_values(raw)
        return wx.Observation(self.key, "", str(report.get("model") or "GW3000")[:40], received, received, values,
                              tuple(dropped))

    def _smoothed_wind(self, now):
        try:
            smoothed = _read_json(self.wind_path)
        except ObservationError:
            return {}
        if not isinstance(smoothed, dict):
            return {}
        at = wx.parse_time(smoothed.get("time"))
        if at is None or (now - at).total_seconds() > wx.MAX_AGE_SECONDS[self.key]:
            return {}
        wind = {"wind_speed_mph": smoothed.get("speed"), "wind_gust_mph": smoothed.get("gust"),
                "wind_direction_deg": smoothed.get("dir")}
        return {name: value for name, value in wind.items() if value is not None}


# NWS ---------------------------------------------------------------------------------------------------------------

#: (field, NWS property, {unit: conversion}).  A value in any other unit is not used.
_C_TO_F = {"wmoUnit:degC": lambda v: v * 9 / 5 + 32, "wmoUnit:degF": lambda v: v}
_TO_MPH = {"wmoUnit:km_h-1": lambda v: v / 1.609344, "wmoUnit:m_s-1": lambda v: v * 3600 / 1609.344}
_TO_INCHES = {"wmoUnit:mm": lambda v: v / 25.4, "wmoUnit:m": lambda v: v / 0.0254}
_NWS_FIELDS = (
    ("temperature_f", "temperature", _C_TO_F),
    ("dew_point_f", "dewpoint", _C_TO_F),
    ("humidity_pct", "relativeHumidity", {"wmoUnit:percent": lambda v: v}),
    ("wind_direction_deg", "windDirection", {"wmoUnit:degree_(angle)": lambda v: v}),
    ("wind_speed_mph", "windSpeed", _TO_MPH),
    ("wind_gust_mph", "windGust", _TO_MPH),
    # The altimeter setting (METAR "A3009" is 101900 Pa here), which is what a barometer reading means on the air.
    ("pressure_inhg", "barometricPressure", {"wmoUnit:Pa": lambda v: v / 3386.389}),
    ("rain_last_hour_in", "precipitationLastHour", _TO_INCHES),
)
#: MADIS quality control: X failed, Q questionable, B subjectively bad.
_REJECTED_QUALITY = {"X", "Q", "B"}
CLOUD_FRACTIONS = {"CLR": 0.0, "SKC": 0.0, "NSC": 0.0, "FEW": 0.15, "SCT": 0.40, "BKN": 0.70, "OVC": 1.00}


def parse_nws(properties, station_id, now):
    """One NWS observation's ``properties`` as an Observation."""
    if not isinstance(properties, dict):
        raise ObservationError(PARSING, "The NWS answer is not an observation.")
    observed = wx.parse_time(properties.get("timestamp"))
    if observed is None:
        raise ObservationError(PARSING, "The NWS observation has no usable time.")
    raw, dropped = {}, []
    for name, prop, units in _NWS_FIELDS:
        entry = properties.get(prop)
        if not isinstance(entry, dict) or entry.get("value") is None:
            continue
        value, convert = wx.number(entry["value"]), units.get(entry.get("unitCode"))
        if value is None or convert is None or entry.get("qualityControl") in _REJECTED_QUALITY:
            dropped.append(name)
        else:
            raw[name] = convert(value)
    layers = properties.get("cloudLayers")
    amounts = [CLOUD_FRACTIONS[layer["amount"]] for layer in layers if isinstance(layer, dict)
               and layer.get("amount") in CLOUD_FRACTIONS] if isinstance(layers, list) else []
    if amounts:
        raw["cloud_fraction"] = max(amounts)
    raw["weather_text"] = properties.get("textDescription")
    values, unbelievable = wx.clean_values(raw)
    if "wind_speed_mph" in values and values["wind_speed_mph"] < 0.5:
        values.pop("wind_direction_deg", None)          # calm: METAR 00000KT says "from 000", which is not north
    return wx.Observation(wx.NWS, station_id, str(properties.get("stationName") or "")[:80], observed, now, values,
                          tuple(dropped + unbelievable))


class NwsStationDriver:
    """The newest report of one NWS observation station, e.g. KSTJ."""

    key = wx.NWS
    URL = "https://api.weather.gov/stations/{station}/observations"
    TIMEOUT = (5, 10)
    #: A report this recent is not asked for again: stations report hourly.
    REASK_AFTER_SECONDS = 20 * 60
    #: ...but a report that is missing the temperature or is older is asked for at most this often.
    MINIMUM_INTERVAL_SECONDS = 9 * 60
    RECENT_REPORTS = 12

    def __init__(self, data_dir, station, user_agent, get=None):
        self.path = Path(data_dir) / wx.NWS_OBSERVATION_FILENAME
        self.station_id, self._problem = wx.normalize_station_id(station)
        self._headers = {"User-Agent": user_agent, "Accept": "application/geo+json"}
        self._get = get or requests.get

    def _check(self):
        if self._problem:
            raise ObservationError(CONFIGURATION, self._problem)

    def read(self, now):
        self._check()
        stored = wx.Observation.from_dict(_read_json(self.path))
        return stored if stored is not None and stored.station_id == self.station_id else None

    def refresh(self, now):
        """Ask for the newest report, keep it when it is at least as new as the stored one, and return the newest.
        On failure the stored observation stays and is judged by its own age."""
        self._check()
        try:
            stored = self.read(now)
        except ObservationError:
            stored = None                               # a damaged store is replaced by the next answer
        if stored is not None:
            asked = (now - stored.received_at).total_seconds()
            if 0 <= asked < self.MINIMUM_INTERVAL_SECONDS or (
                    stored.get("temperature_f") is not None
                    and 0 <= (now - stored.observed_at).total_seconds() < self.REASK_AFTER_SECONDS):
                return stored
        newest = parse_nws(self._fetch("/latest").get("properties"), self.station_id, now)
        if newest.get("temperature_f") is None or not newest.is_current(now):
            newest = self._complete(now) or newest
        if stored is not None and stored.observed_at > newest.observed_at:
            return stored
        if (stored is not None and newest.get("temperature_f") is None and stored.get("temperature_f") is not None
                and stored.is_current(now)):
            return stored                               # a report without a temperature does not hide a current one
        self._store(newest)
        return newest

    def _complete(self, now):
        """The newest recent report that has a temperature, or None.  "latest" is often one that does not."""
        features = self._fetch(f"?limit={self.RECENT_REPORTS}").get("features")
        best = None
        for feature in features if isinstance(features, list) else []:
            try:
                report = parse_nws(feature.get("properties") if isinstance(feature, dict) else None,
                                   self.station_id, now)
            except ObservationError:
                continue
            if (report.get("temperature_f") is not None and report.is_current(now)
                    and (best is None or report.observed_at > best.observed_at)):
                best = report
        return best

    def _fetch(self, suffix):
        url = self.URL.format(station=self.station_id) + suffix
        try:
            response = self._get(url, headers=self._headers, timeout=self.TIMEOUT)
        except requests.exceptions.Timeout as exc:
            raise ObservationError(RETRIEVAL, "The NWS did not answer in time.") from exc
        except requests.exceptions.RequestException as exc:
            raise ObservationError(RETRIEVAL, "The NWS could not be reached.") from exc
        if response.status_code == 404:
            # Also the answer for a real station that has not reported lately, so not a configuration error by itself.
            raise ObservationError(RETRIEVAL, f"The NWS has no observation for station {self.station_id}. If this "
                                              "does not clear, check the station identifier.")
        if response.status_code != 200:
            raise ObservationError(RETRIEVAL, f"The NWS answered HTTP {response.status_code}.")
        try:
            body = response.json()
        except ValueError as exc:
            raise ObservationError(PARSING, "The NWS answer is not valid JSON.") from exc
        if not isinstance(body, dict):
            raise ObservationError(PARSING, "The NWS answer is not an object.")
        return body

    def _store(self, observation):
        staged = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        try:
            staged.write_text(json.dumps(observation.to_dict()), encoding="utf-8")
            os.replace(staged, self.path)
        except OSError as exc:
            raise ObservationError(STORAGE, f"The observation could not be stored ({type(exc).__name__}).") from exc
        finally:
            staged.unlink(missing_ok=True)


# Selection ---------------------------------------------------------------------------------------------------------

def provider_key(config, data_dir):
    return wx.effective_provider(config.get("observation_provider", wx.UNSELECTED),
                                 (Path(data_dir) / wx.GATEWAY_FILENAME).exists())


def driver_for(config, data_dir, get=None):
    """The station's selected driver, or None when it has no observations."""
    key = provider_key(config, data_dir)
    if key == wx.GW3000:
        return Gw3000Driver(data_dir)
    if key == wx.NWS:
        from isadoraair.wx_station_config import PRODUCT
        return NwsStationDriver(data_dir, config.get("nws_observation_station"),
                                config.get("nws_user_agent") or PRODUCT, get)
    return None


def fallback_driver_for(config, data_dir, get=None):
    """The NWS station that stands in for a silent gateway, or None.  Only for a station that selected its gateway and
    turned the fallback on."""
    if config.get("observation_provider") != wx.GW3000 or config.get("observation_fallback_enabled") is not True:
        return None
    return driver_for({**config, "observation_provider": wx.NWS}, data_dir, get)


def is_fallback(config, observation):
    """This observation is the stand-in's, not the selected source's."""
    return (observation is not None and observation.provider == wx.NWS
            and config.get("observation_provider") != wx.NWS)


def current_observation(config, data_dir, now, log=None):
    """The observation that may be announced as current, or None.  Never raises and never uses the network.  Every
    product asks here, so all of them use the same source."""
    found = []
    for driver in (driver_for(config, data_dir), fallback_driver_for(config, data_dir)):
        try:
            found.append(driver.read(now) if driver is not None else None)
        except ObservationError as exc:
            found.append(None)
            if log:
                log(f"Observations from the {wx.PROVIDERS[driver.key]} are not available: {exc}")
    observation = wx.choose(*found, now)
    if log and is_fallback(config, observation):
        log(f"The gateway has no usable observation; NWS station {observation.station_id} is used.")
    elif log and observation is None and provider_key(config, data_dir) != wx.NONE:
        log("There is no current observation; current conditions are left out.")
    return observation


# The poller's record of the source, for Weather Health ---------------------------------------------------------------

def update_status(data_dir, driver, now, observation=None, error=None, standby=None, standby_error=None, chosen=None):
    """Write observation_status.json: evidence only, never read to decide what is announced.

    ``driver``, ``observation`` and ``error`` are the selected source's.  ``standby`` and ``standby_error`` are the
    fallback station's when one is enabled, and ``chosen`` is the observation in use."""
    path = Path(data_dir) / wx.STATUS_FILENAME
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    if (not isinstance(previous, dict) or previous.get("provider") != driver.key
            or previous.get("station_id") != driver.station_id):
        previous = {}                                   # another source's history says nothing about this one
    usable = error is None and wx.is_usable(observation, now)
    stamp = now.astimezone(timezone.utc).isoformat()
    if usable:
        stage, message = "", ""
    elif error is not None:
        stage, message = error.stage, str(error)
    elif observation is None:
        stage, message = RETRIEVAL, "Nothing has been received yet."
    elif observation.is_current(now):
        stage, message = PARSING, "The newest report has no temperature."
    else:
        stage, message = RETRIEVAL, "The newest observation is too old to be current."
    # An outage is the time without a usable observation from the selected source: a single failed request while the
    # stored report is still current is not one.
    interrupted, outage = not wx.is_usable(observation, now), previous.get("outage")
    last_outage = previous.get("last_outage")
    stood_in = chosen is not None and chosen.provider != driver.key
    if interrupted:
        outage = {"since": (outage or {}).get("since") or stamp,
                  "fallback_used": stood_in or bool((outage or {}).get("fallback_used"))}
    elif outage:
        last_outage, outage = {**outage, "until": stamp}, None
    status = {
        "schema": wx.STATUS_SCHEMA, "provider": driver.key, "station_id": driver.station_id,
        "checked_at": stamp, "ok": usable, "stage": stage, "error": message,
        "last_success_at": stamp if usable else previous.get("last_success_at"),
        "failing_since": None if usable else (previous.get("failing_since") or stamp),
        "active": chosen.provider if chosen is not None else "", "outage": outage, "last_outage": last_outage,
        "fallback": None if standby is None else {
            "station_id": standby.station_id, "stage": standby_error.stage if standby_error else "",
            "error": str(standby_error) if standby_error else ""},
        "observation": observation.to_dict() if observation is not None else previous.get("observation"),
    }
    staged = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        staged.write_text(json.dumps(status), encoding="utf-8")
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    return status
