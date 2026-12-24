"""Settings for scripts that open no database. Run from the repository root with -B."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "docs/r10b/prototype")]
for name, value in dict(DJANGO_SETTINGS_MODULE="isadoraair.settings", DEBUG="True", DB_HOST="127.0.0.1", DB_PORT="1",
                        DB_NAME="none", DB_USER="none", DB_PASSWORD="none").items():
    os.environ[name] = value
import django                                                           # noqa: E402
django.setup()
from library.management.commands import analyze_tracks as at             # noqa: E402
from library.services import audio_identity, cue_out, stereo_analysis as sa  # noqa: E402

RATE, WINDOW, POINTS = 4410, 0.05, 2400


def strict(path):
    """The released D4-P: ``(result or None, code)``."""
    try:
        return sa.analyze(str(path), audio_identity.stat_source(path), RATE, WINDOW, POINTS), ""
    except sa.AnalysisFailed as exc:
        return None, exc.code


def measures(result):
    """Everything an analysis stores, except which method verified it."""
    identity = {k: v for k, v in result.identity.items() if k != "algorithm"}
    length = result.times[-1]
    return {"identity": identity, "times": result.times, "envelope": result.envelope_db, "left": result.samples_left,
            "right": result.samples_right, "tail": result.tail, "window": result.window_seconds,
            "next_start": at.detect_next_start(result.times, result.envelope_db, length, -26.0),
            "cue_in": at.detect_cue_in(result.times, result.envelope_db, length, -45.0, 0.1),
            "cue_out": cue_out.propose(result.tail, result.identity, "threshold", -90.0) if result.tail else None}
