import json

from django.conf import settings
from django.core.management.base import BaseCommand

from isadoraair import wx_products, wx_station_config
from library.models import StationTimeConfig
from weather import alert_types, identity
from weather.models import (AmberAlertConfig, WeatherConfig, WeatherVoicePersona,
                            normalize_alert_sound_trigger_events)


class Command(BaseCommand):
    """Print WeatherConfig as JSON for the in-tree weather_ingest jobs.
    Their dedicated environment does not import Django, so this narrow
    management-command bridge is how they read admin-editable config."""

    help = "Dump WeatherConfig as JSON for the in-tree weather_ingest jobs."

    def handle(self, *args, **options):
        identity.seed()
        cfg = WeatherConfig.load()
        personas = {
            persona.slot: {
                "logical_voice": persona.tts_voice.name if persona.tts_voice_id else None,
                "display_name": persona.display_name,
                "full_name": persona.full_name,
                "signoff": persona.signoff,
            }
            for persona in WeatherVoicePersona.objects.select_related("tts_voice")
        }
        self.stdout.write(json.dumps({
            # Narrow config handoff for weather_ingest: expose this
            # one non-secret setting, never IsadoraAir's complete .env.
            "weather_data_dir": str(settings.WEATHER_DATA_DIR),
            "station_lat": cfg.station_lat,
            "station_lon": cfg.station_lon,
            "sun_alt_threshold_deg": cfg.sun_alt_threshold_deg,
            "nws_alert_zone": cfg.nws_alert_zone,
            # What is monitored, the home county first (a list; empty only when the setting is
            # unusable), and the stored setting itself (null = the home county alone). The poller
            # validates the stored setting again, so an unusable one is reported as such.
            "nws_alert_areas": cfg.alert_coverage()[0],
            "nws_alert_areas_configured": cfg.nws_alert_areas,
            # iWeather: False only on a new station whose alert areas are not yet confirmed --
            # alerts are then polled and recorded, but nothing is announced, reminded, beeped or
            # sent as alert text.
            "alerts_enabled": cfg.alerts_enabled,
            # The two sources' own switches. Off is authoritative at once for the spoken announcement and for
            # forecast wording, even before that source's next poll.
            "nws_alerts_enabled": cfg.nws_alerts_enabled,
            "amber_enabled": AmberAlertConfig.objects.filter(pk=1, enabled=True).exists(),
            "forecast_music_bed": {"enabled": cfg.forecast_music_bed_enabled, "path": cfg.forecast_music_bed_path,
                                   "gain_db": cfg.forecast_music_bed_gain_db},
            "alert_types": alert_types.as_list(),
            "critical_override_enabled": cfg.critical_override_enabled,
            "timed_reminders_enabled": cfg.timed_reminders_enabled,
            "timed_reminder_interval_minutes": cfg.timed_reminder_interval_minutes,
            "station_timezone": StationTimeConfig.load().timezone,
            "nws_forecast_office": cfg.nws_forecast_office,
            "nws_forecast_grid_x": cfg.nws_forecast_grid_x,
            "nws_forecast_grid_y": cfg.nws_forecast_grid_y,
            "nws_cloud_stations": [s.strip() for s in cfg.nws_cloud_stations.split(",") if s.strip()],
            # iWeather Release B. "" = an upgraded station that has not chosen (wx_observations.effective_provider).
            "observation_provider": cfg.observation_provider,
            "nws_observation_station": cfg.nws_observation_station,
            "observation_fallback_enabled": cfg.observation_fallback_enabled,
            # The application and, when the operator gave one, a contact, as the NWS asks. The station-local private
            # file is never read here.
            "nws_user_agent": wx_station_config.user_agent(cfg.nws_contact_email),
            "announcement": cfg.spoken_identity(),
            "audio_artist": identity.audio_artist(),
            # True, False, or null: an upgraded station that has not chosen, where the timers decide as before.
            "products": {product.key: getattr(cfg, product.setting) for product in wx_products.PRODUCTS},
            "voice_schedule": cfg.voice_schedule,
            "voice_personas": personas,
            "notify_email": cfg.notify_email,
            "alert_sound_enabled": cfg.alert_sound_enabled,
            "alert_sound_cart_id": cfg.alert_sound_cart_id,
            "alert_sound_interval_seconds": cfg.alert_sound_interval_seconds,
            # r0053: Weather Alert Beep qualifying-event list ONLY --
            # has no bearing on the spoken WxAlert/AMBER-family
            # statement pipelines, which have their own independent
            # selection rules (see weather_ingest/update_local_wx_
            # data.py's own event_triggers_alert_beep()). Always a real
            # list -- a stored NULL (the migration-compatibility state;
            # see normalize_alert_sound_trigger_events()) is resolved to
            # the four legacy defaults here so weather_ingest never
            # needs its own None-handling.
            "alert_sound_trigger_events": normalize_alert_sound_trigger_events(cfg.alert_sound_trigger_events),
        }))
