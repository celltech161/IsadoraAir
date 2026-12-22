"""Stage one verified lossless repair of a native FLAC, outside the library (roadmap 2.29, FLAC-E/H).

The library file, its Track, cue markers and waveform are not changed, and there is no command that installs a stage.
See docs/MEDIA_INTEGRITY.md.

    manage.py stage_flac_repair (--track ID | --file /absolute/path.flac)
                                --operation (unwrap_flac | replace_artwork)
                                --staging-dir /absolute/private/folder
                                [--accept-metadata-loss] [--minutes M] [--json]
"""
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from library.models import Track
from library.services import media_repair


class Command(BaseCommand):
    help = "Stage a verified lossless FLAC repair in a private folder. The library is never changed."

    def add_arguments(self, parser):
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument("--track", type=int, help="The Track, by id.")
        target.add_argument("--file", help="The FLAC file, by absolute path.")
        parser.add_argument("--operation", required=True, choices=media_repair.OPERATIONS)
        parser.add_argument("--staging-dir", required=True,
                            help="Private folder (mode 700) outside station media storage; created if missing.")
        parser.add_argument("--accept-metadata-loss", action="store_true",
                            help="Go on although the foreign tags hold values the native ones do not. They are kept beside the stage.")
        parser.add_argument("--minutes", type=float, default=60, help="Time for the whole operation.")
        parser.add_argument("--json", action="store_true", help="Print the evidence as one JSON object.")

    def handle(self, *args, **options):
        if options["track"] is not None:
            path = Track.objects.filter(id=options["track"]).values_list("filepath", flat=True).first()
            if not path:
                raise CommandError(f"no Track {options['track']} with a file")
        else:
            path = options["file"]
        if not Path(path).is_absolute():
            raise CommandError("--file needs an absolute path")
        if options["minutes"] <= 0:
            raise CommandError("--minutes must be above 0")
        evidence = media_repair.stage(path, options["staging_dir"], options["operation"],
                                      accept_metadata_loss=options["accept_metadata_loss"], timeout=options["minutes"] * 60)
        staged = evidence["result"] == media_repair.STAGED
        if options["json"]:
            self.stdout.write(json.dumps(evidence, indent=1))
        else:
            for kind in ("conflicting", "unique"):
                for name, value in evidence.get("foreign", {}).get(kind, {}).items():
                    self.stdout.write(f"  {kind} foreign value, {name}: {value}")
            for picture in evidence.get("artwork", ()):
                self.stdout.write(f"  picture of type {picture['type']}, {picture['size'][0]}x{picture['size'][1]}: now a PNG of the "
                                  "pixels the damaged JPEG still yields")
            for name, holds in evidence.get("proofs", {}).items():
                self.stdout.write(f"  {'proven' if holds else 'NOT PROVEN'}: {name}")
            if staged:
                self.stdout.write(f"Staged: {evidence['staged']}\nThe library file was not changed. This copy is not installed.")
        if not staged:
            raise CommandError(f"refused: {evidence['reason']}")
