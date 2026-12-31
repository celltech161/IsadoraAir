"""D4-P measures mono at its own level, and Repick knows the older envelopes that are 3.01 dB too low (docs/ANALYSIS_WINDOWS.md)."""
import math
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from library.management.commands import analyze_tracks, sync_track_file
from library.models import AnalysisConfig, Category, Track, TrackAnalysisJob
from library.services import (analysis_jobs, audio_identity, cue_markers, cue_out, media_publication, playout_end,
                              stereo_analysis, waveform_cache)
from library.tests.earlier_analysis import compute_envelope, earlier_analysis, pcm
from library.tests.test_cue_out import NEXT, RATE, SETTINGS, Station, silence, tone, write

DROP = 20 * math.log10(math.sqrt(2))
real_command, real_analyze = stereo_analysis._command, stereo_analysis.analyze


def older_analyze(*args, **kwargs):
    """The analyzer of r0180: "-ac 2" for mono too, and no mark."""
    def command(source, rate, stream, *outputs):
        return real_command(source, rate, {**stream, "mono": False}, *outputs)
    with patch.object(stereo_analysis, "_command", command):
        result = real_analyze(*args, **kwargs)
    if result.tail:
        result.tail.pop(stereo_analysis.ENVELOPE_GAIN, None)
    return result


def r0180():
    return patch.object(stereo_analysis, "analyze", older_analyze)


def analyze(path):
    return stereo_analysis.analyze(path, audio_identity.stat_source(path), *SETTINGS)


def level(sound, db):
    return sound * 10 ** (db / 20)


def programme():
    """12 s whose level crosses both thresholds between its real level and 3 dB less: RMS is 3 dB under the peak."""
    return np.concatenate([silence(1), tone(2, -28), tone(5, -12), tone(2, -21.5), silence(2)])


class MeasurementTests(SimpleTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def both(self, name, signal, channels=1, *options):
        path = write(self.root / name, signal, RATE, channels, *options)
        with r0180():
            before = analyze(path)
        return path, before, analyze(path)

    def native(self, path, window):
        return compute_envelope(pcm(path, 4410, 1), 4410, window)

    def test_mono_equals_its_own_samples_on_both_decoding_paths(self):
        for name, options, strategy in (("a.flac", ("-sample_fmt", "s16"), "single"), ("a.wav", (), "fallback"),
                                        ("a.mp3", ("-b:a", "128k"), "fallback"), ("a.m4a", ("-c:a", "aac"), "fallback")):
            with self.subTest(name):
                path, before, after = self.both(name, programme(), 1, *options)
                self.assertEqual(after.strategy == "single", strategy == "single")
                self.assertEqual((after.times, after.envelope_db), self.native(path, after.window_seconds))
                loud = [b - a for a, b in zip(before.envelope_db, after.envelope_db) if b > -40]
                self.assertAlmostEqual(float(np.median(loud)), DROP, delta=0.002)
                self.assertEqual(after.tail, {**before.tail, "envelope_gain": "unity"})        # Cue Out measures as before
                self.assertEqual(after.identity, before.identity)
                self.assertEqual(after.identity, audio_identity.compute(path))
                self.assertEqual(after.samples_left, after.samples_right)
                self.assertLessEqual(max(abs(a - b) for a, b in zip(after.samples_left, before.samples_left)), 1)

    def test_no_decode_is_added(self):
        for name, launches in (("a.flac", 1), ("a.wav", 2)):
            path = write(self.root / name, programme(), RATE, 1)
            with patch.object(stereo_analysis.subprocess, "Popen", wraps=subprocess.Popen) as popen:
                analyze(path)
            self.assertEqual(sum(call.args[0][0] == "ffmpeg" for call in popen.call_args_list), launches, name)

    def test_two_channels_run_the_same_command_and_give_the_same_result(self):
        stereo = np.stack([programme(), level(programme(), -7)], 1)
        for name, signal in (("dual.flac", programme()), ("stereo.flac", stereo), ("dual.wav", programme()), ("stereo.mp3", stereo)):
            with self.subTest(name):
                _, before, after = self.both(name, signal, 2)
                self.assertEqual(vars(after), vars(before))
        for descriptor in (None, 9):
            command = real_command("x", 4410, {"index": 0, "sample_rate": "44100", "mono": False}, descriptor)
            self.assertNotIn("pan=", " ".join(command))

    def test_silence_full_scale_and_beyond(self):
        _, before, after = self.both("silence.flac", silence(3))
        self.assertEqual(set(after.envelope_db), {-120.0})
        self.assertEqual(after.envelope_db, before.envelope_db)
        square = np.sign(tone(3, 0, hz=100))
        for name, peak, options in (("full.flac", 0.9999, ()), ("over.wav", 1.4, ("-c:a", "pcm_f32le"))):
            path, _, after = self.both(name, square * peak, 1, *options)
            self.assertEqual(after.envelope_db, self.native(path, 0.01)[1])
            self.assertLessEqual(max(after.envelope_db), 0)          # the cache accepts at most +0.5 dB

    def test_several_streams_are_copied_only_if_every_one_is_mono(self):
        mono = write(self.root / "mono.flac", programme(), RATE, 1)
        left = write(self.root / "stereo.flac", np.stack([programme(), tone(12, -9, hz=700)], 1))
        for name, second, copied in (("mixed.m4a", left, False), ("mono.m4a", mono, True)):
            path = self.root / name
            subprocess.run(["ffmpeg", "-v", "error", "-i", str(mono), "-i", str(second), "-map", "0:a", "-map", "1:a", "-c:a",
                            "aac", str(path)], check=True)
            with r0180():
                before = analyze(path)
            after = analyze(path)
            self.assertEqual(after.tail["unsupported"], "audio streams")
            self.assertEqual("envelope_gain" in after.tail, copied)
            if copied:
                self.assertEqual(after.envelope_db, self.native(path, 0.01)[1])
            else:
                self.assertEqual(vars(after), vars(before))

    def test_a_failed_tail_scan_leaves_the_envelope_unmarked(self):
        path = write(self.root / "a.flac", programme(), RATE, 1)
        with patch.object(cue_out.TailScan, "table", return_value=None):
            result = analyze(path)
        self.assertIsNone(result.tail)
        self.assertEqual(result.envelope_db, self.native(path, 0.01)[1])


class ShiftTests(SimpleTestCase):
    IDENTITY = {"sha256": "a" * 64, "frames": 1000, "sample_rate": 100}
    TAIL = {"version": cue_out.VERSION, "audio_sha256": "a" * 64, "source_channels": 1,
            "last_frames": [0] * (len(cue_out.LEVELS) + 1)}

    def payload(self, tail=None, method="stereo_m2_v1", **levels):
        analysis = {} if method is None else {"envelope_method": method}
        return {"analysis": analysis, "audio_identity": self.IDENTITY, "tail": tail, **levels}

    def test_only_a_known_attenuated_envelope_is_compensated(self):
        shift = lambda **change: stereo_analysis.threshold_shift(self.payload({**self.TAIL, **change}))
        self.assertAlmostEqual(shift(), -DROP, places=9)
        for change in ({"envelope_gain": "unity"}, {"envelope_gain": "something later"}, {"source_channels": 2},
                       {"source_channels": 6}, {"source_channels": None}, {"unsupported": "audio streams"},
                       {"audio_sha256": "b" * 64}, {"version": 99}, {"last_frames": None}):
            self.assertEqual(shift(**change), 0, change)
        for tail in (None, {}, "damaged", []):
            self.assertEqual(stereo_analysis.threshold_shift(self.payload(tail)), 0)
        for method in (None, "other"):
            self.assertEqual(stereo_analysis.threshold_shift(self.payload(self.TAIL, method)), 0)
        self.assertEqual(stereo_analysis.threshold_shift({"envelope_times": [1], "envelope_db": [1]}), 0)      # before version 2

    def test_a_very_low_threshold_never_reaches_digital_silence(self):
        times = [0.5 + n for n in range(5)]
        payload = self.payload(self.TAIL, envelope_times=times, envelope_db=[-120.0, -120.0, -20.0, -120.0, -120.0],
                               analysis_duration=4.5)
        self.assertEqual(analyze_tracks.repick_from_payload(payload, -119, -119, 0.1), (3.5, 2.5))


class StationTests(Station, TestCase):
    def setUp(self):
        super().setUp()
        AnalysisConfig.objects.update(next_start_threshold_db=-26, cue_in_threshold_db=-32)
        self.audio_mono()

    def audio_mono(self, signal=None):
        write(self.path, programme() if signal is None else signal, RATE, 1, "-sample_fmt", "s16")

    def cues(self):
        row = self.row()
        return row.next_start_seconds, row.cue_in_seconds

    def history(self):
        """The cue points of r0180, which are wrong, and those of a new analysis; ends with r0180's cache and markers."""
        self.assertTrue(self.analyze())
        right = self.cues()
        with r0180():
            self.assertTrue(self.analyze())
        self.assertNotIn("envelope_gain", self.cache()["tail"])
        wrong = self.cues()
        self.assertGreater(right[0] - wrong[0], 1.5)
        self.assertGreater(wrong[1] - right[1], 1.5)
        return wrong, right

    def test_reanalysis_corrects_the_cue_points_and_marks_the_cache(self):
        wrong, right = self.history()
        cue_out_before = self.row().cue_out_seconds
        self.assertAlmostEqual(cue_out_before, 10.05, delta=0.002)
        self.assertTrue(self.analyze())
        self.assertEqual(self.cues(), right)
        self.assertEqual(self.row().cue_out_seconds, cue_out_before)
        self.assertEqual(self.cache()["tail"]["envelope_gain"], "unity")
        self.assertEqual(self.cache()["analysis"]["envelope_method"], "stereo_m2_v1")

    def test_repick_corrects_an_older_envelope_without_decoding_or_rewriting_it(self):
        for category in (False, True):
            wrong, right = self.history()
            stored = Path(self.row().waveform_path).read_bytes()
            with patch.object(stereo_analysis, "analyze", side_effect=AssertionError("decoded")):
                self.assertEqual(self.repick(category).status_code, 200)
            self.assertEqual(self.cues(), right, f"category {category}")
            self.assertEqual(Path(self.row().waveform_path).read_bytes(), stored)

    def test_repick_does_not_compensate_a_corrected_legacy_stereo_or_unknown_envelope(self):
        self.assertTrue(self.analyze())
        right = self.cues()
        self.repick()
        self.assertEqual(self.cues(), right)
        self.repick(category=True)
        self.assertEqual(self.cues(), right)

        wrong, _ = self.history()
        for change in (lambda p: p.pop("tail"), lambda p: p.update(tail=None), lambda p: p["tail"].update(source_channels=2)):
            with r0180():
                self.analyze()
            self.edit_cache(change)
            self.assertEqual(self.repick().status_code, 200)
            self.assertEqual(self.cues(), wrong)

        with earlier_analysis():
            self.assertTrue(self.analyze())
            legacy = self.cues()
            self.repick()
        self.assertEqual(self.cues(), legacy)
        self.assertAlmostEqual(legacy[0], right[0], delta=0.06)

        write(self.path, programme())                                      # the same sound as dual mono
        with r0180():
            self.assertTrue(self.analyze())
        before = self.cues()
        self.repick()
        self.assertEqual(self.cues(), before)

    def test_category_thresholds_are_compensated_too(self):
        Category.objects.filter(pk=self.category.pk).update(next_start_threshold_db_override=-16, cue_in_threshold_db_override=-16)
        self.assertTrue(self.analyze())
        right = self.cues()
        with r0180():
            self.analyze()
        self.repick(category=True)
        self.assertEqual(self.cues(), right)
        self.assertAlmostEqual(right[1], 3, delta=0.02)

    def test_locked_and_legacy_protected_cue_points_stay(self):
        self.history()
        self.edit(next_start_seconds=7.0)
        for action in (self.analyze, self.repick, lambda: self.repick(category=True)):
            action()
            self.assertEqual(self.row().next_start_seconds, 7.0)
            self.assertEqual(self.row().cue_marker_state[NEXT]["protection"], "locked")

    def settled(self):
        values = analysis_jobs.analysis_values(AnalysisConfig.load(), self.category)
        return analysis_jobs.analyzed_since(self.row(), values, analysis_jobs.configuration(values, self.category),
                                            timezone.now() - timedelta(minutes=5))

    def test_a_queued_request_is_settled_only_by_the_corrected_cue_points(self):
        self.assertTrue(self.analyze())
        self.assertTrue(self.settled())
        with r0180():
            self.assertTrue(self.analyze())                                # a service not restarted yet
        self.assertFalse(self.settled())                                   # its cue points are not what an analysis gives now
        self.repick()
        self.assertTrue(self.settled())

    def test_nothing_is_queued_for_an_older_envelope(self):
        with r0180():
            self.assertTrue(self.analyze())
        analysis_jobs.sweep()
        self.assertFalse(Track.objects.filter(analysis_requested_at__isnull=False).exists())
        self.assertFalse(TrackAnalysisJob.objects.exists())

    def test_the_cue_out_of_a_corrected_waveform_is_played(self):
        self.assertTrue(self.analyze())
        self.assertAlmostEqual(self.row().cue_out_seconds, 10.05, delta=0.002)
        self.assertIsNotNone(waveform_cache.current_audio_revision(self.row()))
        end, reason = playout_end.verdict(self.row(), current_revision=lambda: waveform_cache.current_audio_revision(self.row()))
        self.assertIsNotNone(end, reason)


class PublicationTests(Station, TransactionTestCase):
    def test_every_way_of_delivering_a_file_stores_the_corrected_envelope(self):
        source = write(self.root / "new.flac", programme(), RATE, 1, "-sample_fmt", "s16")
        media_publication.publish([(source, self.path)])
        self.track.refresh_from_db()
        self.assertEqual(self.cache()["tail"]["envelope_gain"], "unity")
        published = self.track.next_start_seconds, self.track.cue_in_seconds
        self.assertAlmostEqual(published[0], 10, delta=0.02)
        self.assertAlmostEqual(published[1], 1, delta=0.02)
        with r0180():
            sync_track_file.sync_track_file(str(self.path))                # the synchronous import of the ingest scripts
        self.assertNotIn("envelope_gain", self.cache()["tail"])
        sync_track_file.sync_track_file(str(self.path))
        self.assertEqual(self.cache()["tail"]["envelope_gain"], "unity")
        self.assertEqual((self.row().next_start_seconds, self.row().cue_in_seconds), published)
