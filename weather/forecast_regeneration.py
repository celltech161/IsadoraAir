"""Operator-initiated regeneration of a forecast recording (Weather Configuration, Forecast Music Bed).

A request starts the ordinary producer, ``weather_ingest/wx_forecast.py``, as a detached low-priority process of the
web service's account, so no web worker waits for speech synthesis.  The producer does everything it does for its
timer -- saved settings, voice schedule, guarded publication of the same file and Track -- except that it does not
reuse the published audio.  It never puts anything on air.

The producer's per-forecast lock (``wx_products.render_lock``) keeps this and a timer from rendering the same
forecast at once, and what the page shows comes from the progress record the producer writes.  Restarting the web
service stops a regeneration it started; the previous recording stays, and the page says it did not finish.
"""
from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import secrets
import subprocess
import time
from pathlib import Path

from django.conf import settings
from django.urls import reverse

from isadoraair import wx_products

logger = logging.getLogger(__name__)

NICE, IONICE, TIMEOUT = "/usr/bin/nice", "/usr/bin/ionice", "/usr/bin/gnutimeout"     # as the reconciliation launcher
NICE_LEVEL = 10
TIME_LIMIT = "10m"
STARTING_SECONDS = 90            # a launched producer records nothing of its own until it has read the settings
MODES = {"1day": (wx_products.CONDITIONS, "Short forecast"), "3day": (wx_products.FORECAST, "Three-day forecast")}


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def data_dir() -> Path:
    return Path(settings.WEATHER_DATA_DIR)


def ingest_python() -> Path:
    return Path(getattr(settings, "WEATHER_INGEST_PYTHON", "")
                or Path(settings.BASE_DIR) / "weather_ingest" / "venv" / "bin" / "python")


def command(mode, job) -> list[str]:
    """Fixed but for the two choices of ``mode`` and a job number made here."""
    script = Path(settings.BASE_DIR) / "weather_ingest" / "wx_forecast.py"
    return [NICE, "-n", str(NICE_LEVEL), IONICE, "-c", "3", TIMEOUT, "--signal=KILL", TIME_LIMIT,
            str(ingest_python()), str(script), "--mode", mode, "--voice", "auto", "--manual", job]


def _product_is_off(product) -> bool:
    from weather.models import WeatherConfig

    return getattr(WeatherConfig.load(), product.setting) is False


def _track_url(product):
    from library.models import Track

    path = Path(settings.LIBRARY_ROOT) / product.category / product.filename
    track = Track.objects.filter(filepath=str(path)).only("pk").first()
    return reverse("library:track-detail", args=[track.pk]) if track else None


def status(mode, *, now=None) -> dict:
    product, label = MODES[mode]
    now = time.time() if now is None else now
    record = wx_products.read_regeneration(data_dir(), mode) or {}
    state, message = record.get("state") or "none", record.get("message") or ""
    if state in wx_products.ACTIVE_STATES and not wx_products.render_in_progress(data_dir(), mode):
        if not (state == wx_products.QUEUED and now - float(record.get("requested_at") or 0) < STARTING_SECONDS):
            state = wx_products.FAILED
            message = ("It stopped before reporting a result (for example, the web service restarted). "
                       "Check the recording on its Track page.")
    return {"mode": mode, "label": label, "job": record.get("job"), "state": state, "message": message,
            "active": state in wx_products.ACTIVE_STATES, "finished_at": record.get("updated_at"),
            "track_url": _track_url(product)}


@contextlib.contextmanager
def _launch_lock():
    directory = data_dir() / wx_products.REGENERATION_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / ".launch.lock", os.O_RDWR | os.O_CREAT, 0o640)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)          # held only while a request starts its process
        yield
    finally:
        os.close(fd)


def launch(mode, *, username="", popen=None) -> dict:
    """Start one regeneration or raise ``Refused``."""
    popen = popen or subprocess.Popen
    product, label = MODES[mode]
    if _product_is_off(product):
        raise Refused(409, f"{product.label} is turned off under Audio Products. Turn it on and save first.")
    if not ingest_python().exists():
        raise Refused(500, "The weather jobs' Python environment is not installed on this computer.")
    with _launch_lock():
        if status(mode)["active"] or wx_products.render_in_progress(data_dir(), mode):
            raise Refused(409, f"The {label.lower()} is already being rendered. Wait for it to finish.")
        job = secrets.token_hex(8)
        record = {"job": job, "state": wx_products.QUEUED, "message": "", "requested_at": time.time(),
                  "updated_at": time.time(), "requested_by": username}
        wx_products.write_regeneration(data_dir(), mode, record)
        env = {**os.environ, "ISADORAAIR_DIR": str(settings.BASE_DIR),
               "ISADORAAIR_ROUTINE_REFRESH_MONITORED": "1"}           # the page reports it; no failure email
        try:
            popen(command(mode, job), cwd=str(Path(settings.BASE_DIR) / "weather_ingest"), env=env,
                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=None, start_new_session=True,
                  close_fds=True)
        except OSError as exc:
            logger.error("forecast regeneration could not be started: %s", exc)
            message = "It could not be started. Nothing was changed; see the web service's journal."
            wx_products.write_regeneration(data_dir(), mode, {**record, "state": wx_products.FAILED,
                                                              "message": message})
            raise Refused(500, message) from None
        logger.info("forecast regeneration %s (%s) started by %s", job, mode, username or "?")
    return status(mode)
