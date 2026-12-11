from contextlib import ExitStack

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from aircheck.manual import maintenance, protocol, runtime, source, storage
from aircheck.manual.authority import Authority
from aircheck.manual.config import RATES
from aircheck.manual.configuration import LiveConfiguration, native_rate, recording_settings, requested_configuration
from aircheck.manual.database_startup import StartupDatabaseError, wait_for_database
from aircheck.manual.recorder import Recorder, boot_identity


class Command(BaseCommand):
    help = "Run the independent Manual Aircheck service using its persisted station configuration."

    def add_arguments(self, parser):
        parser.add_argument("--runtime-dir", default=protocol.RUNTIME_DIR,
                            help="Existing private, same-account runtime directory")

    def handle(self, *args, **opts):
        try:
            wait_for_database(warn=self.stderr.write, info=self.stdout.write)
            try:
                requested = requested_configuration()
            except DatabaseError:
                raise CommandError("Manual Aircheck: could not read recorder configuration from PostgreSQL.") from None
            if not requested.enabled:
                self.stdout.write("Manual Aircheck is disabled.")
                return
            requested.full_clean()
            rate = native_rate()
            if rate not in RATES:
                raise CommandError("Manual Aircheck requires a configured native station rate of 44.1 or 48 kHz.")
            live = LiveConfiguration(requested, rate)
            station = source.resolve("airtap", rate)
            with ExitStack() as stack:
                stage = storage.Staging(*live.bound[:2])
                stack.callback(stage.close)
                destination = storage.PublicationStore(*live.bound[2:])
                stack.callback(destination.close)
                stage.destination = destination
                authority = Authority(boot_identity(), staging=stage, station_zone=settings.TIME_ZONE,
                                      destination=destination.binding.scope(), register_library=requested.register_library,
                                      library_category_id=requested.library_category_id, configuration_guard=live.guard)
                stack.enter_context(stage.lease())
                stack.enter_context(authority.lease())
                authority.initialize()
                recorder = Recorder(recording_settings(requested, rate), station.identity(), stage, authority)
                worker = maintenance.Worker(authority, stage, destination,
                                            allowed=lambda: not recorder.admission_fenced,
                                            unavailable=recorder.authority_fault)
                worker.initialize()
                from aircheck.scheduling.coordinator import Coordinator, SocketTransport

                runtime.run(recorder, station, opts["runtime_dir"], worker, reconcile=live.reconcile,
                            coordinator=lambda path: Coordinator(SocketTransport(path)))
        except StartupDatabaseError as exc:
            raise CommandError(str(exc)) from None
        except (OSError, ValueError, ValidationError, DatabaseError, source.SourceTopologyError,
                runtime.ManualServiceError) as exc:
            raise CommandError(str(exc)) from exc
