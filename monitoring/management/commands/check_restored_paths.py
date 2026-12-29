"""Read-only: files and disks the station's settings name that this machine does not have."""
import os
from pathlib import Path

from django.apps import apps
from django.core.management.base import BaseCommand

FILES = (("library.FXCart", "filepath"), ("weather.WeatherConfig", "forecast_music_bed_path"),
         ("road_conditions.RoadConditionsConfiguration", "transition_sound_path"))
DISKS = (("aircheck.ManualAircheckConfig", "staging_mount"), ("aircheck.ManualAircheckConfig", "destination_mount"))
BY = {"UUID": "/dev/disk/by-uuid", "PARTUUID": "/dev/disk/by-partuuid"}


class Command(BaseCommand):
    help = __doc__

    def handle(self, *args, **options):
        found = 0
        for label, field in FILES + DISKS:
            for row in apps.get_model(label).objects.exclude(**{field: ""}).exclude(**{field: None}):
                value = getattr(row, field)
                kind, _, identity = value.partition("=")
                if (label, field) in DISKS:
                    present = kind in BY and (Path(BY[kind]) / identity).exists()
                else:
                    present = os.path.isfile(value)
                if not present:
                    found += 1
                    self.stdout.write(f"{label} {row.pk}, {field}: not on this machine: {value}")
        self.stdout.write(f"{found} to correct in Django Admin." if found else "All named files and disks are here.")
