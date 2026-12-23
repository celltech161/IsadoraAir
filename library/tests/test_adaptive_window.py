"""D4-P's shorter RMS window for short audio: one rule, the same for every caller."""

import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from library.management.commands import analyze_tracks, sync_track_file
from library.models import AnalysisConfig, Artist, Category, CategoryKind, Track
from library.services import (analysis_jobs, audio_identity, cue_markers, media_publication, stereo_analysis,
                              waveform_cache)

RATE, WINDOW, POINTS = SETTINGS = (4410, 0.05, 1000)


def make(path, frames, *, rate=44100, bursts=(), codec=()):
    """Exactly ``frames`` samples of a tone, or silence with a tone in each ``(start, end)`` of ``bursts``."""
    gate = "+".join(f"between(t\\,{a}\\,{b})" for a, b in bursts) or "1"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    f"aevalsrc=0.5*sin(2*PI*440*t)*({gate})|0.3*sin(2*PI*550*t)*({gate}):sample_rate={rate}"
                    f":duration={frames / rate + 1}", "-af", f"atrim=end_sample={frames}", *codec, str(path)], check=True)
    return path


def analyze(path, settings=SETTINGS):
    return stereo_analysis.analyze(path, audio_identity.stat_source(path), *settings)


class RuleTests(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_the_rule_and_its_boundaries(self):
        for seconds, window in ((0.1, 0.01), (19.999, 0.01), (20, 0.02), (49.999, 0.02), (50, 0.05), (7200, 0.05)):
            self.assertEqual(stereo_analysis.effective_window(RATE, WINDOW, seconds), window, seconds)
        for rate, window in ((8820, 0.05), (4410, 0.1), (4410, 0.02), (22050, 0.01)):      # a station's own choice
            self.assertEqual(stereo_analysis.effective_window(rate, window, 5), window)

    def test_one_sample_decides_at_each_boundary_by_the_decoded_length(self):
        for rate in (44100, 48000):
            for seconds, below, at in ((20, 0.01, 0.02), (50, 0.02, 0.05)):
                for frames, window in ((seconds * rate - 1, below), (seconds * rate, at), (seconds * rate + 1, at)):
                    with self.subTest(rate=rate, frames=frames):
                        result = analyze(make(self.root / f"{rate}-{frames}.flac", frames, rate=rate))
                        self.assertEqual((result.identity["frames"], result.window_seconds), (frames, window))
                        self.assertTrue(waveform_cache.identity_consistent(result.identity, result.times[-1], window))

    def test_values_are_those_of_that_window_and_cost_no_second_decode(self):
        for name, codec in (("a.flac", ()), ("a.mp3", ("-b:a", "192k")), ("a.m4a", ("-c:a", "aac"))):
            for seconds in (3, 30, 55):
                path = make(self.root / f"{seconds}{name}", seconds * 44100, codec=codec)
                with self.subTest(path=path.name), patch.object(
                        stereo_analysis, "_decode", wraps=stereo_analysis._decode) as decode:
                    result = analyze(path)
                    self.assertEqual(decode.call_count, 1)
                    pcm = analyze_tracks.decode_audio_to_pcm_stereo(path, RATE)
                    window = {3: 0.01, 30: 0.02, 55: 0.05}[seconds]
                    self.assertEqual(result.window_seconds, window)
                    self.assertEqual((result.samples_left, result.samples_right),
                                     analyze_tracks.compute_stereo_waveform(pcm, RATE, window, POINTS))
                    self.assertEqual(len(result.times), len(pcm) // 4 // int(RATE * window))
                    self.assertLessEqual(len(result.samples_left), POINTS)

    def test_other_settings_are_used_exactly_and_the_point_limit_is_kept(self):
        path = make(self.root / "a.flac", 5 * 44100)
        for settings in ((4410, 0.1, 1000), (8820, 0.05, 1000), (4410, 0.02, 1000)):
            result = analyze(path, settings)
            self.assertEqual(result.window_seconds, settings[1])
            self.assertEqual(len(result.times), result.stereo_frames // int(settings[0] * settings[1]))
        result = analyze(path, (4410, 0.05, 120))
        self.assertEqual((result.window_seconds, len(result.samples_left)), (0.01, 120))

    def test_times_do_not_drift_and_markers_are_within_a_window(self):
        for total, start, end, window in ((19.9, 0.6137, 19.5021, 0.01), (49.9, 0.6137, 49.2021, 0.02), (60, 0.6137, 59.2021, 0.05)):
            with self.subTest(total=total):
                result = analyze(make(self.root / f"{total}.flac", round(total * 44100), bursts=((start, end),)))
                self.assertEqual(result.window_seconds, window)
                width = int(RATE * window)
                self.assertEqual(result.times, [(i * width + width / 2) / RATE for i in range(len(result.times))])
                last = result.times[-1]
                cue = analyze_tracks.detect_cue_in(result.times, result.envelope_db, last, -32, 0.1)
                following = analyze_tracks.detect_next_start(result.times, result.envelope_db, last, -26)
                self.assertLessEqual(abs(cue - start), window)
                self.assertTrue(end - window <= following <= end + 2 * window, following)

    def test_audio_too_short_before_is_still_refused(self):
        with self.assertRaisesRegex(stereo_analysis.AnalysisFailed, "no complete analysis window"):
            analyze(make(self.root / "a.flac", 1323))                   # 30 ms


class CallerTests(TransactionTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.waves = self.root / "waves"
        self.waves.mkdir()
        settings = override_settings(LIBRARY_ROOT=str(self.root / "music"), WAVEFORMS_DIR=str(self.waves),
                                     TRACK_ANALYSIS_BACKEND="d4p")
        settings.enable()
        self.addCleanup(settings.disable)
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = Category.objects.create(code="Short", name="Short", kind=kind)
        (self.root / "music/Short").mkdir(parents=True)
        self.path = make(self.root / "music/Short/a.flac", 12 * 44100, bursts=((1.0, 11.0),))
        self.track = Track.objects.create(
            title="A", artist=Artist.objects.create(name="A"), category=self.category, filepath=str(self.path),
            filename="a.flac", duration_seconds=12)

    def values(self):
        return analysis_jobs.analysis_values(AnalysisConfig.load(), self.category)

    def analyze(self, **kwargs):
        track = Track.objects.get(pk=self.track.pk)
        return analyze_tracks.analyze_one_track(
            (track.pk, track.filepath, track.filename, track.duration_seconds, track.title, "", ""), self.values(),
            self.waves, True, **kwargs)

    def cache(self):
        verdict = waveform_cache.validate(Track.objects.get(pk=self.track.pk))
        self.assertTrue(verdict.trusted, verdict.reason)
        return verdict.payload

    def test_direct_analysis_records_the_window_and_repick_reads_the_fine_envelope(self):
        self.assertTrue(self.analyze())
        payload = self.cache()
        self.assertEqual(payload["analysis"], {"sample_rate": 4410, "window_seconds": 0.01, "waveform_points": 1000,
                                               "envelope_method": "stereo_m2_v1"})
        track = Track.objects.get(pk=self.track.pk)
        self.assertAlmostEqual(track.cue_in_seconds, 1.0, delta=0.01)
        self.assertAlmostEqual(track.next_start_seconds, 11.0, delta=0.02)
        self.assertEqual(analyze_tracks.repick_from_payload(payload, *self.values()[3:]),
                         (track.next_start_seconds, track.cue_in_seconds))

    def test_guarded_publication_and_synchronous_import_use_the_same_window(self):
        self.assertTrue(self.analyze())
        direct = self.cache()
        source = make(self.root / "new.flac", 12 * 44100, bursts=((1.0, 11.0),))
        prepared = media_publication._decode(source, self.path, SETTINGS, "d4p")
        self.assertEqual((prepared.parameters, prepared.window_seconds), (SETTINGS, 0.01))
        self.assertEqual((prepared.times, prepared.envelope_db), (direct["envelope_times"], direct["envelope_db"]))
        media_publication.publish([(source, self.path)])
        self.assertEqual(self.cache()["analysis"], direct["analysis"])
        self.assertEqual(self.cache()["envelope_db"], direct["envelope_db"])
        sync_track_file.sync_track_file(str(self.path))
        self.assertEqual(self.cache()["analysis"], direct["analysis"])

    def test_legacy_analysis_keeps_the_configured_window(self):
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
            self.assertTrue(self.analyze())
            self.assertEqual(self.cache()["analysis"], {"sample_rate": 4410, "window_seconds": 0.05, "waveform_points": 1000})
            prepared = media_publication._decode(self.path, self.path, SETTINGS, "legacy")
            self.assertEqual((prepared.window_seconds, len(prepared.times)), (0.05, 240))
            self.assertTrue(self.settled())

    def settled(self):
        config = analysis_jobs.configuration(self.values(), self.category)
        return analysis_jobs.analyzed_since(Track.objects.get(pk=self.track.pk), self.values(), config,
                                            timezone.now() - timedelta(hours=1))

    def test_a_queued_request_is_settled_by_this_window_only(self):
        self.assertTrue(self.analyze())
        self.assertTrue(self.settled())
        with patch.object(stereo_analysis, "effective_window", return_value=0.05):      # as measured before this change
            self.assertTrue(self.analyze())
        self.assertFalse(self.settled())
        AnalysisConfig.objects.update(analysis_window_seconds=0.1)
        self.assertFalse(self.settled())
        self.assertTrue(self.analyze())
        self.assertEqual(self.cache()["analysis"]["window_seconds"], 0.1)
        self.assertTrue(self.settled())

    def test_a_process_that_still_holds_the_older_analyzer_records_the_window_it_used(self):
        """A service that an update does not restart can load the new callers beside its older stereo_analysis,
        whose result has no window_seconds and was measured with the configured window."""
        real = stereo_analysis.analyze

        def older(*args, **kwargs):
            with patch.object(stereo_analysis, "effective_window", side_effect=lambda rate, window, seconds: window):
                values = vars(real(*args, **kwargs)).copy()
            del values["window_seconds"]
            return SimpleNamespace(**values)

        with patch.object(stereo_analysis, "analyze", older):
            self.assertTrue(self.analyze())
            payload = self.cache()
            self.assertEqual((payload["analysis"]["window_seconds"], len(payload["envelope_times"])), (0.05, 240))
            prepared = media_publication._decode(self.path, self.path, SETTINGS, "d4p")
            self.assertEqual((prepared.window_seconds, len(prepared.times)), (0.05, 240))
        self.assertFalse(self.settled())              # a waiting request still gets the finer analysis
        self.assertTrue(self.analyze())
        self.assertEqual(self.cache()["analysis"]["window_seconds"], 0.01)

    def test_a_protected_marker_stays(self):
        self.assertTrue(cue_markers.operator_edit(
            self.track.pk, expected_revision=cue_markers.snapshot(self.track.pk)["cue_marker_revision"], user=None,
            values={"next_start_seconds": 7.5}).ok)
        self.assertTrue(self.analyze())
        track = Track.objects.get(pk=self.track.pk)
        self.assertEqual(track.next_start_seconds, 7.5)
        self.assertAlmostEqual(track.cue_in_seconds, 1.0, delta=0.01)
