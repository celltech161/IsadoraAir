from contextlib import ExitStack
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from aircheck.manual import maintenance, runtime, source, storage
from aircheck.manual.authority import Authority
from aircheck.manual.config import Config, Preset, RATES
from aircheck.manual.recorder import Recorder, boot_identity


class Command(BaseCommand):
    help = "Run the durable manual Aircheck service with its private local control socket."

    def add_arguments(self, parser):
        parser.add_argument("--enable", action="store_true", help="Explicit engineering opt-in")
        parser.add_argument("--station-rate", type=int, choices=RATES, required=True)
        parser.add_argument("--preset", choices=[preset.value for preset in Preset], default=Preset.HE_AAC_V2_64.value)
        parser.add_argument("--pre-roll", type=int, default=5)
        parser.add_argument("--post-roll", type=int, default=5)
        parser.add_argument("--staging", required=True, help="Existing directory on the configured persistent mount")
        parser.add_argument("--mount-source", required=True, help="Expected staging UUID=, PARTUUID=, or mount source")
        parser.add_argument("--destination", required=True, help="Existing permanent recording directory")
        parser.add_argument("--destination-mount", required=True, help="Expected destination UUID=, PARTUUID=, or source")
        parser.add_argument("--station-time-zone", default=settings.TIME_ZONE, help="Zone used in recording names")
        parser.add_argument("--register-library", action="store_true", help="Register normal recordings in the Library")
        parser.add_argument("--runtime-dir", required=True, help="Existing same-account 0700 runtime directory")

    def handle(self, *args, **opts):
        if not opts["enable"]:
            raise CommandError("manual recorder is disabled")
        try:
            config = Config(opts["station_rate"], Preset(opts["preset"]), opts["pre_roll"], opts["post_roll"])
            station = source.resolve("airtap", config.rate)
            if opts["register_library"]:
                from library.models import Category

                location = Path(opts["destination"]).resolve().relative_to(Path(settings.LIBRARY_ROOT).resolve())
                if not location.parts or not Category.objects.filter(code=location.parts[0]).exists():
                    raise ValueError("Library destination must be within an existing Library category")
            with ExitStack() as stack:
                stage = storage.Staging(opts["staging"], opts["mount_source"])
                stack.callback(stage.close)
                destination = storage.PublicationStore(opts["destination"], opts["destination_mount"])
                stack.callback(destination.close)
                stage.destination = destination
                authority = Authority(boot_identity(), staging=stage, station_zone=opts["station_time_zone"],
                                      destination=destination.binding.scope(), register_library=opts["register_library"])
                stack.enter_context(stage.lease())
                stack.enter_context(authority.lease())
                authority.initialize()
                recorder = Recorder(config, station.identity(), stage, authority)
                worker = maintenance.Worker(authority, stage, destination,
                                            allowed=lambda: not recorder.admission_fenced,
                                            unavailable=recorder.authority_fault)
                worker.initialize()
                runtime.run(recorder, station, opts["runtime_dir"], worker)
        except (OSError, ValueError, ZoneInfoNotFoundError, DatabaseError, source.SourceTopologyError,
                runtime.ManualServiceError) as exc:
            raise CommandError(str(exc)) from exc
