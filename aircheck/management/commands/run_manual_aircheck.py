from django.core.management.base import BaseCommand, CommandError

from aircheck.manual import runtime, source, storage
from aircheck.manual.config import Config, Preset, RATES
from aircheck.manual.recorder import Recorder


class Command(BaseCommand):
    help = "Run the independent manual Aircheck engineering service with its private local control socket."

    def add_arguments(self, parser):
        parser.add_argument("--enable", action="store_true", help="Explicit engineering opt-in")
        parser.add_argument("--station-rate", type=int, choices=RATES, required=True)
        parser.add_argument("--preset", choices=[preset.value for preset in Preset], default=Preset.HE_AAC_V2_64.value)
        parser.add_argument("--pre-roll", type=int, default=5)
        parser.add_argument("--post-roll", type=int, default=5)
        parser.add_argument("--staging", required=True, help="Existing directory on the configured persistent mount")
        parser.add_argument("--mount-source", required=True, help="Expected source from mountinfo")
        parser.add_argument("--runtime-dir", required=True, help="Existing same-account 0700 runtime directory")

    def handle(self, *args, **opts):
        if not opts["enable"]:
            raise CommandError("manual recorder is disabled")
        try:
            config = Config(opts["station_rate"], Preset(opts["preset"]), opts["pre_roll"], opts["post_roll"])
            station = source.resolve("airtap", config.rate)
            stage = storage.Staging(opts["staging"], opts["mount_source"])
            recorder = Recorder(config, station.identity(), stage)
            runtime.run(recorder, station, opts["runtime_dir"])
        except (OSError, ValueError, source.SourceTopologyError, runtime.ManualServiceError) as exc:
            raise CommandError(str(exc)) from exc
        else:
            stage.close()
