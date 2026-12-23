"""Generated-audio qualification of the prototype. Run from the repository root:
PYTHONPATH=.:docs/cue_out_investigation/prototype python -B -m unittest docs/cue_out_investigation/prototype/test_tail_scan.py"""
import math
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import numpy as np

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "isadoraair.settings")
from integrate import analyze                                        # noqa: E402
from tail_scan import LEVELS, TailScan, cue_out                      # noqa: E402

RATE = 44100
FULL = 2 ** 31


def tone(seconds, db, hz=1000, rate=RATE):
    t = np.arange(int(seconds * rate)) / rate
    return 10 ** (db / 20) * np.sin(2 * np.pi * hz * t)


def silence(seconds, rate=RATE):
    return np.zeros(int(seconds * rate))


def raw(left, right=None):
    right = left if right is None else right
    return (np.stack([left, right], 1) * (FULL - 1)).astype("<i4").tobytes()


def scan(data, rate=RATE, channels=2, sizes=(65536,)):
    result, at, n = TailScan(rate, channels), 0, 0
    while at < len(data):
        size = sizes[n % len(sizes)]
        result.add(data[at:at + size])
        at, n = at + size, n + 1
    return result


class ScanTests(unittest.TestCase):
    def assertNear(self, value, expected, tolerance=0.002):
        self.assertIsNotNone(value)
        self.assertAlmostEqual(value, expected, delta=tolerance)

    def test_every_level_equals_a_plain_search_of_the_whole_signal(self):
        random = np.random.default_rng(1)
        parts = [random.normal(0, 10 ** (db / 20), 9000) for db in (-20, -60, -200, -45, -75, -88, -104, -118, -200)]
        data = raw(np.clip(np.concatenate(parts), -1, 1), np.clip(np.concatenate(parts[::-1]), -1, 1) * 0.01)
        frames = np.abs(np.frombuffer(data, "<i4").reshape(-1, 2).astype(np.int64)).max(axis=1)
        for sizes in ((65536,), (7, 100001, 13), (262144,)):              # pipes deliver partial frames
            result = scan(data, sizes=sizes)
            self.assertEqual(result.frames, len(frames))
            for level, limit in zip([None, *reversed(LEVELS)], result.limits.tolist()):
                above = np.nonzero(frames > limit)[0]
                self.assertEqual(result.ends()[level] * RATE, above[-1] + 1 if len(above) else 0, level)

    def test_exact_silence_after_tone(self):
        ends = scan(raw(np.concatenate([tone(2, -20), silence(3)])))
        for level in (None, -100, -90, -80, -70):
            self.assertNear(cue_out(ends.ends(), ends.duration, level), 2.05)

    def test_near_silence_either_side_of_each_threshold(self):
        for level in (-100, -90, -80, -70):
            for offset, expected in ((-1, 2.05), (1, None)):
                result = scan(raw(np.concatenate([tone(2, -20), tone(3, level + offset)])))
                found = cue_out(result.ends(), result.duration, level)
                self.assertNear(found, expected) if expected else self.assertIsNone(found, level)

    def test_16_bit_dither_is_below_minus_90_and_not_digital_silence(self):
        random = np.random.default_rng(2)
        program = np.concatenate([tone(2, -20), silence(3)]) * 32767
        dithered = np.round(program + random.random(len(program)) - random.random(len(program))) / 32768
        ends = scan(raw(dithered))
        self.assertIsNone(cue_out(ends.ends(), ends.duration, None))
        self.assertIsNone(cue_out(ends.ends(), ends.duration, -100))
        self.assertNear(cue_out(ends.ends(), ends.duration, -90), 2.05)       # one 16-bit step is -90.3 dBFS

    def test_quiet_fade_is_kept_to_the_threshold(self):
        t = np.arange(10 * RATE) / RATE
        fade = np.concatenate([tone(1, -20), np.sin(2 * np.pi * 440 * t) * 10 ** ((-20 - 10 * t) / 20), silence(2)])
        ends = scan(raw(fade))
        for level, seconds in ((-70, 6), (-80, 7), (-90, 8), (-100, 9)):
            self.assertNear(cue_out(ends.ends(), ends.duration, level), seconds + .05, 0.01)

    def test_a_late_brief_peak_is_kept(self):
        signal = np.concatenate([tone(2, -20), silence(4)])
        signal[int(4 * RATE)] = 10 ** (-60 / 20)                       # one sample
        ends = scan(raw(signal))
        self.assertNear(cue_out(ends.ends(), ends.duration, -90), 4.05)

    def test_one_channel_only(self):
        left, right = np.concatenate([tone(2, -20), silence(4)]), np.concatenate([tone(4, -50), silence(2)])
        for pair in ((left, right), (right, left)):
            ends = scan(raw(*pair))
            self.assertNear(cue_out(ends.ends(), ends.duration, -90), 4.05)
        ends = scan(raw(right, -right))                                 # opposite phase: a mono sum would be silent
        self.assertNear(cue_out(ends.ends(), ends.duration, -90), 4.05)

    def test_internal_silence_and_false_ending(self):
        ends = scan(raw(np.concatenate([tone(2, -20), silence(20), tone(1, -30), silence(3)])))
        self.assertNear(cue_out(ends.ends(), ends.duration, None), 23.05)

    def test_abrupt_short_tail_and_silent_audio_have_no_cue_out(self):
        for signal in (tone(3, -20), np.concatenate([tone(3, -20), silence(.4)]), silence(3)):
            ends = scan(raw(signal))
            self.assertIsNone(cue_out(ends.ends(), ends.duration, -90))

    def test_other_markers_limit_it_and_fractions_are_conservative(self):
        ends = scan(raw(np.concatenate([tone(2, -20), silence(3)])))
        self.assertEqual(cue_out(ends.ends(), ends.duration, -90, not_before=3.0), 3.0)
        self.assertIsNone(cue_out(ends.ends(), ends.duration, -90, not_before=5.0))
        ends = scan(raw(np.concatenate([tone(2, -20), tone(3, -89.8)])))
        self.assertIsNone(cue_out(ends.ends(), ends.duration, -89.5))


class FileTests(unittest.TestCase):
    """The real analyzer with the scan attached: one decode, unchanged results, right times."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def make(self, name, signal, rate, channels, *options):
        path = Path(self.directory.name, name)
        data = np.repeat(signal[:, None], channels, 1).astype("<f8").tobytes()
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "f64le", "-ar", str(rate), "-ac",
                        str(channels), "-i", "pipe:0", *options, str(path)], input=data, check=True)
        return path

    def test_formats_rates_and_channels(self):
        cases = [("a.flac", 44100, 2, "s16"), ("b.flac", 48000, 2, "s32"), ("c.flac", 22050, 1, "s16"),
                 ("d.flac", 96000, 2, "s32"), ("e.mp3", 44100, 2, None), ("f.mp3", 48000, 1, None),
                 ("g.m4a", 44100, 2, None), ("h.mp2", 48000, 2, None)]
        from library.services import audio_identity, stereo_analysis
        for name, rate, channels, depth in cases:
            with self.subTest(name):
                signal = np.concatenate([tone(3, -20, rate=rate), silence(3, rate)])
                path = self.make(name, signal, rate, channels, *(["-sample_fmt", depth] if depth else []))
                plain = stereo_analysis.analyze(path, audio_identity.stat_source(path), 4410, .05, 1000)
                result, found = analyze(path, channels)
                self.assertEqual(plain, result)
                self.assertEqual(found.frames, result.identity["frames"])
                self.assertAlmostEqual(cue_out(found.ends(), found.duration, -90), 3.05, delta=.06)

    def test_a_mono_file_is_measured_at_its_own_level(self):
        signal = np.concatenate([tone(2, -20), tone(3, -88.5)])          # -91.5 dBFS after ffmpeg's upmix
        path = self.make("mono.flac", signal, RATE, 1, "-sample_fmt", "s32")
        result, found = analyze(path, 1)
        self.assertIsNone(cue_out(found.ends(), found.duration, -90))
        result, found = analyze(path, 2)                                 # uncorrected: wrongly silent
        self.assertIsNotNone(cue_out(found.ends(), found.duration, -90))

    def test_the_reduced_stream_misses_high_and_quiet_sound(self):
        """Why the 4410 Hz, 16-bit stream cannot decide this: 6 kHz at -40 dBFS vanishes from it."""
        signal = np.concatenate([tone(3, -20), tone(3, -40, hz=6000), silence(3)])
        path = self.make("high.flac", signal, RATE, 2, "-sample_fmt", "s16")
        result, found = analyze(path, 2)
        self.assertAlmostEqual(cue_out(found.ends(), found.duration, -90), 6.05, delta=.01)
        middle = [db for t, db in zip(result.times, result.envelope_db) if 3.2 < t < 5.8]     # not the edges' clicks
        self.assertEqual(max(middle), -120.0)


if __name__ == "__main__":
    unittest.main()
