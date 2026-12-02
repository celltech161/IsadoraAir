"""Read-only export of the retired Legacy Aircheck's historical records (2.1-A).

    manage.py export_legacy_aircheck_provenance [--hash-files] > legacy-aircheck-provenance.json

Prints one JSON document to stdout: the ``AircheckConfig`` row, every
``AircheckSession`` row, and the Library tracks that point at Legacy Aircheck
recordings (the file names the legacy recorder generated, ``aircheck-YYYYMMDD-
HHMMSS.<ext>``), with each file's size and, with ``--hash-files``, its SHA-256.
The operator keeps the output beside the Session 37 evidence
(``deploy/preserve_legacy_aircheck_evidence.sh --record``).

Strictly read-only: the whole read runs in a ``SET TRANSACTION READ ONLY``
transaction, files are only ``stat``ed / read, and nothing is created, moved or
deleted. The independent recorder's own recordings (``manual-aircheck-*``) are
deliberately not included.
"""
import hashlib
import json
import os
import re

from django.core.management.base import BaseCommand
from django.db import connection, transaction

from aircheck.models import AircheckConfig, AircheckSession
from library.models import Track

LEGACY_NAME = re.compile(r"^aircheck-\d{8}-\d{6}(?:-\d+)?\.[A-Za-z0-9]+$")
SESSION_FIELDS = ("id", "started_at", "ended_at", "filename", "audio_format", "bitrate",
                  "source_device", "ffmpeg_pid", "still_running", "size_bytes", "exit_note")
CONFIG_FIELDS = ("id", "audio_format", "bitrate", "source_device", "output_directory", "filename_template")


def _file_facts(path, hash_files):
    try:
        info = os.stat(path)
    except OSError as exc:
        return {"path": path, "exists": False, "error": exc.__class__.__name__}
    facts = {"path": path, "exists": True, "bytes": info.st_size, "mtime": info.st_mtime}
    if hash_files:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        facts["sha256"] = digest.hexdigest()
    return facts


class Command(BaseCommand):
    help = "Print the retired Legacy Aircheck records (config, sessions, Library tracks) as JSON. Read-only."

    def add_arguments(self, parser):
        parser.add_argument("--hash-files", action="store_true",
                            help="Also SHA-256 each existing legacy recording (reads the files).")

    def handle(self, *args, **options):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
            config = list(AircheckConfig.objects.order_by("pk").values(*CONFIG_FIELDS))
            sessions = list(AircheckSession.objects.order_by("pk").values(*SESSION_FIELDS))
            tracks = [
                {"id": pk, "filepath": filepath, "title": title, "ready2air": ready}
                for pk, filepath, title, ready in Track.objects.filter(filepath__contains="/Aircheck/")
                .order_by("pk").values_list("pk", "filepath", "title", "ready2air")
                if LEGACY_NAME.match(os.path.basename(filepath))
            ]
        files = {}
        for path in [s["filename"] for s in sessions] + [t["filepath"] for t in tracks]:
            if path and path not in files:
                files[path] = _file_facts(path, options["hash_files"])
        document = {
            "kind": "legacy-aircheck-provenance",
            "config": config,
            "sessions": sessions,
            "library_tracks": tracks,
            "files": sorted(files.values(), key=lambda item: item["path"]),
        }
        self.stdout.write(json.dumps(document, indent=2, sort_keys=True, default=str))
