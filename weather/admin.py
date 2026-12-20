import copy
import logging
from pathlib import Path

from adminsortable2.admin import SortableAdminMixin
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join

from isadoraair import env_admin, env_config, nws_counties, wx_observations, wx_products, wx_station_config
from monitoring.services.config_audit import emit_config_change_event

from . import alert_types, identity, wx_rotations
from .diagnostics import get_weather_diagnostics
from .forms import WeatherConfigForm
from .models import (
    AmberAlertConfig,
    WeatherAlertType,
    WeatherConfig,
    WeatherVoicePersona,
    normalize_alert_sound_trigger_events,
)
from .nws_discovery import NWSDiscoveryError, fetch_nearby_stations, fetch_nws_point, fetch_station
from .setup_status import render_setup_status
from .voice_schedule import ScheduleError, expand_to_hours

_WEATHER_ENV_KEYS = ["WEATHER_DATA_DIR"]
# The only fields nws-discovery/'s Apply action is ever allowed to
# write -- also the exact set validated via WeatherConfig.full_clean()
# before that write (see nws_discovery_view).
_NWS_APPLY_FIELDS = ["nws_forecast_office", "nws_forecast_grid_x", "nws_forecast_grid_y", "nws_alert_zone",
                     "nws_alert_areas"]
_WEATHER_CONFIG_AUDIT_FIELDS = (
    "station_lat", "station_lon", "sun_alt_threshold_deg", "nws_alert_zone", "nws_alert_areas",
    "nws_alerts_enabled", "forecast_music_bed_enabled", "forecast_music_bed_path", "forecast_music_bed_gain_db",
    "rbds_weather_mode", "rbds_amber_enabled", "alerts_confirmed_at", "timed_reminders_enabled", "timed_reminder_interval_minutes", "critical_override_enabled",
    "nws_forecast_office", "nws_forecast_grid_x", "nws_forecast_grid_y",
    "nws_cloud_stations", "voice_schedule", "notify_email",
    "alert_sound_enabled", "alert_sound_cart",
    "alert_sound_interval_seconds", "alert_sound_trigger_events",
    "alert_confirmation_required", "alert_types_seeded",
    "observation_provider", "nws_observation_station", "observation_fallback_enabled", "nws_contact_email",
    "spoken_station_name", "spoken_frequency", "spoken_locality", "spoken_fallback_locality",
    "time_of_day_greeting", "forecast_intro", "forecast_signoff", "forecast_include_conditions",
    "temperature_product_enabled", "conditions_product_enabled", "forecast_product_enabled",
    "identity_seeded",
)
_WEATHER_CONFIG_APPLY_MODES = {
    "station_lat": "next_weather_ingest_cycle",
    "station_lon": "next_weather_ingest_cycle",
    "sun_alt_threshold_deg": "next_weather_ingest_cycle",
    "nws_alert_zone": "next_weather_ingest_cycle",
    "nws_alert_areas": "next_weather_ingest_cycle",
    "nws_alerts_enabled": "next_weather_ingest_cycle",
    "forecast_music_bed_enabled": "next_weather_ingest_cycle",
    "forecast_music_bed_path": "next_weather_ingest_cycle",
    "forecast_music_bed_gain_db": "next_weather_ingest_cycle",
    # The RBDS engine reads these itself, about every five seconds; nothing is restarted.
    "rbds_weather_mode": "next_rbds_rotation_tick",
    "rbds_amber_enabled": "next_rbds_rotation_tick",
    "alerts_confirmed_at": "next_weather_ingest_cycle",
    "timed_reminders_enabled": "next_weather_ingest_cycle",
    "timed_reminder_interval_minutes": "next_weather_ingest_cycle",
    "critical_override_enabled": "next_weather_ingest_cycle",
    "nws_forecast_office": "next_forecast_cycle",
    "nws_forecast_grid_x": "next_forecast_cycle",
    "nws_forecast_grid_y": "next_forecast_cycle",
    "nws_cloud_stations": "next_weather_ingest_cycle",
    "voice_schedule": "next_voice_schedule_evaluation",
    "notify_email": "next_weather_notification_attempt",
    "alert_sound_enabled": "next_alert_beep_evaluation",
    "alert_sound_cart": "next_alert_beep_evaluation",
    "alert_sound_interval_seconds": "next_alert_beep_evaluation",
    # update_local_wx_data reads this through dump_weather_config at the
    # start of each weather-ingest one-shot; no service restart is needed.
    "alert_sound_trigger_events": "next_weather_ingest_cycle",
    "alert_confirmation_required": "next_weather_ingest_cycle",
    "alert_types_seeded": "next_weather_ingest_cycle",
    "observation_provider": "next_weather_ingest_cycle",
    "nws_observation_station": "next_weather_ingest_cycle",
    "observation_fallback_enabled": "next_weather_ingest_cycle",
    "nws_contact_email": "next_weather_ingest_cycle",
    **{field: "next_announcement" for field in (
        "spoken_station_name", "spoken_frequency", "spoken_locality", "spoken_fallback_locality",
        "time_of_day_greeting", "forecast_intro", "forecast_signoff", "forecast_include_conditions", "temperature_product_enabled",
        "conditions_product_enabled", "forecast_product_enabled", "identity_seeded")},
}
_WEATHER_PRIVATE_AUDIT_FIELDS = frozenset({"notify_email", "nws_contact_email"})

_AMBER_CONFIG_AUDIT_FIELDS = (
    "enabled", "ipaws_base_url", "event_codes", "same_codes",
    "poll_cadence_minutes", "include_instruction_in_forecast",
)
_AMBER_CONFIG_APPLY_MODES = {
    field: "next_amber_alert_poll" for field in _AMBER_CONFIG_AUDIT_FIELDS
}
_AMBER_PRIVATE_AUDIT_FIELDS = frozenset({"ipaws_base_url"})

_ALERT_EVENT_AUDIT_MAX_ITEMS = 20
_ALERT_EVENT_AUDIT_MAX_LENGTH = 120
# r0050: proves weather.diagnostics is genuinely reusable -- this page no
# longer maintains its own separate hardcoded file-presence list, it
# reads the same facts the weather_diagnostics management command does.
_WEATHER_DIAGNOSTIC_FILE_KEYS = [
    "weather_data_file:latest_weather.json",
    "weather_data_file:wind_history.json",
    "weather_data_file:smoothed_wind.json",
]


def _normalized_weather_alert_events(raw):
    """Return the effective case-insensitive event-name set when valid."""

    events = normalize_alert_sound_trigger_events(raw)
    if not isinstance(events, list) or not all(
        isinstance(event, str) for event in events
    ):
        return None
    unique = {}
    for event in events:
        event = event.strip()
        if not event:
            continue
        key = event.casefold()
        # Case variants are runtime-equivalent. Choose a deterministic display
        # spelling so duplicates cannot inflate the retained summary.
        unique[key] = min(event, unique.get(key, event))
    return [unique[key] for key in sorted(unique)]


def _weather_alert_event_audit_summary(raw):
    """Bound the unbounded JSON field without retaining arbitrary JSON."""

    events = _normalized_weather_alert_events(raw)
    if events is None:
        return {
            "count": None,
            "events": [],
            "truncated": True,
            "representation": "invalid_non_string_list_omitted",
        }
    retained = [
        event[:_ALERT_EVENT_AUDIT_MAX_LENGTH]
        for event in events[:_ALERT_EVENT_AUDIT_MAX_ITEMS]
    ]
    return {
        "count": len(events),
        "events": retained,
        "truncated": (
            len(events) > _ALERT_EVENT_AUDIT_MAX_ITEMS
            or any(len(event) > _ALERT_EVENT_AUDIT_MAX_LENGTH for event in events)
        ),
    }


def _alert_areas_audit_value(raw):
    """Named areas (at most 8 by validation); None means the home county alone."""

    if raw is None:
        return None
    codes, problems = nws_counties.validate_areas(raw)
    if problems:
        return {"count": None, "areas": [], "representation": "invalid_area_list_omitted"}
    return {"count": len(codes), "areas": [nws_counties.describe(code) for code in codes]}


def _voice_schedule_audit_value(raw):
    """Retain only the bounded validated schedule shape used by the form."""

    if (
        isinstance(raw, list)
        and len(raw) <= 24
        and all(
            isinstance(entry, (list, tuple))
            and len(entry) == 3
            and isinstance(entry[0], str)
            and len(entry[0]) <= 64
            and isinstance(entry[1], int)
            and isinstance(entry[2], int)
            for entry in raw
        )
    ):
        return [list(entry) for entry in raw]
    return {
        "entry_count": len(raw) if isinstance(raw, list) else None,
        "representation": "invalid_or_unbounded_schedule_omitted",
    }


def _weather_config_snapshot_values(obj, fields):
    comparison = {}
    audit = {}
    for field in fields:
        if field == "alert_sound_cart":
            comparison[field] = obj.alert_sound_cart_id
            audit[field] = {
                "id": obj.alert_sound_cart_id,
                "name": obj.alert_sound_cart.name if obj.alert_sound_cart_id else None,
            }
        elif field == "alert_sound_trigger_events":
            normalized = _normalized_weather_alert_events(
                obj.alert_sound_trigger_events
            )
            comparison[field] = (
                ("valid", tuple(event.casefold() for event in normalized))
                if normalized is not None
                else ("invalid", obj.alert_sound_trigger_events)
            )
            audit[field] = _weather_alert_event_audit_summary(
                obj.alert_sound_trigger_events
            )
        elif field == "nws_alert_areas":
            comparison[field] = obj.nws_alert_areas
            audit[field] = _alert_areas_audit_value(obj.nws_alert_areas)
        elif field == "alerts_confirmed_at":
            comparison[field] = obj.alerts_confirmed_at
            audit[field] = obj.alerts_confirmed_at.isoformat() if obj.alerts_confirmed_at else None
        elif field == "voice_schedule":
            comparison[field] = obj.voice_schedule
            audit[field] = _voice_schedule_audit_value(obj.voice_schedule)
        elif field == "nws_cloud_stations":
            stations = [
                station.strip()
                for station in obj.nws_cloud_stations.split(",")
                if station.strip()
            ]
            comparison[field] = stations
            audit[field] = stations
        elif field == "notify_email":
            comparison[field] = obj.notify_email
            audit[field] = None
        else:
            comparison[field] = getattr(obj, field)
            audit[field] = getattr(obj, field)
    return comparison, audit


def _weather_config_snapshot(obj, fields=_WEATHER_CONFIG_AUDIT_FIELDS):
    comparison, audit = _weather_config_snapshot_values(obj, fields)
    return {"pk": obj.pk, "comparison": comparison, "audit": audit}


def _persisted_weather_config_snapshot(
    obj, fields=_WEATHER_CONFIG_AUDIT_FIELDS
):
    if not getattr(obj, "pk", None):
        return None
    persisted = WeatherConfig.objects.select_related("alert_sound_cart").filter(
        pk=obj.pk
    ).first()
    return _weather_config_snapshot(persisted, fields) if persisted else None


def _normalized_code_list(raw, *, uppercase):
    codes = {
        code.strip().upper() if uppercase else code.strip()
        for code in (raw or "").split(",")
        if code.strip()
    }
    return sorted(codes)


def _amber_config_snapshot(obj):
    event_codes = _normalized_code_list(obj.event_codes, uppercase=True)
    same_codes = _normalized_code_list(obj.same_codes, uppercase=False)
    return {
        "pk": obj.pk,
        "comparison": {
            "enabled": obj.enabled,
            "ipaws_base_url": obj.ipaws_base_url,
            "event_codes": event_codes,
            "same_codes": same_codes,
            "poll_cadence_minutes": obj.poll_cadence_minutes,
            "include_instruction_in_forecast": obj.include_instruction_in_forecast,
        },
        "audit": {
            "enabled": obj.enabled,
            "ipaws_base_url": None,
            "event_codes": {"count": len(event_codes), "codes": event_codes},
            "same_codes": {"count": len(same_codes), "codes": same_codes},
            "poll_cadence_minutes": obj.poll_cadence_minutes,
            "include_instruction_in_forecast": obj.include_instruction_in_forecast,
        },
    }


def _persisted_amber_config_snapshot(obj):
    if not getattr(obj, "pk", None):
        return None
    persisted = AmberAlertConfig.objects.filter(pk=obj.pk).first()
    return _amber_config_snapshot(persisted) if persisted else None


def _audit_weather_config_change(
    *, request, action, before, after, fields, title, object_type,
    object_name, apply_modes, private_fields=(), change_source="django_admin",
):
    old_comparison = (before or {}).get("comparison", {})
    new_comparison = after["comparison"]
    changed_fields = (
        list(fields)
        if before is None
        else [
            field
            for field in fields
            if old_comparison[field] != new_comparison[field]
        ]
    )
    if not changed_fields:
        return

    private = frozenset(private_fields)
    changes = {
        field: {
            "old": before["audit"][field] if before is not None else None,
            "new": after["audit"][field],
        }
        for field in changed_fields
        if field not in private
    }
    emit_config_change_event(
        category="weather",
        title=title,
        action=action,
        object_type=object_type,
        object_id=after["pk"],
        object_name=object_name,
        changed_fields=changed_fields,
        changes=changes,
        redacted_fields=[field for field in changed_fields if field in private],
        request=request,
        change_source=change_source,
        apply_modes={field: apply_modes[field] for field in changed_fields},
        restart_required=False,
    )


def _warn_about_rotations(request, config):
    """A product that is off makes nothing new, but a slot still plays the audio already in the library."""
    for product in wx_products.PRODUCTS:
        used = wx_rotations.using(product) if getattr(config, product.setting) is False else []
        if used:
            messages.warning(request, f"{config._meta.get_field(product.setting).verbose_name} is off, but "
                                      f"{wx_rotations.sentence(product, used)}")


def _weather_schedule_reference_status():
    """The one place that decides whether the current Weather announcer
    schedule can be trusted to say a persona slot is safe to delete.
    Returns one of:

      ("missing_config", None)  -- no WeatherConfig row exists at all;
                                    nothing can reference any slot.
      ("malformed", None)       -- a WeatherConfig row exists but its
                                    stored voice_schedule cannot be
                                    interpreted (see voice_schedule.
                                    expand_to_hours()) -- deletion
                                    safety CANNOT be determined, so
                                    every caller here must fail closed
                                    (refuse deletion) rather than ever
                                    assuming "not referenced".
      ("ok", {slots...})        -- the schedule is well-formed; the set
                                    is every slot it currently
                                    references.

    Deliberately reuses voice_schedule.expand_to_hours() -- the SAME
    authority WeatherConfigForm's own validation uses -- rather than a
    separate raw scan, so "is this schedule interpretable at all" can
    never disagree between the two. Never touches WeatherConfig.load()
    -- a persona-admin action must not risk creating the WeatherConfig
    singleton just to check for references."""
    cfg = WeatherConfig.objects.filter(pk=1).first()
    if cfg is None:
        return "missing_config", None
    try:
        hour_to_slot = expand_to_hours(cfg.voice_schedule)
    except ScheduleError:
        return "malformed", None
    return "ok", set(hour_to_slot.values())


def _audit_amber_change(request, action, before, obj):
    _audit_weather_config_change(
        request=request,
        action=action,
        before=before,
        after=_amber_config_snapshot(obj),
        fields=_AMBER_CONFIG_AUDIT_FIELDS,
        title="AMBER alert configuration updated",
        object_type="weather.AmberAlertConfig",
        object_name="AMBER Alert Configuration",
        apply_modes=_AMBER_CONFIG_APPLY_MODES,
        private_fields=_AMBER_PRIVATE_AUDIT_FIELDS,
    )


@admin.register(WeatherVoicePersona)
class WeatherVoicePersonaAdmin(admin.ModelAdmin):
    """r0053 (Pass D): `slot` is treated as a stable identity once a
    persona exists -- WeatherConfig.voice_schedule references it by
    that exact string, so a casual rename would silently orphan
    whatever hours currently point at it (see get_readonly_fields()).
    A new persona may still choose any valid unique slot on creation.

    Deletion safety (r0053 review amendment): the built-in bulk
    `delete_selected` action is removed entirely (see get_actions) --
    it bypasses delete_view()'s own guard otherwise. Individual
    deletion stays available through delete_view(), which refuses (with
    a clear message) both a slot still referenced by the current
    schedule AND a schedule that cannot currently be interpreted at all
    (fail closed -- see _weather_schedule_reference_status(); an
    uninterpretable schedule is never treated as "references nothing")."""

    list_display = ["slot", "display_name", "full_name", "tts_voice"]
    search_fields = ["slot", "display_name", "full_name", "tts_voice__name"]
    autocomplete_fields = ["tts_voice"]

    def get_readonly_fields(self, request, obj=None):
        return ["slot"] if obj is not None else []

    def get_actions(self, request):
        # The documented way to remove ONE built-in action while
        # leaving the action framework (and any other action) intact --
        # `actions = None`/`[]` would also disable per-object deletion
        # semantics this admin doesn't otherwise touch.
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def delete_view(self, request, object_id, extra_context=None):
        obj = self.get_object(request, object_id)
        if obj is not None:
            status, referenced_slots = _weather_schedule_reference_status()
            if status == "malformed":
                self.message_user(
                    request,
                    "The current Weather announcer schedule could not be read (it is "
                    f'malformed) -- repair the announcer schedule on the Weather '
                    f'Configuration page first, then retry deleting "{obj.slot}".',
                    level=messages.ERROR,
                )
                return HttpResponseRedirect(reverse("admin:weather_weathervoicepersona_change", args=[object_id]))
            if status == "ok" and obj.slot in referenced_slots:
                self.message_user(
                    request,
                    f'"{obj.slot}" is still referenced by the current Weather announcer '
                    f"schedule -- reassign those hours to a different persona first, then delete it.",
                    level=messages.ERROR,
                )
                return HttpResponseRedirect(reverse("admin:weather_weathervoicepersona_change", args=[object_id]))
            # status == "missing_config", or "ok" and not referenced -- permitted.
        return super().delete_view(request, object_id, extra_context)


@admin.register(WeatherAlertType)
class WeatherAlertTypeAdmin(SortableAdminMixin, admin.ModelAdmin):
    """The station's NWS alert types in announcement priority order (drag to reorder)."""

    list_display = ["name", "announce", "reminder", "beep", "critical", "radiotext"]
    list_editable = ["announce", "reminder", "beep", "critical", "radiotext"]
    list_filter = ["announce", "reminder", "beep", "critical", "radiotext"]
    search_fields = ["name"]
    fields = ["name", "announce", "reminder", "beep", "critical", "radiotext"]

    def changelist_view(self, request, extra_context=None):
        alert_types.seed()
        extra_context = {**(extra_context or {}), "subtitle": (
            "Order is announcement priority, after the home county (see Critical hazards first under Weather "
            "Configuration). An NWS type that is not listed is announced and reminded if it is a Watch or "
            "Warning, and beeps if it matches the beep trigger list under Weather Configuration. RadioText: blank "
            "follows the default (Warnings that are announced or reminded); yes or no decides for that type.")}
        return super().changelist_view(request, extra_context)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        changed = list(form.changed_data) if change else ["name", "announce", "reminder", "beep", "critical", "radiotext"]
        emit_config_change_event(
            category="weather", title=f"Weather alert type {obj.name} {'updated' if change else 'added'}",
            action="update" if change else "create", object_type="weather.WeatherAlertType", object_id=obj.pk,
            object_name=obj.name, changed_fields=changed,
            changes={field: getattr(obj, field) for field in changed}, request=request,
            apply_modes={field: "next_weather_ingest_cycle" for field in changed},
        )

    def delete_model(self, request, obj):
        name, pk = obj.name, obj.pk
        super().delete_model(request, obj)
        emit_config_change_event(
            category="weather", title=f"Weather alert type {name} removed", action="delete",
            object_type="weather.WeatherAlertType", object_id=pk, object_name=name, changed_fields=["name"],
            changes={"name": name}, request=request, apply_modes={"name": "next_weather_ingest_cycle"},
        )


@admin.register(WeatherConfig)
class WeatherConfigAdmin(admin.ModelAdmin):
    """weather_env_link/weather_env_view (Phase 2, 2026-08-11): Weather
    data directory (WEATHER_DATA_DIR) is a separate, .env-backed setting
    -- surfaced here via a sub-page (isadoraair/env_admin.py's shared
    helper), not injected into this ModelAdmin's own save_model().

    r0053 (Pass D) adds two more of the same shape: announcer-personas/
    (a summary + links into WeatherVoicePersonaAdmin's own real add/
    change views -- never a second persona form) and nws-discovery/ (an
    explicit, operator-triggered NWS /points lookup -- see
    weather/nws_discovery.py). Both follow the same "no nested form
    inside WeatherConfig's own POST" shape weather_env_view already
    established."""

    form = WeatherConfigForm
    fieldsets = [
        ("Weather Setup Status", {
            "fields": ["setup_status"],
            "description": "Read-only snapshot from weather.diagnostics, generated fresh on "
                            "every page load -- reload the page to recheck. This panel never "
                            "changes anything; the ordinary form below is unaffected by it.",
        }),
        ("Alert Sources", {
            "fields": ["nws_alerts_enabled", "nws_source_status", "amber_alerts_enabled", "amber_source_status"],
            "description": "iWeather announces alerts from two independent sources. Either can be off, and trouble "
                            "with one does not stop the other. iWeather supplements the station's EAS equipment and "
                            "does not replace it.",
        }),
        ("Station and On-Air Identity", {
            "fields": ["spoken_station_name", "spoken_frequency", "spoken_locality", "time_of_day_greeting",
                       "forecast_intro", "forecast_signoff", "identity_preview", "station_lat", "station_lon"],
            "description": "How forecasts name the station, and where it is. The station's time zone is set once for "
                            "all of IsadoraAir under Station Time, and its legal name and call letters under "
                            "Station Info.",
        }),
        ("Observation Source", {
            "fields": ["observation_provider", "nws_observation_station", "observation_fallback_enabled",
                       "spoken_fallback_locality", "observation_summary"],
            "description": "Where the current temperature, humidity and wind come from. Forecasts and NWS alerts do "
                            "not depend on this: they work without any observations. Readings of two sources are "
                            "never mixed.",
        }),
        ("Forecast", {
            "fields": ["nws_summary", "nws_contact_email", "forecast_include_conditions"],
            "description": "The manual office/grid/alert-zone values below (Advanced Weather "
                            "Settings) are what weather_ingest actually reads. Discovery here "
                            "only assists filling them in from your station's coordinates -- it "
                            "never runs automatically and never saves without an explicit Apply.",
        }),
        ("NWS Alerts", {
            "fields": ["alert_areas_summary", "nws_alert_zone", "additional_alert_areas", "confirm_alert_areas",
                       "critical_override_enabled", "alert_types_link", "timed_reminders_enabled",
                       "timed_reminder_interval_minutes"],
            "description": "The areas whose NWS watches, warnings and advisories this station follows, and how "
                            "they are announced. A change takes effect at the next alert poll, within about 5 "
                            "minutes. AMBER alerts have their own six-digit SAME area codes and are not changed "
                            "here.",
        }),
        ("Alert Beep", {
            "fields": ["alert_sound_enabled", "alert_sound_cart", "alert_sound_interval_minutes",
                       "alert_sound_trigger_events_text"],
            "description": "The repeating sonar/ping Weather Alert Beep -- fires the selected "
                            "FX Cart while a qualifying NWS event remains active, through "
                            "IsadoraAir's normal FX/program bus, present on air and in studio/"
                            "remote-DJ monitoring, same as any other cart fire. This is "
                            "completely separate from the generated spoken Weather (WxAlert) "
                            "and AMBER-family statements -- those have their own independent "
                            "selection rules and are unaffected by the trigger list below. The "
                            "cart's own filepath, gain, and retrigger mode are set on the FX "
                            "Cart itself (Library -> FX Carts), not here.",
        }),
        ("Announcer Voices", {
            "fields": ["announcer_summary", "voice_schedule"],
            "description": "Click an hour to assign the announcer on duty for that hour, "
                            "station-local time.",
        }),
        ("Audio Products", {
            "fields": ["temperature_product_enabled", "conditions_product_enabled", "forecast_product_enabled"],
            "description": "Which routine announcements this station makes. Each also needs its timer on this "
                            "computer (see the iWeather provisioning documentation). IMPORTANT: turning one off "
                            "stops making new audio, but the last recording stays in the library and keeps airing, "
                            "more and more out of date, until you also take its category (WxTemp, WxObs or "
                            "WxForecast) out of your rotations and playlists.",
        }),
        ("Forecast Music Bed", {
            "fields": ["forecast_music_bed_enabled", "forecast_music_bed_path", "forecast_music_bed_gain_db",
                       "forecast_regeneration"],
            "description": "Music under the two forecast recordings, mixed in when each is made: it starts one second "
                            "before the voice and fades out over three seconds after it. The temperature, NWS and "
                            "AMBER alerts and beeps never get one. If the file cannot be used, the forecast goes out "
                            "as voice only and Weather Setup Status says why.",
        }),
        ("Notifications", {
            "fields": ["notify_email"],
        }),
        ("Weather RadioText (RBDS)", {
            "fields": ["rbds_weather_mode", "rbds_amber_enabled", "rbds_radiotext_status"],
            "description": "Current conditions, replaced by the eligible alerts while there are any, as RadioText "
                            "on the RBDS rotation. Choose Combined, then add an RT Rotation Message with Source "
                            "Type iWeather (RBDS) for where it goes in the rotation and how long it stays. Which "
                            "alert types qualify is the RadioText column of Weather Alert Types. Existing RBDS "
                            "messages are never changed from here.",
        }),
        ("Weather data storage", {
            "fields": ["weather_env_link"],
            "description": "Where GW3000/Ecowitt weather JSON files land -- stored in "
                            ".env, not this database record.",
        }),
        ("Advanced Weather Settings", {
            "fields": ["sun_alt_threshold_deg", "nws_forecast_office",
                       "nws_forecast_grid_x", "nws_forecast_grid_y", "nws_cloud_stations"],
            "classes": ["collapse"],
            "description": "Manual overrides -- fully editable by hand at any time. Forecast's "
                            "discovery action can fill the home county and nws_forecast_office/"
                            "nws_forecast_grid_x/nws_forecast_grid_y in for you, but never "
                            "touches sun_alt_threshold_deg or nws_cloud_stations (METAR station "
                            "selection stays entirely operator-controlled). The cloud stations give the sky "
                            "condition for a local weather station, which cannot see it.",
        }),
    ]
    readonly_fields = ["setup_status", "forecast_regeneration", "rbds_radiotext_status", "nws_source_status", "amber_source_status", "identity_preview", "observation_summary", "announcer_summary", "nws_summary", "alert_areas_summary",
                       "alert_types_link", "weather_env_link"]
    autocomplete_fields = ["alert_sound_cart"]

    def get_fieldsets(self, request, obj=None):
        """The confirmation checkbox is shown only on a new station whose alert areas are not yet confirmed."""
        alert_types.seed()
        if identity.seed() and obj is not None:
            obj.refresh_from_db()
        gated = obj is not None and obj.alert_areas_unconfirmed
        return [(name, {**options, "fields": [f for f in options["fields"] if gated or f != "confirm_alert_areas"]})
                for name, options in self.fieldsets]

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        if not request.user.has_perm("weather.change_amberalertconfig") and "amber_alerts_enabled" in form.base_fields:
            form.base_fields = dict(form.base_fields)
            form.base_fields["amber_alerts_enabled"] = copy.copy(form.base_fields["amber_alerts_enabled"])
            form.base_fields["amber_alerts_enabled"].disabled = True
        return form

    def _source_status(self, keys):
        facts = get_weather_diagnostics()
        found = [facts.get(key) for key in keys]
        return format_html_join("", "<div>{}</div>", ((fact.summary,) for fact in found if fact is not None))

    @admin.display(description="NWS status")
    def nws_source_status(self, obj):
        return self._source_status(("nws_alert_coverage", "watch_warnings"))

    @admin.display(description="AMBER status")
    def amber_source_status(self, obj):
        config = AmberAlertConfig.objects.filter(pk=1).first() or AmberAlertConfig.load()
        return format_html(
            '{}<p><a href="{}">AMBER event codes, SAME area codes and wording</a></p>',
            self._source_status(("amber_alerts_config", "amber_alerts_data")),
            reverse("admin:weather_amberalertconfig_change", args=[config.pk]))

    def has_add_permission(self, request):
        return not WeatherConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = WeatherConfig.load()
        return HttpResponseRedirect(
            reverse("admin:weather_weatherconfig_change", args=[obj.pk])
        )

    def save_model(self, request, obj, form, change):
        before = _persisted_weather_config_snapshot(obj) if change else None
        super().save_model(request, obj, form, change)
        _audit_weather_config_change(
            request=request,
            action="update" if change else "create",
            before=before,
            after=_weather_config_snapshot(obj),
            fields=_WEATHER_CONFIG_AUDIT_FIELDS,
            title="Weather configuration updated",
            object_type="weather.WeatherConfig",
            object_name="Weather Configuration",
            apply_modes=_WEATHER_CONFIG_APPLY_MODES,
            private_fields=_WEATHER_PRIVATE_AUDIT_FIELDS,
        )
        self._save_amber_switch(request, form)
        _warn_about_rotations(request, obj)

    def _save_amber_switch(self, request, form):
        """The AMBER switch is stored only in AmberAlertConfig; this page is a second place to set it."""
        enabled = getattr(form, "cleaned_data", {}).get("amber_alerts_enabled")
        if (enabled is None or enabled == form.amber_was_enabled
                or not request.user.has_perm("weather.change_amberalertconfig")):
            return
        config = AmberAlertConfig.load()
        before = _persisted_amber_config_snapshot(config)
        config.enabled = enabled
        config.save(update_fields=["enabled"])
        _audit_amber_change(request, "update", before, config)

    @admin.display(description="")
    def setup_status(self, obj):
        """Pass C: the whole panel is rendered by weather.setup_status
        from a single, fresh get_weather_diagnostics() call -- this
        method itself does no ORM/filesystem inspection of its own (see
        that module's own docstring). `obj` is intentionally unused:
        the diagnostics snapshot reads WeatherConfig/AmberAlertConfig
        directly, so this renders identically on the add form (before
        a row exists) and the change form."""
        return render_setup_status()

    @admin.display(description="Configured announcers")
    def announcer_summary(self, obj):
        """A plain directory of existing personas plus a link into the
        real announcer-personas/ subpage -- never a second copy of
        WeatherVoicePersonaAdmin's own add/change form."""
        personas = list(WeatherVoicePersona.objects.select_related("tts_voice").order_by("slot"))
        manage_url = reverse("admin:weather_weatherconfig_announcer_personas")
        if not personas:
            body = format_html('<p style="color:#888;">No Weather Voice Personas exist yet.</p>')
        else:
            items = format_html_join(
                "", "<li>{} ({}): {}</li>",
                (
                    (
                        p.display_name or p.full_name or p.slot,
                        p.slot,
                        p.tts_voice.name if p.tts_voice_id else "no logical voice selected",
                    )
                    for p in personas
                ),
            )
            body = format_html("<ul>{}</ul>", items)
        return format_html('{}<p><a class="button" href="{}">Manage Weather Announcers</a></p>', body, manage_url)

    @admin.display(description="How it sounds")
    def identity_preview(self, obj):
        """The saved identity around a forecast, for the announcer on duty now."""
        if obj is None or obj.pk is None:
            return "(save the configuration first)"
        from django.utils import timezone

        from isadoraair import wx_announcement

        hour, voice = timezone.localtime().hour, {"name": "(announcer)", "signoff": "(announcer's signoff)"}
        try:
            persona = WeatherVoicePersona.objects.filter(slot=expand_to_hours(obj.voice_schedule)[hour]).first()
        except ScheduleError:
            persona = None
        if persona is not None:
            voice = {"name": persona.display_name or persona.full_name or persona.slot, "signoff": persona.signoff}
        saved = obj.spoken_identity()
        place = f"Currently in {obj.spoken_locality} it's" if obj.spoken_locality else "Currently it's"
        words = (wx_announcement.opening(saved, voice, hour), f"{place} \N{HORIZONTAL ELLIPSIS}",
                 wx_announcement.closing(saved, voice, hour))
        return format_html("<p>{}</p>", " ".join(part for part in words if part))

    @admin.display(description="In use now")
    def observation_summary(self, obj):
        if obj is None or obj.pk is None:
            return "(save the configuration first)"
        fact = get_weather_diagnostics().get("observation_source")
        return format_html(
            '<p>{}</p><p><a class="button" href="{}">Find or check an NWS station</a> '
            '<span style="color:#888;font-size:0.85em;">Asks api.weather.gov only when you press a button '
            "there.</span></p>",
            fact.summary if fact else "", reverse("admin:weather_weatherconfig_nws_stations"))

    @admin.display(description="NWS setup")
    def nws_summary(self, obj):
        if obj is None or obj.pk is None:
            return "(save the configuration first)"
        discovery_url = reverse("admin:weather_weatherconfig_nws_discovery")
        return format_html(
            "<p>Forecast office/grid: <strong>{} {},{}</strong><br>"
            "Alert {}: <strong>{}</strong></p>"
            '<p><a class="button" href="{}">Discover / Validate from Station Location</a> '
            '<span style="color:#888;font-size:0.85em;">Calls api.weather.gov only when you '
            "click this -- never on an ordinary page load, and never saves without an "
            "explicit Apply.</span></p>",
            obj.nws_forecast_office, obj.nws_forecast_grid_x, obj.nws_forecast_grid_y,
            *(("county UGC", obj.nws_alert_zone) if obj.nws_alert_areas is None
              else ("areas", ", ".join(obj.alert_coverage()[0]) or "not usable, see below")),
            discovery_url,
        )

    @admin.display(description="Monitored now")
    def alert_areas_summary(self, obj):
        """The saved setting with names, from the shipped catalogues (no network request), and whether automatic
        alerts are on. Weather Setup Status says what was last polled."""
        if obj is None or obj.pk is None:
            return "(save the configuration first)"
        codes, source, problems = obj.alert_coverage()
        if not obj.nws_alerts_enabled:
            gate = format_html('<p class="errornote">NWS alerts are turned off (Alert Sources, above). They are '
                               'polled, but nothing is announced, reminded, beeped or sent as alert text.</p>')
        elif obj.alert_areas_unconfirmed:
            gate = format_html('<p class="errornote">Automatic alerts are off on this new station until the alert '
                               'areas are confirmed below. Alerts are polled and shown in Weather Setup Status, but '
                               'nothing is announced, reminded, beeped or sent as alert text.</p>')
        else:
            gate = format_html("<p>Automatic alerts are on{}.</p>", format_html(
                " (confirmed {})", obj.alerts_confirmed_at.strftime("%Y-%m-%d %H:%M")) if obj.alerts_confirmed_at
                else "")
        if problems:
            return format_html('{}<p class="errornote">Not usable, so NWS alerts are not polled: {}</p>', gate,
                               " ".join(problems))
        listing = format_html("<ul>{}</ul>", format_html_join(
            "", "<li>{}{}</li>", ((nws_counties.describe(code), " -- home county" if i == 0 else "")
                                  for i, code in enumerate(codes))))
        note = ""
        if source == "legacy" and nws_counties.is_forecast_zone(codes[0]):
            note = format_html("<p>{}</p>", "The home area is a forecast-zone code: tornado and severe "
                                            "thunderstorm warnings and watches are left out. Choose the county.")
        return format_html("{}{}{}", gate, listing, note)

    @admin.display(description="Alert types")
    def alert_types_link(self, obj):
        return format_html('<a href="{}">Which alert types are announced, reminded and beeped, and their order</a>',
                           reverse("admin:weather_weatheralerttype_changelist"))

    change_form_template = "admin/weather/weatherconfig/change_form.html"

    @admin.display(description="What it sends now")
    def rbds_radiotext_status(self, obj):
        from weather import rbds_source
        facts = get_weather_diagnostics()
        fact = facts.get("rbds_weather_radiotext")
        preview = rbds_source.preview()
        arrangement = {"combined": "Combined weather RadioText (this page)",
                       "split": "The existing separate temperature and wind messages",
                       "off": "Nothing from this page"}[preview["mode"]]
        lines = format_html_join(
            "", "<li><code>{}</code> <small>({} characters)</small></li>",
            ((line, len(line)) for line in preview["lines"])) if preview["lines"] else format_html(
            "<li><em>Nothing to say right now (no current observation and no eligible alert), so the message "
            "would be skipped.</em></li>")
        sources = format_html_join(
            ", ", "{}: {}", (({"nws": "NWS alerts", "amber": "AMBER alerts"}[name], state)
                              for name, state in preview["sources"].items()))
        notes = format_html_join("", "<li>{}</li>", ((p,) for p in preview["problems"]))
        return format_html(
            "<div><strong>Arrangement:</strong> {}</div><div><strong>Preview</strong> (what Combined would send "
            "now{}):<ul>{}</ul></div><div><strong>Alert sources:</strong> {}</div>{}{}",
            arrangement, "" if preview["mode"] == "combined" else "; it is not selected", lines,
            sources or "not read",
            format_html("<ul>{}</ul>", notes) if preview["problems"] else "",
            format_html("<div><strong>Check:</strong> {}</div>", fact.summary) if fact is not None else "")

    @admin.display(description="Regenerate now")
    def forecast_regeneration(self, obj):
        if obj is None or obj.pk is None:
            return "(save the configuration first)"
        rows = format_html_join(
            "", '<div class="wx-regenerate" data-url="{}" style="margin-bottom:.5rem">'
                '<button type="button" class="button">{}</button> <span role="status"></span></div>',
            ((reverse("admin:weather_weatherconfig_regenerate", args=[mode]), button)
             for mode, button in (("1day", "Regenerate Short Forecast"), ("3day", "Regenerate Three-Day Forecast"))))
        return format_html(
            '{}<p>Renders and publishes the recording again with the <strong>saved</strong> settings, '
            "with or without a music bed. It does not put anything on air.</p>", rows)

    def regenerate_view(self, request, mode):
        """POST starts a regeneration of one forecast; GET says how the last one is doing."""
        from django.http import JsonResponse
        from weather import forecast_regeneration

        if not self.has_change_permission(request):
            return JsonResponse({"error": "You do not have permission to regenerate forecasts."}, status=403)
        if mode not in forecast_regeneration.MODES:
            return JsonResponse({"error": "No such forecast."}, status=404)
        if request.method == "GET":
            return JsonResponse(forecast_regeneration.status(mode))
        if request.method != "POST":
            return JsonResponse({"error": "Use GET or POST."}, status=405)
        try:
            return JsonResponse(forecast_regeneration.launch(mode, username=request.user.get_username()), status=202)
        except forecast_regeneration.Refused as exc:
            return JsonResponse({"error": exc.message}, status=exc.status)

    def music_bed_browse_view(self, request):
        """Read-only directory listing for choosing the music bed (the FX Cart picker's own boundaries)."""
        from django.http import JsonResponse
        from library.services import fx_cart_browser as browser

        if not self.has_change_permission(request):
            return JsonResponse({"error": "You do not have permission to choose the music bed."}, status=403)
        return browser.browse_response(request)

    def music_bed_upload_view(self, request):
        """POST one audio file: stored in the station's music bed folder, never in the library.  Returns the path to
        fill in; the choice is saved with the rest of the form."""
        from django.http import JsonResponse
        from weather import music_bed_files

        if not self.has_change_permission(request):
            return JsonResponse({"error": "You do not have permission to upload a music bed."}, status=403)
        if request.method != "POST":
            return JsonResponse({"error": "Use POST."}, status=405)
        upload = request.FILES.get("file")
        if upload is None:
            return JsonResponse({"error": "No file was sent."}, status=400)
        try:
            stored = music_bed_files.store(upload)
        except music_bed_files.Refused as exc:
            return JsonResponse({"error": exc.message}, status=exc.status)
        logging.getLogger(__name__).info(
            "Music bed %s (%d bytes, %.1f s) uploaded by %s.", stored["path"], stored["size_bytes"],
            stored["duration_seconds"], request.user.get_username())
        return JsonResponse({"ok": True, **stored})

    def get_urls(self):
        return [
            path(
                "music-bed-upload/",
                self.admin_site.admin_view(self.music_bed_upload_view),
                name="weather_weatherconfig_music_bed_upload",
            ),
            path(
                "music-bed-browse/",
                self.admin_site.admin_view(self.music_bed_browse_view),
                name="weather_weatherconfig_music_bed_browse",
            ),
            path(
                "regenerate-forecast/<str:mode>/",
                self.admin_site.admin_view(self.regenerate_view),
                name="weather_weatherconfig_regenerate",
            ),
            path(
                "weather-data-settings/",
                self.admin_site.admin_view(self.weather_env_view),
                name="weather_weatherconfig_weather_env",
            ),
            path(
                "announcer-personas/",
                self.admin_site.admin_view(self.announcer_personas_view),
                name="weather_weatherconfig_announcer_personas",
            ),
            path(
                "nws-discovery/",
                self.admin_site.admin_view(self.nws_discovery_view),
                name="weather_weatherconfig_nws_discovery",
            ),
            path(
                "nws-stations/",
                self.admin_site.admin_view(self.nws_stations_view),
                name="weather_weatherconfig_nws_stations",
            ),
            *super().get_urls(),
        ]

    @admin.display(description="Weather data storage")
    def weather_env_link(self, obj):
        if obj is None or obj.pk is None:
            return "(save the configuration first)"
        url = reverse("admin:weather_weatherconfig_weather_env")
        try:
            saved = env_config.read_managed_values(_WEATHER_ENV_KEYS)
            path_value = saved["WEATHER_DATA_DIR"].display_value or "(not set)"
        except env_config.EnvConfigError:
            path_value = "(could not read .env)"
        return format_html(
            "<p>Weather data path: <code>{}</code><br>"
            '<span style="color:#888;font-size:0.85em;">Status: see Weather Setup Status above.</span></p>'
            '<p><a class="button" href="{}">Edit weather data storage</a></p>',
            path_value, url,
        )

    # ---------------------------------
    # announcer-personas/ -- summary + links into the real
    # WeatherVoicePersonaAdmin add/change/delete views. This view itself
    # never edits a persona; it only reads for display.
    # ---------------------------------

    def announcer_personas_view(self, request):
        obj = WeatherConfig.load()
        change_url = reverse("admin:weather_weatherconfig_change", args=[obj.pk])
        status, referenced_slots = _weather_schedule_reference_status()
        personas = []
        for p in WeatherVoicePersona.objects.select_related("tts_voice").order_by("slot"):
            # Fail closed here too: a malformed schedule means "cannot
            # confirm this is safe to delete", displayed the same as an
            # actually-referenced slot -- never treated as unreferenced.
            blocked = status == "malformed" or (status == "ok" and p.slot in referenced_slots)
            personas.append({
                "slot": p.slot,
                "display_name": p.display_name,
                "full_name": p.full_name,
                "tts_voice_name": p.tts_voice.name if p.tts_voice_id else None,
                "tts_voice_enabled": p.tts_voice.enabled if p.tts_voice_id else None,
                "referenced": blocked,
                "change_url": reverse("admin:weather_weathervoicepersona_change", args=[p.pk]),
                "delete_url": reverse("admin:weather_weathervoicepersona_delete", args=[p.pk]),
            })
        context = {
            **self.admin_site.each_context(request),
            "title": "Manage Weather Announcers",
            "opts": self.model._meta,
            "change_url": change_url,
            "personas": personas,
            "add_url": reverse("admin:weather_weathervoicepersona_add"),
        }
        return TemplateResponse(request, "admin/weather/announcer_personas.html", context)

    # ---------------------------------
    # nws-discovery/ -- explicit operator action only. GET never
    # contacts NWS; POST action=discover does (and does not save);
    # POST action=apply saves ONLY the 4 fields discovery covers, from
    # values carried in this same request's hidden fields (never a
    # second live lookup).
    # ---------------------------------

    def nws_discovery_view(self, request):
        # r0053 review amendment: admin_site.admin_view() (wrapping this
        # in get_urls()) only establishes "is this an authenticated
        # staff user", the same as any other admin page -- it is NOT a
        # substitute for this specific model's own change permission.
        # Viewing requires view-or-change (Django's own default
        # has_view_permission semantics); any POST that can trigger a
        # real NWS call or write WeatherConfig requires change.
        if not self.has_view_permission(request):
            raise PermissionDenied
        obj = WeatherConfig.load()
        change_url = reverse("admin:weather_weatherconfig_change", args=[obj.pk])
        discovery_url = reverse("admin:weather_weatherconfig_nws_discovery")
        discovered = None
        discovery_error = None

        if request.method == "POST":
            if not self.has_change_permission(request):
                raise PermissionDenied
            action = request.POST.get("action")
            if action == "discover":
                try:
                    discovered = fetch_nws_point(obj.station_lat, obj.station_lon, user_agent=wx_station_config.user_agent(obj.nws_contact_email))
                except NWSDiscoveryError as exc:
                    discovery_error = str(exc)
            elif action == "apply":
                # Validate BEFORE touching `obj` for real -- these are
                # hidden POST values (carrying an already-reviewed
                # discovery result forward, so Apply never needs a
                # second live NWS call), and must cross the same
                # validation boundary the ordinary WeatherConfigForm
                # save would, not bypass it. full_clean() converts an
                # overlong/malformed value into a caught
                # ValidationError instead of a DB-level exception.
                before = _persisted_weather_config_snapshot(
                    obj, fields=_NWS_APPLY_FIELDS
                )
                office = (request.POST.get("grid_id") or "").strip()
                county_ugc = (request.POST.get("county_ugc") or "").strip().upper()
                try:
                    grid_x = int((request.POST.get("grid_x") or "").strip())
                except (TypeError, ValueError):
                    grid_x = None
                try:
                    grid_y = int((request.POST.get("grid_y") or "").strip())
                except (TypeError, ValueError):
                    grid_y = None

                obj.nws_forecast_office = office
                obj.nws_forecast_grid_x = grid_x
                obj.nws_forecast_grid_y = grid_y
                obj.nws_alert_zone = county_ugc

                problems = []
                kept_home = None
                _code, problem = nws_counties.normalize_legacy_code(county_ugc)
                if problem:
                    problems.append(problem)
                elif obj.nws_alert_areas is not None:
                    # Saved areas are the operator's: the discovered county becomes the home county, and the
                    # previous home county stays as an additional area; nothing is dropped.
                    codes, problems = nws_counties.validate_areas(obj.nws_alert_areas)
                    if not problems and codes[0] != county_ugc:
                        kept_home = codes[0]
                        codes, problems = nws_counties.validate_areas([county_ugc, *codes])
                    if not problems:
                        obj.nws_alert_areas = codes
                exclude_fields = [f.name for f in WeatherConfig._meta.fields if f.name not in _NWS_APPLY_FIELDS]
                try:
                    obj.full_clean(exclude=exclude_fields)
                except ValidationError as exc:
                    for field, errs in exc.message_dict.items():
                        problems.extend(f"{field}: {e}" for e in errs)
                # No additional zero-rejection here: NWS's own /points
                # schema declares gridX/gridY as "integer, minimum 0" --
                # zero is a legitimate coordinate, not a sentinel for
                # "missing". PositiveIntegerField's own validator (via
                # full_clean() above) already establishes the correct
                # >= 0 boundary; negative/non-numeric/null values are
                # caught there (non-numeric/null were already coerced to
                # None above, which full_clean rejects as required).

                if problems:
                    self.message_user(
                        request,
                        "Discovered values failed validation -- nothing changed: " + "; ".join(problems),
                        level=messages.ERROR,
                    )
                    return HttpResponseRedirect(discovery_url)

                obj.save(update_fields=_NWS_APPLY_FIELDS)
                _audit_weather_config_change(
                    request=request,
                    action="update",
                    before=before,
                    after=_weather_config_snapshot(obj, fields=_NWS_APPLY_FIELDS),
                    fields=_NWS_APPLY_FIELDS,
                    title="Weather NWS configuration updated",
                    object_type="weather.WeatherConfig",
                    object_name="Weather Configuration",
                    apply_modes=_WEATHER_CONFIG_APPLY_MODES,
                    change_source="weather_nws_discovery_apply",
                )
                self.message_user(
                    request,
                    f"Applied discovered NWS values: office {office}, grid {grid_x},{grid_y}, "
                    f"home county {county_ugc}."
                    + (f" The previous home county {nws_counties.describe(kept_home)} is kept as an additional "
                       "alert area." if kept_home
                       else " The other alert areas are unchanged." if obj.nws_alert_areas is not None else ""),
                )
                return HttpResponseRedirect(change_url)

        context = {
            **self.admin_site.each_context(request),
            "title": "NWS Setup Discovery",
            "opts": self.model._meta,
            "change_url": change_url,
            "discovery_url": discovery_url,
            "station_lat": obj.station_lat,
            "station_lon": obj.station_lon,
            "current": {
                "office": obj.nws_forecast_office,
                "grid_x": obj.nws_forecast_grid_x,
                "grid_y": obj.nws_forecast_grid_y,
                "alert_zone": obj.nws_alert_zone,
                "alert_areas": (None if obj.nws_alert_areas is None
                                else [nws_counties.describe(c) for c in obj.alert_coverage()[0]]),
            },
            "discovered": discovered,
            "discovery_error": discovery_error,
        }
        return TemplateResponse(request, "admin/weather/nws_discovery.html", context)

    # ---------------------------------
    # nws-stations/ -- find nearby NWS observation stations, or check one.
    # GET never contacts the NWS. Only "use" saves, and only the station
    # identifier the operator picked: a configured station is never replaced
    # by a discovered one, and choosing a station does not choose the source.
    # ---------------------------------

    def nws_stations_view(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        obj = WeatherConfig.load()
        change_url = reverse("admin:weather_weatherconfig_change", args=[obj.pk])
        stations = checked = error = None
        if request.method == "POST":
            if not self.has_change_permission(request):
                raise PermissionDenied
            action, wanted = request.POST.get("action"), request.POST.get("station", "")
            try:
                if action == "find":
                    stations = fetch_nearby_stations(obj.nws_forecast_office, obj.nws_forecast_grid_x,
                                                     obj.nws_forecast_grid_y, user_agent=wx_station_config.user_agent(obj.nws_contact_email))
                elif action == "check":
                    checked = fetch_station(wanted, user_agent=wx_station_config.user_agent(obj.nws_contact_email))
                elif action == "use":
                    code, error = wx_observations.normalize_station_id(wanted)
                    if code and not error:
                        fields = ["nws_observation_station"]
                        before = _persisted_weather_config_snapshot(obj, fields=fields)
                        obj.nws_observation_station = code
                        obj.save(update_fields=fields)
                        _audit_weather_config_change(
                            request=request, action="update", before=before,
                            after=_weather_config_snapshot(obj, fields=fields), fields=fields,
                            title="Weather observation station updated", object_type="weather.WeatherConfig",
                            object_name="Weather Configuration", apply_modes=_WEATHER_CONFIG_APPLY_MODES,
                            change_source="weather_nws_station_choice",
                        )
                        self.message_user(
                            request, f"The NWS observation station is now {code}."
                            + ("" if obj.observation_provider == wx_observations.NWS
                               or obj.observation_fallback_enabled else
                               " It is used once it is the observation source, or the gateway's fallback."))
                        return HttpResponseRedirect(change_url)
            except NWSDiscoveryError as exc:
                error = str(exc)
        return TemplateResponse(request, "admin/weather/nws_stations.html", {
            **self.admin_site.each_context(request), "title": "NWS Observation Station", "opts": self.model._meta,
            "change_url": change_url, "configured": obj.nws_observation_station, "stations": stations,
            "checked": checked, "error": error, "wanted": request.POST.get("station", "")[:20],
            "grid": f"{obj.nws_forecast_office} {obj.nws_forecast_grid_x},{obj.nws_forecast_grid_y}",
        })

    def weather_env_view(self, request):
        obj = WeatherConfig.load()
        change_url = reverse("admin:weather_weatherconfig_change", args=[obj.pk])
        if request.method == "POST":
            self._handle_weather_env_post(request)
            return HttpResponseRedirect(reverse("admin:weather_weatherconfig_weather_env"))

        notices = [{
            "level": "info",
            "text": (
                "The in-tree weather_ingest jobs read this authoritative setting through "
                "the dump_weather_config management-command bridge on every new job. A "
                "saved path therefore takes effect for the next invocation; move existing "
                "shared files before jobs resume, and restart the web service for Django's "
                "long-running process."
            ),
        }]
        try:
            saved = env_config.read_managed_values(_WEATHER_ENV_KEYS)
            data_dir_value = saved["WEATHER_DATA_DIR"].display_value
        except env_config.EnvConfigError:
            data_dir_value = None
        if data_dir_value:
            snapshot = get_weather_diagnostics(data_dir=Path(data_dir_value))
            # r0051: a malformed-but-present file is physically here --
            # `exists` (structured filesystem evidence on the fact,
            # independent of `state`) is what settles that, so a parse
            # failure is never described as "Missing". State alone
            # decides only healthy-vs-not among files that DO exist.
            present = []
            unhealthy = []
            missing = []
            for key in _WEATHER_DIAGNOSTIC_FILE_KEYS:
                fact = snapshot.get(key)
                filename = key.split(":", 1)[1]
                exists = bool(fact and fact.evidence and fact.evidence.get("exists"))
                if fact and fact.state == "ready":
                    present.append(filename)
                elif exists:
                    unhealthy.append(filename)
                else:
                    missing.append(filename)
            status_text = f"Diagnostic files currently in the saved directory: {', '.join(present) if present else 'none yet'}."
            if unhealthy:
                status_text += f" Present but failed to parse (needs attention): {', '.join(unhealthy)}."
            if missing:
                status_text += f" Missing (optional -- not required to save this page): {', '.join(missing)}."
            notices.append({"level": "info", "text": status_text})

        context = env_admin.env_subform_context(
            request, _WEATHER_ENV_KEYS,
            title="Weather data storage", change_url=change_url,
            admin_site=self.admin_site, model=self.model,
            extra={"notices": notices},
        )
        return TemplateResponse(request, "admin/env_subform.html", context)

    def _handle_weather_env_post(self, request):
        values = {"WEATHER_DATA_DIR": request.POST.get("weather_data_dir", "").strip()}
        env_admin.handle_env_subform_post(
            request, self.message_user, values,
            audit_title="Weather environment configuration updated",
            audit_category="weather",
            dedupe_key="weather|env-updated",
            restart_check_keys=_WEATHER_ENV_KEYS,
        )


@admin.register(AmberAlertConfig)
class AmberAlertConfigAdmin(admin.ModelAdmin):
    fieldsets = [
        ("Master Switch", {
            "fields": ["enabled"],
            "description": "Part of iWeather: the same switch is under Alert Sources in Weather Configuration, "
                            "beside NWS alerts. OFF by default. Nothing polls, speaks, or inserts until this is on. "
                            "Read the CAP event-code and area-filter settings below before you flip it.",
        }),
        ("IPAWS Feed", {
            "fields": ["ipaws_base_url", "poll_cadence_minutes"],
        }),
        ("What to Include", {
            "fields": ["event_codes", "same_codes"],
            "description": "Event codes are CAP/SAME 3-letter mnemonics (BLU/CAE/MEP by default). "
                            "SAME area codes are 6-digit state+county FIPS -- 020000 for a whole "
                            "state, 020139 for Ottawa County KS specifically.",
        }),
        ("Speech Formatting", {
            "fields": ["include_instruction_in_forecast"],
            "description": "Unlike weather safety instructions, the 'instruction' field on "
                            "AMBER alerts is usually the tip-line phone number -- typically "
                            "worth repeating on every scheduled forecast, not just the urgent insert.",
        }),
    ]

    def has_add_permission(self, request):
        return not AmberAlertConfig.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = AmberAlertConfig.load()
        return HttpResponseRedirect(
            reverse("admin:weather_amberalertconfig_change", args=[obj.pk])
        )

    def save_model(self, request, obj, form, change):
        before = _persisted_amber_config_snapshot(obj) if change else None
        super().save_model(request, obj, form, change)
        _audit_amber_change(request, "update" if change else "create", before, obj)
