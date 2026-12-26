"""Hidden Track Detection: which waveforms it calls reliable, and the level of older mono ones (r0188)."""
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from library.models import Artist, Category, CategoryKind, Track, TrackAnalysisJob
from library.services import audio_identity, cue_markers, cue_out, hidden_track_detection as h, stereo_analysis, waveform_cache
from library.tests import test_incomplete_last_frame as last_frame, test_range_analysis as ranges
from library.tests.test_cue_out import RATE, silence, tone, write
from library.tests.test_hidden_track_detection import build_envelope
from library.tests.test_mono_envelope import DROP, older_analyze

NO_MARKERS = {name: None for name in cue_markers.MARKERS}
GAP = [(90, -10.0), (25, -70.0), (40, -10.0)]
MONO = {"version": cue_out.VERSION, "source_channels": 1, "last_frames": [0] * (len(cue_out.LEVELS) + 1)}


def payload(audio, times, db, *, track_id=1, tail=None):
    """What the D4-P analyzer writes for this audio file."""
    identity = {"algorithm": audio_identity.ALGORITHM, "sha256": "a" * 64, "sample_rate": 44100, "channels": audio_identity.CHANNELS,
                "sample_format": audio_identity.SAMPLE_FORMAT, "frames": round(times[-1] * 44100), "decoder": "test"}
    made = waveform_cache.build_payload(
        track_id, identity=identity, source=audio_identity.stat_source(audio), writer="analysis", started_ns=1,
        analysis={"sample_rate": 4410, "window_seconds": 0.05, "waveform_points": 4}, analysis_duration=times[-1], times=times,
        envelope_db=db, samples_left=[1, 2], samples_right=[1, 2], envelope_method=stereo_analysis.ENVELOPE_METHOD)
    made.update(marker_revision=0, markers=dict(NO_MARKERS))
    if tail:
        made["tail"] = {**tail, "audio_sha256": identity["sha256"]}
    return made


def by_the_scanner(track, path=None):
    loaded = h.load_envelope(str(path or track.waveform_path))
    return h._verdict(track, loaded) if loaded.ok else REAL(track, path)


REAL = waveform_cache.validate


class RangeVerdicts(ranges.CacheTests):
    """Every case of the validator's own range tests, put to the scanner's route to it."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(waveform_cache, "validate", by_the_scanner))


class LastFrameVerdicts(last_frame.TrustTests):
    """The same for a waveform whose last MP3 frame is incomplete."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(waveform_cache, "validate", by_the_scanner))


class VerdictTests(SimpleTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.audio = self.folder / "a.flac"
        self.audio.write_bytes(b"audio")
        self.times, self.db = build_envelope(GAP)

    def verdicts(self, change=None, track=None):
        made = payload(self.audio, self.times, self.db)
        if change:
            change(made)
        cache = self.folder / "1.json"
        cache.write_text(json.dumps(made))
        row = SimpleNamespace(**{"pk": 1, "filepath": str(self.audio), "waveform_path": str(cache), "cue_marker_revision": 0,
                                 "duration_seconds": self.times[-1], **NO_MARKERS, **(track or {})})
        return by_the_scanner(row), REAL(row)

    def test_the_same_verdict_as_everywhere_else(self):
        def swap(p):
            p["envelope_times"][3], p["envelope_times"][4] = p["envelope_times"][4], p["envelope_times"][3]
        cases = {
            "trusted": (None, {}), "stale_markers": (None, {"cue_marker_revision": 3}),
            "inconsistent": (None, {"cue_in_seconds": 5.0}), "newer": (lambda p: p.update(marker_revision=9), {}),
            "duration": (None, {"duration_seconds": 300.0}), "moved": (None, {"filepath": str(self.folder / "b.flac")}),
            "wrong track": (lambda p: p.update(track_id=2), {}), "no schema": (lambda p: [p.pop("schema"), p.pop("schema_version")], {}),
            "version": (lambda p: p.update(schema_version=9), {}), "method": (lambda p: p["analysis"].update(envelope_method="x"), {}),
            "no identity": (lambda p: p.update(audio_identity=None), {}), "no picture": (lambda p: p.update(samples_left=[], samples_right=[]), {}),
            "uneven picture": (lambda p: p.update(samples_left=[1]), {}), "order": (swap, {}),
            "loud": (lambda p: p["envelope_db"].__setitem__(5, 3.0), {}), "quiet": (lambda p: p["envelope_db"].__setitem__(5, -130.0), {}),
            "before zero": (lambda p: p["envelope_times"].__setitem__(0, -1.0), {}),
            "past the end": (lambda p: p.update(analysis_duration=60.0), {}), "no duration": (lambda p: p.update(analysis_duration=None), {}),
            "source": (lambda p: p["source"].update(ctime_ns=1), {}), "generation": (lambda p: p.update(generation={}), {}),
        }
        seen = set()
        for name, (change, track) in cases.items():
            with self.subTest(name):
                ours, theirs = self.verdicts(change, track)
                self.assertEqual((ours.status, ours.reason), (theirs.status, theirs.reason))
                seen.add(ours.status)
        self.assertGreaterEqual(len(seen), 9)
        self.assertLessEqual(seen - {waveform_cache.TRUSTED, waveform_cache.TRUSTED_STALE_MARKERS}, set(h.UNVERIFIED_LABELS))

    def test_metadata_of_the_wrong_kind_is_unverified_and_not_an_error(self):
        for change in (lambda p: p.update(analysis="x"), lambda p: p.update(analysis=["x"]), lambda p: p.update(source=7),
                       lambda p: p.update(tail="x"), lambda p: p.update(verification=7), lambda p: p.update(markers=[1])):
            made = payload(self.audio, self.times, self.db)
            change(made)
            (self.folder / "1.json").write_text(json.dumps(made))
            row = (1, "t", "a", "", self.times[-1], str(self.folder / "1.json"), str(self.audio), 0, *[None] * 8)
            results, counts = h._process_track_rows([row], h.DetectionSettings())
            self.assertEqual((len(results), counts["skipped_total"], counts["unverified_total"]),
                             (1, 0, int(made.get("tail") != "x")))              # the tail is not part of the verdict
        with patch.object(waveform_cache, "validate_payload", side_effect=TypeError("odd")), self.assertLogs(h.log, "WARNING"):
            results, counts = h._process_track_rows([row], h.DetectionSettings())
        self.assertEqual((len(results), results[0]["verified"], counts["unverified_total"]), (1, False, 1))


class MonoLevelTests(SimpleTestCase):
    def scan(self, spec, tail, **settings):
        with tempfile.TemporaryDirectory() as tmp:
            audio, cache = Path(tmp) / "a.flac", Path(tmp) / "1.json"
            audio.write_bytes(b"audio")
            times, db = build_envelope(spec)
            made = payload(audio, times, db, tail=tail)
            if settings.pop("legacy", False):
                made.pop("schema"), made.pop("schema_version")
            cache.write_text(json.dumps(made))
            row = (1, "t", "a", "", times[-1], str(cache), str(audio), 0, *[None] * 8)
            results, counts = h._process_track_rows([row], h.DetectionSettings(**settings))
            return results, counts["mono_corrected"]

    def test_only_a_known_attenuated_envelope_is_raised(self):
        noise = [(90, -10.0), (25, -52.0), (40, -10.0)]             # really -48.99 dB: not silence
        faint = [(90, -10.0), (25, -70.0), (40, -37.0)]             # really -33.99 dB: resumed audio
        for tail, corrected in ((MONO, 1), (None, 0), ({**MONO, "source_channels": 2}, 0), ({**MONO, "envelope_gain": "unity"}, 0),
                                ({**MONO, "version": 99}, 0), ({**MONO, "unsupported": "audio streams"}, 0)):
            with self.subTest(tail=tail):
                results, count = self.scan(noise, tail)
                self.assertEqual((len(results), count), (0 if corrected else 1, corrected))
                results, count = self.scan(faint, tail)
                self.assertEqual((len(results), count), (1 if corrected else 0, corrected))
        self.assertAlmostEqual(self.scan(faint, MONO)[0][0]["representative_level_db"], -37 + DROP, places=6)
        results, count = self.scan(noise, MONO, legacy=True)
        self.assertEqual((len(results), count, results[0]["verified"]), (1, 0, False))

    def test_digital_silence_stays_silent(self):
        results, count = self.scan([(90, -10.0), (25, -120.0), (40, -10.0)], MONO, silence_threshold_db=-119.0)
        self.assertEqual((len(results), count), (1, 1))

    def test_real_mono_audio_gives_the_result_of_a_new_analysis(self):
        """A gap with room noise at -48.5 dB, a hidden song at -33.5 dB (RMS): both on the wrong side in r0180's envelope."""
        sound = np.concatenate([tone(30, -9), tone(8, -45.5), tone(8, -9), silence(8), tone(8, -30.5)])
        settings = h.DetectionSettings(min_silence_seconds=6, min_resumed_audio_seconds=6, min_position_seconds=10)
        with tempfile.TemporaryDirectory() as tmp:
            audio, found = Path(tmp) / "a.flac", {}
            write(audio, sound, RATE, 1, "-sample_fmt", "s16")
            for name, analyze in (("r0180", older_analyze), ("now", stereo_analysis.analyze)):
                result = analyze(audio, audio_identity.stat_source(audio), 4410, 0.05, 1000)
                made = payload(audio, result.times, result.envelope_db)
                made.update(audio_identity=result.identity, tail=result.tail)
                cache = Path(tmp) / "1.json"
                cache.write_text(json.dumps(made))
                row = (1, "t", "a", "", result.times[-1], str(cache), str(audio), 0, *[None] * 8)
                results, counts = h._process_track_rows([row], settings)
                self.assertEqual((counts["unverified_total"], counts["mono_corrected"]), (0, int(name == "r0180")))
                found[name] = results
                if name == "r0180":
                    as_stored = h.detect_hidden_track_candidates(
                        result.times, result.envelope_db, silence_threshold_db=-50, min_silence_seconds=6, resumed_audio_threshold_db=-35,
                        min_resumed_audio_seconds=6, required_active_ratio=0.6, min_position_seconds=10)
        self.assertEqual([round(c.silence_start) for c in as_stored], [30])          # r0187: the noise, not the silence
        old, new = found["r0180"], found["now"]
        self.assertEqual([round(r["silence_start"]) for r in new], [46])
        self.assertEqual(len(old), 1)
        self.assertAlmostEqual(old[0].pop("representative_level_db"), new[0].pop("representative_level_db"), delta=0.05)
        self.assertEqual(old, new)


@override_settings(SECURE_SSL_REDIRECT=False)
class ReportTests(TestCase):
    BODY = {"silence_threshold_db": "-50", "min_silence_seconds": "20", "resumed_audio_threshold_db": "-35",
            "min_resumed_audio_seconds": "15", "required_active_ratio_percent": "60", "min_position_seconds": "60",
            "category": "HTTRUST"}

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        kind, _ = CategoryKind.objects.get_or_create(code="test-ht-trust", defaults={"name": "Test"})
        self.category = Category.objects.create(code="HTTRUST", name="HT Trust", kind=kind)
        self.artist, _ = Artist.get_or_create_ci("Trust Artist")
        self.client.force_login(User.objects.create_superuser("httrust", "httrust@example.invalid", "pw"))

    def track(self, name, spec=GAP, change=None):
        audio, cache = self.folder / f"{name}.flac", self.folder / f"{name}.json"
        audio.write_bytes(b"audio")
        times, db = build_envelope(spec)
        track = Track.objects.create(filepath=str(audio), filename=audio.name, title=name, artist=self.artist, category=self.category,
                                     duration_seconds=times[-1], ready2air=True, waveform_path=str(cache))
        made = payload(audio, times, db, track_id=track.pk)
        made.update(marker_revision=track.cue_marker_revision, markers={n: getattr(track, n) for n in cue_markers.MARKERS})
        if change:
            change(made)
        cache.write_text(json.dumps(made))
        return track

    def scan(self):
        return self.client.post(reverse("library:api-hidden-track-scan"), data=self.BODY).json()

    def test_nothing_unreliable_goes_unsaid(self):
        good = self.track("good")
        changed, quiet = self.track("changed"), self.track("quiet", [(120, -10.0)])
        for track in (changed, quiet):
            os.utime(track.filepath, (1, 1))
        broken, missing, older = self.track("broken"), self.track("missing"), self.track("older", change=lambda p: [p.pop("schema"), p.pop("schema_version")])
        Path(broken.waveform_path).write_text("{")
        os.unlink(missing.waveform_path)
        gone = self.track("gone")
        os.unlink(gone.filepath)
        data = self.scan()
        summary = data["summary"]
        self.assertEqual({r["track_id"]: r["verified"] for r in data["results"]},
                         {good.pk: True, changed.pk: False, older.pk: False, gone.pk: False})
        self.assertTrue(all(bool(r["unverified_reason"]) != r["verified"] for r in data["results"]))
        self.assertEqual((summary["tracks_considered"], summary["waveforms_scanned"], summary["skipped_total"], summary["unverified_total"]),
                         (7, 5, 2, 4))
        self.assertEqual(summary["unverified"], {h.UNVERIFIED_LABELS["unverified_audio"]: 3, h.UNVERIFIED_LABELS["legacy"]: 1})
        self.assertEqual({a["track_id"]: a["scanned"] for a in summary["attention"]},
                         {changed.pk: True, quiet.pk: True, broken.pk: False, missing.pk: False, older.pk: True, gone.pk: True})
        self.assertTrue(all(a["reason"] and a["track_url"] == reverse("library:track-detail", args=[a["track_id"]]) for a in summary["attention"]))

    def test_the_scan_asks_for_no_analysis_and_writes_nothing(self):
        track = self.track("changed")
        os.utime(track.filepath, (1, 1))
        jobs = list(TrackAnalysisJob.objects.values())
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.folder.iterdir()}
        row = Track.objects.values().get(pk=track.pk)
        self.scan()
        self.assertEqual(list(TrackAnalysisJob.objects.values()), jobs)
        self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.folder.iterdir()}, before)
        self.assertEqual(Track.objects.values().get(pk=track.pk), row)
