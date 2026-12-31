"""D4-P PCM equivalence, subprocess failure handling and publication ownership."""

import builtins
from dataclasses import replace
import hashlib
from io import StringIO
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import DatabaseError, close_old_connections, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from authz.models import Capability
from library.management.commands import analyze_tracks, sync_track_file
from library.models import AnalysisConfig, Artist, Category, CategoryKind, Track, TrackAnalysisJob
from library.services import audio_identity, cue_markers, media_remediation, stereo_analysis, waveform_cache


CFG = (4410, 0.05, 1000, -26.0, -32.0, 0.1)


def make_audio(path, *args, frequency=440, duration=0.8):
    signal = f"0.6*sin(2*PI*{frequency}*t)|0.2*sin(2*PI*876*t)"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
         f"aevalsrc={signal}:sample_rate=44100:duration={duration}", *args, str(path)], check=True,
    )
    return path


class MediaTests(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_exact_pcm_identity_and_waveform_for_both_strategies(self):
        for file, args, single in (
                ("stereo.flac", (), True),
                ("mono.flac", ("-ac", "1", "-ar", "48000"), True),
                ("variable.mp3", ("-q:a", "2"), True),
                ("radio.mp2", ("-b:a", "192k"), True),
                ("compressed.m4a", ("-c:a", "aac"), False),
                ("float.wav", ("-c:a", "pcm_f32le"), False)):
            with self.subTest(file=file):
                path = make_audio(self.root / file, *args)
                if file.startswith("mono"):               # its own samples, in both channels
                    mono = analyze_tracks.decode_audio_to_pcm(path, 4410)
                    expected = b"".join(mono[at:at + 2] * 2 for at in range(0, len(mono), 2))
                else:
                    expected = analyze_tracks.decode_audio_to_pcm_stereo(path, 4410)
                windows_add = stereo_analysis._StereoWindows.add
                digest = hashlib.sha256()

                def capture(windows, block):
                    if windows.kept is not None:          # what was decoded, not its second measurement
                        digest.update(block)
                    windows_add(windows, block)

                with patch.object(stereo_analysis._StereoWindows, "add", capture), patch.object(
                        stereo_analysis, "_decode", wraps=stereo_analysis._decode) as decode, patch.object(
                        audio_identity, "compute_fd", wraps=audio_identity.compute_fd) as separate:
                    result = stereo_analysis.analyze(path, audio_identity.stat_source(path), *CFG[:3])
                self.assertEqual(result.identity, audio_identity.compute(path))
                self.assertEqual(digest.digest(), hashlib.sha256(expected).digest())
                self.assertEqual(result.stereo_frames, len(expected) // 4)
                self.assertEqual((result.samples_left, result.samples_right),
                                 analyze_tracks.compute_stereo_waveform(expected, 4410, 0.01, 1000))
                self.assertEqual(result.strategy == "single", single)
                self.assertEqual(decode.call_count + separate.call_count, 1 if single else 2)

    def test_full_scale_phase_cancellation_asymmetry_and_incomplete_windows(self):
        data = b"".join(struct.pack("<hh", l, r) for l, r in (
            (0, 0), (0, 0), (-32768, 32767), (-32768, 32767), (16000, 0), (16000, 0), (32767, 32767),
        ))
        windows = stereo_analysis._StereoWindows(20, 0.1, 4)
        for offset in range(0, len(data), 3):
            windows.add(data[offset:offset + 3])
        result = windows.finish({}, "test")
        self.assertEqual(result.times, [0.05, 0.15, 0.25])
        self.assertEqual(result.envelope_db, [
            -120.0,
            20 * math.log10(math.sqrt(((-32768) ** 2 + 32767 ** 2) / 2 / 32768.0 ** 2)),
            20 * math.log10(math.sqrt(16000 ** 2 / 2 / 32768.0 ** 2)),
        ])
        self.assertEqual(result.stereo_frames, 7)
        self.assertEqual((result.samples_left, result.samples_right),
                         analyze_tracks.compute_stereo_waveform(data, 20, 0.1, 4))
        self.assertEqual(analyze_tracks.detect_cue_in(result.times, result.envelope_db, 0.25, -32, 0.1), 0.15)

    def test_bad_media_missing_numpy_and_no_complete_window(self):
        empty = self.root / "empty.flac"
        empty.touch()
        corrupt = self.root / "invalid.flac"
        corrupt.write_bytes(b"not audio")
        short = make_audio(self.root / "short.flac", duration=0.012)
        truncated = self.root / "truncated.flac"
        truncated.write_bytes(make_audio(self.root / "full.flac").read_bytes()[:-100])
        for path in (empty, corrupt, short, truncated):
            with self.subTest(path=path), self.assertRaises(stereo_analysis.AnalysisFailed):
                stereo_analysis.analyze(path, audio_identity.stat_source(path), *CFG[:3])

        importing = builtins.__import__

        def no_numpy(name, *args, **kwargs):
            if name == "numpy":
                raise ImportError("simulated incompatible dependency")
            return importing(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=no_numpy), self.assertRaisesRegex(
                stereo_analysis.AnalysisFailed, "incompatible dependency"):
            stereo_analysis.analyze(short, audio_identity.stat_source(short), *CFG[:3])

    def test_duration_tolerance_uses_all_stereo_frames(self):
        path = make_audio(self.root / "audio.flac", "-ar", "48000")
        cfg = (4410, 0.05, 12)
        witness = audio_identity.stat_source(path)
        for extra, accepted in ((0, True), (308, True), (-308, True), (309, False), (-309, False)):
            with self.subTest(extra=extra):
                def decode(source, fd, sample_rate, stream, windows, deadline, native):
                    native.add(bytes(48000 * audio_identity.BYTES_PER_FRAME))
                    windows.add(bytes((4410 + extra) * 4))

                with patch.object(stereo_analysis, "_decode", side_effect=decode):
                    if not accepted:
                        with self.assertRaisesRegex(stereo_analysis.AnalysisFailed, "branch lengths disagree"):
                            stereo_analysis.analyze(path, witness, *cfg)
                        continue
                    result = stereo_analysis.analyze(path, witness, *cfg)
                width = 44                               # 10 ms: the audio is one second long
                self.assertEqual(result.identity["sample_rate"], 48000)
                self.assertEqual(result.stereo_frames, 4410 + extra)
                self.assertNotEqual(result.stereo_frames % width, 0)
                self.assertEqual(len(result.times), result.stereo_frames // width)
                end = ((len(result.times) - 1) * width + width / 2.0) / cfg[0]
                self.assertEqual(result.times[-1], end)

    def test_compatibility_duration_mismatch_is_rejected(self):
        path = make_audio(self.root / "audio.m4a", "-c:a", "aac", duration=2)

        def short_stereo(source, fd, rate, stream, windows, deadline):
            windows.add(bytes(rate * 4))

        with patch.object(stereo_analysis, "_decode", side_effect=short_stereo) as decode, (
                self.assertRaisesRegex(stereo_analysis.AnalysisFailed, "branch lengths disagree")):
            stereo_analysis.analyze(path, audio_identity.stat_source(path), *CFG[:3])
        decode.assert_called_once()

    def test_fanout_handle_failures_and_no_retry(self):
        path = make_audio(self.root / "audio.flac")
        witness = audio_identity.stat_source(path)
        spawn = subprocess.Popen

        for name, body, match, timeout in (
                ("identity_half", "os.write(out, bytes(176400)); os.write(1, bytes(17640))",
                 "branch lengths disagree", 3),
                ("stereo_half", "os.write(out, bytes(352800)); os.write(1, bytes(8820))",
                 "branch lengths disagree", 3),
                ("identity_empty", "os.write(1, bytes(17640))", "complete decoded frames", 3),
                ("stereo_empty", "os.write(out, bytes(352800))", "empty or ends with a partial frame", 3),
                ("identity_partial", "os.write(1, b'\\0' * 16000); os.write(out, b'123')",
                 "complete decoded frames", 3),
                ("stereo_partial", "os.write(out, b'\\0' * 16000); os.write(1, b'123')",
                 "partial frame", 3),
                ("exit", "sys.exit(2)", "did not decode", 3),
                ("stderr", "os.write(2, b'x' * 131072)", "did not decode", 3),
                ("stall", "time.sleep(30)", "time allowed", 0.4),
                ("hash", "os.write(out, b'native'); time.sleep(30)", "hash interrupted", 3),
                ("numeric", "os.write(1, b'\\0' * 524288); time.sleep(30)", "numerical failure", 3),
                ("backpressure", "os.write(out, bytes(5242880)); os.write(1, bytes(262144))", "", 5),
                ("startup", "", "missing binary", 3)):
            with self.subTest(name=name):
                spawned = []

                def intercept(cmd, *args, **kwargs):
                    if cmd[0] == "ffmpeg" and "-filter_complex" in cmd:
                        if name == "startup":
                            raise FileNotFoundError("missing binary")
                        output = int(cmd[-1].split(":")[1])
                        code = f"import os,sys,time; out={output}; {body}"
                        proc = spawn([sys.executable, "-c", code], *args, **kwargs)
                        spawned.append(proc)
                        return proc
                    return spawn(cmd, *args, **kwargs)

                count = len(os.listdir("/proc/self/fd"))
                with patch.object(stereo_analysis.subprocess, "Popen", side_effect=intercept), patch.object(
                        audio_identity, "compute_fd") as fallback:
                    if name == "backpressure":
                        result = stereo_analysis.analyze(path, witness, *CFG[:3], timeout=timeout)
                        self.assertEqual(result.identity["frames"], 5242880 // 8)
                    elif name == "hash":
                        with patch.object(audio_identity.PCMIdentity, "add", side_effect=RuntimeError(
                                "hash interrupted")), self.assertRaisesRegex(stereo_analysis.AnalysisFailed, match):
                            stereo_analysis.analyze(path, witness, *CFG[:3], timeout=timeout)
                    elif name == "numeric":
                        with patch.object(stereo_analysis._StereoWindows, "_reduce", side_effect=RuntimeError(
                                "numerical failure")), self.assertRaisesRegex(stereo_analysis.AnalysisFailed, match):
                            stereo_analysis.analyze(path, witness, *CFG[:3], timeout=timeout)
                    else:
                        with self.assertRaisesRegex(stereo_analysis.AnalysisFailed, match):
                            stereo_analysis.analyze(path, witness, *CFG[:3], timeout=timeout)
                    fallback.assert_not_called()
                self.assertTrue(all(proc.returncode is not None for proc in spawned))
                self.assertEqual(len(os.listdir("/proc/self/fd")), count)


@override_settings(TRACK_ANALYSIS_BACKEND="d4p")
class PublicationTests(TransactionTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.waves = self.root / "waves"
        self.waves.mkdir()
        settings = override_settings(WAVEFORMS_DIR=str(self.waves))
        settings.enable()
        self.addCleanup(settings.disable)
        category_folder = self.root / "D4TEST"
        category_folder.mkdir()
        self.path = make_audio(category_folder / "audio.flac")
        self.artist, _ = Artist.get_or_create_ci("D4-P testing")
        self.track = Track.objects.create(
            filepath=str(self.path), filename=self.path.name, title="Analysis", artist=self.artist, format="flac",
        )
        self.cache = self.waves / f"{self.track.pk}.json"

    def analyze(self, **kwargs):
        self.track.refresh_from_db()
        row = (self.track.pk, self.track.filepath, self.track.filename, self.track.duration_seconds,
               self.track.title, self.artist.name, self.track.related_artists)
        return analyze_tracks.analyze_one_track(row, CFG, self.waves, force=True, **kwargs)

    def test_cache_versions_repick_and_legacy_rebuild(self):
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
            self.assertTrue(self.analyze())
        self.track.refresh_from_db()
        previous = waveform_cache.validate(self.track)
        self.assertTrue(previous.trusted)
        self.assertEqual(previous.payload["schema_version"], 2)
        self.assertTrue(self.analyze())
        self.track.refresh_from_db()
        current = waveform_cache.validate(self.track)
        self.assertTrue(current.trusted, current)
        self.assertEqual(current.payload["schema_version"], 3)
        self.assertEqual(current.payload["analysis"]["envelope_method"], "stereo_m2_v1")
        # The same display calculation on both backends; D4-P's window is shorter for short audio.
        pcm = analyze_tracks.decode_audio_to_pcm_stereo(self.path, CFG[0])
        for payload, window in ((previous.payload, 0.05), (current.payload, 0.01)):
            self.assertEqual(payload["analysis"]["window_seconds"], window)
            self.assertEqual((payload["samples_left"], payload["samples_right"]),
                             analyze_tracks.compute_stereo_waveform(pcm, CFG[0], window, CFG[2]))
        for payload in (previous.payload, current.payload):
            self.assertEqual(
                analyze_tracks.repick_from_payload(payload, *CFG[3:]),
                (payload["next_start"], payload["cue_in_seconds"]),
            )
        for version in (2, 3):
            invalid = {**current.payload, "schema_version": version,
                       "analysis": {**current.payload["analysis"], "envelope_method": "other"}}
            self.assertIsNotNone(waveform_cache.check_payload(invalid, self.track.pk))
        self.cache.unlink()
        self.assertEqual(waveform_cache.validate(self.track).status, waveform_cache.MISSING)
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
            self.assertTrue(self.analyze())
        self.track.refresh_from_db()
        self.assertEqual(waveform_cache.validate(self.track).payload["schema_version"], 2)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_operator_repick_writes_markers_from_trusted_m2_cache(self):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
             "aevalsrc='if(lt(t,0.15),0,if(lt(t,0.45),0.10,0.75))*sin(2*PI*440*t)':d=0.8",
             "-ac", "2", str(self.path)], check=True,
        )
        self.assertTrue(self.analyze())
        self.track.refresh_from_db()
        initial_cue = self.track.cue_in_seconds
        state = waveform_cache.validate(self.track)
        self.assertTrue(state.trusted)
        self.assertEqual(state.payload["schema_version"], 3)
        cache_bytes = self.cache.read_bytes()
        config = AnalysisConfig.load()
        config.cue_in_threshold_db = -12
        config.save()
        Capability.objects.get_or_create(slug="library.manage_tracks", defaults={"label": "Manage tracks"})
        operator = get_user_model().objects.create_superuser("repick-operator", "repick@example.invalid", "pw")
        self.client.force_login(operator)

        with patch.object(stereo_analysis, "analyze") as decode:
            response = self.client.post(f"/api/tracks/{self.track.pk}/repick-cue-points/", data={})
        self.assertEqual(response.status_code, 200, response.content)
        decode.assert_not_called()
        self.track.refresh_from_db()
        expected = analyze_tracks.detect_cue_in(state.payload["envelope_times"], state.payload["envelope_db"],
                                                state.payload["analysis_duration"], -12, config.cue_in_min_seconds)
        self.assertEqual(self.track.cue_in_seconds, expected)
        self.assertGreater(expected, initial_cue)
        self.assertEqual(self.cache.read_bytes(), cache_bytes)
        self.assertEqual(waveform_cache.validate(self.track).status, waveform_cache.TRUSTED_STALE_MARKERS)

    def test_branch_mismatch_and_midpoint_guard_stop_publication(self):
        result = stereo_analysis.analyze(self.path, audio_identity.stat_source(self.path), *CFG[:3])

        def short_identity(source, fd, rate, stream, windows, deadline, native):
            native.add(bytes(44100 * 8))
            windows.add(bytes(2 * rate * 4))

        with (patch.object(cue_markers, "apply_calculation") as apply,
              patch.object(waveform_cache, "promote") as promote):
            with patch.object(stereo_analysis, "_decode", side_effect=short_identity):
                self.assertIn("branch lengths disagree", self.analyze().reason)
            with patch.object(stereo_analysis, "analyze", return_value=replace(result, times=[0.025])):
                self.assertIn("analysis lengths disagree", self.analyze().reason)
            apply.assert_not_called()
            promote.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_relocation_after_selection_preserves_analyzed_tracks_queued_request(self):
        self.assertTrue(self.analyze())
        request_time = timezone.now()
        Track.objects.filter(pk=self.track.pk).update(analysis_requested_at=request_time)
        before = self.cache.read_bytes()
        moved = self.root / "relocated.flac"
        actual_blocked = analyze_tracks.media_publication.blocked

        def relocate(*args):
            if self.path.exists():
                self.path.rename(moved)
                Track.objects.filter(pk=self.track.pk).update(filepath=str(moved), filename=moved.name)
            return actual_blocked(*args)

        with patch.object(analyze_tracks.media_publication, "blocked", side_effect=relocate):
            poll = StringIO()
            call_command("analyze_tracks", stdout=poll)
        # R7: the same run tries the Track again at its new place.
        self.assertIn("Analyzed: 1, skipped: 1", poll.getvalue())
        self.assertNotEqual(self.cache.read_bytes(), before)
        self.track.refresh_from_db()
        self.assertIsNone(self.track.analysis_requested_at)
        self.assertTrue(waveform_cache.validate(self.track).trusted)

    def test_forced_relocation_without_request_needs_new_operator_request(self):
        self.assertTrue(self.analyze())
        moved = self.root / "during-decode.flac"
        actual_decode = stereo_analysis._decode

        def relocate(*args, **kwargs):
            actual_decode(*args, **kwargs)
            self.path.rename(moved)
            Track.objects.filter(pk=self.track.pk).update(filepath=str(moved), filename=moved.name)

        with patch.object(stereo_analysis, "_decode", side_effect=relocate):
            self.assertIn("source changed", self.analyze().reason)
        next_poll = StringIO()
        call_command("analyze_tracks", stdout=next_poll)
        self.assertIn("Found 0 tracks", next_poll.getvalue())
        self.track.refresh_from_db()
        self.assertIsNone(self.track.analysis_requested_at)
        self.assertIsNotNone(self.track.next_start_seconds)

    def test_stable_invalid_media_without_next_start_is_given_up_not_retried_for_ever(self):
        self.path.write_bytes(b"invalid audio")
        Track.objects.filter(pk=self.track.pk).update(analysis_requested_at=timezone.now())
        for found, state in ((1, "retry"), (0, "retry"), (1, "failed"), (0, "failed"), (0, "failed")):
            output = StringIO()
            call_command("analyze_tracks", stdout=output)
            self.assertIn(f"Found {found} tracks", output.getvalue())
            self.track.refresh_from_db()
            self.assertEqual(self.track.analysis_job.state, state)
            self.assertIsNone(self.track.analysis_requested_at)
            self.assertIsNone(self.track.next_start_seconds)
            self.assertFalse(self.cache.exists())
            if found == 0 and state == "retry":                     # the one retry's delay passes
                TrackAnalysisJob.objects.update(next_attempt_at=timezone.now())

    def test_publication_failure_and_database_failure_restore_previous_cache_and_markers(self):
        self.assertTrue(self.analyze())
        cache = self.cache.read_bytes()
        markers = cue_markers.snapshot(self.track.pk)
        with patch.object(waveform_cache, "_stage", side_effect=OSError("simulated cache write failure")):
            outcome = self.analyze(media_replaced=True)
        self.assertFalse(outcome)
        self.assertIn("simulated cache write failure", outcome.waveform_error)
        self.assertEqual(self.cache.read_bytes(), cache)
        self.assertEqual(cue_markers.snapshot(self.track.pk), markers)
        with patch.object(analyze_tracks, "_clear_processed_analysis_request", side_effect=DatabaseError("DB failed")):
            with self.assertRaises(DatabaseError):
                self.analyze(media_replaced=True)
        self.assertEqual(self.cache.read_bytes(), cache)
        self.assertEqual(cue_markers.snapshot(self.track.pk), markers)

    def test_replaced_source_and_retained_promotion(self):
        self.assertTrue(self.analyze())
        cache = self.cache.read_bytes()
        markers = cue_markers.snapshot(self.track.pk)
        original = stereo_analysis.analyze
        replacement = make_audio(self.root / "another.flac", frequency=860)

        def substitute(*args, **kwargs):
            result = original(*args, **kwargs)
            os.replace(replacement, self.path)
            return result

        with patch.object(stereo_analysis, "analyze", side_effect=substitute):
            self.assertFalse(self.analyze(media_replaced=True))
        self.assertEqual(self.cache.read_bytes(), cache)
        self.assertEqual(cue_markers.snapshot(self.track.pk), markers)
        with transaction.atomic():
            outcome = self.analyze(media_replaced=True, keep_previous_waveform=True)
            self.assertTrue(outcome)
            outcome.promotion.undo()
            transaction.set_rollback(True)
        self.assertEqual(self.cache.read_bytes(), cache)
        self.assertEqual(cue_markers.snapshot(self.track.pk), markers)

    def test_manual_markers_keep_authority_and_failed_request_is_not_republished(self):
        self.assertTrue(self.analyze())
        cache = waveform_cache.validate(Track.objects.get(pk=self.track.pk))
        operator = get_user_model().objects.create_user("d4p-operator")
        basis = cue_markers.snapshot(self.track.pk)["cue_marker_revision"]
        change = cue_markers.operator_edit(
            self.track.pk, expected_revision=basis, user=operator,
            values={"cue_in_seconds": 0.15, "next_start_seconds": 0.65},
            audio_revision=cache.payload["audio_identity"]["sha256"],
        )
        self.assertTrue(change.ok)
        current = self.analyze()
        self.assertTrue(current)
        self.assertEqual(set(current.markers.preserved), {"cue_in_seconds", "next_start_seconds"})
        marks = cue_markers.snapshot(self.track.pk)
        self.assertEqual((marks["cue_in_seconds"], marks["next_start_seconds"]), (0.15, 0.65))
        cached = self.cache.read_bytes()
        Track.objects.filter(pk=self.track.pk).update(analysis_requested_at=timezone.now())
        with patch.object(stereo_analysis, "analyze", side_effect=stereo_analysis.AnalysisFailed("decoder failed")):
            self.assertFalse(self.analyze())
        self.track.refresh_from_db()
        self.assertIsNone(self.track.analysis_requested_at)
        self.assertEqual(self.cache.read_bytes(), cached)

    def test_static_path_sync_reuses_track_and_updates_identity(self):
        self.assertTrue(self.analyze())
        self.track.refresh_from_db()
        before = waveform_cache.validate(self.track).payload["audio_identity"]
        replacement = make_audio(self.root / "another.flac", frequency=880)
        os.replace(replacement, self.path)
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        Category.objects.create(code="D4TEST", name="D4-P test", kind=kind)
        with override_settings(LIBRARY_ROOT=str(self.root)):
            synced, created = sync_track_file.sync_track_file(self.path, wave_dir=self.waves)
        self.assertFalse(created)
        self.assertEqual(synced.pk, self.track.pk)
        synced.refresh_from_db()
        after = waveform_cache.validate(synced)
        self.assertTrue(after.trusted, after)
        self.assertNotEqual(before["sha256"], after.payload["audio_identity"]["sha256"])
        self.assertEqual(after.payload["schema_version"], 3)

    def test_lossless_normalization_keeps_database_metadata_authority(self):
        from mutagen.flac import FLAC

        wav = make_audio(self.path.with_name("legacy.wav"), "-metadata", "title=Source tag")
        Track.objects.filter(pk=self.track.pk).update(filepath=str(wav), filename=wav.name, format="wav")
        with override_settings(LIBRARY_ROOT=str(self.root)), patch.object(media_remediation, "loaded", return_value=""):
            self.assertTrue(self.analyze())
        self.track.refresh_from_db()
        expected = wav.with_suffix(".flac")
        self.assertEqual(self.track.filepath, str(expected))
        self.assertFalse(wav.exists())
        self.assertEqual(FLAC(expected)["title"], ["Analysis"])
        self.assertEqual(FLAC(expected)["artist"], [self.artist.name])
        self.assertTrue(waveform_cache.validate(self.track).trusted)

    def test_concurrent_older_analysis_cannot_replace_a_newer_cache(self):
        original = stereo_analysis.analyze
        older_decoded = threading.Event()
        newer_completed = threading.Event()
        outcomes = []
        row = (self.track.pk, self.track.filepath, self.track.filename, None,
               self.track.title, self.artist.name, self.track.related_artists)

        def delay(*args, **kwargs):
            result = original(*args, **kwargs)
            if threading.current_thread().name == "older-analyzer":
                older_decoded.set()
                if not newer_completed.wait(10):
                    raise RuntimeError("newer analysis timed out")
            return result

        def older():
            try:
                outcomes.append(analyze_tracks.analyze_one_track(row, CFG, self.waves, force=True))
            finally:
                close_old_connections()

        thread = threading.Thread(target=older, name="older-analyzer")
        with patch.object(stereo_analysis, "analyze", side_effect=delay):
            thread.start()
            try:
                self.assertTrue(older_decoded.wait(10))
                self.assertTrue(self.analyze())
                newer = self.cache.read_bytes()
            finally:
                newer_completed.set()
                thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(outcomes), 1)
        self.assertFalse(outcomes[0])
        self.assertEqual(newer, self.cache.read_bytes())
