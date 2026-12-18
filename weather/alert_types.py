"""Fill in the station's Weather Alert Type list once, from its earlier settings."""
from __future__ import annotations

from django.db import transaction

from isadoraair import nws_alert_types

from .models import WeatherAlertType, WeatherConfig, normalize_alert_sound_trigger_events


def seed():
    """Create the list on first use; never again, so an operator's deletions and edits stay.  Returns the
    number of types created."""
    config = WeatherConfig.load()
    if config.alert_types_seeded:
        return 0
    with transaction.atomic():
        config = WeatherConfig.objects.select_for_update().get(pk=config.pk)
        if config.alert_types_seeded:
            return 0
        existing = set(WeatherAlertType.objects.values_list("name", flat=True))
        triggers = normalize_alert_sound_trigger_events(config.alert_sound_trigger_events)
        rows = [WeatherAlertType(**row) for row in nws_alert_types.seed_rows(triggers if isinstance(triggers, list)
                                                                              else [])
                if row["name"] not in existing]
        WeatherAlertType.objects.bulk_create(rows)
        config.alert_types_seeded = True
        config.save(update_fields=["alert_types_seeded"])
    return len(rows)


def as_list():
    """The list in priority order, as ``dump_weather_config`` hands it to weather_ingest."""
    seed()
    return [{"name": t.name, "announce": t.announce, "reminder": t.reminder, "beep": t.beep, "critical": t.critical}
            for t in WeatherAlertType.objects.order_by("position", "name")]
