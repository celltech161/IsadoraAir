"""Weather's RadioText for RBDS: this station's settings and local data in, the lines to transmit out.

The RBDS engine (``rbds.services.rbds_manager``) asks ``current()`` about once a second for each RT Rotation Message
whose Source Type is iWeather; the admin preview asks ``preview()``.  Everything is read from this machine: the
settings, the observation the pollers keep (``observation_providers.current_observation`` -- local files only), and
the two alert snapshots.  There is no network request here, and no write.

``isadoraair.wx_radiotext`` decides what is said.  This module only gathers the inputs and keeps the answer for a few
seconds, never past the moment it stops being true (an alert's end, the age limit of the observation).
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from django.conf import settings

from isadoraair import wx_observations, wx_radiotext, wx_station_config
from library.models import StationTimeConfig
from weather.models import AmberAlertConfig, WeatherAlertType, WeatherConfig

log = logging.getLogger(__name__)

#: The settings are read this seldom; a change reaches the air within this many seconds.
CACHE_SECONDS = 5.0
#: A stand-in station's place in RadioText: the fallback locality when it is this short, else the station's identifier
#: (the same rule as the existing rds_temp.txt).
FALLBACK_PLACE_LENGTH = 12

_cache = {"at": None, "expires_at": None, "result": None}


def reset_cache():
    _cache.update(at=None, expires_at=None, result=None)


def _observation_settings(cfg):
    return {"observation_provider": cfg.observation_provider, "nws_observation_station": cfg.nws_observation_station,
            "observation_fallback_enabled": cfg.observation_fallback_enabled,
            "nws_user_agent": wx_station_config.user_agent(cfg.nws_contact_email)}


def _observation_and_place(cfg, data_dir, now):
    """``(observation or None, place, sky)``: the observation every product uses, where it is from, and the sky
    wording the poller recorded for it."""
    from weather_ingest.lib import conditions, observation_providers     # local files only; imported on first use

    settings_dict = _observation_settings(cfg)
    observation = observation_providers.current_observation(settings_dict, data_dir, now)
    if observation is None:
        return None, "", ""
    if observation_providers.is_fallback(settings_dict, observation):
        locality = (cfg.spoken_fallback_locality or "").strip()
        place = locality if 0 < len(locality) <= FALLBACK_PLACE_LENGTH else observation.station_id
    else:
        place = (cfg.spoken_locality or "").strip()
    sky, _trend = conditions.read_sky(data_dir, observation, now)
    if sky.startswith("with "):
        sky = sky[len("with "):].capitalize()
    return observation, place, sky


def _compute(now, assume_combined=False):
    cfg = WeatherConfig.load()
    if cfg.rbds_weather_mode != "combined" and not assume_combined:
        return wx_radiotext.Result()
    try:
        tz = ZoneInfo(StationTimeConfig.load().timezone)
    except Exception:                                      # an unreadable zone name must not blank the RadioText
        tz = timezone.utc
    types = {t.name: {"announce": t.announce, "reminder": t.reminder, "radiotext": t.radiotext}
             for t in WeatherAlertType.objects.all()}
    amber = cfg.rbds_amber_enabled and AmberAlertConfig.objects.filter(pk=1, enabled=True).exists()
    data_dir = settings.WEATHER_DATA_DIR
    observation, place, sky = _observation_and_place(cfg, data_dir, now)
    return wx_radiotext.compose(
        now=now, tz=tz, data_dir=data_dir, nws_enabled=cfg.alerts_enabled, amber_enabled=amber, types=types,
        critical_first=cfg.critical_override_enabled, codes=tuple(cfg.alert_coverage()[0] or ()),
        observation=observation, place=place, sky=sky)


def current(now=None, *, force=False):
    """The ``wx_radiotext.Result`` for now.  Cached for ``CACHE_SECONDS``, and not at all once its own ``expires_at``
    has passed, so a line never outlives the alert or observation it describes.  An unexpected failure is no answer
    (the message is skipped), never an all-clear and never the previous answer."""
    now = now or datetime.now(timezone.utc)
    cached = _cache["result"]
    if (not force and cached is not None and _cache["at"] is not None
            and 0 <= time.monotonic() - _cache["at"] < CACHE_SECONDS
            and (_cache["expires_at"] is None or now < _cache["expires_at"])):
        return cached
    try:
        result = _compute(now)
    except Exception:
        log.exception("Weather RadioText could not be built; the message is skipped until the next try.")
        result = wx_radiotext.Result(problems=("Weather RadioText could not be built; see the RBDS log.",))
    _cache.update(at=time.monotonic(), expires_at=result.expires_at, result=result)
    return result


def preview(now=None):
    """What the admin shows: the mode, what Combined would send right now (whatever the mode is set to), and what is
    limiting it.  Read-only, and never touches the cache the engine uses."""
    now = now or datetime.now(timezone.utc)
    cfg = WeatherConfig.load()
    try:
        result = _compute(now, assume_combined=True)
        failed = ""
    except Exception as exc:
        log.exception("The Weather RadioText preview failed.")
        result, failed = wx_radiotext.Result(), f"The preview could not be built ({type(exc).__name__})."
    return {"mode": cfg.rbds_weather_mode, "lines": list(result.lines), "alerts": result.alerts,
            "conditions": result.conditions, "sources": dict(result.sources),
            "problems": list(result.problems) + ([failed] if failed else []),
            "expires_at": result.expires_at,
            "observation_provider": wx_observations.effective_provider(
                cfg.observation_provider, (Path(settings.WEATHER_DATA_DIR) / wx_observations.GATEWAY_FILENAME).exists())}
