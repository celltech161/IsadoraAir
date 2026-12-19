"""Keep an upgraded station's spoken identity when the fixed wording became settings (iWeather Release B).

Until then every forecast said KOGR's locality, name and frequency.  KOGR must go on sounding the same without a
visit to the Admin, and no other station may inherit those words.  KOGR's configuration is recognised by the place
it forecasts for: the shipped starter home county together with the shipped starter forecast grid.  (A new
installation starts from the same place but is created with ``identity_seeded`` set, so it never gets the words.)
"""
from __future__ import annotations

from django.db import transaction

from .models import WeatherConfig

STARTER_PLACE = {"nws_alert_zone": "KSC143", "nws_forecast_office": "TOP", "nws_forecast_grid_x": 10,
                 "nws_forecast_grid_y": 53}
STARTER_IDENTITY = {"spoken_station_name": "Oak Grove Radio", "spoken_frequency": "ninety-eight point five",
                    "spoken_locality": "Minneapolis"}


def seed():
    """Fill in the identity once, on an upgraded station; afterwards it is the operator's."""
    config = WeatherConfig.load()
    if config.identity_seeded:
        return False
    with transaction.atomic():
        config = WeatherConfig.objects.select_for_update(of=("self",)).get(pk=config.pk)
        if config.identity_seeded:
            return False
        fields = ["identity_seeded"]
        if (all(getattr(config, name) == value for name, value in STARTER_PLACE.items())
                and not any(getattr(config, name) for name in STARTER_IDENTITY)):
            for name, value in STARTER_IDENTITY.items():
                setattr(config, name, value)
            fields += STARTER_IDENTITY
        config.identity_seeded = True
        config.save(update_fields=fields)
    return True


def audio_artist():
    """The artist tag of iWeather audio: the spoken name, else the station's central Station Info."""
    from library.models import StationInfo

    name = WeatherConfig.load().spoken_station_name.strip()
    if name:
        return name
    info = StationInfo.objects.filter(pk=1).first()
    return next((text.strip() for text in (info.stream_name, info.legal_name, info.call_letters) if text.strip()),
                "iWeather") if info else "iWeather"
