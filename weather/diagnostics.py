"""Weather diagnostics/readiness authority (P1 1.15 / 2.4 Passes B, G).

One reusable, side-effect-free, structured snapshot of Weather
configuration/data/artifact evidence -- consumed by the Admin "Weather
data storage" subpage, the `weather_diagnostics` management command
(Pass B's two proving consumers), and (Pass G) the Monitoring
`weather` probe (monitoring/services/probes.py::probe_weather). All
three read this SAME authority rather than re-deriving their own
notion of "is Weather healthy".

Design rule (see the Pass B brief): evidence first, policy later. Pass
G adds the "policy later" half for routine (non-event-driven)
freshness -- see weather/freshness.py for the actual thresholds/
cadence rationale, applied here via _freshness_overlay() -- and
provenance -- see weather/provenance.py, applied here via
_apply_provenance_overlay(). The one threshold this module has always
exposed (even before Pass G's own freshness policy) is wx_forecast.py's
pre-existing 6-hour "cache is stale" warning, surfaced as `degraded`
evidence at `forecast_cache` rather than reinvented; Pass G additionally
made that same six-hour value AUTHORITATIVE on the producer side (see
weather_ingest/wx_forecast.py's own docstring) -- a distinct question
from whether the currently-PUBLISHED WxForecast/WxObs artifact itself
is fresh, which _ARTIFACT_FRESHNESS_SECONDS answers.

State vocabulary (`DiagnosticFact.state`):
    ready             -- evidence collected and everything checked is fine
    optional_disabled -- a feature is intentionally off; absence of its
                          evidence is therefore expected, not a failure
    degraded          -- evidence exists but is suboptimal (a forecast
                          cache older than the existing 6h warning, a
                          recurring artifact not yet produced) -- doesn't
                          necessarily require operator action
    needs_attention   -- something requires operator action (missing
                          required config, malformed data, a scheduled
                          persona with no enabled voice, a delivered
                          file with no matching Track)
    not_applicable    -- deliberate 5th state, added in Pass B: evidence
                          for an EVENT-DRIVEN artifact (WxAlert/
                          wx_alert.flac, the urgent spoken watch/warning
                          and AMBER-family statement -- NOT the FX
                          "alert beep", which is a separate, always-
                          available cart tracked by `alert_fx_cart`)
                          when there is currently no active alert. The
                          brief is explicit that "event-driven alert
                          audio must not automatically be considered
                          broken merely because there is currently no
                          active alert" -- none of the other four states
                          honestly describes "nothing to check right
                          now", so this is a narrow, named addition
                          rather than overloading `ready` (which would
                          claim more than we know) or `optional_disabled`
                          (which implies an operator turned something off).

This module performs NO network requests, NO subprocess/TTS/ffmpeg
calls, and NO writes -- see test_diagnostics.py's own
DiagnosticsSideEffectTests for the enforced proof. It uses ordinary
read-only Django ORM queries and read-only filesystem access only.
r0051 correctness fix: `WeatherConfig.load()` / `AmberAlertConfig.
load()` use get_or_create and may silently persist a new singleton
(and, for WeatherConfig, a default WeatherVoicePersona) merely by being
called -- diagnostics must never do that just to inspect a
configuration that doesn't exist yet, so this module reads both
singletons with a plain `.filter(pk=1).first()` and represents an
absent row explicitly (see `_check_station_location` et al. and
`_check_amber_config`/`_check_amber_alerts_data`) rather than ever
calling `.load()` itself. Ordinary Admin workflows may keep using
`.load()` where creating the row on first visit is the intended
behavior; only this collector must stay pure.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from typing import Any

from django.conf import settings
from django.utils import timezone as dj_timezone

from isadoraair import nws_counties, wx_observations, wx_products, wx_station_config
from library.models import Category, Track
from . import provenance as provenance_mod, wx_rotations
from .freshness import (
    CURRENT_DERIVED_FRESHNESS_SECONDS,
    WX_FORECAST_FRESHNESS_SECONDS,
    WX_OBS_FRESHNESS_SECONDS,
    WX_TEMP_FRESHNESS_SECONDS,
    is_stale,
)
from .models import AmberAlertConfig, WeatherConfig, WeatherVoicePersona, normalize_alert_sound_trigger_events
from .persona_readiness import check_persona_slots
from .voice_schedule import ScheduleError, expand_to_hours

STATES = ("ready", "optional_disabled", "degraded", "needs_attention", "not_applicable")

# The pre-existing production warning boundary from weather_ingest/wx_forecast.py
# (get_periods()'s own `if age_hr > 6:` check) -- exposed here, not reinvented.
FORECAST_CACHE_WARN_HOURS = 6

# Ordinary (non-forecast, non-alert) weather data files with a plain
# JSON-object shape and no semantic timestamp field of their own beyond
# what's noted per-file below.
_SIMPLE_DATA_FILES = ["processed_weather.json", "sky_condition.json"]

GENERATED_ARTIFACTS = [
    # (fact key suffix, category code, filename, event_driven)
    ("wx_temp", "WxTemp", "current_temp.flac", False),
    ("wx_obs", "WxObs", "current_obs.flac", False),
    ("wx_forecast", "WxForecast", "forecast.flac", False),
    ("wx_alert", "WxAlert", "wx_alert.flac", True),
]

_NWS_ZONE_RE = re.compile(r"^[A-Z]{2}[CZ]\d{3}$")


@dataclass(frozen=True)
class DiagnosticFact:
    """One structured diagnostic fact. Raw evidence (path/timestamp/
    age_seconds/count/evidence) is kept separate from the interpreted
    `state` so future freshness policy can change without rewriting how
    the underlying evidence is collected (see module docstring)."""

    key: str
    state: str
    summary: str
    detail: str = ""
    path: str | None = None
    timestamp: str | None = None
    age_seconds: float | None = None
    count: int | None = None
    evidence: dict[str, Any] | None = None

    def __post_init__(self):
        if self.state not in STATES:
            raise ValueError(f"invalid diagnostic state {self.state!r} for {self.key!r}")

    def to_dict(self) -> dict[str, Any]:
        d = {
            "key": self.key,
            "state": self.state,
            "summary": self.summary,
            "detail": self.detail,
        }
        for attr in ("path", "timestamp", "age_seconds", "count", "evidence"):
            value = getattr(self, attr)
            if value is not None:
                d[attr] = value
        return d


@dataclass(frozen=True)
class WeatherDiagnosticsSnapshot:
    generated_at: str
    facts: tuple[DiagnosticFact, ...]

    def get(self, key: str) -> DiagnosticFact | None:
        for fact in self.facts:
            if fact.key == key:
                return fact
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "facts": [f.to_dict() for f in self.facts],
        }

    @property
    def needs_attention(self) -> tuple[DiagnosticFact, ...]:
        return tuple(f for f in self.facts if f.state == "needs_attention")


def _iso(dt: datetime) -> str:
    return dt.astimezone(dt_timezone.utc).isoformat().replace("+00:00", "Z")


def _age_seconds(now: datetime, dt: datetime) -> float:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=dt_timezone.utc)
    return max(0.0, (now - dt).total_seconds())


def _parse_semantic_timestamp(value: str) -> datetime | None:
    """Best-effort ISO-8601 parse (the shape every producer in this
    pipeline actually writes -- record_gateway_payload's `Z`-suffixed
    UTC, smooth_wind()'s same, wind-history entries' offset-aware
    isoformat). Returns None (never raises) for anything else, so
    callers can fall back to mtime and label it explicitly as such."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


def get_weather_diagnostics(now=None, data_dir=None, library_root=None) -> WeatherDiagnosticsSnapshot:
    """The one public entry point. All dependencies are injectable for
    deterministic tests; every argument defaults to the real runtime
    value. Never raises for ordinary "missing/malformed data" cases --
    those become `needs_attention`/`degraded` facts instead."""
    now = now or dj_timezone.now()
    data_dir = Path(data_dir) if data_dir is not None else Path(
        getattr(settings, "WEATHER_DATA_DIR", "/var/lib/isadoraair/weather")
    )
    library_root = Path(library_root) if library_root is not None else Path(
        getattr(settings, "LIBRARY_ROOT", "/srv/isadoraair/music")
    )

    facts: list[DiagnosticFact] = []
    # Plain read-only lookup -- NEVER WeatherConfig.load()/AmberAlertConfig.
    # load(), which are get_or_create and would silently persist a new
    # singleton (WeatherConfig.load() a WeatherVoicePersona too) just
    # because diagnostics asked. `cfg`/`amber_cfg` are None, not a
    # freshly-created row, when nothing has been configured yet -- see
    # module docstring and every _check_*(cfg) function below.
    cfg = WeatherConfig.objects.filter(pk=1).first()
    amber_cfg = AmberAlertConfig.objects.filter(pk=1).first()

    provider = wx_observations.effective_provider(
        cfg.observation_provider if cfg is not None else wx_observations.UNSELECTED,
        (data_dir / wx_observations.GATEWAY_FILENAME).exists())

    facts.append(_check_station_location(cfg))
    facts.append(_check_station_file())
    facts.append(_check_nws_config(cfg, provider))
    facts.append(_check_nws_alert_coverage(cfg, data_dir / NWS_ALERT_FETCH_STATUS_FILENAME, now))
    facts.extend(_check_announcer_schedule(cfg))
    facts.append(_check_alert_fx_cart(cfg))
    facts.append(_check_notifications(cfg))
    facts.extend(_check_forecast_music_bed(cfg, data_dir, mode) for mode in MUSIC_BED_PRODUCTS)
    facts.append(_check_amber_config(amber_cfg))

    facts.append(_check_data_dir(data_dir))
    facts.append(_with_fallback(_check_observation_source(cfg, provider, data_dir, now), cfg, provider, data_dir, now))
    for filename in _SIMPLE_DATA_FILES:
        facts.append(_for_provider(provider, filename, lambda: _check_simple_json_file(data_dir / filename, now)))
    facts.append(_for_provider(provider, "latest_weather.json",
                               lambda: _check_latest_weather(data_dir / "latest_weather.json", now)))
    facts.append(_for_provider(provider, "wind_history.json",
                               lambda: _check_wind_history(data_dir / "wind_history.json", now)))
    facts.append(_for_provider(provider, "smoothed_wind.json",
                               lambda: _check_smoothed_wind(data_dir / "smoothed_wind.json", now)))
    products = {product.category: _product_use(cfg, product, library_root) for product in wx_products.PRODUCTS}
    if OFF == products["WxObs"] == products["WxForecast"]:
        facts.append(DiagnosticFact(key="forecast_cache", state="optional_disabled",
                                    summary="This station makes no forecast announcements."))
    else:
        facts.append(_check_forecast_cache(data_dir / "wx_forecast_cache.json", now))
    watch_fact = _check_watch_warnings(
        data_dir / "active_watches_warnings.json", now, data_dir / NWS_ALERT_FETCH_STATUS_FILENAME)
    facts.append(watch_fact)
    amber_data_fact = _check_amber_alerts_data(amber_cfg, data_dir / "active_amber_alerts.json", now)
    facts.append(amber_data_fact)

    # WxAlert/wx_alert.flac is shared by both source types and, being
    # event-driven, exists only for an announcement the coordinator actually
    # requires -- an active alert is not by itself one.  See
    # _assess_announcement() and _check_generated_artifact().
    announcement = _assess_announcement(cfg, amber_cfg, data_dir, library_root, now, watch_fact, amber_data_fact)
    for suffix, category_code, filename, event_driven in GENERATED_ARTIFACTS:
        applicability = announcement if event_driven else None
        if products.get(category_code) == OFF:
            facts.append(_product_off(cfg, suffix, category_code, filename, library_root))
            continue
        facts.append(_check_generated_artifact(
            suffix, category_code, filename, event_driven, library_root, data_dir, now, applicability,
        ))

    facts.append(_check_wx_alert_state(data_dir, now))
    facts.append(_check_routine_alert_refresh(data_dir))
    facts.append(_check_rbds_weather_provenance(data_dir))
    facts.append(_check_rbds_weather_radiotext(cfg))

    return WeatherDiagnosticsSnapshot(generated_at=_iso(now), facts=tuple(facts))


# ---------------------------------
# Configuration readiness
# ---------------------------------

# Shared wording for every config-dependent fact when no WeatherConfig
# row exists at all yet -- distinct from "a row exists but this
# particular field is invalid". See get_weather_diagnostics()'s own
# read-only lookup and the module docstring.
_NO_WEATHER_CONFIG_SUMMARY = "Weather Configuration has not been created yet -- visit Weather Configuration in Admin to initialize it."


def _check_station_location(cfg: WeatherConfig | None) -> DiagnosticFact:
    if cfg is None:
        return DiagnosticFact(key="station_location", state="needs_attention", summary=_NO_WEATHER_CONFIG_SUMMARY)
    problems = []
    if not (-90.0 <= cfg.station_lat <= 90.0):
        problems.append(f"station_lat {cfg.station_lat!r} is outside -90..90.")
    if not (-180.0 <= cfg.station_lon <= 180.0):
        problems.append(f"station_lon {cfg.station_lon!r} is outside -180..180.")
    evidence = {"station_lat": cfg.station_lat, "station_lon": cfg.station_lon,
                "sun_alt_threshold_deg": cfg.sun_alt_threshold_deg}
    if problems:
        return DiagnosticFact(
            key="station_location", state="needs_attention",
            summary="Station location has an out-of-range value.",
            detail=" ".join(problems), evidence=evidence,
        )
    return DiagnosticFact(
        key="station_location", state="ready",
        summary=f"Station location set ({cfg.station_lat}, {cfg.station_lon}).",
        evidence=evidence,
    )


def _check_station_file() -> DiagnosticFact:
    """The station-local private file: whether it is usable, never what it says."""
    key = "station_file"
    local = wx_station_config.load(settings.IWEATHER_STATION_CONFIG)
    if local.state == wx_station_config.MISSING:
        return DiagnosticFact(key=key, state="optional_disabled",
                              summary="There is no station-local iWeather file (optional: gateway "
                                      "restrictions).")
    if local.state == wx_station_config.INVALID:
        return DiagnosticFact(key=key, state="needs_attention", path=str(settings.IWEATHER_STATION_CONFIG),
                              summary="The station-local iWeather file is not usable; gateway reports are refused "
                                      "until it is corrected.", detail=" ".join(local.problems))
    used = [name for name, given in (("a gateway passkey", local.passkey),
                                     ("allowed gateway networks", local.allowed_networks)) if given]
    summary = f"The station-local iWeather file sets {', '.join(used) or 'nothing'}."
    if local.readable_by_everyone:
        return DiagnosticFact(key=key, state="degraded", path=str(settings.IWEATHER_STATION_CONFIG),
                              summary=summary + " Every account on this computer can read it; use mode 0640.")
    return DiagnosticFact(key=key, state="ready", summary=summary, path=str(settings.IWEATHER_STATION_CONFIG))


def _check_nws_config(cfg: WeatherConfig | None, provider=wx_observations.GW3000) -> DiagnosticFact:
    """Structural sanity only -- no network call to api.weather.gov."""
    if cfg is None:
        return DiagnosticFact(key="nws_config", state="needs_attention", summary=_NO_WEATHER_CONFIG_SUMMARY)
    problems = []
    if not _NWS_ZONE_RE.match(cfg.nws_alert_zone or ""):
        problems.append(f"nws_alert_zone {cfg.nws_alert_zone!r} does not look like NWS zone/county format (e.g. KSC143).")
    if not (cfg.nws_forecast_office or "").strip():
        problems.append("nws_forecast_office is blank.")
    if cfg.nws_forecast_grid_x is None or cfg.nws_forecast_grid_y is None:
        problems.append("forecast grid X/Y is not set.")
    stations = [s.strip() for s in (cfg.nws_cloud_stations or "").split(",") if s.strip()]
    if not stations and provider == wx_observations.GW3000:     # the sky for a gateway that cannot see it
        problems.append("nws_cloud_stations has no METAR station codes configured.")
    evidence = {
        "nws_alert_zone": cfg.nws_alert_zone,
        "nws_forecast_office": cfg.nws_forecast_office,
        "nws_forecast_grid_x": cfg.nws_forecast_grid_x,
        "nws_forecast_grid_y": cfg.nws_forecast_grid_y,
        "nws_cloud_stations": stations,
    }
    if problems:
        return DiagnosticFact(
            key="nws_config", state="needs_attention",
            summary="NWS lookup configuration is incomplete or malformed.",
            detail=" ".join(problems), evidence=evidence,
        )
    return DiagnosticFact(
        key="nws_config", state="ready",
        summary=f"NWS lookup configured ({cfg.nws_forecast_office} {cfg.nws_forecast_grid_x},{cfg.nws_forecast_grid_y}, zone {cfg.nws_alert_zone}).",
        evidence=evidence,
    )


def _read_last_complete_poll(path: Path) -> tuple[list[str] | None, datetime | None]:
    """``(counties, time)`` of the last complete NWS answer, or ``(None, None)`` when not recorded."""
    data, error = _load_json_file(path)
    last = data.get("last_complete") if not error and isinstance(data, dict) else None
    counties = last.get("counties") if isinstance(last, dict) else None
    checked_at = _parse_aware_timestamp(last.get("checked_at")) if isinstance(last, dict) else None
    if checked_at is None or not isinstance(counties, list) or not all(isinstance(c, str) for c in counties):
        return None, None
    return sorted(counties), checked_at


def _check_nws_alert_coverage(cfg: WeatherConfig | None, status_path: Path, now) -> DiagnosticFact:
    """Which alert areas are saved, which were last polled successfully, and why they differ. No network call."""
    key = "nws_alert_coverage"
    if cfg is None:
        return DiagnosticFact(key=key, state="needs_attention", summary=_NO_WEATHER_CONFIG_SUMMARY)
    codes, source, problems = cfg.alert_coverage()
    polled, polled_at = _read_last_complete_poll(status_path)
    evidence = {"saved_counties": codes, "source": source, "legacy_nws_alert_zone": cfg.nws_alert_zone,
                "last_polled_counties": polled, "last_polled_at": _iso(polled_at) if polled_at else None}
    if problems:
        return DiagnosticFact(key=key, state="needs_attention",
                              summary="The NWS alert area setting is unusable, so alerts are not polled.",
                              detail=" ".join(problems), evidence=evidence)
    failure = _read_nws_alert_fetch_failure(status_path, now)
    if failure is not None:
        evidence["nws_alert_fetch"] = failure
    summary = f"Monitoring {', '.join(nws_counties.describe(code) for code in codes)}."
    state = "ready"
    if failure is not None and failure["kind"] in ("config", "partial", "local"):
        state = "needs_attention" if failure["kind"] in ("config", "local") else "degraded"
        summary += f" {_describe_nws_alert_fetch_failure(failure)}"
    if polled is not None and polled != sorted(codes):
        added, removed = sorted(set(codes) - set(polled)), sorted(set(polled) - set(codes))
        changes = "; ".join(part for part in (added and f"not polled yet: {', '.join(added)}",
                                              removed and f"still in the last snapshot: {', '.join(removed)}") if part)
        summary += f" This setting is not in effect yet ({changes})."
        # Normal until the next poll; a fault once a poll with it has failed or polling has stopped.
        if state == "ready" and (failure is not None or is_stale(_age_seconds(now, polled_at),
                                                                 CURRENT_DERIVED_FRESHNESS_SECONDS)):
            state = "degraded"
    evidence["alerts_enabled"] = cfg.alerts_enabled
    if not cfg.nws_alerts_enabled:
        summary += (" NWS alerts are turned off in the Weather settings: they are polled and recorded, but nothing "
                    "is announced, reminded, beeped or sent as alert text.")
    elif cfg.alert_areas_unconfirmed:
        state = "degraded" if state == "ready" else state
        summary += (" Automatic alerts are off until an operator confirms these areas in the Weather settings: "
                    "alerts are polled and recorded, but nothing is announced, reminded, beeped or sent as alert "
                    "text.")
    if source == "legacy" and nws_counties.is_forecast_zone(codes[0]):
        state = "degraded" if state == "ready" else state
        summary += (" This is a forecast-zone code: tornado and severe thunderstorm warnings and watches are left "
                    "out. Choose the home county under NWS Alerts.")
    elif source == "legacy" and not nws_counties.is_known(codes[0]):
        state = "needs_attention"
        summary += " This code is not in the NWS county list, so NWS returns no alerts for it."
    return DiagnosticFact(key=key, state=state, summary=summary, evidence=evidence)


def _check_announcer_schedule(cfg: WeatherConfig | None) -> list[DiagnosticFact]:
    """Reuses voice_schedule.expand_to_hours() (schedule shape) and
    persona_readiness.check_persona_slots() (persona/voice readiness)
    -- the SAME authorities WeatherConfigForm's own validation uses, so
    this can never disagree with what the admin form would accept."""
    if cfg is None:
        return [DiagnosticFact(key="announcer_schedule", state="needs_attention", summary=_NO_WEATHER_CONFIG_SUMMARY)]
    facts = []
    try:
        hour_to_slot = expand_to_hours(cfg.voice_schedule)
    except ScheduleError as exc:
        facts.append(DiagnosticFact(
            key="announcer_schedule", state="needs_attention",
            summary="Announcer schedule is malformed or incomplete.",
            detail=str(exc), evidence={"voice_schedule": cfg.voice_schedule},
        ))
        return facts

    referenced_slots = sorted(set(hour_to_slot.values()))
    facts.append(DiagnosticFact(
        key="announcer_schedule", state="ready",
        summary=f"Schedule covers all 24 hours across {len(referenced_slots)} persona slot(s).",
        evidence={"referenced_slots": referenced_slots},
    ))
    for check in check_persona_slots(referenced_slots):
        if check.problem:
            facts.append(DiagnosticFact(
                key=f"announcer_persona:{check.slot}", state="needs_attention",
                summary=check.problem, evidence={
                    "slot": check.slot, "exists": check.exists,
                    "tts_voice_id": check.tts_voice_id,
                },
            ))
        else:
            facts.append(DiagnosticFact(
                key=f"announcer_persona:{check.slot}", state="ready",
                summary=f'"{check.label}" is ready ({check.tts_voice_name}).',
                evidence={
                    "slot": check.slot, "tts_voice_id": check.tts_voice_id,
                    "tts_voice_name": check.tts_voice_name,
                },
            ))
    return facts


def _check_alert_fx_cart(cfg: WeatherConfig | None) -> DiagnosticFact:
    """r0053 amendment: also owns readiness of WeatherConfig.
    alert_sound_trigger_events (the Weather Alert Beep's qualifying-
    event list) -- weather.diagnostics stays the one readiness
    authority for this, never a second Admin-only interpretation. This
    fact is about the repeating sonar/ping FX Cart ONLY; it never
    reflects on generated_artifact:wx_alert (the spoken urgent-alert
    artifact), which has its own independent applicability logic."""
    if cfg is None:
        return DiagnosticFact(key="alert_fx_cart", state="needs_attention", summary=_NO_WEATHER_CONFIG_SUMMARY)
    if not cfg.alert_sound_enabled:
        return DiagnosticFact(
            key="alert_fx_cart", state="optional_disabled",
            summary="Alert beep is disabled.",
        )

    # A stored NULL is a deliberate migration-compatibility state (see
    # normalize_alert_sound_trigger_events()), never malformed data and
    # never an operator's explicit empty choice -- it evaluates to the
    # same four legacy defaults an upgraded row has always effectively
    # had, so it proceeds straight into the normal readiness checks
    # below exactly as if those defaults had been saved explicitly.
    triggers = normalize_alert_sound_trigger_events(cfg.alert_sound_trigger_events)
    well_formed = isinstance(triggers, list) and all(isinstance(t, str) and t.strip() for t in triggers)
    if not well_formed:
        return DiagnosticFact(
            key="alert_fx_cart", state="needs_attention",
            summary="Weather Alert Beep trigger-event configuration is malformed.",
            detail="alert_sound_trigger_events must be a list of non-empty NWS event-name strings.",
            evidence={"trigger_events": triggers},
        )
    if not triggers:
        return DiagnosticFact(
            key="alert_fx_cart", state="optional_disabled",
            summary="Weather Alert Beep has no trigger event types configured; it will not fire.",
            evidence={"trigger_event_count": 0},
        )

    cart = cfg.alert_sound_cart
    evidence = {"trigger_events": triggers, "trigger_event_count": len(triggers)}
    if cart is None:
        return DiagnosticFact(
            key="alert_fx_cart", state="needs_attention",
            summary="Alert beep is enabled but no FX Cart is selected.",
            evidence=evidence,
        )
    if not Path(cart.filepath).is_file():
        return DiagnosticFact(
            key="alert_fx_cart", state="needs_attention",
            summary=f'Alert FX Cart "{cart.name}" is selected but its audio file is missing.',
            path=cart.filepath, evidence={**evidence, "cart_id": cart.id, "cart_name": cart.name},
        )
    return DiagnosticFact(
        key="alert_fx_cart", state="ready",
        summary=f'Alert beep configured with FX Cart "{cart.name}" for {len(triggers)} trigger event type(s).',
        path=cart.filepath, evidence={**evidence, "cart_id": cart.id, "cart_name": cart.name},
    )


def _check_notifications(cfg: WeatherConfig | None) -> DiagnosticFact:
    if cfg is None:
        return DiagnosticFact(key="notifications", state="needs_attention", summary=_NO_WEATHER_CONFIG_SUMMARY)
    if not cfg.notify_email:
        return DiagnosticFact(
            key="notifications", state="optional_disabled",
            summary="Failure-notification email is not configured.",
        )
    return DiagnosticFact(
        key="notifications", state="ready",
        summary=f"Failure notifications will be sent to {cfg.notify_email}.",
        evidence={"notify_email": cfg.notify_email},
    )


def _check_amber_config(cfg: AmberAlertConfig | None) -> DiagnosticFact:
    # No row at all is equivalent to the model's own enabled=False
    # default -- reported as optional_disabled, same as an explicit
    # off, but worded so it's never mistaken for "checked and enabled".
    if cfg is None:
        return DiagnosticFact(
            key="amber_alerts_config", state="optional_disabled",
            summary="AMBER-family alerts have not been configured (defaults to disabled).",
        )
    if not cfg.enabled:
        return DiagnosticFact(
            key="amber_alerts_config", state="optional_disabled",
            summary="AMBER-family alerts are disabled.",
        )
    problems = []
    if not cfg.event_codes_set:
        problems.append("no event codes configured.")
    if not cfg.same_codes_set:
        problems.append("no SAME area codes configured.")
    if not (cfg.ipaws_base_url or "").strip():
        problems.append("ipaws_base_url is blank.")
    evidence = {
        "event_codes": sorted(cfg.event_codes_set),
        "same_codes": sorted(cfg.same_codes_set),
        "poll_cadence_minutes": cfg.poll_cadence_minutes,
    }
    if problems:
        return DiagnosticFact(
            key="amber_alerts_config", state="needs_attention",
            summary="AMBER-family alerts are enabled but misconfigured.",
            detail=" ".join(problems), evidence=evidence,
        )
    return DiagnosticFact(
        key="amber_alerts_config", state="ready",
        summary=f"AMBER-family alerts enabled ({len(cfg.event_codes_set)} event code(s), "
                f"{len(cfg.same_codes_set)} area code(s)).",
        evidence=evidence,
    )


# ---------------------------------
# Weather data directory
# ---------------------------------

def _check_data_dir(data_dir: Path) -> DiagnosticFact:
    if not data_dir.exists():
        return DiagnosticFact(
            key="weather_data_dir", state="needs_attention",
            summary="Weather data directory does not exist.", path=str(data_dir),
        )
    if not data_dir.is_dir():
        return DiagnosticFact(
            key="weather_data_dir", state="needs_attention",
            summary="Weather data path exists but is not a directory.", path=str(data_dir),
        )
    try:
        next(data_dir.iterdir(), None)
    except PermissionError:
        return DiagnosticFact(
            key="weather_data_dir", state="needs_attention",
            summary="Weather data directory exists but is not readable.", path=str(data_dir),
        )
    return DiagnosticFact(
        key="weather_data_dir", state="ready",
        summary="Weather data directory exists and is readable.", path=str(data_dir),
    )


# ---------------------------------
# Observation source and products (iWeather Release B)
# ---------------------------------

OFF, AS_BEFORE, ON = "off", "as_before", "on"


def _product_use(cfg: WeatherConfig | None, product, library_root: Path) -> str:
    """Whether the station makes this product. An upgraded station that has not chosen is judged by what it has: a
    product that never existed here is not in use, and one that does is expected to stay fresh, as before."""
    choice = getattr(cfg, product.setting) if cfg is not None else None
    if choice is not None:
        return ON if choice else OFF
    path = library_root / product.category / product.filename
    return AS_BEFORE if path.is_file() or Track.objects.filter(filepath=str(path)).exists() else OFF


def _product_off(cfg: WeatherConfig | None, suffix, category_code, filename, library_root: Path) -> DiagnosticFact:
    path = library_root / category_code / filename
    product = next(p for p in wx_products.PRODUCTS if p.category == category_code)
    chosen = cfg is not None and getattr(cfg, product.setting) is False
    used = wx_rotations.using(product) if path.is_file() else []
    summary = ("Turned off in the Weather settings." if chosen else "This station does not make this announcement.")
    if used:
        summary += f" But {wx_rotations.sentence(product, used)}"
    elif path.is_file():
        summary += f" Earlier audio is still in the library: keep {category_code} out of the rotations."
    return DiagnosticFact(key=f"generated_artifact:{suffix}", state="degraded" if used else "optional_disabled",
                          summary=summary, evidence={"category_code": category_code, "filename": filename,
                                                     "exists": path.is_file(), "used_by": used})


def _for_provider(provider, filename, check) -> DiagnosticFact:
    """``check()``, unless the selected observation source does not produce this file."""
    if provider == wx_observations.GW3000 or (provider == wx_observations.NWS and filename == "sky_condition.json"):
        return check()
    return DiagnosticFact(key=f"weather_data_file:{filename}", state="optional_disabled",
                          summary="Not used with this station's observation source.", evidence={"exists": None})


def _words_for_age(seconds) -> str:
    minutes = int(seconds // 60)
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"


def _check_observation_source(cfg: WeatherConfig | None, provider, data_dir: Path, now) -> DiagnosticFact:
    """The one fact about where observations come from and whether they arrive. The poller's observation_status.json
    and the gateway's last refusal explain; the age of the newest observation decides."""
    key, configured = "observation_source", cfg.observation_provider if cfg is not None else ""
    evidence = {"configured": configured or "not chosen", "provider": provider}
    label = wx_observations.PROVIDERS[provider]
    if provider == wx_observations.NONE:
        summary = ("This station uses no observations, as selected." if configured == wx_observations.NONE else
                   "No observation source has been chosen, so current conditions are not announced.")
        return DiagnosticFact(key=key, state="optional_disabled", evidence=evidence,
                              summary=f"{summary} Forecasts and alerts do not need one.")

    station = ""
    if provider == wx_observations.NWS:
        station, problem = wx_observations.normalize_station_id(cfg.nws_observation_station)
        if problem:
            return DiagnosticFact(key=key, state="needs_attention", evidence=evidence, detail=problem,
                                  summary="The NWS observation station is not set correctly.")
        label = f"NWS station {station}"
        evidence["station"] = station

    status, _error = _load_json_file(data_dir / wx_observations.STATUS_FILENAME)
    if (not isinstance(status, dict) or status.get("provider") != provider
            or (status.get("station_id") or "") != station):
        status = {}
    evidence.update({name: status.get(name) for name in ("checked_at", "last_success_at", "failing_since", "stage",
                                                         "error")})
    path = data_dir / (wx_observations.GATEWAY_FILENAME if provider == wx_observations.GW3000
                       else wx_observations.NWS_OBSERVATION_FILENAME)
    stored, error = _load_json_file(path)
    observed, missing = None, []
    if isinstance(stored, dict) and provider == wx_observations.GW3000:
        observed = _parse_aware_timestamp(stored.get("timestamp"))
        missing = [] if stored.get("tempf") is not None else ["temperature"]
    elif isinstance(stored, dict):
        observation = wx_observations.Observation.from_dict(stored)
        if observation is not None and observation.station_id == station:
            observed = observation.observed_at
            if observation.station_name:
                label = f"NWS station {station} ({observation.station_name})"
            missing = [] if observation.get("temperature_f") is not None else ["temperature"]
    reason = f" {status['error']}" if status.get("error") else ""
    refusal = _recent_refusal(data_dir, now) if provider == wx_observations.GW3000 else None
    if refusal:
        evidence["gateway_refused"] = refusal
        reason += f" The last refused gateway report: {refusal['reason']}."
    if not configured:
        label += " (in use because it already reports here; confirm it under Observation Source)"

    if error and error != "missing":
        return DiagnosticFact(key=key, state="needs_attention", path=str(path), evidence=evidence, detail=error,
                              summary=f"{label}: the stored observation cannot be read.")
    if observed is None:
        since = _parse_aware_timestamp(status.get("failing_since"))
        prolonged = since is not None and _age_seconds(now, since) > wx_observations.PROLONGED_OUTAGE_SECONDS
        return DiagnosticFact(key=key, state="needs_attention" if prolonged else "degraded", path=str(path),
                              evidence=evidence,
                              summary=f"{label}: selected, but nothing has been received yet.{reason}")
    age = _age_seconds(now, observed)
    common = dict(key=key, path=str(path), timestamp=_iso(observed), age_seconds=age, evidence=evidence)
    if age > wx_observations.MAX_AGE_SECONDS[provider]:
        prolonged = age > wx_observations.PROLONGED_OUTAGE_SECONDS
        return DiagnosticFact(
            state="needs_attention" if prolonged else "degraded",
            summary=f"{label}: no current observation for {_words_for_age(age)}; current conditions are left out of "
                    f"announcements. It recovers by itself when reports return.{reason}", **common)
    if missing:
        return DiagnosticFact(state="degraded", summary=f"{label}: the newest report has no temperature.{reason}",
                              **common)
    recovered = _recovery_words(status, now) if configured else ""
    note = f" The last attempt failed and is repeated every poll; the stored one is still current.{reason}" if (
        status.get("error")) else ""
    return DiagnosticFact(state="ready", summary=f"{label}: current.{recovered}{note}", **common)


def _recovery_words(status, now) -> str:
    """The last outage of the selected source, for a day after it ended. The poller records it."""
    last = status.get("last_outage")
    since, until = (_parse_aware_timestamp(last.get(name)) if isinstance(last, dict) else None
                    for name in ("since", "until"))
    if since is None or until is None or _age_seconds(now, until) > 24 * 3600:
        return ""
    words = f" It recovered {_words_for_age(_age_seconds(now, until))} ago after {_words_for_age(_age_seconds(until, since))}"
    return words + (" on the NWS fallback station." if last.get("fallback_used") else " without observations.")


def _with_fallback(fact: DiagnosticFact, cfg: WeatherConfig | None, provider, data_dir: Path, now) -> DiagnosticFact:
    """What the enabled NWS fallback makes of a gateway fact: the gateway alone, the stand-in in use, or neither."""
    if cfg is None or not cfg.observation_fallback_enabled or cfg.observation_provider != wx_observations.GW3000:
        return fact
    station, problem = wx_observations.normalize_station_id(cfg.nws_observation_station)
    evidence = {**(fact.evidence or {}), "fallback_station": station}
    if problem:
        return dataclasses.replace(fact, state="needs_attention", evidence=evidence, detail=problem,
                                   summary=f"{fact.summary} The NWS fallback station is not set correctly.")
    if fact.state == "ready":
        return dataclasses.replace(fact, evidence={**evidence, "active": provider},
                                   summary=f"{fact.summary} NWS station {station} stands by.")
    stored, _error = _load_json_file(data_dir / wx_observations.NWS_OBSERVATION_FILENAME)
    stand_in = wx_observations.Observation.from_dict(stored) if isinstance(stored, dict) else None
    if stand_in is not None and stand_in.station_id == station and wx_observations.is_usable(stand_in, now):
        since = _words_for_age(_age_seconds(now, stand_in.observed_at))
        missing = fact.summary.replace("; current conditions are left out of announcements", "")
        return dataclasses.replace(
            fact, state="degraded", evidence={**evidence, "active": wx_observations.NWS},
            summary=f"NWS station {station} is in use (observed {since} ago) instead of the gateway. {missing}")
    status, _error = _load_json_file(data_dir / wx_observations.STATUS_FILENAME)
    asked = status.get("fallback") if isinstance(status, dict) else None
    why = asked.get("error") if isinstance(asked, dict) and asked.get("station_id") == station else ""
    return dataclasses.replace(
        fact, evidence={**evidence, "active": ""},
        summary=f"No observations from either source. {fact.summary} NWS station {station} has no current "
                f"observation either.{' ' + why if why else ''}")


def _recent_refusal(data_dir: Path, now) -> dict[str, Any] | None:
    data, _error = _load_json_file(data_dir / wx_observations.GATEWAY_REFUSED_FILENAME)
    at = _parse_aware_timestamp(data.get("refused_at")) if isinstance(data, dict) else None
    if at is None or _age_seconds(now, at) > 24 * 3600:
        return None
    return {"refused_at": _iso(at), "reason": str(data.get("reason") or "")[:100]}


def _load_json_file(path: Path):
    """Returns (data, error). error is None on success; a short string
    describing why parsing failed otherwise. Never raises."""
    if not path.is_file():
        return None, "missing"
    try:
        return json.loads(path.read_text()), None
    except Exception as exc:
        return None, f"malformed JSON: {exc}"


def _mtime_evidence(path: Path, now):
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=dt_timezone.utc)
    except OSError:
        return None, None
    return _iso(mtime), _age_seconds(now, mtime)


def _freshness_overlay(state: str, summary: str, age_seconds, threshold_seconds: float):
    """If `state` is otherwise 'ready' but `age_seconds` exceeds
    `threshold_seconds` (see weather.freshness), downgrades to
    'degraded' and appends a plain-English staleness note to
    `summary`. Never touches a state that is already worse than
    'ready' -- staleness is additive evidence, never a reason to mask
    an existing needs_attention/degraded/not_applicable/
    optional_disabled fact with a different-sounding one."""
    if state != "ready" or not is_stale(age_seconds, threshold_seconds):
        return state, summary
    age_minutes = age_seconds / 60.0
    threshold_minutes = threshold_seconds / 60.0
    return "degraded", (
        f"{summary} Stale: {age_minutes:.0f} min old "
        f"(freshness threshold {threshold_minutes:.0f} min)."
    )


def _check_simple_json_file(path: Path, now) -> DiagnosticFact:
    """Generic evidence for a data file with no semantic timestamp and
    no established staleness policy -- presence/parse-validity plus
    file mtime ONLY, explicitly labelled as mtime (never claimed to be
    "last successful fetch"). No age-based state judgement is made
    here; see module docstring on not inventing new staleness policy.

    `now` is always the snapshot's own resolved clock (see
    get_weather_diagnostics()) -- never resolved independently here, so
    an injected `now=` stays authoritative for every fact, not just
    most of them."""
    key = f"weather_data_file:{path.name}"
    data, error = _load_json_file(path)
    if error == "missing":
        return DiagnosticFact(
            key=key, state="degraded",
            summary=f"{path.name} does not exist yet.", path=str(path),
            evidence={"exists": False},
        )
    if error:
        return DiagnosticFact(
            key=key, state="needs_attention",
            summary=f"{path.name} exists but failed to parse.", detail=error, path=str(path),
            evidence={"exists": True},
        )
    timestamp, age = _mtime_evidence(path, now)
    state, summary = _freshness_overlay(
        "ready", f"{path.name} exists and parses.", age, CURRENT_DERIVED_FRESHNESS_SECONDS,
    )
    return DiagnosticFact(
        key=key, state=state, summary=summary, path=str(path),
        timestamp=timestamp, age_seconds=age,
        evidence={"timestamp_source": "file_mtime", "exists": True},
    )


def _check_latest_weather(path: Path, now) -> DiagnosticFact:
    key = "weather_data_file:latest_weather.json"
    data, error = _load_json_file(path)
    if error == "missing":
        return DiagnosticFact(key=key, state="degraded", summary="latest_weather.json does not exist yet.", path=str(path), evidence={"exists": False})
    if error:
        return DiagnosticFact(key=key, state="needs_attention", summary="latest_weather.json exists but failed to parse.", detail=error, path=str(path), evidence={"exists": True})
    ts = _parse_semantic_timestamp(data.get("timestamp")) if isinstance(data, dict) else None
    if ts is not None:
        age = _age_seconds(now, ts)
        state, summary = _freshness_overlay(
            "ready", "latest_weather.json exists and parses.", age, CURRENT_DERIVED_FRESHNESS_SECONDS,
        )
        return DiagnosticFact(
            key=key, state=state, summary=summary,
            path=str(path), timestamp=_iso(ts), age_seconds=age,
            evidence={"timestamp_source": "payload.timestamp", "exists": True},
        )
    timestamp, age = _mtime_evidence(path, now)
    state, summary = _freshness_overlay(
        "ready", "latest_weather.json exists and parses (no semantic timestamp found).",
        age, CURRENT_DERIVED_FRESHNESS_SECONDS,
    )
    return DiagnosticFact(
        key=key, state=state, summary=summary,
        path=str(path), timestamp=timestamp, age_seconds=age,
        evidence={"timestamp_source": "file_mtime", "exists": True},
    )


def _check_wind_history(path: Path, now) -> DiagnosticFact:
    key = "weather_data_file:wind_history.json"
    data, error = _load_json_file(path)
    if error == "missing":
        return DiagnosticFact(key=key, state="degraded", summary="wind_history.json does not exist yet.", path=str(path), evidence={"exists": False})
    if error:
        return DiagnosticFact(key=key, state="needs_attention", summary="wind_history.json exists but failed to parse.", detail=error, path=str(path), evidence={"exists": True})
    if not isinstance(data, list):
        return DiagnosticFact(key=key, state="needs_attention", summary="wind_history.json is not a list.", path=str(path), evidence={"exists": True})
    latest_ts = None
    for entry in data:
        if isinstance(entry, dict):
            ts = _parse_semantic_timestamp(entry.get("time"))
            if ts is not None and (latest_ts is None or ts > latest_ts):
                latest_ts = ts
    evidence = {"entry_count": len(data), "exists": True}
    if latest_ts is not None:
        age = _age_seconds(now, latest_ts)
        state, summary = _freshness_overlay(
            "ready", f"wind_history.json has {len(data)} entr(y/ies).", age, CURRENT_DERIVED_FRESHNESS_SECONDS,
        )
        return DiagnosticFact(
            key=key, state=state, summary=summary,
            path=str(path), count=len(data), timestamp=_iso(latest_ts), age_seconds=age,
            evidence={**evidence, "timestamp_source": "latest_entry.time"},
        )
    timestamp, age = _mtime_evidence(path, now)
    state, summary = _freshness_overlay(
        "ready", f"wind_history.json has {len(data)} entr(y/ies).", age, CURRENT_DERIVED_FRESHNESS_SECONDS,
    )
    return DiagnosticFact(
        key=key, state=state, summary=summary,
        path=str(path), count=len(data), timestamp=timestamp, age_seconds=age,
        evidence={**evidence, "timestamp_source": "file_mtime"},
    )


def _check_smoothed_wind(path: Path, now) -> DiagnosticFact:
    key = "weather_data_file:smoothed_wind.json"
    data, error = _load_json_file(path)
    if error == "missing":
        return DiagnosticFact(key=key, state="degraded", summary="smoothed_wind.json does not exist yet.", path=str(path), evidence={"exists": False})
    if error:
        return DiagnosticFact(key=key, state="needs_attention", summary="smoothed_wind.json exists but failed to parse.", detail=error, path=str(path), evidence={"exists": True})
    ts = _parse_semantic_timestamp(data.get("time")) if isinstance(data, dict) else None
    if ts is not None:
        age = _age_seconds(now, ts)
        state, summary = _freshness_overlay(
            "ready", "smoothed_wind.json exists and parses.", age, CURRENT_DERIVED_FRESHNESS_SECONDS,
        )
        return DiagnosticFact(
            key=key, state=state, summary=summary,
            path=str(path), timestamp=_iso(ts), age_seconds=age,
            evidence={"timestamp_source": "payload.time", "exists": True},
        )
    timestamp, age = _mtime_evidence(path, now)
    state, summary = _freshness_overlay(
        "ready", "smoothed_wind.json exists and parses (no semantic timestamp found).",
        age, CURRENT_DERIVED_FRESHNESS_SECONDS,
    )
    return DiagnosticFact(
        key=key, state=state, summary=summary,
        path=str(path), timestamp=timestamp, age_seconds=age,
        evidence={"timestamp_source": "file_mtime", "exists": True},
    )


def _check_forecast_cache(path: Path, now) -> DiagnosticFact:
    """Exposes wx_forecast.py's own existing 6-hour "cache is stale"
    warning as `degraded` evidence -- see FORECAST_CACHE_WARN_HOURS.
    Does not invent a new expiration/fallback rule."""
    key = "forecast_cache"
    data, error = _load_json_file(path)
    if error == "missing":
        # get_periods() only ever writes this file after a successful NWS
        # fetch -- absence on a fresh install/data-dir move means "hasn't
        # run yet", not a config problem, so this matches the other
        # not-yet-produced runtime evidence below (`degraded`, not
        # `needs_attention`).
        return DiagnosticFact(key=key, state="degraded", summary="No forecast cache exists yet.", path=str(path), evidence={"exists": False})
    if error:
        return DiagnosticFact(key=key, state="needs_attention", summary="Forecast cache exists but failed to parse.", detail=error, path=str(path), evidence={"exists": True})
    if not isinstance(data, list) or not data:
        return DiagnosticFact(key=key, state="needs_attention", summary="Forecast cache is not a non-empty list of periods.", path=str(path), evidence={"exists": True})

    timestamp, age = _mtime_evidence(path, now)
    age_hours = (age / 3600.0) if age is not None else None
    evidence = {"period_count": len(data), "timestamp_source": "file_mtime", "exists": True}
    if age_hours is not None and age_hours > FORECAST_CACHE_WARN_HOURS:
        return DiagnosticFact(
            key=key, state="degraded",
            summary=f"Forecast cache is {age_hours:.1f}h old, past the existing {FORECAST_CACHE_WARN_HOURS}h warning boundary.",
            path=str(path), count=len(data), timestamp=timestamp, age_seconds=age, evidence=evidence,
        )
    return DiagnosticFact(
        key=key, state="ready",
        summary=f"Forecast cache has {len(data)} period(s).",
        path=str(path), count=len(data), timestamp=timestamp, age_seconds=age, evidence=evidence,
    )


#: Written by weather_ingest/update_local_wx_data.py (NWS_ALERT_FETCH_STATUS_FILE; a test pins the two names).
NWS_ALERT_FETCH_STATUS_FILENAME = "nws_alert_fetch_status.json"


def _parse_aware_timestamp(value) -> datetime | None:
    """A timezone-AWARE datetime from an ISO-8601 string, else None (never raises). Stricter than
    _parse_semantic_timestamp() on purpose: the fetch-status contract requires an explicit offset, and a naive
    value is not guessed to be UTC. Used only for that contract."""
    parsed = _parse_semantic_timestamp(value)
    if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


#: The failure kinds update_local_wx_data.py records (weather_ingest/lib/nws_alerts.py; a test pins them together).
_FETCH_FAILURE_KINDS = ("upstream", "local", "config", "partial")


def _read_nws_alert_fetch_failure(path: Path, now) -> dict[str, Any] | None:
    """The updater's record of a CURRENTLY failing NWS alerts fetch/publication, or None.

    Explanatory evidence only -- never a state input. Returned only for a coherent record: it parses as an object;
    `ok` is exactly False; `kind` is a known failure kind; `checked_at` and `failing_since` are timezone-aware;
    `failing_since` <= `checked_at` <= now (nothing from the future, no start after the last check); and
    `checked_at` is within CURRENT_DERIVED_FRESHNESS_SECONDS of now (an older record means the updater stopped
    reporting, which is plain staleness, not an outage). Anything else -- missing, malformed, wrongly typed,
    naive, future or contradictory -- yields None, so the caller keeps the original plain staleness explanation
    instead of inferring a cause. Never raises."""
    try:
        record = json.loads(path.read_text())
        if not isinstance(record, dict) or record.get("ok") is not False:
            return None
        kind = record.get("kind")
        if kind not in _FETCH_FAILURE_KINDS:
            return None
        checked_at = _parse_aware_timestamp(record.get("checked_at"))
        failing_since = _parse_aware_timestamp(record.get("failing_since"))
        if checked_at is None or failing_since is None:
            return None
        if not (failing_since <= checked_at <= now):
            return None
        if is_stale(_age_seconds(now, checked_at), CURRENT_DERIVED_FRESHNESS_SECONDS):
            return None
        status_code = record.get("status_code")
        error = record.get("error")
        return {
            "kind": kind,
            "status_code": status_code if isinstance(status_code, int) and not isinstance(status_code, bool) else None,
            "error": error[:200] if isinstance(error, str) and error else None,
            "checked_at": _iso(checked_at),
            "failing_since": _iso(failing_since),
            "failing_seconds": _age_seconds(now, failing_since),        # >= 0: failing_since <= checked_at <= now
        }
    except Exception:
        return None


def _describe_nws_alert_fetch_failure(failure: dict[str, Any]) -> str:
    minutes = failure["failing_seconds"] / 60.0
    if failure["kind"] == "local":
        # NWS answered; this station could not process or publish the answer. Never an NWS outage.
        return (f"The NWS alerts answer could not be processed or published on this station for {minutes:.0f} min "
                f"({failure['error'] or 'error'}); the last snapshot is kept until it succeeds.")
    if failure["kind"] == "config":
        return (f"NWS alerts have not been polled for {minutes:.0f} min because the alert county setting is unusable "
                f"or was refused ({failure['error'] or 'error'}); the last snapshot is kept.")
    if failure["kind"] == "partial":
        return (f"NWS answers have been incomplete for {minutes:.0f} min ({failure['error'] or 'error'}): new alerts "
                "are added, and earlier ones stay until they expire or a complete answer arrives.")
    if failure["status_code"] not in (None, 200):
        how = f"HTTP {failure['status_code']}"
    else:
        how = failure["error"] or "error"
    return (f"The NWS alerts fetch has been failing for {minutes:.0f} min ({how}); the last snapshot is kept "
            "until it succeeds.")


def _check_watch_warnings(path: Path, now, fetch_status_path: Path | None = None) -> DiagnosticFact:
    fact = _check_watch_warnings_snapshot(path, now)
    if fetch_status_path is None:
        return fact
    # The snapshot is missing or stale: if the updater is also recording failed NWS fetches, name that as the
    # likely cause. The state itself is unchanged.
    failure = _read_nws_alert_fetch_failure(fetch_status_path, now)
    if failure is None:
        return fact
    if failure["kind"] == "local":
        return dataclasses.replace(
            fact, state="needs_attention",
            summary=f"Last committed snapshot: {fact.summary} {_describe_nws_alert_fetch_failure(failure)}",
            evidence={**(fact.evidence or {}), "nws_alert_fetch": failure},
        )
    if fact.state != "degraded":
        return fact
    return dataclasses.replace(
        fact, summary=f"{fact.summary} {_describe_nws_alert_fetch_failure(failure)}",
        evidence={**(fact.evidence or {}), "nws_alert_fetch": failure},
    )


def _check_watch_warnings_snapshot(path: Path, now) -> DiagnosticFact:
    key = "watch_warnings"
    data, error = _load_json_file(path)
    if error == "missing":
        # update_local_wx_data.py writes this file unconditionally on
        # every successful fetch cycle (even an empty list) -- absence
        # means the pipeline has not yet completed a cycle, not
        # necessarily a config problem, hence `degraded` not
        # `needs_attention`.
        return DiagnosticFact(key=key, state="degraded", summary="No watch/warning snapshot exists yet -- pipeline has not completed a cycle.", path=str(path), evidence={"exists": False})
    if error:
        return DiagnosticFact(key=key, state="needs_attention", summary="Watch/warning snapshot exists but failed to parse.", detail=error, path=str(path), evidence={"exists": True})
    if not isinstance(data, list):
        return DiagnosticFact(key=key, state="needs_attention", summary="Watch/warning snapshot is not a list.", path=str(path), evidence={"exists": True})
    # iWeather records carry their own validity (consumers apply it at every use): one past its end is no longer
    # in effect; one whose last NWS message has expired without a newer one is in effect only as a short reminder
    # ("according to the last update ...") -- honest, but not current NWS confirmation.
    data = [e for e in data if not isinstance(e, dict) or _record_until(e, "valid_until") is None
            or _record_until(e, "valid_until") > now]
    lapsed = [e for e in data if isinstance(e, dict) and _record_until(e, "detail_until") is not None
              and _record_until(e, "detail_until") <= now]
    events = [e.get("event") for e in data if isinstance(e, dict) and e.get("event")]
    timestamp, age = _mtime_evidence(path, now)
    # P1 2.4 Pass G: this is recurring source evidence written every
    # successful update_local_wx_data.py cycle (5-minute cadence, same
    # as the other CURRENT_DERIVED_FRESHNESS_SECONDS-governed files) --
    # a stale snapshot must downgrade to `degraded` so
    # _source_confirmed() stops treating it as trustworthy current-alert
    # evidence. This is what makes a stale EMPTY snapshot correctly fall
    # through to an unknown verdict in _assess_announcement() instead of
    # a confident "no alerts".
    state, summary = _freshness_overlay(
        "ready",
        f"{len(data)} active watch/warning(s)." if data else "No active watches/warnings.",
        age, CURRENT_DERIVED_FRESHNESS_SECONDS,
    )
    if lapsed:
        state = "degraded" if state == "ready" else state
        summary += (" No current NWS message for "
                    + ", ".join(f"{e.get('event') or e.get('key')} (only its short reminder airs, until "
                                f"{e.get('valid_until')})" for e in lapsed) + ".")
    return DiagnosticFact(
        key=key, state=state, summary=summary,
        path=str(path), count=len(data), timestamp=timestamp, age_seconds=age,
        evidence={"events": events, "timestamp_source": "file_mtime", "exists": True,
                  "without_current_message": [e.get("key") for e in lapsed]},
    )


def _record_until(entry, name):
    """An iWeather record's validity boundary (``valid_until``/``detail_until``), or None for an older entry."""
    if "valid_until" not in entry or "detail_until" not in entry:
        return None
    value = entry.get(name)
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


#: The two recordings that may carry a music bed, by wx_forecast.py's mode.
MUSIC_BED_PRODUCTS = {"1day": wx_products.CONDITIONS, "3day": wx_products.FORECAST}


def _check_forecast_music_bed(cfg, data_dir: Path, mode: str) -> DiagnosticFact:
    """One forecast's optional music bed: whether its next render can use it, and what its last one did."""
    product = MUSIC_BED_PRODUCTS[mode]
    name = product.category
    key = f"forecast_music_bed:{mode}"
    if cfg is None or not cfg.forecast_music_bed_enabled:
        return DiagnosticFact(key=key, state="optional_disabled", summary=f"{name} is voice only (no music bed).")
    if getattr(cfg, product.setting) is False:
        return DiagnosticFact(key=key, state="optional_disabled",
                              summary=f"{name} is turned off under Audio Products.")
    path = cfg.forecast_music_bed_path
    evidence = {"file": os.path.basename(path), "gain_db": cfg.forecast_music_bed_gain_db}
    if not path or not os.path.isfile(path) or not os.access(path, os.R_OK):
        return DiagnosticFact(
            key=key, state="degraded",
            summary=f"The music bed file is missing or cannot be read, so {name} goes out as voice only. "
                    "Choose another file or restore it.",
            path=path or None, evidence=evidence)
    status = wx_products.read_music_bed_status(data_dir, mode)
    if status and status.get("ok") is False and status.get("file") == path:
        return DiagnosticFact(
            key=key, state="degraded",
            summary=f"The last {name} recording went out as voice only: {str(status.get('problem'))[:200]} Its next "
                    "render tries the music bed again.",
            path=path, evidence=evidence)
    return DiagnosticFact(
        key=key, state="ready",
        summary=f"{name} is mixed with {os.path.basename(path)} at {cfg.forecast_music_bed_gain_db:g} dB.",
        path=path, evidence=evidence)


_AMBER_UNSEEN = "new alerts and cancellations are not being seen."
_AMBER_UNCONFIRMED = "whether new alerts and cancellations are being seen cannot be told."


def _amber_fetch_trouble(path: Path, now, cadence_minutes) -> tuple[str, str] | None:
    """``(what is wrong, what follows from it)`` with the AMBER poller's own record of its last attempt; None only
    when that record shows the set is being refreshed (or has been failing too briefly to matter)."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "The AMBER poller has left no record of a retrieval.", _AMBER_UNCONFIRMED
    except (OSError, ValueError):
        return "The AMBER poller's status record cannot be read.", _AMBER_UNCONFIRMED
    invalid = "The AMBER poller's status record is not valid.", _AMBER_UNCONFIRMED
    if not isinstance(record, dict) or not isinstance(record.get("ok"), bool):
        return invalid
    checked_at = _parse_aware_timestamp(record.get("checked_at"))
    if checked_at is None:
        return invalid
    try:
        limit = max(CURRENT_DERIVED_FRESHNESS_SECONDS, 3 * 60 * int(cadence_minutes or 0))
    except (TypeError, ValueError):
        limit = CURRENT_DERIVED_FRESHNESS_SECONDS
    if (checked_at - now).total_seconds() > limit:
        return "The AMBER poller's status record is dated in the future.", _AMBER_UNCONFIRMED
    silent = _age_seconds(now, checked_at)
    if silent > limit:
        return f"The AMBER poller has not reported for {silent / 60:.0f} min.", _AMBER_UNSEEN
    if not record["ok"]:
        since = _parse_aware_timestamp(record.get("failing_since"))
        if since is None:
            return invalid
        failing = _age_seconds(now, since)
        if failing >= CURRENT_DERIVED_FRESHNESS_SECONDS:
            return (f"AMBER retrieval has been failing for {failing / 60:.0f} min "
                    f"({str(record.get('error') or 'error')[:200]}).", _AMBER_UNSEEN)
    return None


def _check_amber_alerts_data(amber_cfg: AmberAlertConfig | None, path: Path, now) -> DiagnosticFact:
    key = "amber_alerts_data"
    # No row (never configured) behaves exactly like an explicit
    # enabled=False for this purpose: no active-alert snapshot is
    # expected either way, and neither case may be reported as if
    # AMBER were actively configured.
    if amber_cfg is None or not amber_cfg.enabled:
        return DiagnosticFact(
            key=key, state="optional_disabled",
            summary="AMBER-family alerts disabled -- no active-alert snapshot expected.",
        )
    data, error = _load_json_file(path)
    if error == "missing":
        return DiagnosticFact(key=key, state="degraded", summary="AMBER-family alerts enabled but no snapshot exists yet.", path=str(path), evidence={"exists": False})
    if error:
        return DiagnosticFact(key=key, state="needs_attention", summary="AMBER-family alert snapshot exists but failed to parse.", detail=error, path=str(path), evidence={"exists": True})
    if not isinstance(data, list):
        return DiagnosticFact(key=key, state="needs_attention", summary="AMBER-family alert snapshot is not a list.", path=str(path), evidence={"exists": True})
    from isadoraair import wx_alert_state
    current = [e for e in data if isinstance(e, dict)
               and (wx_alert_state.parse_ts(e.get("expires")) is None or wx_alert_state.parse_ts(e["expires"]) > now)]
    events = [e.get("event") for e in current if e.get("event")]
    timestamp, age = _mtime_evidence(path, now)
    common = dict(key=key, path=str(path), count=len(current), timestamp=timestamp, age_seconds=age,
                  evidence={"events": events, "timestamp_source": "file_mtime", "exists": True,
                            "expired": len(data) - len(current)})
    trouble = _amber_fetch_trouble(path.with_name(wx_alert_state.AMBER_FETCH_STATUS_FILENAME), now,
                                   amber_cfg.poll_cadence_minutes)
    if trouble:
        why, follows = trouble
        return DiagnosticFact(
            state="degraded",
            summary=f"{why} {len(current)} unexpired AMBER-family alert(s) are kept until they expire; {follows}",
            **common)
    return DiagnosticFact(
        state="ready",
        summary=f"{len(current)} active AMBER-family alert(s)." if current else "No active AMBER-family alerts.",
        **common)


# ---------------------------------
# Generated Weather artifacts
# ---------------------------------

def _source_confirmed(fact: DiagnosticFact) -> bool:
    """May this source's snapshot be taken as the truth about what is in effect?  Ready, switched off, or fresh with
    only some descriptions lapsed (which is not doubt about what is in effect)."""
    if fact.state in ("ready", "optional_disabled"):
        return True
    lapsed = (fact.evidence or {}).get("without_current_message")
    return bool(fact.state == "degraded" and lapsed and fact.age_seconds is not None
                and not is_stale(fact.age_seconds, CURRENT_DERIVED_FRESHNESS_SECONDS))


def _assess_announcement(cfg, amber_cfg, data_dir: Path, library_root: Path, now, watch_fact, amber_data_fact):
    """Is a spoken WxAlert announcement REQUIRED now, and has it been published?  The one decision is the
    coordinator's own (``isadoraair.wx_alert_decision``), applied read-only to the same records the coordinator
    reads: an active alert is not by itself an announcement (a reminder-only advisory, an alert already read, a
    baseline alert and a timed reminder that is not yet due need none).  Writes nothing, renders nothing, acknowledges
    nothing."""
    from isadoraair import wx_alert_decision as decision, wx_alert_state

    disabled = []
    if cfg is not None and not cfg.alerts_enabled:            # the master switch, or alert areas not yet confirmed
        disabled.append("nws")
    if amber_cfg is None or not amber_cfg.enabled:
        disabled.append("amber")
    alerts, sources, _excluded = wx_alert_state.effective_alerts(data_dir, now, disabled=tuple(disabled))
    # A snapshot that exists is evidence of absence only while its source is demonstrably alive: a stale one (the
    # poller has stopped), a failing retrieval or a rejected record leaves what is in effect UNKNOWN, never "none".
    # (A snapshot only some of whose descriptions have lapsed is fresh and stays trusted.)
    for source, fact in (("nws", watch_fact), ("amber", amber_data_fact)):
        if sources.get(source) == wx_alert_state.OK and not _source_confirmed(fact):
            sources[source] = f"unconfirmed: {fact.summary}"
    state, state_error = wx_alert_state.read_state(wx_alert_state.state_path(data_dir), accept_legacy=True)
    polled = {}                     # when each source's snapshot was last committed (the poll that could bring an alert)
    for source in ("nws", "amber"):
        try:
            stamp = os.stat(data_dir / wx_alert_state.SOURCE_FILES[source]).st_mtime
        except OSError:
            continue
        polled[source] = datetime.fromtimestamp(stamp, dt_timezone.utc)
    enabled = cfg.timed_reminders_enabled if cfg is not None else False
    minutes = cfg.timed_reminder_interval_minutes if cfg is not None else None
    from isadoraair import wx_alert_coordination
    return decision.assess(
        state, state_error, alerts, sources, now, lambda: decision.timed_interval(enabled, minutes),
        audio=wx_alert_state.audio_identity(wx_alert_state.audio_path(library_root)), polled=polled,
        coordination=wx_alert_coordination.failure(wx_alert_coordination.read_outcomes(data_dir), now))


# Per-suffix routine-artifact freshness thresholds (weather.freshness)
# -- wx_alert intentionally has NO entry here. It is event-driven; its
# "not_applicable when no announcement is required" semantics are
# entirely owned by _assess_announcement()/
# _check_wx_alert_artifact() below, never by an age comparison.
_ARTIFACT_FRESHNESS_SECONDS = {
    "wx_temp": WX_TEMP_FRESHNESS_SECONDS,
    "wx_obs": WX_OBS_FRESHNESS_SECONDS,
    "wx_forecast": WX_FORECAST_FRESHNESS_SECONDS,
}
#: A routine product that is switched on and this far past its freshness threshold is no longer late, it is not being
#: made.  Monitoring sends on a change of status and drops one inside the notification cooldown (60 minutes by
#: default), so this has to come well after the "degraded" warning that precedes it.
_NOT_BEING_MADE_SECONDS = 2 * 60 * 60


def _apply_provenance_overlay(fact: DiagnosticFact, data_dir: Path, category_code: str, expected_path: Path) -> DiagnosticFact:
    """Compares the artifact's recorded provenance sidecar (weather.
    provenance) against the actual file currently on disk, and folds
    the result into `fact`:

      - no sidecar at all -- a legacy artifact published before
        provenance existed, or before its producer's first post-r0057
        regeneration. NOT an error: downgrades an otherwise-`ready`
        fact to `degraded` (never upgrades/masks a fact that was
        already worse than `ready` for some other reason).
      - sidecar present but its recorded final_path/sha256 disagree
        with the actual current file -- real integrity evidence that
        something published this file OUTSIDE the normal publish_
        weather_asset pipeline. Always forces `needs_attention`.
      - sidecar present and matches -- no change to `fact.state`, just
        attaches the provenance payload as evidence.

    Only called when the artifact file actually exists -- provenance
    has nothing to compare against otherwise, and the missing-file
    case is already `needs_attention`/`degraded` for its own reasons."""
    payload, error = provenance_mod.read_provenance(data_dir, category_code)
    if error == "missing":
        evidence = {**(fact.evidence or {}), "provenance_state": "missing"}
        if fact.state == "ready":
            return dataclasses.replace(
                fact, state="degraded",
                summary=f"{fact.summary} No provenance sidecar recorded yet.",
                evidence=evidence,
            )
        return dataclasses.replace(fact, evidence=evidence)
    if error:
        evidence = {**(fact.evidence or {}), "provenance_state": "malformed", "provenance_error": error}
        return dataclasses.replace(
            fact, state="needs_attention",
            summary=f"{fact.summary} Provenance sidecar exists but failed to parse.",
            evidence=evidence,
        )

    try:
        actual_hash = provenance_mod.sha256_of(expected_path)
    except OSError:
        actual_hash = None
    recorded_path = payload.get("final_path")
    recorded_hash = payload.get("sha256")
    mismatch = (recorded_path != str(expected_path)) or (
        actual_hash is not None and recorded_hash != actual_hash
    )
    evidence = {
        **(fact.evidence or {}),
        "provenance_state": "mismatch" if mismatch else "ok",
        "provenance": payload,
    }
    if mismatch:
        return dataclasses.replace(
            fact, state="needs_attention",
            summary=f"{fact.summary} Provenance sidecar disagrees with the current artifact.",
            detail=(f"{fact.detail} " if fact.detail else "")
                   + "Recorded provenance path/hash does not match the file currently on disk.",
            evidence=evidence,
        )
    return dataclasses.replace(fact, evidence=evidence)


def _check_generated_artifact(
    suffix, category_code, filename, event_driven, library_root: Path, data_dir: Path, now,
    announcement=None,
) -> DiagnosticFact:
    """Inspects file-vs-Track agreement WITHOUT mutating anything --
    never creates a Track, never calls sync_track_file, never
    synthesizes. publish_weather_asset already atomically publishes the
    file and runs sync_track_file together, so a disagreement here
    (file without a Track, or vice versa) is itself useful evidence of
    something interrupted between those two steps.

    `announcement` (only meaningful when `event_driven`) is
    _assess_announcement()'s verdict -- the coordinator's own decision of
    whether an announcement is required -- computed once; this function
    never decides that itself.

    Two P1 2.4 Pass G overlays are applied uniformly to whichever fact
    the logic below produces, for BOTH event-driven and routine
    artifacts, whenever the file exists: a per-suffix freshness
    threshold (routine artifacts only -- see _ARTIFACT_FRESHNESS_
    SECONDS) and the provenance sidecar comparison (all artifacts,
    including wx_alert -- see _apply_provenance_overlay)."""
    key = f"generated_artifact:{suffix}"
    expected_path = library_root / category_code / filename
    file_exists = expected_path.is_file()

    category = Category.objects.filter(code=category_code).first()
    track = None
    if category is not None:
        track = Track.objects.filter(category=category, filepath=str(expected_path)).first()

    evidence = {"category_code": category_code, "filename": filename, "event_driven": event_driven, "exists": file_exists}
    timestamp = age = None
    if file_exists:
        timestamp, age = _mtime_evidence(expected_path, now)
        product = next((p for p in wx_products.PRODUCTS if p.category == category_code), None)
        confirmed = wx_products.confirmed_at(data_dir, product, expected_path) if product is not None else None
        if confirmed is not None:
            # A run that found nothing new to say keeps the audio and confirms it: as fresh as that run.
            confirmed = datetime.fromtimestamp(confirmed, tz=dt_timezone.utc)
            evidence["confirmed_at"] = _iso(confirmed)
            timestamp, age = _iso(confirmed), _age_seconds(now, confirmed)
    if track is not None:
        evidence["track_id"] = track.id

    if event_driven:
        fact = _check_wx_alert_artifact(key, expected_path, file_exists, track, timestamp, age, evidence, announcement, now)
    else:
        fact = _check_routine_generated_artifact(key, suffix, filename, expected_path, file_exists, track, timestamp, age, evidence)
        fact = _overdue_overlay(fact, age, _ARTIFACT_FRESHNESS_SECONDS.get(suffix))

    if file_exists:
        fact = _apply_provenance_overlay(fact, data_dir, category_code, expected_path)
        said = _WHAT_IT_SAYS_INSTEAD.get(((fact.evidence or {}).get("provenance") or {}).get("source_kind"))
        if said and fact.evidence.get("provenance_state") == "ok":
            state = "degraded" if said[0] and fact.state == "ready" else fact.state
            fact = dataclasses.replace(fact, state=state, summary=f"{fact.summary} {said[1]}")
    return fact


#: source_kind of the temperature announcement when it is not a reading (weather_ingest/current_temp.py):
#: (counts as degraded, words).
_WHAT_IT_SAYS_INSTEAD = {
    "forecast_fallback": (False, "It gives the forecast, because there is no current temperature."),
    "unavailable": (True, "It says that weather information is not available: there is neither a current temperature "
                          "nor a usable forecast."),
}


def _overdue_overlay(fact: DiagnosticFact, age, threshold) -> DiagnosticFact:
    """Repeated failures of a scheduled job show only as audio that gets older; a script that cannot start sends
    nothing itself.  Switched-off products never get here (see _product_off)."""
    if fact.state != "degraded" or age is None or threshold is None or age <= threshold + _NOT_BEING_MADE_SECONDS:
        return fact
    return dataclasses.replace(
        fact, state="needs_attention",
        summary=f"{fact.summary} It is not being regenerated: check the scheduled job's journal, or switch the "
                "product off in Weather Configuration.")


def _check_routine_generated_artifact(key, suffix, filename, expected_path, file_exists, track, timestamp, age, evidence) -> DiagnosticFact:
    if not file_exists and track is None:
        return DiagnosticFact(
            key=key, state="degraded",
            summary=f"{filename} has not been generated yet.",
            path=str(expected_path), evidence=evidence,
        )
    if file_exists and track is None:
        return DiagnosticFact(
            key=key, state="needs_attention",
            summary=f"{filename} exists on disk but has no matching Track -- delivery may have been interrupted.",
            path=str(expected_path), timestamp=timestamp, age_seconds=age, evidence=evidence,
        )
    if not file_exists and track is not None:
        return DiagnosticFact(
            key=key, state="needs_attention",
            summary=f"A Track references {filename} but the file is missing on disk.",
            path=str(expected_path), evidence=evidence,
        )
    if not track.ready2air:
        return DiagnosticFact(
            key=key, state="needs_attention",
            summary=f"{filename}'s Track exists but is not marked Ready to Air.",
            path=str(expected_path), timestamp=timestamp, age_seconds=age,
            evidence=evidence,
        )
    state, summary = _freshness_overlay(
        "ready", f"{filename} is present and its Track is Ready to Air.",
        age, _ARTIFACT_FRESHNESS_SECONDS.get(suffix, float("inf")),
    )
    return DiagnosticFact(
        key=key, state=state, summary=summary,
        path=str(expected_path), timestamp=timestamp, age_seconds=age,
        evidence=evidence,
    )


_REASON_WORDS = {
    "reminder_only": "reminder-only alerts are carried by the routine weather announcements",
    "already_announced": "already announced",
    "baseline": "recorded as already announced at first run or upgrade",
    "timed_reminders_off": "timed reminders are off",
    "timed_reminder_not_due": "the next timed reminder is not yet due",
    "baseline_pending": "the next coordinator pass records them as already announced",
}


def _check_wx_alert_artifact(key, expected_path, file_exists, track, timestamp, age, evidence, announcement, now) -> DiagnosticFact:
    """WxAlert/wx_alert.flac is the urgent spoken watch/warning and AMBER-family statement (one combined
    announcement built by the coordinator weather_ingest/wx_alert.py) -- NOT the FX "alert beep" tracked separately
    by `alert_fx_cart`, and NOT the short reminders the routine weather products carry.  It is shared by both source
    types and event-driven: it exists only for an announcement the coordinator REQUIRES (``wx_alert_decision``), so
    an active alert alone never asks for it, and a file or Track surviving from an earlier one is not read as a
    current artifact.  Read-only."""
    from isadoraair import wx_alert_decision as decision

    present = file_exists or track is not None
    evidence = {**evidence, "track_ready_to_air": track.ready2air if track is not None else None,
                "announcement": {"verdict": announcement.verdict, "reasons": list(announcement.reasons),
                                 "recorded": announcement.recorded, "published": announcement.published, "unknown_sources": list(announcement.unknown),
                                 "items": [f"{i.get('kind')}:{i.get('source')}:{i.get('event') or i.get('key')}"
                                           for i in announcement.items],
                                 "due_at": announcement.due_at.isoformat() if announcement.due_at else None,
                                 "due_evidence": announcement.due_how,
                                 "coordinator_error": announcement.last_error,
                                 "coordinator_run": announcement.coordination}}
    path = str(expected_path) if file_exists else None
    history = " Historical wx_alert.flac is present." if present else " wx_alert.flac has never been generated."

    if announcement.verdict == decision.UNKNOWN:
        return DiagnosticFact(
            key=key, state="degraded",
            summary="Current alert-artifact applicability cannot be established from source evidence.",
            detail=announcement.detail or "Watch/warning and/or AMBER-family source evidence is missing, malformed, "
                   "or not yet produced -- cannot confirm whether an announcement is presently required.",
            path=path, timestamp=timestamp, age_seconds=age, evidence=evidence,
        )

    if announcement.verdict == decision.NO_ALERTS:
        return DiagnosticFact(
            key=key, state="not_applicable",
            summary="No active Weather/AMBER alert; no announcement is required." + history,
            path=path, timestamp=timestamp, age_seconds=age, evidence=evidence,
        )

    if announcement.verdict == decision.NONE_REQUIRED:
        why = "; ".join(_REASON_WORDS.get(reason, reason) for reason in announcement.reasons)
        return DiagnosticFact(
            key=key, state="not_applicable",
            summary="Active alert(s) need no urgent announcement" + (f" ({why})" if why else "")
                    + "; no wx_alert.flac is required." + history,
            path=path, timestamp=timestamp, age_seconds=age, evidence=evidence,
        )

    # An announcement is required.
    if announcement.recorded and not announcement.published:
        return DiagnosticFact(
            key=key, state="needs_attention",
            summary="An announcement is required and the coordinator published it, but wx_alert.flac is now missing "
                    "or is not the file it published.",
            path=path, timestamp=timestamp, age_seconds=age, evidence=evidence)
    if announcement.published:
        if announcement.last_error:
            return DiagnosticFact(
                key=key, state="needs_attention",
                summary="An announcement is published but its delivery is not confirmed: the coordinator's last pass "
                        f"reported {announcement.last_error}; it retries every poll.",
                path=path, timestamp=timestamp, age_seconds=age, evidence=evidence)
        if file_exists and track is not None and track.ready2air:
            return DiagnosticFact(
                key=key, state="ready",
                summary="An announcement is waiting to air: wx_alert.flac is published with its Track Ready to Air.",
                path=str(expected_path), timestamp=timestamp, age_seconds=age, evidence=evidence,
            )
        if file_exists and track is None:
            summary = "An announcement is required but wx_alert.flac has no matching Track -- delivery may have been interrupted."
        elif not file_exists:
            summary = "An announcement is required but wx_alert.flac is missing on disk (a Track still references it)."
        else:
            summary = "An announcement is required but wx_alert.flac's Track is not marked Ready to Air."
        return DiagnosticFact(key=key, state="needs_attention", summary=summary, path=path,
                              timestamp=timestamp, age_seconds=age, evidence=evidence)

    older = " The wx_alert.flac that exists does not say it." if file_exists else ""
    if announcement.last_error:
        return DiagnosticFact(
            key=key, state="needs_attention",
            summary="An announcement is required but wx_alert.flac has not been published: the coordinator's last pass failed "
                    f"({announcement.last_error}); it retries every poll." + older,
            path=path, timestamp=timestamp, age_seconds=age, evidence=evidence,
        )
    if announcement.coordination:
        run = announcement.coordination
        return DiagnosticFact(
            key=key, state="needs_attention",
            summary=f"An announcement is required but wx_alert.flac has not been published: the alert coordinator's "
                    f"newest run ({run['outcome']}{': ' + run['error'] if run.get('error') else ''}) failed, and has "
                    f"been failing since {run['since']}; check the weather and AMBER pollers' journals." + older,
            path=path, timestamp=timestamp, age_seconds=age, evidence=evidence,
        )
    due_for = (now - announcement.due_at).total_seconds() if announcement.due_at is not None else None
    grace = decision.GENERATION_GRACE.total_seconds()
    if due_for is not None and due_for <= grace:
        # Ordinary work, not a fault: every timed reminder and new alert passes through here, and the failures above
        # were ruled out.  The audio is not expected to exist yet, so this is a healthy state, but not "ready".  A
        # degraded one notified the operator of every announcement (r0170).
        return DiagnosticFact(
            key=key, state="not_applicable",
            summary=f"An announcement became due {int(due_for)} s ago and wx_alert.flac is being prepared (allowed up to "
                    f"{int(grace)} s: one poll cycle and one coordinator run)." + older,
            path=path, timestamp=timestamp, age_seconds=age, evidence=evidence,
        )
    since = f" for {int(due_for // 60)} min" if due_for is not None else ""
    return DiagnosticFact(
        key=key, state="needs_attention",
        summary=f"An announcement is required and wx_alert.flac has not been published for it{since}: check the weather and AMBER "
                "pollers' journals and the alert coordinator." + older,
        path=path, timestamp=timestamp, age_seconds=age, evidence=evidence,
    )


def _check_routine_alert_refresh(data_dir: Path) -> DiagnosticFact:
    from isadoraair import wx_alert_state

    key = "routine_alert_refresh"
    path = data_dir / wx_alert_state.ROUTINE_REFRESH_STATUS_FILENAME
    status, error = wx_alert_state.read_state(path)
    if error == "missing":
        return DiagnosticFact(key=key, state="not_applicable", summary="No routine alert refresh has been recorded.")
    failures = status.get("failures") if status else None
    if not isinstance(failures, dict):
        return DiagnosticFact(key=key, state="degraded", summary="Routine alert refresh status cannot be read.",
                              path=str(path), detail=error or "Invalid refresh status")
    if failures:
        details = ", ".join(f"{product}: {reason}" for product, reason in sorted(failures.items()))
        return DiagnosticFact(key=key, state="degraded", path=str(path),
                              summary="Routine weather alert refresh is incomplete. Last-good audio may contain "
                                      f"outdated warning wording. Retried every poll ({details}).",
                              evidence={"failures": failures, "checked_at": status.get("checked_at")})
    return DiagnosticFact(key=key, state="ready", path=str(path), summary="Routine alert refresh has no failures.")


def _check_wx_alert_state(data_dir: Path, now) -> DiagnosticFact:
    """r0137: the combined Weather/AMBER announcement record written by the
    coordinator (weather_ingest/wx_alert.py) -- what the engine is allowed to
    start playing. Read-only; see isadoraair.wx_alert_state."""
    from isadoraair import wx_alert_state

    key = "wx_alert_state"
    path = wx_alert_state.state_path(data_dir)
    state, error = wx_alert_state.read_state(path)
    if error == "legacy":
        return DiagnosticFact(
            key=key, state="degraded",
            summary="The alert coordinator's record is from before iWeather; the next weather or AMBER poll "
                    "replaces it (alerts in effect then count as already announced). Until then no announcement "
                    "may start.",
            path=str(path), evidence={"exists": True, "schema": wx_alert_state.LEGACY_SCHEMA_VERSION},
        )
    if error == "missing":
        return DiagnosticFact(
            key=key, state="degraded",
            summary="The combined Weather/AMBER alert coordinator has not recorded a state yet.",
            detail="It records one on its first run after a weather or AMBER poll; until then no "
                   "announcement may start.",
            path=str(path), evidence={"exists": False},
        )
    if state is None:
        return DiagnosticFact(
            key=key, state="needs_attention",
            summary="The combined Weather/AMBER alert state is unreadable; no announcement may start.",
            detail=error, path=str(path), evidence={"exists": True},
        )
    timestamp, age = _mtime_evidence(path, now)
    alerts = state.get("alerts") or []
    evidence = {
        "generation": state.get("generation"),
        "active": bool(state.get("active")),
        "items": [f"{a.get('kind', 'full')}:{a.get('source')}:{a.get('event') or a.get('key')}"
                  for a in alerts if isinstance(a, dict)],
        "delivered_at": state.get("delivered_at"),
        "last_delivered_at": state.get("last_delivered_at"),
        "baseline": bool(state.get("baseline")),
        "alerts": [f"{a.get('source')}:{a.get('event') or a.get('key')}" for a in alerts if isinstance(a, dict)],
        "valid_until": state.get("valid_until"),
        "published_at": state.get("published_at"),
        "sources": state.get("sources"),
        "excluded": state.get("excluded"),
        "last_error": state.get("last_error"),
    }
    common = dict(key=key, path=str(path), count=len(alerts), timestamp=timestamp, age_seconds=age, evidence=evidence)
    if state.get("last_error"):
        summary = f"The last alert coordinator pass failed: {state['last_error']} (retried every poll)."
        if "source snapshot missing" in str(state["last_error"]) or "unreadable" in str(state["last_error"]):
            summary += (" Nothing new can be announced until a poller writes a readable snapshot; an "
                        "announcement already published stays available until it expires.")
        return DiagnosticFact(state="needs_attention", summary=summary, **common)
    from isadoraair import wx_alert_coordination
    run = wx_alert_coordination.failure(wx_alert_coordination.read_outcomes(data_dir), now)
    if run:
        evidence["coordinator_run"] = run
        return DiagnosticFact(
            state="degraded",
            summary=f"The alert coordinator's newest run ({run['outcome']}{': ' + run['error'] if run.get('error') else ''}) "
                    f"failed and has been failing since {run['since']}; it is retried every poll. Nothing new can be "
                    "announced until a run succeeds.", **common)
    recorded = state.get("sources") if isinstance(state.get("sources"), dict) else {}
    unknown = [label for source, label in (("nws", "NWS"), ("amber", "AMBER"))
               if recorded.get(source) not in (None, wx_alert_state.OK, wx_alert_state.DISABLED)]
    if unknown:
        return DiagnosticFact(
            state="needs_attention",
            summary=f"The {' and '.join(unknown)} alert snapshot cannot be read, so its new alerts, changes and "
                    "cancellations are missed until it is restored; the other source carries on. Run its poller, "
                    "or turn that source off if this station does not use it.",
            **common)
    if not state.get("active"):
        if state.get("delivered_at"):
            summary = (f"Announcement generation {state.get('generation')} aired at {state['delivered_at']}; "
                       f"nothing new to announce.")
        elif state.get("baseline"):
            summary = "Alerts in effect at first run (or at the upgrade) were recorded as already announced."
        else:
            summary = f"No Weather/AMBER announcement is active (generation {state.get('generation')})."
        return DiagnosticFact(state="ready", summary=summary, **common)
    valid_until = wx_alert_state.parse_ts(state.get("valid_until"))
    if valid_until is None or now >= valid_until:
        return DiagnosticFact(
            state="needs_attention",
            summary="The published announcement passed its validity deadline but the coordinator has not "
                    "retired it -- pending occurrences are refused; check the weather/AMBER pollers.",
            **common,
        )
    return DiagnosticFact(
        state="ready",
        summary=f"Announcement generation {state.get('generation')} is waiting to air with {len(alerts)} "
                f"item(s) until {state.get('valid_until')}.",
        **common,
    )


# ---------------------------------
# RBDS cross-check (P1 2.4 Pass G)
# ---------------------------------

# update_local_wx_data.py's own RDS_FILE_1/RDS_FILE_2 basenames --
# the only two filenames Weather ever writes for RBDS RadioText
# consumption. Kept as a literal set here rather than importing
# weather_ingest (a separate, isolated venv/checkout this Django app
# has no import path to at all).
_CANONICAL_RDS_FILENAMES = {"rds_temp.txt", "rds_wind.txt"}


def _check_rbds_weather_provenance(data_dir: Path) -> DiagnosticFact:
    """r0048 RDS wrong-path regression. A station may point one or more
    RBDSMessage rows (Source Type = Local file) at Weather's
    rds_temp.txt/rds_wind.txt for RadioText -- entirely optional, since
    a station need not use Weather RadioText at all, so no such row
    existing is `not_applicable`, not an error.

    When such a row DOES exist, its resolved file_path must equal the
    exact canonical file under WEATHER_DATA_DIR. A row still pointing
    at a legacy standalone-repo path (e.g. /home/jreed/weather-ingest/
    .../rds_temp.txt) is `needs_attention` even when that old file
    happens to still exist and contain plausible-looking text -- this
    is a real repository incident (r0048), not a hypothetical: an
    operator/installer left an RBDS message pointed at the pre-
    migration standalone tree instead of the canonical IsadoraAir
    Weather data directory, so RadioText kept silently broadcasting
    ever-more-stale legacy data while canonical Weather data was
    current and correct.

    Never auto-rewrites the RBDSMessage row -- this is detection-only
    evidence, exactly like every other fact this module collects."""
    from rbds.models import RBDSMessage

    candidates = [
        row for row in RBDSMessage.objects.filter(enabled=True, source_type="file").exclude(file_path="")
        if Path(row.file_path).name in _CANONICAL_RDS_FILENAMES
    ]

    if not candidates:
        return DiagnosticFact(
            key="rbds_weather_provenance", state="not_applicable",
            summary="No enabled RBDS message is configured to read a Weather RadioText file.",
        )

    mismatches = []
    for row in candidates:
        basename = Path(row.file_path).name
        expected_path = (Path(data_dir) / basename).resolve()
        actual_path = Path(row.file_path).expanduser().resolve()
        if actual_path != expected_path:
            mismatches.append({
                "id": row.id, "name": row.name,
                "actual_path": str(actual_path), "expected_path": str(expected_path),
            })

    if mismatches:
        return DiagnosticFact(
            key="rbds_weather_provenance", state="needs_attention",
            summary=f"{len(mismatches)} RBDS message(s) point at a Weather RadioText file "
                    f"outside the canonical Weather data directory.",
            detail="An RBDS 'Local file' message's configured path must match the canonical "
                   "rds_temp.txt/rds_wind.txt file under WEATHER_DATA_DIR -- a stale/legacy "
                   "path is never auto-corrected here; an operator must update the RBDS message.",
            evidence={"mismatches": mismatches, "matching_row_count": len(candidates)},
        )
    return DiagnosticFact(
        key="rbds_weather_provenance", state="ready",
        summary=f"{len(candidates)} RBDS message(s) correctly reference the canonical "
                f"Weather RadioText file(s).",
        evidence={"matching_row_count": len(candidates)},
    )


def _check_rbds_weather_radiotext(cfg: WeatherConfig | None) -> DiagnosticFact:
    """How Weather reaches RBDS RadioText: the combined iWeather message, the older separate temperature and wind
    messages, or nothing.  Only a conflicting or ineffective arrangement is reported (degraded, a warning -- RadioText
    is supplemental and the sources it draws on have their own facts); a station that uses neither is not applicable.
    Never rewrites an RBDS message."""
    from rbds.models import RBDSMessage

    mode = cfg.rbds_weather_mode if cfg is not None else "off"
    enabled = list(RBDSMessage.objects.filter(enabled=True))
    combined = [m for m in enabled if m.source_type == "wx"]
    separate = [m for m in enabled if m.source_type == "file" and Path(m.file_path).name in _CANONICAL_RDS_FILENAMES]
    problems = []
    if mode == "combined":
        if not combined:
            problems.append("Combined is selected but no enabled RBDS RT Rotation Message has the iWeather source, "
                            "so nothing is sent.")
        elif len(combined) > 1:
            problems.append(f"{len(combined)} enabled RBDS messages have the iWeather source; one is enough and "
                            "each repeats the same text.")
        if separate:
            problems.append("The separate temperature or wind messages are still enabled, so conditions are sent "
                            "twice.")
    else:
        if combined:
            problems.append("An RBDS message has the iWeather source but Weather RadioText is not set to Combined, "
                            "so it sends nothing.")
        if mode == "split" and not separate:
            problems.append("Existing separate messages is selected but no enabled RBDS message reads rds_temp.txt "
                            "or rds_wind.txt.")
    evidence = {"mode": mode, "iweather_messages": [m.name for m in combined],
                "separate_messages": [m.name for m in separate]}
    if problems:
        return DiagnosticFact(key="rbds_weather_radiotext", state="degraded", summary=" ".join(problems),
                              detail="Weather Configuration, Weather RadioText (RBDS), and RBDS, RT Rotation Messages.",
                              evidence=evidence)
    if mode == "combined":
        return DiagnosticFact(key="rbds_weather_radiotext", state="ready",
                              summary="Combined weather RadioText is set up: one RBDS message carries it.",
                              evidence=evidence)
    if separate:
        return DiagnosticFact(key="rbds_weather_radiotext", state="ready",
                              summary=f"Weather RadioText is sent by {len(separate)} separate RBDS message(s).",
                              evidence=evidence)
    return DiagnosticFact(key="rbds_weather_radiotext", state="not_applicable",
                          summary="This station does not send Weather on RBDS RadioText.", evidence=evidence)
