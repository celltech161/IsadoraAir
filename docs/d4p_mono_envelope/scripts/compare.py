"""Compare, for one file: native mono, legacy, r0180 D4-P, the prototype, and two alternatives. Reads only the audio file.

Run with the repository root as the working directory; see README.md. No database is opened."""
import math, os, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parents[1] / "prototype")]
for name, value in dict(DJANGO_SETTINGS_MODULE="isadoraair.settings", DEBUG="True", DB_HOST="127.0.0.1", DB_PORT="1",
                        DB_NAME="none", DB_USER="none", DB_PASSWORD="none").items():
    os.environ[name] = value
import django
django.setup()
import numpy as np
from library.management.commands import analyze_tracks as at
from library.services import audio_identity, cue_out, stereo_analysis as sa
import unity_mono

RATE, WINDOW, POINTS, GAIN = 4410, 0.05, 2400, 20 * math.log10(math.sqrt(2))


def envelope(samples, window):
    """compute_envelope's arithmetic, vectorized (checked against it in fixtures.py)."""
    width = max(1, int(RATE * window))
    count = len(samples) // width
    power = (samples[:count * width].reshape(count, width).astype(float) ** 2).mean(axis=1)
    level = np.full(count, -120.0)
    level[power > 0] = 10 * np.log10(power[power > 0])
    return ((np.arange(count) * width + width / 2) / RATE).tolist(), level.tolist()


def pcm(path, kind="<i2"):
    form = {"<i2": "s16le", "<f8": "f64le"}[kind]
    raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-ac", "1", "-ar", str(RATE), "-f", form, "-"],
                         capture_output=True, check=True).stdout
    data = np.frombuffer(raw, kind)
    return data / 32768 if kind == "<i2" else data


def cues(times, level, thresholds):
    next_db, cue_db, least = thresholds
    return (at.detect_next_start(times, level, times[-1], next_db), at.detect_cue_in(times, level, times[-1], cue_db, least))


def deviation(level, reference):
    """Median, and the range, of the difference in windows where the reference is louder than -60 dBFS. For mono only:
    ffmpeg's float downmix of stereo is not normalized, so it is no reference for the controls."""
    both = [a - b for a, b in zip(level, reference) if b > -60]
    return [round(v, 4) for v in (float(np.median(both)), min(both), max(both))] if both else None


def compare(path, thresholds=(-26.0, -32.0, 0.1), cue_out_db=-90.0):
    path = str(path)
    current = sa.analyze(path, audio_identity.stat_source(path), RATE, WINDOW, POINTS)
    with unity_mono.applied():
        fixed = sa.analyze(path, audio_identity.stat_source(path), RATE, WINDOW, POINTS)
    window, channels = current.window_seconds, current.tail["source_channels"]
    mono = pcm(path)
    _, native = envelope(mono, window)
    legacy = envelope(mono, WINDOW)
    exact = envelope(pcm(path, "<f8"), window)[1] if channels == 1 else [-120.0] * len(native)
    numeric = [v + GAIN if v > -120 and channels == 1 else v for v in current.envelope_db]
    shift = GAIN if channels == 1 else 0.0
    tail = lambda r: cue_out.propose(r.tail, r.identity, cue_out.THRESHOLD, cue_out_db)
    return dict(
        channels=channels, seconds=round(sa.audio_seconds(current.identity), 3), strategy=current.strategy, window=window,
        points=len(current.samples_left), same_identity=current.identity == fixed.identity, same_tail=current.tail == fixed.tail,
        same_result=(current.envelope_db, current.samples_left, current.samples_right) ==
                    (fixed.envelope_db, fixed.samples_left, fixed.samples_right),
        fixed_is_native=max(abs(a - b) for a, b in zip(fixed.envelope_db, native)) < 1e-9 and len(native) == len(fixed.envelope_db),
        display_change=max(abs(a - b) for a, b in zip(current.samples_left, fixed.samples_left)),
        current_dev=deviation(current.envelope_db, exact), fixed_dev=deviation(fixed.envelope_db, exact),
        numeric_dev=deviation(numeric, exact), numeric_peak=round(max(numeric), 3), peak=round(max(fixed.envelope_db), 3),
        silent=[sum(v <= -120 for v in e) for e in (current.envelope_db, fixed.envelope_db)],
        legacy=cues(*legacy, thresholds), current=cues(current.times, current.envelope_db, thresholds),
        fixed=cues(fixed.times, fixed.envelope_db, thresholds),
        shifted=cues(current.times, current.envelope_db, (thresholds[0] - shift, thresholds[1] - shift, thresholds[2])),
        cue_out=[tail(current), tail(fixed)])
