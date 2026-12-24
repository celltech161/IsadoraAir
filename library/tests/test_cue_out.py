"""Automatic Cue Out: detection, settings, marker rules, publication, Repick and analysis jobs (docs/CUE_OUT.md)."""
import json
import math
import subprocess
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from isadoraair.announcements import renderer
from library.management.commands import analyze_tracks, sync_track_file
from library.models import AnalysisConfig, Artist, Category, CategoryKind, Track, TrackAnalysisJob
from library.services import (analysis_jobs, analysis_worker, audio_identity, cue_markers, cue_out, media_publication,
                              range_analysis,
                              stereo_analysis, waveform_cache)
from monitoring.models import SystemEvent

RATE, FULL = 44100, 2 ** 31
OUT, NEXT, OUTRO = "cue_out_seconds", "next_start_seconds", "outro_starts_seconds"
SETTINGS = (4410, 0.05, 1000)


def tone(seconds, db, hz=1000, rate=RATE):
    return 10 ** (db / 20) * np.sin(2 * np.pi * hz * np.arange(int(seconds * rate)) / rate)


def silence(seconds, rate=RATE):
    return np.zeros(int(seconds * rate))


def raw(left, right=None):
    return (np.stack([left, left if right is None else right], 1) * (FULL - 1)).astype("<i4").tobytes()


def write(path, signal, rate=RATE, channels=2, *options):
    data = np.repeat(signal[:, None], channels, 1) if signal.ndim == 1 else signal
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "f64le", "-ar", str(rate), "-ac",
                    str(data.shape[1]), "-i", "pipe:0", *options, str(path)], input=data.astype("<f8").tobytes(), check=True)
    return Path(path)


def scanned(data, sizes=(65536,), channels=2):
    scan, at, n = cue_out.TailScan(RATE, channels), 0, 0
    while at < len(data):
        size = sizes[n % len(sizes)]
        scan.add(data[at:at + size])
        at, n = at + size, n + 1
    identity = {"sha256": "a" * 64, "frames": len(data) // 8, "sample_rate": RATE}
    return scan.table(identity), identity


def proposal(signal, threshold=-90, **kwargs):
    """``threshold`` None: digital silence only."""
    table, identity = scanned(signal if isinstance(signal, bytes) else raw(signal), **kwargs)
    assert cue_out.usable(json.loads(json.dumps(table)), identity)
    return cue_out.propose(table, identity, cue_out.DIGITAL if threshold is None else cue_out.THRESHOLD, threshold)


class DetectorTests(SimpleTestCase):
    def near(self, value, expected, tolerance=0.002):
        self.assertIsNotNone(value)
        self.assertAlmostEqual(value, expected, delta=tolerance)

    def test_every_level_equals_a_plain_search_of_the_whole_signal(self):
        random = np.random.default_rng(1)
        parts = [random.normal(0, 10 ** (db / 20), 9000) for db in (-20, -200, -58, -75, -88, -104, -118, -200)]
        data = raw(np.clip(np.concatenate(parts), -1, 1), np.clip(np.concatenate(parts[::-1]), -1, 1) * 0.001)
        frames = np.abs(np.frombuffer(data, "<i4").reshape(-1, 2).astype(np.int64)).max(axis=1)
        for sizes in ((65536,), (7, 100001, 13), (262144,)):              # pipes deliver partial frames
            table, _ = scanned(data, sizes)
            limits = cue_out.TailScan(RATE).limits.tolist()
            self.assertEqual(table["last_frames"], [
                int(above[-1]) + 1 if len(above := np.nonzero(frames > limit)[0]) else 0 for limit in limits])

    def test_a_quiet_recording_is_searched_once_and_little_of_it_is_kept(self):
        noise = raw(np.random.default_rng(4).uniform(-1, 1, 60 * RATE) * 0.0003)                   # never above -70 dBFS
        fading = raw(np.random.default_rng(5).uniform(-1, 1, 60 * RATE) * 10 ** (-np.arange(60 * RATE) / RATE / 10))
        for data in (noise, fading):
            scan = cue_out.TailScan(RATE)
            with patch.object(scan, "_scan", wraps=scan._scan) as search:
                for at in range(0, len(data), 65536):
                    scan.add(data[at:at + 65536])
                    self.assertLessEqual(len(scan.pending), len(scan.limits))
                search.assert_not_called()
                scan.table({"sha256": "a" * 64, "frames": 60 * RATE})
                self.assertLessEqual(search.call_count, len(scan.limits))

    def test_a_sample_exactly_at_the_level_is_silence_and_one_step_above_is_not(self):
        for level in (-60, -90, -110):
            limit = int(10 ** (level / 20) * FULL)
            for value, expected in ((limit, 1.05), (-limit, 1.05), (limit + 1, 3.05), (-limit - 1, 3.05)):
                signal = np.zeros((5 * RATE, 2), "<i4")
                signal[:RATE] = FULL // 4
                signal[3 * RATE - 1, 1] = value
                self.near(proposal(signal.tobytes(), level), expected, 0.0011)

    def test_silence_near_silence_and_dither(self):
        ending = np.concatenate([tone(2, -20), silence(3)])
        for level in (None, -110, -100, -90, -60):
            self.near(proposal(ending, level), 2.05)
        for level in (-105, -90, -70):
            self.near(proposal(np.concatenate([tone(2, -20), tone(3, level - 1)]), level), 2.05)
            self.assertIsNone(proposal(np.concatenate([tone(2, -20), tone(3, level + 1)]), level))
        random = np.random.default_rng(2)
        dithered = np.round(ending * 32767 + random.random(len(ending)) - random.random(len(ending))) / 32768
        self.assertEqual([proposal(dithered, level) for level in (None, -100)], [None, None])
        self.near(proposal(dithered), 2.05)                              # one 16-bit step is -90.3 dBFS

    def test_a_fade_and_a_reverb_tail_are_kept_to_the_threshold(self):
        t = np.arange(10 * RATE) / RATE
        noise = np.random.default_rng(3).uniform(-1, 1, len(t))
        for carrier in (np.sin(2 * np.pi * 440 * t), noise):
            fade = np.concatenate([tone(1, -20), carrier * 10 ** ((-20 - 10 * t) / 20), silence(2)])
            for level, seconds in ((-70, 6), (-80, 7), (-90, 8), (-100, 9)):
                self.near(proposal(fade, level), seconds + 0.05, 0.02)

    def test_later_sound_always_wins(self):
        self.near(proposal(np.concatenate([tone(2, -20), silence(20), tone(1, -30), silence(3)]), None), 23.05)
        self.near(proposal(np.concatenate([tone(2, -20), silence(20), tone(1, -85), silence(3)])), 23.05)     # hidden, faint
        signal = np.concatenate([tone(2, -20), silence(4)])
        signal[4 * RATE] = 10 ** (-60 / 20) * 1.01                         # one sample
        self.near(proposal(signal), 4.05)

    def test_either_channel_counts(self):
        left, right = np.concatenate([tone(2, -20), silence(4)]), np.concatenate([tone(4, -50), silence(2)])
        for pair in ((left, right), (right, left), (right, -right)):       # opposite phase: a mono sum would be silent
            self.near(proposal(raw(*pair)), 4.05)

    def test_no_worthwhile_tail(self):
        self.assertIsNone(proposal(tone(3, -20)))
        self.assertIsNone(proposal(np.concatenate([tone(3, -20), silence(0.549)])))
        self.near(proposal(np.concatenate([tone(3, -20), silence(0.552)])), 3.05)
        self.assertIsNone(proposal(tone(0.2, -20)))
        for level in (None, -90):
            self.assertIsNone(proposal(silence(3), level))                 # silent throughout
        self.assertIsNone(proposal(tone(3, -95)))                          # below the threshold throughout

    def test_a_fraction_uses_the_next_quieter_level_and_the_range_is_bounded(self):
        signal = np.concatenate([tone(2, -20), tone(3, -89.8)])
        self.assertIsNone(proposal(signal, -89.5))
        self.near(proposal(signal, -89), 2.05)
        self.assertEqual(proposal(signal, -10), proposal(signal, -60))
        self.assertEqual(proposal(signal, -300), proposal(signal, -110))

    def test_only_a_table_of_this_version_and_audio_is_usable(self):
        table, identity = scanned(raw(np.concatenate([tone(2, -20), silence(3)])))
        self.assertTrue(cue_out.usable(table, identity))
        frames = table["last_frames"]
        for bad in (None, [], {**table, "version": 2}, {**table, "audio_sha256": "b" * 64}, {**table, "last_frames": None},
                    {**table, "last_frames": frames[:-1]}, {**table, "last_frames": [identity["frames"] + 1, *frames[1:]]},
                    {**table, "last_frames": [True, *frames[1:]]}, {**table, "last_frames": [0, *frames[1:]]},
                    {**table, "last_frames": [str(n) for n in frames]}):
            self.assertFalse(cue_out.usable(bad, identity), bad)
        self.assertFalse(cue_out.usable(table, None))

    def test_a_fault_in_the_scan_costs_only_the_cue_out(self):
        scan = cue_out.TailScan(RATE)
        with patch.object(scan, "_scan", side_effect=MemoryError), self.assertLogs(cue_out.logger, "ERROR"):
            scan.add(raw(np.concatenate([tone(1, -20), silence(1)])))
            self.assertIsNone(scan.table({"sha256": "a" * 64, "frames": 2 * RATE}))
        scan = cue_out.TailScan(RATE)
        scan.add(raw(tone(1, -20)))
        with self.assertLogs(cue_out.logger, "ERROR"):                     # not the whole file
            self.assertIsNone(scan.table({"sha256": "a" * 64, "frames": 2 * RATE}))

    def test_settings_are_inherited_independently(self):
        def settings(mode="off", threshold=-90.0, own_mode=None, own_threshold=None):
            return cue_out.settings_for(
                SimpleNamespace(cue_out_mode_override=own_mode, cue_out_threshold_db_override=own_threshold),
                SimpleNamespace(cue_out_mode=mode, cue_out_threshold_db=threshold))
        self.assertEqual(settings(), ("off", None))
        self.assertEqual(settings(own_threshold=-70), ("off", None))
        self.assertEqual(settings("threshold", own_threshold=-70), ("threshold", -70.0))
        self.assertEqual(settings("threshold", -80, own_mode="off"), ("off", None))
        self.assertEqual(settings("digital", -80, own_mode="threshold"), ("threshold", -80.0))
        self.assertEqual(settings("threshold", own_mode="digital", own_threshold=-70), ("digital", None))
        self.assertEqual(cue_out.settings_for(None, SimpleNamespace(cue_out_mode="threshold", cue_out_threshold_db=-85)),
                         ("threshold", -85.0))
        self.assertEqual(cue_out.settings_for(object(), object()), ("off", None))         # models of an older process


class FileTests(SimpleTestCase):
    """The real analyzer: no further decode, unchanged results, right times."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def analyze(self, path):
        return stereo_analysis.analyze(path, audio_identity.stat_source(path), *SETTINGS)

    def value(self, result, threshold=-90):
        return cue_out.calculation(result.tail, result.identity, (cue_out.THRESHOLD, threshold))[OUT]

    def test_formats_rates_channels_and_the_number_of_decodes(self):
        for name, rate, channels, depth in (
                ("a.flac", 44100, 2, "s16"), ("b.flac", 48000, 2, "s32"), ("c.flac", 22050, 1, "s16"),
                ("d.flac", 96000, 2, "s32"), ("e.mp3", 44100, 2, ""), ("f.mp3", 48000, 1, ""), ("g.m4a", 44100, 2, ""),
                ("h.mp2", 48000, 2, ""), ("i.ogg", 44100, 2, ""), ("j.wav", 32000, 1, "")):
            with self.subTest(name):
                path = write(self.root / name, np.concatenate([tone(3, -20, rate=rate), silence(3, rate)]), rate, channels,
                             *(("-sample_fmt", depth) if depth else ()))
                real, commands = subprocess.Popen, []
                with patch.object(subprocess, "Popen", side_effect=lambda command, *a, **k: (
                        commands.append(command), real(command, *a, **k))[1]):
                    result = self.analyze(path)
                self.assertEqual(sum(command[0] == "ffmpeg" and "-version" not in command for command in commands),
                                 1 if result.strategy == "single" else 2)
                with patch.object(cue_out.TailScan, "add"), patch.object(cue_out.TailScan, "table", return_value=None):
                    plain = self.analyze(path)
                self.assertEqual({**vars(plain), "tail": 0}, {**vars(result), "tail": 0})
                self.assertEqual(result.identity, audio_identity.compute(path))
                self.assertAlmostEqual(self.value(result), 3.05, delta=0.06)

    def test_mono_is_measured_at_its_own_level(self):
        signal = np.concatenate([tone(2, -20), tone(3, -88.5)])            # -91.5 dBFS after ffmpeg's upmix
        for name in ("mono.flac", "mono.wav"):                             # both decoding strategies
            result = self.analyze(write(self.root / name, signal, RATE, 1, *(
                ("-sample_fmt", "s32") if name.endswith("flac") else ("-c:a", "pcm_s24le"))))
            self.assertIsNone(self.value(result))
            self.assertAlmostEqual(self.value(result, -88), 2.05, delta=0.002)

    def test_high_sound_the_waveform_never_sees_is_kept(self):
        signal = np.concatenate([tone(3, -20), tone(3, -40, hz=12000), silence(3)])
        result = self.analyze(write(self.root / "high.flac", signal, RATE, 2, "-sample_fmt", "s16"))
        self.assertAlmostEqual(self.value(result), 6.05, delta=0.01)

    def test_more_than_two_channels_or_several_streams_get_none(self):
        signal = np.concatenate([tone(2, -20), silence(3)])
        surround = self.analyze(write(self.root / "surround.flac", signal, RATE, 6))
        self.assertEqual(surround.tail["unsupported"], "channels")
        write(self.root / "one.flac", signal)
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(self.root / "one.flac"), "-map", "0:a", "-map", "0:a", "-c:a", "aac",
                        str(self.root / "two.m4a")], check=True)
        double = self.analyze(self.root / "two.m4a")
        self.assertEqual(double.tail["unsupported"], "audio streams")
        for result in (surround, double):
            self.assertTrue(cue_out.usable(result.tail, result.identity))
            self.assertIsNone(self.value(result))

    def test_an_older_identity_module_beside_this_analyzer(self):
        path = write(self.root / "a.wav", np.concatenate([tone(2, -20), silence(3)]))
        real = audio_identity.compute_fd
        with patch.object(audio_identity, "OBSERVABLE", False), self.assertLogs(cue_out.logger, "ERROR"), patch.object(
                audio_identity, "compute_fd", side_effect=lambda fd, *, timeout: real(fd, timeout=timeout)):
            result = self.analyze(path)
        self.assertIsNone(result.tail)
        self.assertEqual(result.identity, audio_identity.compute(path))


class Station:
    """A 12 s Track whose sound ends at 8 s: Cue Out 8.05."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.waves = self.root / "waves"
        self.waves.mkdir()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.root / "music"), WAVEFORMS_DIR=str(self.waves),
                                            TRACK_ANALYSIS_BACKEND="d4p", SECURE_SSL_REDIRECT=False))
        self.enterContext(patch.object(analysis_jobs, "WAKE_PATH", self.root / "analysis.wake"))
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = Category.objects.create(code="Tail", name="Tail", kind=kind)
        (self.root / "music/Tail").mkdir(parents=True)
        self.path = self.audio(self.root / "music/Tail/a.flac", 8)
        self.track = Track.objects.create(title="A", artist=Artist.objects.create(name="A"), category=self.category,
                                          filepath=str(self.path), filename="a.flac", duration_seconds=12)
        self.user = User.objects.create_superuser("operator", "o@example.invalid", "pw")
        self.client = Client()
        self.client.force_login(self.user)
        self.setting("threshold")

    def audio(self, path, end, seconds=12, faint=None):
        tail = silence(seconds - end) if faint is None else tone(seconds - end, faint)
        return write(path, np.concatenate([tone(end, -20), tail]), RATE, 2, "-sample_fmt", "s32")

    def setting(self, mode, threshold=-90.0):
        AnalysisConfig.load()
        AnalysisConfig.objects.update(cue_out_mode=mode, cue_out_threshold_db=threshold)

    def row(self):
        return Track.objects.get(pk=self.track.pk)

    def entry(self):
        return self.row().cue_marker_state.get(OUT)

    def display(self):
        return self.client.get(f"/api/tracks/{self.track.pk}/cue-markers/").json()["cue_marker_review"][OUT]["display"]

    def analyze(self, **kwargs):
        track = self.row()
        values = analysis_jobs.analysis_values(AnalysisConfig.load(), Category.objects.get(pk=track.category_id))
        return analyze_tracks.analyze_one_track(
            (track.pk, track.filepath, track.filename, track.duration_seconds, track.title, "", ""), values, self.waves,
            True, **kwargs)

    def edit(self, approve=(), unlock=(), **values):
        result = cue_markers.operator_edit(self.track.pk, expected_revision=self.row().cue_marker_revision, user=self.user,
                                           values=values, approve=approve, unlock=unlock)
        self.assertTrue(result.ok, result.error)
        return result

    def repick(self, category=False):
        kind, pk = ("categories", self.category.pk) if category else ("tracks", self.track.pk)
        return self.client.post(f"/api/{kind}/{pk}/repick-cue-points/", "{}", content_type="application/json")

    def cache(self):
        verdict = waveform_cache.validate(self.row())
        self.assertTrue(verdict.trusted, verdict.reason)
        return verdict.payload

    def edit_cache(self, change):
        path = Path(self.row().waveform_path)
        payload = json.loads(path.read_text())
        change(payload)
        path.write_text(json.dumps(payload))


class StationTests(Station, TestCase):
    # -------------------------------------------------- analysis and settings

    def test_off_is_the_default_and_changes_nothing(self):
        AnalysisConfig.objects.all().delete()
        self.assertEqual(cue_out.settings_for(self.category), ("off", None))
        self.assertTrue(self.analyze())
        row = self.row()
        self.assertEqual((row.cue_out_seconds, self.entry()), (None, None))
        self.assertTrue(cue_out.usable(self.cache()["tail"], self.cache()["audio_identity"]))      # for a later Repick

    def test_analysis_sets_an_unlocked_calculated_value_and_no_other_result_changes(self):
        self.setting("off")
        self.analyze()
        before, plain = self.row(), self.cache()
        self.setting("threshold")
        outcome = self.analyze()
        row = self.row()
        self.assertAlmostEqual(row.cue_out_seconds, 8.05, delta=0.0011)
        self.assertEqual({key: self.entry()[key] for key in ("protection", "source", "audio_revision")}, {
            "protection": "unlocked", "source": "analysis", "audio_revision": outcome.audio_revision})
        self.assertEqual((row.cue_in_seconds, row.next_start_seconds, row.duration_seconds, row.ready2air),
                         (before.cue_in_seconds, before.next_start_seconds, before.duration_seconds, before.ready2air))
        payload = self.cache()
        for key in ("audio_identity", "analysis", "envelope_times", "envelope_db", "samples_left", "samples_right", "tail"):
            self.assertEqual(payload[key], plain[key], key)
        self.assertEqual(self.display(), "auto")
        self.analyze()
        self.assertEqual(self.row().cue_marker_revision, row.cue_marker_revision)               # nothing new to record

    def test_category_settings_override_mode_and_threshold(self):
        self.audio(self.path, 8, faint=-75)
        self.analyze()
        self.assertIsNone(self.row().cue_out_seconds)
        for field, value, expected in (("cue_out_threshold_db_override", -70, 8.05), ("cue_out_mode_override", "digital", None),
                                       ("cue_out_mode_override", "threshold", 8.05), ("cue_out_mode_override", "off", None)):
            Category.objects.filter(pk=self.category.pk).update(**{field: value})
            before = self.row().cue_out_seconds
            self.assertEqual(self.row().cue_out_seconds, before)            # a setting alone moves nothing
            self.assertEqual(self.repick().status_code, 200)
            self.assertAlmostEqual(self.row().cue_out_seconds or 0, expected or 0, delta=0.002)

    def test_a_finding_of_none_clears_the_earlier_automatic_value(self):
        self.analyze()
        self.audio(self.path, 12)
        self.assertTrue(self.analyze())
        self.assertIsNone(self.row().cue_out_seconds)
        self.assertEqual(self.display(), "unset")

    def test_switching_off_clears_only_automatic_values_when_asked_again(self):
        self.analyze()
        self.setting("off")
        self.assertIsNotNone(self.row().cue_out_seconds)
        self.repick()
        self.assertIsNone(self.row().cue_out_seconds)
        self.edit(cue_out_seconds=9.0)
        for action in (self.analyze, self.repick):
            action()
            self.assertEqual((self.row().cue_out_seconds, self.entry()["protection"]), (9.0, "locked"))
        self.edit(unlock=[OUT])                                            # typed by an operator: not automatic
        self.repick()
        self.assertEqual(self.row().cue_out_seconds, 9.0)
        self.setting("threshold")
        self.repick()
        self.assertAlmostEqual(self.row().cue_out_seconds, 8.05, delta=0.0011)

    def test_legacy_analysis_proposes_none_and_keeps_the_value_of_the_same_audio(self):
        self.analyze()
        value = self.row().cue_out_seconds
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
            self.assertTrue(self.analyze())
            self.assertEqual(self.row().cue_out_seconds, value)
            self.assertNotIn("tail", self.cache())
            self.audio(self.path, 6)                                       # replaced without notice
            self.assertTrue(self.analyze())
            self.assertIsNone(self.row().cue_out_seconds)

    def test_a_failed_analysis_leaves_the_last_good_value(self):
        self.analyze()
        before, wave = self.row(), Path(self.row().waveform_path).read_bytes()
        self.path.write_bytes(self.path.read_bytes()[:3000])
        self.assertFalse(self.analyze())
        self.assertEqual((self.row().cue_out_seconds, self.row().cue_marker_revision, Path(before.waveform_path).read_bytes()),
                         (before.cue_out_seconds, before.cue_marker_revision, wave))

    def test_an_edit_during_the_analysis_wins(self):
        real = stereo_analysis.analyze

        def analyze(*args, **kwargs):
            result = real(*args, **kwargs)
            self.edit(approve=[OUT])
            return result
        with patch.object(stereo_analysis, "analyze", side_effect=analyze):
            self.analyze()
        self.assertEqual((self.row().cue_out_seconds, self.display()), (None, "plays_to_end"))

    # -------------------------------------------------- operator authority

    def test_playing_to_the_end_can_be_locked_and_unlocked(self):
        url = f"/api/tracks/{self.track.pk}/cue-markers/"

        def post(**body):
            return self.client.post(url, json.dumps({"cue_marker_revision": self.row().cue_marker_revision, **body}),
                                    content_type="application/json").json()
        self.assertEqual(post(approve=[OUT])["result"]["approved"], [OUT])
        self.assertEqual(self.display(), "plays_to_end")
        self.analyze()
        self.repick()
        self.assertEqual((self.row().cue_out_seconds, self.display()), (None, "plays_to_end"))
        self.assertEqual(self.repick(category=True).json()["preserved_by_marker"].get(OUT), [self.track.pk])
        answer = self.client.patch(f"/api/tracks/{self.track.pk}/", json.dumps({
            OUT: 9.0, "cue_marker_revision": self.row().cue_marker_revision}), content_type="application/json")
        self.assertEqual((answer.status_code, answer.json()["confirmation_required"]), (409, [OUT]))
        self.assertIn(OUT, post(action="unlock_all")["result"]["unlocked"])
        self.repick()
        self.assertAlmostEqual(self.row().cue_out_seconds, 8.05, delta=0.0011)
        self.assertEqual(post(unlock=["hook_out_seconds"], )["result"]["skipped"], {"hook_out_seconds": "no value to unlock"})

    def test_clearing_a_value_locks_playing_to_the_end(self):
        self.analyze()
        self.edit(cue_out_seconds=None)
        self.assertEqual(self.display(), "plays_to_end")
        self.analyze()
        self.assertIsNone(self.row().cue_out_seconds)

    def test_an_automatic_value_gives_way_to_a_later_cue_point(self):
        self.analyze()
        revision = self.row().cue_marker_revision
        answer = self.client.patch(f"/api/tracks/{self.track.pk}/", json.dumps({
            NEXT: 10.0, "cue_marker_revision": revision, "confirm_override": []}), content_type="application/json")
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual((self.row().next_start_seconds, self.row().cue_out_seconds, self.display()), (10.0, 10.0, "auto"))
        self.repick()                                                      # Next Start is locked at 10
        self.assertEqual(self.row().cue_out_seconds, 10.0)
        self.edit(outro_starts_seconds=11.8)
        self.assertIsNone(self.row().cue_out_seconds)                      # under 0.5 s would be left
        self.repick()
        self.assertIsNone(self.row().cue_out_seconds)
        self.edit(outro_starts_seconds=None, next_start_seconds=5.0)
        self.repick()
        self.assertAlmostEqual(self.row().cue_out_seconds, 8.05, delta=0.0011)

    def test_a_protected_value_does_not_give_way(self):
        self.edit(cue_out_seconds=9.0)
        result = cue_markers.operator_edit(self.track.pk, expected_revision=self.row().cue_marker_revision, user=self.user,
                                           values={NEXT: 10.0})
        self.assertIn("Next Start", result.error)
        self.assertEqual(self.row().cue_out_seconds, 9.0)

    # -------------------------------------------------- new audio

    def new_media(self, end, seconds=12, **kwargs):
        self.audio(self.path, end, seconds)
        return self.analyze(media_replaced=True, **kwargs)

    def test_new_audio_never_inherits_an_automatic_value(self):
        self.analyze()
        self.assertTrue(self.new_media(10))
        self.assertAlmostEqual(self.row().cue_out_seconds, 10.05, delta=0.0011)
        self.new_media(20, 20)
        self.assertIsNone(self.row().cue_out_seconds)
        self.new_media(8)
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
            self.new_media(20, 20)
        self.assertIsNone(self.row().cue_out_seconds)
        self.new_media(8)
        self.setting("off")
        self.new_media(20, 20)
        self.assertIsNone(self.row().cue_out_seconds)

    def test_a_publisher_that_never_heard_of_cue_out_cannot_carry_one_over(self):
        self.analyze()
        result = cue_markers.apply_calculation(
            self.track.pk, {"cue_in_seconds": 0.0, NEXT: 11.9}, basis_revision=self.row().cue_marker_revision,
            source=cue_markers.SOURCE_GENERATED, media_replaced=True, duration=12)
        self.assertTrue(result.ok, result.error)
        self.assertIsNone(self.row().cue_out_seconds)
        self.analyze()
        renderer._set_speech_markers(self.track.pk, 11.95)                 # the voice airs whole
        self.assertIsNone(self.row().cue_out_seconds)

    def test_a_protected_value_of_replaced_audio_goes_to_review(self):
        self.analyze()
        self.edit(cue_out_seconds=9.0)
        self.assertTrue(self.new_media(20, 20))                            # its Next Start is after 9.0: no contradiction
        self.assertEqual((self.row().cue_out_seconds, self.display()), (9.0, "review"))
        self.assertGreater(self.row().next_start_seconds, 19)
        self.assertEqual(self.entry()["previous_approval"]["value"], 9.0)
        self.assertTrue(self.analyze())                                    # nor in a later reanalysis
        self.assertEqual(self.display(), "review")
        with cue_markers._authorized():                                    # a value from before cue-point protection
            Track.objects.filter(pk=self.track.pk).update(cue_out_seconds=7.0, cue_marker_state={}, next_start_seconds=5.0)
        self.assertEqual(self.display(), "historical")
        self.new_media(8)
        self.assertEqual((self.row().cue_out_seconds, self.display()), (7.0, "review"))

    def test_the_same_audio_keeps_its_approval_and_playing_to_the_end_holds_for_any_audio(self):
        revision = self.analyze().audio_revision
        cue_markers.operator_edit(self.track.pk, expected_revision=self.row().cue_marker_revision, user=self.user,
                                  values={OUT: 9.0}, audio_revision=revision)
        self.analyze(media_replaced=True)
        self.assertEqual((self.row().cue_out_seconds, self.display()), (9.0, "approved"))
        self.edit(cue_out_seconds=None)
        self.new_media(8)
        self.assertEqual((self.row().cue_out_seconds, self.display()), (None, "plays_to_end"))
        cleared = {name: None for name in cue_markers.MARKERS} | {"cue_in_seconds": 0.0}       # as prep_mitd_show does
        self.assertTrue(cue_markers.apply_calculation(
            self.track.pk, cleared, basis_revision=self.row().cue_marker_revision, source=cue_markers.SOURCE_GENERATED,
            media_replaced=True, duration=12).ok)
        self.assertEqual(self.display(), "plays_to_end")

    # -------------------------------------------------- the same position, calculated again

    def other_sound(self):
        """Other audio in the same file, ending at the same place, put there without the guarded publisher."""
        write(self.path, np.concatenate([tone(8, -20, hz=700), silence(4)]), RATE, 2, "-sample_fmt", "s32")

    def test_the_same_position_in_replaced_audio_belongs_to_the_new_audio(self):
        old = self.analyze().audio_revision
        before = self.row()
        self.other_sound()
        new = self.analyze().audio_revision
        after = self.row()
        self.assertNotEqual(old, new)
        self.assertEqual((after.cue_out_seconds, self.entry()["audio_revision"], self.entry()["source"], self.display()),
                         (before.cue_out_seconds, new, "analysis", "auto"))
        self.assertEqual(after.cue_marker_revision, before.cue_marker_revision + 1)
        for again in (self.analyze, self.repick):
            again()
            self.assertEqual(self.row().cue_marker_revision, after.cue_marker_revision)
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):           # cannot tell, but knows it is the same audio
            self.analyze()
        self.assertEqual(self.row().cue_out_seconds, before.cue_out_seconds)

    def test_a_calculation_takes_over_an_unlocked_position_it_agrees_with(self):
        self.analyze()
        value = self.row().cue_out_seconds
        self.setting("off")
        self.repick()
        self.assertIsNone(self.row().cue_out_seconds)
        self.setting("threshold")
        for recalculate in (self.analyze, self.repick):
            for typed in ([value + 1, value], [value]):                    # typed, and only locked where it stood
                for position in typed:
                    self.edit(cue_out_seconds=position)
                recalculate()
                self.assertEqual(self.entry()["protection"], "locked")
                self.edit(unlock=[OUT])
                history, revision = cue_markers.approval_history(self.entry()), self.row().cue_marker_revision
                self.assertEqual((self.display(), history[-1]["value"]), ("unlocked_operator", value))
                recalculate()
                entry = self.entry()
                self.assertEqual((self.row().cue_out_seconds, entry["protection"], entry["source"], self.display()),
                                 (value, "unlocked", "analysis", "auto"))
                self.assertEqual(entry["audio_revision"], audio_identity.revision(self.cache()["audio_identity"]))
                self.assertEqual(cue_markers.approval_history(entry), history)
                self.assertEqual(self.row().cue_marker_revision, revision + 1)
                recalculate()
                self.assertEqual(self.row().cue_marker_revision, revision + 1)
        self.setting("off")
        self.repick()
        self.assertIsNone(self.row().cue_out_seconds)                      # automatic, so switching off clears it

    def test_an_edit_before_the_calculation_is_applied_still_wins_at_the_same_position(self):
        self.analyze()
        row = self.row()
        self.edit(cue_out_seconds=row.cue_out_seconds)
        result = cue_markers.apply_calculation(self.track.pk, {OUT: row.cue_out_seconds}, audio_revision="f" * 64,
                                               basis_revision=row.cue_marker_revision)
        self.assertFalse(result.ok)
        self.assertEqual(self.entry()["protection"], "locked")

    def test_synchronous_import_of_replaced_audio(self):
        self.analyze()
        self.audio(self.path, 5)
        sync_track_file.sync_track_file(str(self.path))
        self.assertAlmostEqual(self.row().cue_out_seconds, 5.05, delta=0.0011)

    def test_equivalent_media_copies(self):
        self.analyze()
        other = Track.objects.create(title="B", artist=self.row().artist, category=self.category,
                                     filepath=str(self.root / "b.flac"), filename="b.flac", duration_seconds=12)
        identity = audio_identity.compute(self.path)

        def copied(verified):
            with cue_markers._authorized():
                Track.objects.filter(pk=other.pk).update(cue_out_seconds=None, cue_marker_state={}, cue_marker_revision=0)
            self.assertTrue(cue_markers.copy_for_equivalent_media(
                self.track.pk, other.pk, (OUT,), source_identity=identity if verified else None,
                target_identity=identity if verified else None).ok)
            other.refresh_from_db()
            return other.cue_out_seconds, (other.cue_marker_state.get(OUT) or {}).get("protection")
        self.assertEqual(copied(True), (self.row().cue_out_seconds, "unlocked"))
        self.assertEqual(copied(False), (None, None))                      # calculated for audio not proven the same
        self.edit(cue_out_seconds=None)
        self.assertEqual((copied(True), copied(False)), ((None, "locked"), (None, "locked")))

    # -------------------------------------------------- Repick and older caches

    def test_repick_decodes_nothing_and_an_older_cache_keeps_the_value(self):
        self.setting("off")
        self.analyze()
        self.setting("threshold")
        with patch.object(subprocess, "Popen", side_effect=AssertionError), patch.object(
                subprocess, "run", side_effect=AssertionError):
            self.assertFalse(self.repick().json()["cue_out_needs_analysis"])
        self.assertAlmostEqual(self.row().cue_out_seconds, 8.05, delta=0.0011)
        for change in (lambda p: p.pop("tail"), lambda p: p.update(tail={**table, "audio_sha256": "0" * 64}),
                       lambda p: p.update(tail={**table, "version": 99}), lambda p: p.update(tail="nonsense")):
            table = self.cache().get("tail") or {}
            self.edit_cache(change)
            answer = self.repick()
            self.assertEqual((answer.status_code, answer.json()["cue_out_needs_analysis"]), (200, True))
            self.assertAlmostEqual(self.row().cue_out_seconds, 8.05, delta=0.0011)
        state = self.client.get(f"/api/tracks/{self.track.pk}/cue-markers/").json()
        self.assertEqual(state["cue_out"], {"mode": "threshold", "threshold_db": -90.0, "needs_analysis": True})
        answer = self.repick(category=True).json()
        self.assertEqual((answer["cue_out_needs_analysis"], answer["unchanged"]), (1, 1))
        self.assertIn("Cue Out left as it was on 1 track(s)", answer["message"])
        self.analyze()
        self.assertFalse(self.repick().json()["cue_out_needs_analysis"])

    def test_repick_with_an_untrusted_cache_changes_nothing(self):
        self.analyze()
        before = self.row().cue_marker_revision
        self.audio(self.path, 5)
        self.assertEqual(self.repick().status_code, 409)
        self.assertEqual(self.row().cue_marker_revision, before)

    # -------------------------------------------------- jobs

    def settled(self):
        values = analysis_jobs.analysis_values(AnalysisConfig.load(), self.category)
        self.category.refresh_from_db()
        return analysis_jobs.analyzed_since(self.row(), values, analysis_jobs.configuration(values, self.category),
                                            timezone.now() - timedelta(hours=1))

    def test_a_job_is_satisfied_only_by_an_analysis_that_answers_its_settings(self):
        self.setting("off")
        self.analyze()
        self.assertTrue(self.settled())
        self.setting("threshold")
        self.assertFalse(self.settled())
        self.analyze()
        self.assertTrue(self.settled())
        self.setting("threshold", -80)
        self.assertTrue(self.settled())                                    # the same position
        self.setting("off")
        self.assertFalse(self.settled())                                   # an analysis would clear it
        self.setting("threshold")
        with patch.object(cue_out, "VERSION", 2):
            self.assertFalse(self.settled())
        self.edit_cache(lambda payload: payload.pop("tail"))
        self.assertFalse(self.settled())
        self.analyze()
        self.edit(cue_out_seconds=9.0)
        self.assertTrue(self.settled())                                    # protected: nothing would change

    def test_a_job_is_not_satisfied_while_the_same_position_has_another_origin(self):
        self.analyze()
        self.edit(cue_out_seconds=self.row().cue_out_seconds)
        self.assertTrue(self.settled())                                    # locked: an analysis would change nothing
        self.edit(unlock=[OUT])
        self.assertFalse(self.settled())
        self.analyze()
        self.assertTrue(self.settled())
        state = self.row().cue_marker_state
        state[OUT]["audio_revision"] = "0" * 64                            # calculated for the audio before this one
        with cue_markers._authorized():
            Track.objects.filter(pk=self.track.pk).update(cue_marker_state=state)
        self.assertFalse(self.settled())
        self.analyze()
        self.assertTrue(self.settled())

    def test_legacy_requests_do_not_wait_for_evidence_legacy_never_has(self):
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
            self.analyze()
            self.assertTrue(self.settled())

    def test_the_job_records_the_settings_and_a_changed_one_reopens_nothing(self):
        def job():
            return TrackAnalysisJob.objects.get(track_id=self.track.pk)
        self.setting("off")
        analysis_jobs.request_by_operator(self.track, self.user)
        call_command("analyze_tracks", stdout=StringIO())
        self.assertEqual(set(job().configuration), {"backend", "sample_rate", "window_seconds", "waveform_points",
                                                    "next_start_db", "cue_in_db", "cue_in_min_seconds"})
        self.setting("threshold", -85)
        analysis_jobs.request_by_operator(self.track, self.user)
        call_command("analyze_tracks", stdout=StringIO())
        self.assertEqual({key: job().configuration[key] for key in ("cue_out", "cue_out_db", "cue_out_detector")},
                         {"cue_out": "threshold", "cue_out_db": -85.0, "cue_out_detector": cue_out.VERSION})
        self.assertAlmostEqual(self.row().cue_out_seconds, 8.05, delta=0.0011)
        self.assertIn(OUT, job().result["cue_markers"]["changed"])
        with patch.object(stereo_analysis, "analyze", side_effect=stereo_analysis.AnalysisFailed("no", "undecodable")), \
                patch.object(range_analysis, "after_refusal", return_value=range_analysis.Fallback("undecodable", "no")):
            analysis_jobs.request_by_operator(self.track, self.user)
            call_command("analyze_tracks", stdout=StringIO())
        self.assertEqual(job().state, "failed")
        for mode in ("digital", "off"):
            self.setting(mode)
            self.assertFalse(analysis_jobs._needs_another_look(job(), AnalysisConfig.load()))
        AnalysisConfig.objects.update(next_start_threshold_db=-30)
        self.assertTrue(analysis_jobs._needs_another_look(job(), AnalysisConfig.load()) or not analysis_jobs._quiet(
            audio_identity.stat_source(self.path)))

    def test_a_category_reanalysis_applies_the_settings(self):
        self.client.post(f"/api/categories/{self.category.pk}/reset-analysis/")
        call_command("analyze_tracks", stdout=StringIO())
        self.assertAlmostEqual(self.row().cue_out_seconds, 8.05, delta=0.0011)

    # -------------------------------------------------- configuration surfaces

    def test_the_category_api_validates_and_moves_nothing(self):
        self.analyze()
        revision = self.row().cue_marker_revision
        url = f"/api/categories/{self.category.pk}/"

        def patch_category(**body):
            return self.client.patch(url, json.dumps(body), content_type="application/json")
        for body in ({"cue_out_mode_override": "sometimes"}, {"cue_out_threshold_db_override": -59},
                     {"cue_out_threshold_db_override": -111}):
            self.assertEqual(patch_category(**body).status_code, 400, body)
        answer = patch_category(cue_out_mode_override="digital", cue_out_threshold_db_override=-72.5).json()
        self.assertEqual((answer["cue_out_mode_override"], answer["cue_out_threshold_db_override"]), ("digital", -72.5))
        answer = patch_category(cue_out_mode_override="", cue_out_threshold_db_override="").json()
        self.assertEqual((answer["cue_out_mode_override"], answer["cue_out_threshold_db_override"]), ("", None))
        self.category.refresh_from_db()
        self.assertIsNone(self.category.cue_out_mode_override)
        self.assertEqual(self.row().cue_marker_revision, revision)

    def test_the_migration_only_adds_fields_that_a_running_older_service_can_live_with(self):
        from importlib import import_module

        from updatecenter.management.commands.updatecenter_probe import _classify_migration_operation
        module = import_module("library.migrations.0113_automatic_cue_out")
        migration = module.Migration("0113_automatic_cue_out", "library")
        self.assertEqual([_classify_migration_operation(migration, operation)["classification"]
                          for operation in migration.operations], ["additive"] * 4)
        self.assertTrue(all(operation.field.null for operation in migration.operations
                            if operation.model_name == "category"))        # it may still insert a category

    def test_the_global_settings_in_admin(self):
        config = AnalysisConfig.load()
        for threshold in (-60, -110, -90.5):
            config.cue_out_threshold_db = threshold
            config.full_clean()
        for threshold in (-59.9, -110.1):
            config.cue_out_threshold_db = threshold
            with self.assertRaises(ValidationError):
                config.full_clean()
        page = self.client.get("/admin/library/analysisconfig/1/change/", follow=True).content.decode()
        for text in ('name="cue_out_mode"', 'name="cue_out_threshold_db"', "Digital silence only", "Update Cue Points"):
            self.assertIn(text, page)
        page = self.client.get(f"/admin/library/category/{self.category.pk}/change/").content.decode()
        self.assertIn('name="cue_out_mode_override"', page)

    # -------------------------------------------------- a service that was not restarted

    def test_this_analyzer_beside_older_modules(self):
        real = stereo_analysis.analyze

        def older(*args, **kwargs):
            values = vars(real(*args, **kwargs)).copy()
            del values["tail"]
            return SimpleNamespace(**values)
        self.analyze()
        with patch.object(stereo_analysis, "analyze", older):
            self.assertTrue(self.analyze())
            self.assertNotIn("tail", self.cache())
            self.assertAlmostEqual(self.row().cue_out_seconds, 8.05, delta=0.0011)
            self.assertIsNone(media_publication._decode(self.path, self.path, SETTINGS, "d4p").tail)

    def test_no_event_or_notification_comes_from_a_missing_cue_out(self):
        before = SystemEvent.objects.count()
        self.audio(self.path, 12)
        self.analyze()
        self.assertEqual(SystemEvent.objects.count(), before)


class PublicationTests(Station, TransactionTestCase):
    def test_guarded_publication_carries_the_measurement_and_a_failure_changes_nothing(self):
        media_publication.publish([(self.audio(self.root / "one.flac", 9), self.path)])
        self.assertAlmostEqual(self.row().cue_out_seconds, 9.05, delta=0.0011)
        self.assertTrue(cue_out.usable(self.cache()["tail"], audio_identity.compute(self.path)))

        def waveform():                       # a restored one names the restored file's new change time
            return {key: value for key, value in self.cache().items() if key != "source"}
        before, wave = self.row(), waveform()
        bad = self.audio(self.root / "bad.flac", 5)
        bad.write_bytes(bad.read_bytes()[:3000])
        broken = [(bad, None), (self.audio(self.root / "two.flac", 5), waveform_cache.WaveformBusy("held"))]
        for source, fault in broken:
            with self.assertRaises(media_publication.PublicationFailed), patch.object(
                    waveform_cache, "promote", side_effect=fault, wraps=None if fault else waveform_cache.promote):
                media_publication.publish([(source, self.path)])
            row = self.row()
            self.assertEqual((row.cue_out_seconds, row.next_start_seconds, row.cue_marker_revision),
                             (before.cue_out_seconds, before.next_start_seconds, before.cue_marker_revision))
            self.assertEqual(waveform(), wave)
        media_publication.publish([(self.audio(self.root / "three.flac", 20, 20), self.path)])
        self.assertIsNone(self.row().cue_out_seconds)
