"""WSGI entry point for IsadoraAir's Gunicorn workers."""
import os
from pathlib import Path

import django
from django.conf import settings
from django.core.handlers.wsgi import WSGIHandler

from isadoraair.web_release import ReleaseWSGIHandler, SourceRevision

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "isadoraair.settings")

# Detect source advancement even while Django is importing application code.
revision = None if settings.DEBUG else SourceRevision(Path(__file__).resolve().parents[1])
starting = revision.checkpoint() if revision is not None else None
django.setup(set_prefix=False)

from isadoraair.static_storage import prime_process_generation, process_generation_ready  # noqa: E402
from isadoraair.version_info import capture_web_runtime_commit  # noqa: E402

# Each worker starts without Gunicorn preload and records its own release.
capture_web_runtime_commit()
generation = prime_process_generation()
if revision is None:
    application = WSGIHandler()
else:
    started = generation is not None and starting is not None and revision.checkpoint() == starting
    application = ReleaseWSGIHandler(revision, started, process_generation_ready)
