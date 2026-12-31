"""The analysis that r0197 retired, for tests only.

``pcm*``, ``compute_*``: its decoders and calculations, an independent reference for what D4-P measures.
``earlier_analysis()``: while it is active the analyzer leaves what the earlier one left: a version 2 waveform, the configured
window for every length, no final silence and no FLAC comparison. Stations keep thousands of such waveforms, which must go on
working."""
import dataclasses
import math
import struct
import subprocess
from contextlib import contextmanager
from unittest.mock import patch

from library.services import stereo_analysis, waveform_cache


def pcm(path, rate, channels):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-ac", str(channels), "-ar", str(rate),
                           "-f", "s16le", "-"], stdout=subprocess.PIPE, check=True).stdout


def compute_stereo_waveform(raw_stereo, sample_rate, window_seconds, target_points):
    if not raw_stereo:
        return [], []

    frame_count = len(raw_stereo) // 4  # 2 channels * 2 bytes/sample
    if frame_count == 0:
        return [], []

    window_size = max(1, int(sample_rate * window_seconds))
    max_int16 = 32768.0

    left_db, right_db = [], []
    pos = 0
    while pos + window_size <= frame_count:
        window = raw_stereo[pos * 4: (pos + window_size) * 4]
        acc_l, acc_r = 0.0, 0.0
        for i in range(0, len(window), 4):
            l = struct.unpack_from("<h", window, i)[0]
            r = struct.unpack_from("<h", window, i + 2)[0]
            norm_l = l / max_int16
            norm_r = r / max_int16
            acc_l += norm_l * norm_l
            acc_r += norm_r * norm_r
        rms_l = math.sqrt(acc_l / window_size) if window_size > 0 else 0.0
        rms_r = math.sqrt(acc_r / window_size) if window_size > 0 else 0.0
        left_db.append(20.0 * math.log10(rms_l) if rms_l > 0.0 else -120.0)
        right_db.append(20.0 * math.log10(rms_r) if rms_r > 0.0 else -120.0)
        pos += window_size

    if not left_db:
        return [], []

    num_envelope = len(left_db)
    if num_envelope <= target_points:
        step = 1.0
        points = num_envelope
    else:
        step = num_envelope / float(target_points)
        points = target_points

    left_linear = [10.0 ** (db / 20.0) if db > -120.0 else 0.0 for db in left_db]
    right_linear = [10.0 ** (db / 20.0) if db > -120.0 else 0.0 for db in right_db]
    max_linear = max(max(left_linear, default=0.0), max(right_linear, default=0.0))

    def scale_linear(linear_envelope):
        out = []
        for i in range(points):
            start = int(i * step)
            end = int((i + 1) * step)
            if start >= num_envelope:
                break
            end = max(end, start + 1)
            end = min(end, num_envelope)
            peak = max(linear_envelope[start:end])
            level = int(round((peak / max_linear) * 255.0)) if max_linear > 0 else 0
            out.append(level)
        return out

    return scale_linear(left_linear), scale_linear(right_linear)


def compute_envelope(raw, sample_rate, window_seconds):
    if not raw:
        return [], []

    sample_count = len(raw) // 2
    if sample_count == 0:
        return [], []

    window_size = max(1, int(sample_rate * window_seconds))
    max_int16 = 32768.0

    envelope_db = []
    times = []
    pos = 0

    while pos + window_size <= sample_count:
        window = raw[pos * 2 : (pos + window_size) * 2]
        acc = 0.0
        for i in range(0, len(window), 2):
            sample = struct.unpack_from("<h", window, i)[0]
            norm = sample / max_int16
            acc += norm * norm
        rms = math.sqrt(acc / window_size) if window_size > 0 else 0.0
        db = 20.0 * math.log10(rms) if rms > 0.0 else -120.0
        t = (pos + window_size / 2.0) / float(sample_rate)
        envelope_db.append(db)
        times.append(t)
        pos += window_size

    return times, envelope_db


@contextmanager
def earlier_analysis():
    analyze, build = stereo_analysis.analyze, waveform_cache.build_payload

    def measured(path, witness, rate, window, points, **kwargs):
        result, stereo = analyze(path, witness, rate, window, points, **kwargs), pcm(path, rate, 2)
        times, levels = compute_envelope(pcm(path, rate, 1), rate, window)
        left, right = compute_stereo_waveform(stereo, rate, window, points)
        return dataclasses.replace(result, times=times, envelope_db=levels, samples_left=left, samples_right=right,
                                   window_seconds=window, tail=None, native_flac=None)

    def payload(*args, **kwargs):
        return build(*args, **{**kwargs, "envelope_method": None})
    with patch.object(stereo_analysis, "analyze", measured), patch.object(waveform_cache, "build_payload", payload):
        yield
