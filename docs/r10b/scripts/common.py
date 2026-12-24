"""Settings for scripts that open no database. ``CHECKOUT``: the code to measure (default: this one). Run with -B."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(os.environ.get("CHECKOUT") or Path(__file__).resolve().parents[3]).resolve()
sys.path.insert(0, str(ROOT))
for name, value in dict(DJANGO_SETTINGS_MODULE="isadoraair.settings", DEBUG="True", DB_HOST="127.0.0.1", DB_PORT="1",
                        DB_NAME="none", DB_USER="none", DB_PASSWORD="none").items():
    os.environ[name] = value
import django                                                           # noqa: E402
django.setup()
from library.management.commands import analyze_tracks as at             # noqa: E402
from library.services import audio_identity, cue_out, stereo_analysis as sa  # noqa: E402
try:
    from library.services import range_analysis                          # noqa: E402
except ImportError:                                                      # r0181 and earlier
    range_analysis = None

RATE, WINDOW, POINTS = 4410, 0.05, 2400
programs = []


class Counted(subprocess.Popen):
    def __init__(self, cmd, *args, **kwargs):
        programs.append(cmd[0])
        super().__init__(cmd, *args, **kwargs)


def analyze(path, timeout=1800):
    """What the background worker does: ``(result or None, outcome, completeness)``. ``programs`` counts what it started."""
    witness = audio_identity.stat_source(path)
    audio_identity.decoder_version()
    subprocess.Popen, saved = Counted, subprocess.Popen
    programs.clear()
    try:
        try:
            return sa.analyze(str(path), witness, RATE, WINDOW, POINTS, timeout=timeout), "strict_file", None
        except sa.AnalysisFailed as exc:
            if range_analysis is None or exc.code not in sa.CONTENT_CODES:
                return None, exc.code, None
            found = range_analysis.after_refusal(exc, str(path), witness, RATE, WINDOW, POINTS, timeout=timeout)
            done = found.verification or {}
            return found.result, done.get("method", found.code), found.report and found.report.completeness
    finally:
        subprocess.Popen = saved


def measures(result):
    """A digest of everything an analysis stores or calculates, except which method verified it."""
    length = result.times[-1]
    everything = [{k: v for k, v in result.identity.items() if k != "algorithm"}, result.times, result.envelope_db,
                  result.samples_left, result.samples_right, result.tail, result.window_seconds,
                  at.detect_next_start(result.times, result.envelope_db, length, -26.0),
                  at.detect_cue_in(result.times, result.envelope_db, length, -45.0, 0.1),
                  cue_out.propose(result.tail, result.identity, "threshold", -90.0) if result.tail else None]
    return hashlib.sha256(json.dumps(everything, sort_keys=True, default=repr).encode()).hexdigest()
