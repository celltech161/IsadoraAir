"""Uploading a music bed for the forecasts (Weather Configuration, Forecast Music Bed).

A bed is one audio file.  An upload is stored under the station's FX Cart folder, in its own ``weather-beds``
subfolder, which is where it stays:

* that folder is already part of every backup and restore of the station's own content (carts/), already fixed in
  the restore safety policy, and already a folder the Browse Server picker and the Weather form accept;
* it is outside the music library, so an upload is never a Track, never in a rotation, and never touched by the
  library importer (which converts and replaces WAV files in the library -- not here).

The file is first written under a hidden temporary name beside its final one, checked, and only then linked to its
final name; a failure removes it.  A name that exists is never overwritten (the new file gets " (1)", " (2)", ...), so
a bed in use is never replaced under a render.  The caller fills the path field only after this returns, and the form
still validates the path again when Weather Configuration is saved.
"""
from __future__ import annotations

import json
import logging
import math
import os
import shutil
import subprocess
import uuid
from pathlib import Path

from django.conf import settings
from django.utils.text import get_valid_filename

from library.management.commands.import_songs import SUPPORTED_EXT

log = logging.getLogger(__name__)

DEFAULT_DIR = "/srv/isadoraair/carts/weather-beds"
MAX_BYTES = 200 * 1024 * 1024
MIN_SECONDS = 10.0                  # weather_ingest/lib/music_bed.py MIN_BED_SECONDS: a shorter bed is refused there
MAX_NAME = 120
PROBE_TIMEOUT_SECONDS = 30
FREE_SPACE_RESERVE = 512 * 1024 * 1024


class Refused(Exception):
    """The upload cannot be used; ``message`` says why in the operator's terms."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


def bed_dir():
    return Path(getattr(settings, "WEATHER_MUSIC_BED_DIR", DEFAULT_DIR))


def max_bytes():
    return int(getattr(settings, "WEATHER_MUSIC_BED_MAX_BYTES", MAX_BYTES))


def clean_name(original):
    """A safe file name from the uploaded one: no folders, no hidden or odd characters, a supported extension."""
    base = os.path.basename(str(original or "").replace("\\", "/")).strip().lstrip(".")
    name = get_valid_filename(base)
    suffix = Path(name).suffix.lower()
    if not name or suffix not in SUPPORTED_EXT:
        allowed = ", ".join(sorted(ext.lstrip(".") for ext in SUPPORTED_EXT))
        raise Refused(f"That file type is not supported. Use one of: {allowed}.")
    stem = Path(name).stem[: MAX_NAME - len(suffix)].strip("._-") or "music-bed"
    return stem, suffix


def probe_seconds(path):
    """The playing time of the first audio stream in ``path``; ``Refused`` when it is not readable audio."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_type:format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("The music bed check could not run: %s", exc)
        raise Refused("The server could not check the audio file. Try again, or choose a file already on the server.",
                      status=503) from exc
    if result.returncode != 0:
        raise Refused("That file cannot be read as audio.")
    try:
        data = json.loads(result.stdout)
        if not data.get("streams"):
            raise Refused("That file holds no audio.")
        seconds = float(data["format"]["duration"])
    except (ValueError, KeyError, TypeError) as exc:
        raise Refused("That audio file has no usable length.") from exc
    if not 0 < seconds < math.inf:
        raise Refused("That audio file has no usable length.")
    return seconds


def store(upload, directory=None):
    """Store an uploaded file (Django ``UploadedFile``) and return ``{"path", "name", "size_bytes",
    "duration_seconds"}``; raises ``Refused`` and leaves nothing behind otherwise."""
    directory = Path(directory) if directory is not None else bed_dir()
    stem, suffix = clean_name(getattr(upload, "name", ""))
    limit = max_bytes()
    size = getattr(upload, "size", None)
    if size is not None and size > limit:
        raise Refused(f"That file is larger than the {limit // (1024 * 1024)} MB limit.", status=413)
    if not size:
        raise Refused("That file is empty.")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(directory).free < (size or 0) + FREE_SPACE_RESERVE:
            raise Refused("The server does not have room for that file.", status=507)
    except OSError as exc:
        log.warning("The music bed folder %s cannot be used: %s", directory, exc)
        raise Refused("The music bed folder cannot be written by the server.", status=500) from exc

    part = directory / f".upload-{uuid.uuid4().hex}.part"
    try:
        written = 0
        with open(part, "xb") as out:
            for chunk in upload.chunks():
                written += len(chunk)
                if written > limit:
                    raise Refused(f"That file is larger than the {limit // (1024 * 1024)} MB limit.", status=413)
                out.write(chunk)
        seconds = probe_seconds(part)
        if seconds < MIN_SECONDS:
            raise Refused(f"A music bed must be at least {MIN_SECONDS:g} seconds long; this one is {seconds:.1f}.")
        os.chmod(part, 0o644)
        number = 0
        while True:
            name = f"{stem}{suffix}" if number == 0 else f"{stem} ({number}){suffix}"
            final = directory / name
            try:
                os.link(part, final)                       # fails, never replaces, when the name is taken
                break
            except FileExistsError:
                number += 1
    except OSError as exc:
        log.warning("Storing a music bed failed: %s", exc)
        raise Refused("The file could not be stored on the server.", status=500) from exc
    finally:
        try:
            part.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("Could not remove the temporary upload %s", part)
    return {"path": str(final), "name": final.name, "size_bytes": written, "duration_seconds": round(seconds, 1)}
