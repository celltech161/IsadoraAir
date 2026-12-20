"""The routine iWeather audio products: their identity, whether the station uses them, and reuse of unchanged audio.

Pure Python, shared by ``weather_ingest`` (which renders them) and Weather Health (which judges them).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Product:
    key: str                    # in dump_weather_config's "products"
    setting: str                # WeatherConfig field: True, False, or None (an upgraded station, as before)
    category: str
    filename: str
    label: str


TEMPERATURE = Product("temperature", "temperature_product_enabled", "WxTemp", "current_temp.flac",
                      "Current temperature")
CONDITIONS = Product("conditions", "conditions_product_enabled", "WxObs", "current_obs.flac",
                     "Current conditions and one-day forecast")
FORECAST = Product("forecast", "forecast_product_enabled", "WxForecast", "forecast.flac", "Three-day forecast")
PRODUCTS = (TEMPERATURE, CONDITIONS, FORECAST)


def switched_off(config, product):
    """The operator turned this product off.  A missing or null choice (an upgraded station) is not "off"."""
    return (config.get("products") or {}).get(product.key) is False


# Reuse of unchanged audio ------------------------------------------------------------------------------------------
#
# Speech synthesis is most of iWeather's CPU cost.  A run whose words and voice equal those already published keeps
# the published file and only records that it was confirmed.

RENDERED_DIRNAME = "rendered"
#: Render again at least this often, so a change the words do not show (a retrained voice, a new gain) is heard.
MAX_REUSE_SECONDS = 3 * 3600


def _record_path(data_dir, product):
    return Path(data_dir) / RENDERED_DIRNAME / f"{product.category}.json"


def _identity(path):
    info = os.stat(path)
    return [info.st_size, info.st_mtime_ns]


def _digest(text, voice, title, production=None):
    """``production`` is what the audio depends on besides its words (the music bed).  None, the usual case, leaves
    the digest what it was before music beds."""
    parts = [text, voice, title] if production is None else [text, voice, title, production]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def read_record(data_dir, product):
    try:
        record = json.loads(_record_path(data_dir, product).read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _write(data_dir, product, record):
    path = _record_path(data_dir, product)
    path.parent.mkdir(exist_ok=True)
    staged = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        staged.write_text(json.dumps(record))
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def record_published(data_dir, product, published, text, voice, title, now=None, production=None):
    """Remember what the file just published says.  ``published`` must be the final library path."""
    now = time.time() if now is None else now
    _write(data_dir, product, {"words": _digest(text, voice, title, production), "file": _identity(published),
                               "rendered_at": now, "confirmed_at": now})


def confirm_unchanged(data_dir, product, published, text, voice, title, now=None, production=None):
    """True when the published file already says exactly this in this voice; its confirmation time is then renewed.
    False whenever anything is unknown or different, including a file something else has replaced."""
    now = time.time() if now is None else now
    record = read_record(data_dir, product)
    try:
        if (record is None or record.get("words") != _digest(text, voice, title, production)
                or record.get("file") != _identity(published)
                or not 0 <= now - record["rendered_at"] < MAX_REUSE_SECONDS):
            return False
        _write(data_dir, product, {**record, "confirmed_at": now})
    except (OSError, KeyError, TypeError):
        return False
    return True


def confirmed_at(data_dir, product, published):
    """When the published file was last confirmed to be what would be said (epoch seconds), or None."""
    record = read_record(data_dir, product)
    try:
        if record is None or record.get("file") != _identity(published):
            return None
        return float(record["confirmed_at"])
    except (OSError, KeyError, TypeError, ValueError):
        return None


# Forecast music bed ------------------------------------------------------------------------------------------------

#: Part of the reuse identity: raise it when the mix itself changes.
BED_ALGORITHM = 1
#: Recorded for audio that should have had a bed and went out without: it equals no wanted identity, so the next run
#: renders again.
VOICE_ONLY_FALLBACK = "voice-only fallback"
BED_STATUS_FILENAME = "music_bed_status_{mode}.json"


def bed_identity(bed):
    """The reuse identity of a wanted bed ``{"path", "gain_db"}``: a replaced file at the same path differs by its
    size, times or inode, so nothing has to be hashed."""
    try:
        info = os.stat(bed["path"])
        found = [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino]
    except OSError:
        found = None
    return {"algorithm": BED_ALGORITHM, "path": bed["path"], "gain_db": float(bed["gain_db"]), "file": found}


def record_music_bed_status(data_dir, mode, path, problem=None, now=None):
    """Whether forecast ``mode``'s last render that wanted a bed got one, for Weather Health.  One record for each
    forecast, so that one succeeding never hides the other's failure."""
    target = Path(data_dir) / BED_STATUS_FILENAME.format(mode=mode)
    staged = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        staged.write_text(json.dumps({"ok": problem is None, "file": path, "problem": problem,
                                      "at": time.time() if now is None else now}))
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def read_music_bed_status(data_dir, mode):
    try:
        record = json.loads((Path(data_dir) / BED_STATUS_FILENAME.format(mode=mode)).read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


# One render of a forecast at a time, and manual regeneration -----------------------------------------------------

RENDER_LOCK_FILENAME = ".wx_forecast-{mode}.lock"
#: A timer's run waits this long for the other render of its forecast; with its own render it stays within the
#: poller's limit for rendering a product again (300 s).
RENDER_WAIT_SECONDS = 120
MANUAL_WAIT_SECONDS = 5          # only to get past a status request's momentary probe
REGENERATION_DIRNAME = "regeneration"
QUEUED, RENDERING, MIXING, PUBLISHING, DONE, FAILED = "queued", "rendering", "mixing", "publishing", "done", "failed"
ACTIVE_STATES = (QUEUED, RENDERING, MIXING, PUBLISHING)


class RenderLockUnavailable(RuntimeError):
    """The forecast's render lock cannot be established, so nothing may be rendered or published."""


@contextmanager
def render_lock(data_dir, mode, wait_seconds=RENDER_WAIT_SECONDS, sleep=time.sleep):
    """Exclusive while forecast ``mode`` is rendered and published.  Yields False when another render still holds it
    after ``wait_seconds``.  Fails closed: a lock file that cannot be opened or locked raises RenderLockUnavailable,
    because two renders of one forecast share their working files and their destination."""
    path = Path(data_dir) / RENDER_LOCK_FILENAME.format(mode=mode)
    try:
        handle = open(path, "a")
    except OSError as e:
        raise RenderLockUnavailable(f"the render lock {path} cannot be opened: {e.strerror or e}") from e
    with handle:
        deadline, held = time.monotonic() + wait_seconds, False
        while not held:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                sleep(0.5)
            except OSError as e:
                raise RenderLockUnavailable(f"the render lock {path} cannot be locked: {e.strerror or e}") from e
        yield held


def render_in_progress(data_dir, mode):
    """Whether a render holds the lock now.  Advisory (status and early refusal); render_lock is what decides."""
    try:
        handle = open(Path(data_dir) / RENDER_LOCK_FILENAME.format(mode=mode), "r")
    except OSError:
        return False
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        return False


def write_regeneration(data_dir, mode, record):
    target = Path(data_dir) / REGENERATION_DIRNAME / f"{mode}.json"
    target.parent.mkdir(exist_ok=True)
    staged = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        staged.write_text(json.dumps(record))
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)


def read_regeneration(data_dir, mode):
    try:
        record = json.loads((Path(data_dir) / REGENERATION_DIRNAME / f"{mode}.json").read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


# One routine synthesis at a time -----------------------------------------------------------------------------------

SLOT_FILENAME = ".routine_speech.lock"
#: With the synthesis after it, this stays within the poller's limit for rendering a product again (300 s).
SLOT_WAIT_SECONDS = 120


@contextmanager
def routine_speech_slot(data_dir, wait_seconds=SLOT_WAIT_SECONDS, sleep=time.sleep):
    """Keep routine products from synthesizing at the same time.  Alerts do not use it and never wait for it.  It
    only orders work: after ``wait_seconds``, or without a usable lock file, the product goes ahead."""
    try:
        handle = open(Path(data_dir) / SLOT_FILENAME, "a")
    except OSError:
        yield False
        return
    with handle:
        deadline, held = time.monotonic() + wait_seconds, False
        while not held:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                sleep(1)
        yield held
