"""Guarded replacement of recurring delivered files: real media, real PostgreSQL commits, real process death."""
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack, nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, ProgrammingError, connection, connections, transaction
from django.test import TransactionTestCase, override_settings

import library.services.engine as eng
from library.management.commands import analyze_tracks
from library.models import AnalysisConfig, Category, CategoryKind, LogItem, MediaPublicationReceipt, Track
from library.services import (
    audio_identity, cue_markers, media_publication as mp, media_relocation, source_paths, waveform_cache,
)
from library.tests import test_queue_swap_claim as claim
from monitoring.models import NotificationConfig, SystemEvent


def make(path, *args, rate=44100, seconds=5, lead=0.4, tone=440):
    """Silence, then a tone: Cue In follows ``lead``, Next Start follows ``seconds``."""
    expression = f"if(lt(t,{lead}),0,0.4)*sin(2*PI*{tone}*t)"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='{expression}|{expression}':s={rate}:d={seconds}", *map(str, args), str(path)], check=True)
    return Path(path)


def corrupt(path):
    """Playable, but with a damaged middle: the case a strict decode refuses and a player does not."""
    raw = path.read_bytes()
    path.write_bytes(raw[:len(raw) // 2] + bytes(range(1, 250)) * 6 + raw[len(raw) // 2:])
    return path


MP3 = ("-c:a", "libmp3lame", "-b:a", "128k")


class Fixture:
    backend = "d4p"

    def station(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.lib, self.waves, self.src = root / "music", root / "waves", root / "src"
        for path in (self.lib, self.waves, self.src, self.lib / "Show"):
            path.mkdir()
        override = override_settings(LIBRARY_ROOT=str(self.lib), WAVEFORMS_DIR=str(self.waves),
                                     TRACK_ANALYSIS_BACKEND=self.backend)
        override.enable()
        self.addCleanup(override.disable)
        config = AnalysisConfig.load()
        config.cue_in_threshold_db = -32.0
        config.save()
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category, _ = Category.objects.get_or_create(code="Show", defaults={"name": "The Weekly Show", "kind": kind})
        notify = NotificationConfig.load()
        notify.recipients = "operator@example.invalid"
        notify.save()
        sender = patch("monitoring.services.notify._send", side_effect=lambda c, s, b: self.sent.append((s, b)) or "sent")
        self.sent = []
        sender.start()
        self.addCleanup(sender.stop)

    def dest(self, name="seg1.mp3"):
        return self.lib / "Show" / name

    def last_good(self, name="seg1.mp3", **kw):
        source = make(self.src / f"old-{name}", *(MP3 if name.endswith("mp3") else ()), **kw)
        mp.publish([(source, self.dest(name))])
        return Track.objects.get(filepath=str(self.dest(name)))

    def new(self, name="new.mp3", **kw):
        return make(self.src / name, *(MP3 if name.endswith("mp3") else ()), **{"lead": 1.3, "seconds": 7, **kw})

    def state(self, name="seg1.mp3"):
        track = Track.objects.get(filepath=str(self.dest(name)))
        verdict = waveform_cache.validate(track)
        return {"pk": track.pk, "bytes": mp._digest(track.filepath), "cue": track.cue_in_seconds,
                "next": track.next_start_seconds, "revision": track.cue_marker_revision, "title": track.title,
                "duration": track.duration_seconds, "ready": track.ready2air, "category": track.category_id,
                "wave": verdict.status, "envelope": (verdict.payload or {}).get("envelope_db")}

    def admit(self, name="seg1.mp3"):
        with ExitStack() as scope:
            return mp.authorize_open(Track.objects.get(filepath=str(self.dest(name))), scope)

    def settled(self):
        """No journal, rollback copy or staging folder is left."""
        control = self.lib / mp.CONTROL_DIRNAME
        self.assertEqual([p.name for p in control.iterdir() if p.suffix in (".json", ".prev", ".cache", ".tmp")], [])
        self.assertEqual(list((control / "staging").iterdir()), [])

    def consistent(self, name="seg1.mp3"):
        """The markers are those of the bytes on disk, and the waveform is trusted for them."""
        track = Track.objects.get(filepath=str(self.dest(name)))
        identity = audio_identity.compute(track.filepath)
        verdict = waveform_cache.validate(track)
        self.assertEqual(verdict.status, waveform_cache.TRUSTED, verdict.reason)
        self.assertEqual(verdict.payload["audio_identity"], identity)
        self.assertAlmostEqual(track.duration_seconds, identity["frames"] / identity["sample_rate"], delta=0.11)
        self.assertLessEqual(track.next_start_seconds, track.duration_seconds + 0.06)


class Replacement(Fixture, TransactionTestCase):
    def setUp(self):
        self.station()

    def test_a_clean_episode_replaces_the_last_one_on_the_same_track(self):
        track = self.last_good()
        before = self.state()
        source = self.new()
        result = mp.publish([(source, self.dest())])
        after = self.state()
        self.assertEqual(result, [{"path": str(self.dest()), "track_id": track.pk, "created": False}])
        self.assertEqual(after["bytes"], mp._digest(source))
        self.assertEqual((after["category"], after["ready"]), (before["category"], True))
        self.assertGreater(after["cue"], before["cue"] + 0.7)
        self.assertGreater(after["next"], before["next"] + 1.5)
        self.assertGreater(after["revision"], before["revision"])
        self.consistent()
        self.settled()
        self.assertEqual(self.admit()[1], None)
        self.assertEqual(self.sent, [])

    def test_any_supported_rate_depth_and_codec_is_accepted_and_kept_byte_for_byte(self):
        self.last_good("show.flac")
        for label, args, rate in (("s16", ("-sample_fmt", "s16"), 44100), ("22k", ("-sample_fmt", "s16"), 22050),
                                  ("s24", ("-sample_fmt", "s32", "-bits_per_raw_sample", "24"), 96000),
                                  ("mono", ("-ac", "1", "-sample_fmt", "s16"), 48000)):
            with self.subTest(label):
                source = make(self.src / f"{label}.flac", *args, rate=rate, lead=1)
                mp.publish([(source, self.dest("show.flac"))])
                track = Track.objects.get(filepath=str(self.dest("show.flac")))
                self.assertEqual(self.dest("show.flac").read_bytes(), source.read_bytes())
                self.assertEqual(track.sample_rate, rate)
                self.consistent("show.flac")
        for name, args, rate in (("a.mp2", ("-c:a", "mp2"), 48000), ("a.m4a", ("-c:a", "aac"), 44100),
                                 ("a.mp3", MP3, 22050), ("a.ogg", ("-c:a", "libvorbis"), 44100)):
            with self.subTest(name):
                mp.publish([(make(self.src / name, *args, rate=rate), self.dest(name))])
                self.consistent(name)

    def test_a_corrupt_replacement_changes_nothing(self):
        self.last_good()
        before, witness = self.state(), audio_identity.stat_source(self.dest())
        self.assertEqual(before["wave"], waveform_cache.TRUSTED)
        with self.assertRaises(mp.PublicationFailed) as caught:
            mp.publish([(corrupt(self.new()), self.dest())])
        self.assertEqual((caught.exception.code, caught.exception.last_good), ("validation", "retained"))
        self.assertEqual(self.state(), before)
        self.assertEqual(audio_identity.stat_source(self.dest()), witness, "the live file was touched")
        self.assertEqual(self.admit()[1], None)
        self.settled()

    def test_truncated_empty_and_non_audio_are_refused(self):
        self.last_good("show.flac")
        before = self.state("show.flac")
        whole = self.new("whole.flac").read_bytes()
        for label, data in (("truncated", whole[:len(whole) * 3 // 4]), ("empty", b""), ("text", b"<html>404</html>" * 99)):
            with self.subTest(label), self.assertRaises(mp.PublicationFailed):
                (self.src / "bad.flac").write_bytes(data)
                mp.publish([(self.src / "bad.flac", self.dest("show.flac"))])
            self.assertEqual(self.state("show.flac"), before)

    def test_a_failure_after_validation_restores_media_markers_and_trust(self):
        self.last_good()
        before, source = self.state(), self.new()
        real_replace = os.replace

        def no_rename(a, b):
            if Path(b) == self.dest() and "staging" in str(a):
                raise OSError(28, "No space left on device")
            return real_replace(a, b)

        def after_everything(*args, **kwargs):
            raise RuntimeError("late failure")
        failures = {
            "rename": patch.object(os, "replace", no_rename),
            "markers": patch.object(cue_markers, "apply_calculation", side_effect=RuntimeError("marker authority")),
            "waveform": patch.object(waveform_cache, "promote", side_effect=waveform_cache.WaveformBusy("locked")),
            "metadata": patch("library.management.commands.sync_track_file.parse_tags", side_effect=ValueError("tags")),
            "after the waveform": patch.object(analyze_tracks, "_clear_processed_analysis_request", after_everything),
        }
        for label, failure in failures.items():
            with self.subTest(label), failure, self.assertRaises(mp.PublicationFailed) as caught:
                mp.publish([(source, self.dest())])
            self.assertEqual(caught.exception.last_good, "retained" if label == "rename" else "restored", label)
            self.assertIs(caught.exception.published, False)
            self.assertEqual(self.state(), before, label)
            self.consistent()
            self.settled()
        mp.publish([(source, self.dest())])
        self.consistent()

    def test_losing_the_database_connection_mid_publication_restores_the_last_episode(self):
        self.last_good()
        before = self.state()
        real = cue_markers.apply_calculation

        def cut(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid = cursor.fetchone()[0]
            other = connections.create_connection("default")
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_terminate_backend(%s)", [pid])
            other.close()
            time.sleep(0.2)
            return real(*args, **kwargs)
        with patch.object(cue_markers, "apply_calculation", cut), self.assertRaises(mp.PublicationFailed) as caught:
            mp.publish([(self.new(), self.dest())])
        mp.recover_all()
        self.assertIn(caught.exception.last_good, ("restored", "uncertain"))
        self.assertEqual(self.state(), before)
        self.settled()

    def test_a_first_delivery_that_fails_leaves_nothing(self):
        with patch.object(cue_markers, "apply_calculation", side_effect=RuntimeError("x")), \
                self.assertRaises(mp.PublicationFailed) as caught:
            mp.publish([(self.new(), self.dest())])
        self.assertEqual(caught.exception.last_good, "none")
        self.assertFalse(self.dest().exists())
        self.assertFalse(Track.objects.filter(filepath=str(self.dest())).exists())
        self.settled()

    def test_a_library_import_never_registers_a_staged_file(self):
        """With --category the importer takes any folder, and staging holds a whole valid file until it is published."""
        self.last_good()
        staged = self.lib / mp.CONTROL_DIRNAME / "staging" / "token" / "0" / "seg1.mp3"
        staged.parent.mkdir(parents=True)
        shutil.copyfile(self.new(), staged)
        shutil.copyfile(self.new("other.mp3", seconds=5), self.dest("imported.mp3"))
        call_command("import_songs", str(self.lib), category="Show", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(sorted(Track.objects.values_list("filepath", flat=True)),
                         sorted([str(self.dest()), str(self.dest("imported.mp3"))]))

    def test_destinations_outside_a_category_folder_are_refused(self):
        source = self.new()
        for dest in (self.lib / "x.mp3", self.lib / "Nowhere" / "x.mp3", self.src / "x.mp3", self.dest(".x.mp3"),
                     self.dest("x.wav"), self.lib / "Show" / ".." / ".." / "x.mp3"):
            with self.subTest(str(dest)), self.assertRaises(mp.PublicationFailed) as caught:
                mp.publish([(source, dest)])
            self.assertEqual(caught.exception.code, "configuration")


class LegacyReplacement(Replacement):
    backend = "legacy"


class Episodes(Fixture, TransactionTestCase):
    NAMES = ("seg1.mp3", "seg2.mp3", "seg3.mp3")

    def setUp(self):
        self.station()
        for number, name in enumerate(self.NAMES):
            self.last_good(name, tone=300 + 50 * number)
        self.before = [self.state(name) for name in self.NAMES]
        self.sources = [self.new(f"n{number}.mp3", tone=600 + 50 * number) for number in range(3)]
        self.items = [(source, self.dest(name)) for source, name in zip(self.sources, self.NAMES)]

    def states(self):
        return [self.state(name) for name in self.NAMES]

    def test_one_bad_segment_publishes_none_wherever_it_is(self):
        clean = [source.read_bytes() for source in self.sources]
        for bad in range(3):
            for source, data in zip(self.sources, clean):
                source.write_bytes(data)
            corrupt(self.sources[bad])
            with self.subTest(bad), self.assertRaises(mp.PublicationFailed) as caught:
                mp.publish(self.items)
            self.assertEqual(caught.exception.path, self.dest(self.NAMES[bad]))
            self.assertEqual(self.states(), self.before)

    def test_a_good_episode_publishes_every_segment(self):
        mp.publish(self.items)
        self.assertEqual([state["bytes"] for state in self.states()], [mp._digest(source) for source in self.sources])
        for name in self.NAMES:
            self.consistent(name)

    def test_a_failure_at_the_last_segment_restores_the_whole_episode(self):
        real, calls = cue_markers.apply_calculation, []

        def third(*args, **kwargs):
            calls.append(args)
            if len(calls) == 3:
                raise RuntimeError("third segment")
            return real(*args, **kwargs)
        with patch.object(cue_markers, "apply_calculation", third), self.assertRaises(mp.PublicationFailed) as caught:
            mp.publish(self.items)
        self.assertEqual(caught.exception.path, self.dest("seg3.mp3"))
        self.assertEqual(self.states(), self.before)
        self.settled()


class Death(Fixture, TransactionTestCase):
    """SIGKILL of a real publisher with its own database session, at each boundary of the commit."""
    NAMES = ("seg1.mp3", "seg2.mp3")

    def setUp(self):
        self.station()
        for name in self.NAMES:
            self.last_good(name)
        self.before = [self.state(name) for name in self.NAMES]
        self.sources = [self.new(f"n{number}.mp3", tone=700 + number) for number in range(2)]

    def killed(self, hook):
        connections.close_all()
        pid = os.fork()
        if pid == 0:
            try:
                hook(lambda: os.kill(os.getpid(), signal.SIGKILL))
                mp.publish([(source, self.dest(name)) for source, name in zip(self.sources, self.NAMES)])
            finally:
                os._exit(0)
        self.assertEqual(os.waitpid(pid, 0)[1] & 127, signal.SIGKILL)
        deadline = time.monotonic() + 5      # the server notices the closed session
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                               "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%%'")
                if not cursor.fetchone()[0]:
                    break
            time.sleep(0.05)

    def states(self):
        return [self.state(name) for name in self.NAMES]

    @staticmethod
    def on_call(target, attribute, number, before=False):
        def hook(kill):
            real, calls = getattr(target, attribute), [0]

            def wrapped(*args, **kwargs):
                calls[0] += 1
                if before and calls[0] == number:
                    kill()
                result = real(*args, **kwargs)
                if calls[0] == number:
                    kill()
                return result
            setattr(target, attribute, wrapped)
        return hook

    def test_every_boundary_recovers_to_one_whole_episode(self):
        boundaries = {
            "while validating": (self.on_call(mp, "_decode", 1), False, False),
            "first journal written": (self.on_call(mp, "_journal", 1), True, False),
            "both journals written": (self.on_call(mp, "_journal", 2), True, False),
            "first segment renamed and applied": (self.on_call(analyze_tracks, "_clear_processed_analysis_request", 1), True, False),
            "second segment applied, not committed": (self.on_call(analyze_tracks, "_clear_processed_analysis_request", 2), True, False),
            "committed, journals still there": (self.on_call(mp, "_release", 1, before=True), True, True),
            "one journal finished": (self.on_call(mp, "_finish", 1), True, True),
        }
        for label, (hook, journaled, published) in boundaries.items():
            with self.subTest(label):
                self.killed(hook)
                refused = [self.admit(name)[1] for name in self.NAMES]
                self.assertEqual(any(refused), journaled, refused)
                self.assertTrue(all(reason is None or isinstance(reason, mp.Busy) for reason in refused))
                # Where the media and the database disagree, the deck must be refused.
                for name, reason, before in zip(self.NAMES, refused, self.before):
                    now = self.state(name)
                    if (now["bytes"] != before["bytes"]) != (now["revision"] != before["revision"]):
                        self.assertIsNotNone(reason, f"{label}: {name} was admitted with the wrong timing")
                call_command("analyze_tracks", stdout=StringIO())
                now = self.states()
                if published:
                    self.assertEqual([state["bytes"] for state in now], [mp._digest(source) for source in self.sources])
                else:
                    self.assertEqual(now, self.before)
                for name in self.NAMES:
                    self.consistent(name)
                    self.assertIsNone(self.admit(name)[1])
                self.assertEqual(mp.recover_all(), {})
                if published:
                    mp.publish([(self.src / f"old-{name}", self.dest(name)) for name in self.NAMES])
                    self.before = self.states()

    def test_recovery_itself_may_die_and_is_repeated(self):
        self.killed(self.on_call(analyze_tracks, "_clear_processed_analysis_request", 2))
        for target, attribute in ((mp, "_restore_cache"), (mp, "_finish")):
            connections.close_all()
            pid = os.fork()
            if pid == 0:
                try:
                    self.on_call(target, attribute, 1, before=True)(lambda: os.kill(os.getpid(), signal.SIGKILL))
                    mp.recover_all()
                finally:
                    os._exit(0)
            os.waitpid(pid, 0)
            self.assertIsInstance(self.admit("seg2.mp3")[1], mp.Busy)
        mp.recover_all()
        self.assertEqual(self.states(), self.before)
        self.assertEqual(len(list((self.lib / mp.CONTROL_DIRNAME / "staging").iterdir())), 1)
        with patch.object(mp, "STAGING_ABANDONED_SECONDS", 0):
            mp.recover_all()
        self.settled()

    def test_the_next_delivery_recovers_first_and_the_interruption_is_reported(self):
        self.killed(self.on_call(analyze_tracks, "_clear_processed_analysis_request", 2))
        mp.publish([(self.sources[0], self.dest("seg1.mp3"))])
        self.assertIn("interrupted while publishing", self.sent[0][1])
        self.assertIn("the previous audio was put back and verified", self.sent[0][1])
        self.assertEqual(self.state("seg1.mp3")["bytes"], mp._digest(self.sources[0]))
        mp.recover_all()
        self.assertEqual(self.state("seg2.mp3"), self.before[1])

    def test_a_recall_during_recovery_is_not_undone(self):
        self.killed(self.on_call(analyze_tracks, "_clear_processed_analysis_request", 1))
        call_command("remove_track_file", str(self.dest("seg1.mp3")), stdout=StringIO())
        mp.recover_all()
        self.assertFalse(self.dest("seg1.mp3").exists())
        self.assertFalse(Track.objects.filter(filepath=str(self.dest("seg1.mp3"))).exists())
        self.assertEqual(self.state("seg2.mp3"), self.before[1])

    def test_without_a_commit_record_the_file_stays_fenced_and_says_so_once(self):
        self.killed(self.on_call(analyze_tracks, "_clear_processed_analysis_request", 2))
        with patch.object(mp, "_transaction_state", return_value=None):
            for _ in range(3):
                self.assertEqual(set(mp.recover_all().values()), {mp.UNRESOLVED})
            with self.assertRaises(mp.PublicationFailed) as caught:
                mp.publish([(self.sources[0], self.dest("seg1.mp3"))])
        self.assertEqual(caught.exception.last_good, "uncertain")
        self.assertIsInstance(self.admit()[1], mp.Busy)
        self.assertEqual(len(self.sent), 2, "one alert for each segment")
        self.assertIn("recall this file", self.sent[0][1])


class Contention(Fixture, TransactionTestCase):
    def setUp(self):
        self.station()
        self.last_good()
        self.source = self.new()

    def during_validation(self, action):
        real = mp._decode

        def decode(*args):
            prepared = real(*args)
            action()
            return prepared
        return patch.object(mp, "_decode", decode)

    def test_a_file_or_track_changed_meanwhile_is_never_overwritten(self):
        other = self.new("other.mp3", tone=999)

        def replaced():
            self.dest().write_bytes(other.read_bytes())
        with self.during_validation(replaced), self.assertRaises(mp.PublicationFailed) as caught:
            mp.publish([(self.source, self.dest())])
        self.assertEqual(caught.exception.code, "changed")
        self.assertEqual(self.dest().read_bytes(), other.read_bytes())

        def recalled():
            call_command("remove_track_file", str(self.dest()), stdout=StringIO())
        with self.during_validation(recalled), self.assertRaises(mp.PublicationFailed):
            mp.publish([(self.source, self.dest())])
        self.assertFalse(self.dest().exists())
        self.settled()

    def test_an_analysis_of_the_old_audio_cannot_land_on_the_new(self):
        track = Track.objects.get(filepath=str(self.dest()))
        config = AnalysisConfig.load()
        values = (config.analysis_sample_rate, config.analysis_window_seconds, config.waveform_points,
                  config.next_start_threshold_db, config.cue_in_threshold_db, config.cue_in_min_seconds)
        row = (track.pk, track.filepath, track.filename, track.duration_seconds, track.title, track.artist.name, "")
        from library.services import stereo_analysis
        real, once = stereo_analysis.analyze, []

        def analyze(path, *args, **kwargs):
            result = real(path, *args, **kwargs)
            if not once:
                once.append(1)
                mp.publish([(self.source, self.dest())])
            return result
        with patch.object(stereo_analysis, "analyze", analyze):
            outcome = analyze_tracks.analyze_one_track(row, values, self.waves, True)
        self.assertFalse(outcome)
        self.assertEqual(self.state()["bytes"], mp._digest(self.source))
        self.consistent()

    def test_an_operators_marker_edit_of_the_old_audio_is_stale_after_the_replacement(self):
        revision = self.state()["revision"]
        mp.publish([(self.source, self.dest())])
        after = self.state()
        track = Track.objects.get(filepath=str(self.dest()))
        self.assertNotEqual(track.cue_marker_revision, revision)
        outcome = cue_markers.apply_calculation(track.pk, {"cue_in_seconds": 0.1}, basis_revision=revision,
                                                source=cue_markers.SOURCE_ANALYSIS)
        self.assertFalse(outcome.ok)
        self.assertEqual(self.state()["cue"], after["cue"])

    def test_two_deliveries_of_one_file_are_serialized(self):
        second, errors = self.new("second.mp3", tone=880, lead=2), []

        def deliver(source):
            try:
                mp.publish([(source, self.dest())])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connections.close_all()
        threads = [threading.Thread(target=deliver, args=(source,)) for source in (self.source, second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(errors, [])
        self.assertIn(self.state()["bytes"], {mp._digest(self.source), mp._digest(second)})
        self.consistent()
        self.settled()

    def test_no_publication_or_database_lock_is_held_while_decoding(self):
        seen = []

        def probe():
            seen.append((self.admit()[1], connection.in_atomic_block))
        with self.during_validation(probe):
            mp.publish([(self.source, self.dest())])
        self.assertEqual(seen, [(None, False)])

    def test_a_deck_never_opens_between_the_rename_and_the_commit(self):
        seen, real = [], cue_markers.apply_calculation

        def apply(*args, **kwargs):
            thread = threading.Thread(target=lambda: (seen.append(self.admit()[1]), connections.close_all()))
            thread.start()
            thread.join(20)
            return real(*args, **kwargs)
        with patch.object(cue_markers, "apply_calculation", apply):
            mp.publish([(self.source, self.dest())])
        self.assertIsInstance(seen[0], mp.Busy)
        self.assertIsNone(self.admit()[1])

    def test_a_queued_copy_of_the_track_gets_the_timing_of_the_audio_it_opens(self):
        queued = Track.objects.get(filepath=str(self.dest()))
        mp.publish([(self.source, self.dest())])
        with ExitStack() as scope:
            opened, refusal = mp.authorize_open(queued, scope)
        self.assertIsNone(refusal)
        self.assertNotEqual(queued.cue_in_seconds, opened.cue_in_seconds)
        self.assertEqual(opened.cue_in_seconds, self.state()["cue"])

    def test_unreadable_timing_refuses_the_deck_instead_of_raising(self):
        track = Track.objects.get(filepath=str(self.dest()))
        with patch.object(Track._base_manager.__class__, "select_related", side_effect=OperationalError("gone")), \
                ExitStack() as scope:
            opened, reason = mp.authorize_open(track, scope)
        self.assertIsNone(opened)
        self.assertIn("could not be read", reason)

    def test_the_decode_is_handed_over_only_when_there_is_one(self):
        """A worker that still has the previous analyze_one_track loaded can call the new sync_track_file."""
        from library.management.commands import sync_track_file as sync
        with patch.object(sync, "analyze_one_track", return_value=True) as analyze:
            sync.sync_track_file(str(self.dest()))
        self.assertNotIn("prepared", analyze.call_args.kwargs)

    def test_ordinary_music_costs_no_query_and_survives_an_unusable_lock_folder(self):
        track = Track(pk=999999, filepath=str(self.dest("music.mp3")))
        with self.assertNumQueries(0), ExitStack() as scope:
            self.assertEqual(mp.authorize_open(track, scope), (track, None))
        with patch.object(os, "open", side_effect=PermissionError(13, "denied")), ExitStack() as scope:
            self.assertEqual(mp.authorize_open(track, scope), (track, None))


class Reporting(Fixture, TransactionTestCase):
    def setUp(self):
        self.station()

    def run_command(self, *items):
        out = StringIO()
        arguments = [value for item in items for value in ("--item", str(item[0]), str(item[1]))]
        try:
            call_command("publish_media", *arguments, stdout=out)
            failed = None
        except CommandError as exc:
            failed = str(exc)
        return json.loads(out.getvalue().strip().splitlines()[-1]), failed

    def test_a_refusal_sends_one_complete_alert_then_stays_quiet_until_it_recovers(self):
        self.last_good()
        bad = corrupt(self.new())
        reasons = set()
        for _ in range(4):
            facts, error = self.run_command((bad, self.dest()))
            reasons.add(facts["reason"])
        self.assertEqual(len(reasons), 1, "a repeat must read the same, or the scripts report it as new")
        self.assertIn("seg1.mp3", error)
        self.assertEqual(len(self.sent), 1)
        subject, body = self.sent[0]
        self.assertEqual(subject, "[IsadoraAir] CRITICAL: The Weekly Show NOT UPDATED")
        for line in ("Segment: seg1.mp3", "Reason: the audio did not decode cleanly", "New audio published: No",
                     "Failed while: validating the new audio",
                     "Last-good audio kept: Yes, the previous audio was not touched; it is still marked Ready to Air",
                     "Action needed: Yes"):
            self.assertIn(line, body)
        self.assertNotIn(str(self.lib), body + json.dumps(facts))
        self.assertIs(facts["published"], False)
        self.assertEqual((facts["last_good_state"], facts["segments"]), ("retained", ["seg1.mp3"]))
        self.assertEqual(SystemEvent.objects.filter(category="media_delivery", level="critical").count(), 1)
        facts, error = self.run_command((self.new(), self.dest()))
        self.assertIsNone(error)
        self.assertTrue(facts["published"])
        self.assertEqual([subject for subject, _ in self.sent][1:], ["[IsadoraAir] The Weekly Show delivery recovered"])
        self.run_command((self.new(), self.dest()))
        self.assertEqual(len(self.sent), 2)

    def test_new_bad_audio_waits_only_for_the_cooldown(self):
        self.last_good()
        self.run_command((corrupt(self.new()), self.dest()))
        self.run_command((corrupt(self.new(tone=901)), self.dest()))
        self.assertEqual(len(self.sent), 1)
        NotificationConfig.objects.update(cooldown_minutes=0)
        self.run_command((corrupt(self.new(tone=902)), self.dest()))
        self.assertEqual(len(self.sent), 2)

    def test_a_broken_notification_path_never_changes_the_result(self):
        self.last_good()
        before = self.state()
        with patch("monitoring.services.notify.send_operational_email", side_effect=RuntimeError("smtp")):
            facts, error = self.run_command((corrupt(self.new()), self.dest()))
        self.assertEqual(facts["notification"], "failed")
        self.assertIsNotNone(error)
        self.assertEqual(self.state(), before)


class Interrupted(Fixture):
    """A genuine aborted (or committed) PostgreSQL transaction, journaled, with the candidate already renamed."""

    def interrupt(self, name="seg1.mp3", rename=True, **kw):
        prepared = mp._prepare(self.new(f"next-{name}", **kw), self.dest(name), Path(tempfile.mkdtemp(dir=self.src)) / "p")
        kept = mp._keep_cache(prepared)
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_current_xact_id()::text")
                xid = cursor.fetchone()[0]
            mp._journal(prepared, xid, kept)
            if rename:
                os.replace(prepared.staged, self.dest(name))
            transaction.set_rollback(True)
        self.assertEqual(mp._transaction_state(xid, "default"), "aborted")
        return xid

    def analysis_row(self, name="seg1.mp3"):
        track = Track.objects.get(filepath=str(self.dest(name)))
        config = AnalysisConfig.load()
        values = (config.analysis_sample_rate, config.analysis_window_seconds, config.waveform_points,
                  config.next_start_threshold_db, config.cue_in_threshold_db, config.cue_in_min_seconds)
        return (track.pk, track.filepath, track.filename, track.duration_seconds, track.title, track.artist.name,
                ""), values


class OrdinaryWriters(Interrupted, TransactionTestCase):
    """An unsettled delivery owns its file: no ordinary write path may touch the file, the Track's timing or the
    waveform before recovery, which then restores one coherent episode."""

    def setUp(self):
        self.station()
        self.track = self.last_good()
        self.before = self.state()
        self.other = Category.objects.create(code="Moved", name="Moved", kind=self.category.kind)
        (self.lib / "Moved").mkdir()
        self.interrupt()

    def relocate(self):
        target = self.lib / "Moved" / "seg1.mp3"

        def write(track, path):
            track.filepath, track.category = path, self.other
            track.save(update_fields=["filepath", "category"])
        result = media_relocation.execute(track_id=self.track.pk, source=str(self.dest()), destination=str(target),
                                          origin="track_detail", user=None, write=write, strict=False)
        self.assertEqual((result.outcome, result.committed), (media_relocation.BUSY, False))
        self.assertFalse(target.exists())

    def sync(self):
        from library.management.commands.sync_track_file import sync_track_file
        with self.assertRaises(CommandError) as caught:
            sync_track_file(str(self.dest()))
        self.assertIn("not settled yet", str(caught.exception))

    def analyze(self):
        row, values = self.analysis_row()
        cue_markers.request_analysis(Track.objects.filter(pk=self.track.pk))
        self.assertIn("not settled yet", analyze_tracks.analyze_one_track(row, values, self.waves, True).reason)
        self.assertIsNotNone(Track.objects.get(pk=self.track.pk).analysis_requested_at, "the request survives")

    def markers(self):
        revision = self.before["revision"]
        edit = cue_markers.operator_edit(self.track.pk, expected_revision=revision, user=None,
                                         values={"cue_in_seconds": 0.1}, confirm_protected=["cue_in_seconds"])
        calculation = cue_markers.apply_calculation(self.track.pk, {"cue_in_seconds": 0.1}, basis_revision=revision)
        for outcome in (edit, calculation):
            self.assertFalse(outcome.ok)
            self.assertIn("not settled yet", outcome.error)

    def waveform(self):
        payload, _failure = waveform_cache.read(waveform_cache.canonical_path(self.waves, self.track.pk))
        with self.assertRaises(waveform_cache.PromotionRefused) as caught:
            waveform_cache.promote(self.track.pk, payload, self.waves)
        self.assertEqual(caught.exception.code, "fenced")

    def import_library(self):
        errors = StringIO()
        call_command("import_songs", str(self.lib), stdout=StringIO(), stderr=errors)
        self.assertIn("not settled yet", errors.getvalue())

    def register(self):
        track = Track.objects.get(pk=self.track.pk)
        track.filepath = str(self.lib / "Moved" / "elsewhere.mp3")
        for write in (track.save, lambda: Track.objects.filter(pk=self.track.pk).update(filepath=str(self.dest())),
                      lambda: Track.objects.create(filepath=str(self.dest()), filename="x", title="x",
                                                   artist=self.track.artist)):
            with self.assertRaises(source_paths.PathFenced):
                write()

    def write_tags(self):
        self.client.force_login(get_user_model().objects.create_superuser("op", "op@example.invalid", "x"))
        with patch("library.views.authorize", return_value=True):     # its seeded capabilities are flushed here
            return self.client.post(f"/api/tracks/{self.track.pk}/write-metadata/", {"title": "Edited"},
                                    content_type="application/json", secure=True)

    def edit_tags(self):
        answer = self.write_tags()
        self.assertEqual(answer.status_code, 409, answer.content[:200])
        self.assertIn("Nothing was changed", answer.json()["error"])

    def drift(self):
        out = StringIO()
        Track.objects.filter(pk=self.track.pk).update(category=self.other)
        call_command("find_category_drift", apply=True, stdout=out, stderr=out)
        self.assertIn("Moved: 0, move errors: 1", out.getvalue())
        Track.objects.filter(pk=self.track.pk).update(category=self.category)

    def edit_in_place(self):
        with self.assertRaises(source_paths.PathFenced), mp.editing(self.dest()):
            self.fail("the file could be edited")

    def test_every_writer_is_refused_until_recovery_restores_the_episode(self):
        for attempt in (self.relocate, self.sync, self.analyze, self.markers, self.waveform, self.import_library,
                        self.register, self.edit_tags, self.drift, self.edit_in_place):
            with self.subTest(attempt.__name__):
                attempt()
                self.assertIsInstance(self.admit()[1], mp.Busy)
        self.assertEqual(list(mp.recover_all().values()), [mp.RESTORED])
        self.assertEqual(self.state(), self.before)
        self.assertIsNone(self.admit()[1])
        self.settled()
        row, values = self.analysis_row()
        self.assertTrue(analyze_tracks.analyze_one_track(row, values, self.waves, True), "writable again")

    def test_tag_edits_and_drift_moves_work_once_it_is_settled(self):
        mp.recover_all()
        self.assertEqual(self.write_tags().status_code, 200)
        Track.objects.filter(pk=self.track.pk).update(category=self.other)
        call_command("find_category_drift", apply=True, stdout=StringIO())
        self.assertEqual(Track.objects.get(pk=self.track.pk).filepath, str(self.lib / "Moved" / "seg1.mp3"))
        self.assertTrue((self.lib / "Moved" / "seg1.mp3").is_file())

    def test_an_alias_of_the_folder_is_the_same_file(self):
        (self.lib / "alias").symlink_to(self.lib / "Show")
        self.assertIsNotNone(mp.blocked(self.lib / "alias" / "seg1.mp3"))
        self.assertIsNone(mp.blocked(self.dest("seg2.mp3")))

    def test_writers_of_other_files_are_not_held_up(self):
        self.last_good("seg2.mp3")
        row, values = self.analysis_row("seg2.mp3")
        self.assertTrue(analyze_tracks.analyze_one_track(row, values, self.waves, True))

    def test_a_write_the_fence_could_not_stop_keeps_the_file_fenced(self):
        """A process that still runs the previous release knows no fence."""
        with patch.object(mp, "blocked", return_value=None):
            cue_markers.apply_calculation(self.track.pk, {"cue_in_seconds": 1.0},
                                          basis_revision=self.before["revision"], media_replaced=True)
        self.assertEqual(list(mp.recover_all().values()), [mp.UNRESOLVED])
        self.assertIsInstance(self.admit()[1], mp.Busy)

    def test_a_foreign_file_at_the_path_keeps_it_fenced(self):
        os.replace(self.new("foreign.mp3", tone=999), self.dest())
        self.assertEqual(list(mp.recover_all().values()), [mp.UNRESOLVED])
        self.assertIsInstance(self.admit()[1], mp.Busy)


class LegacyOrdinaryWriters(OrdinaryWriters):
    backend = "legacy"

    def test_an_analysis_overtaken_by_a_delivery_leaves_it_alone(self):
        mp.recover_all()
        row, values = self.analysis_row()
        real, once = analyze_tracks.detect_cue_in, []

        def after_the_last_look_at_the_file(*args):
            if not once:
                once.append(1)
                mp.publish([(self.new(), self.dest())])
            return real(*args)
        with patch.object(analyze_tracks, "detect_cue_in", after_the_last_look_at_the_file):
            outcome = analyze_tracks.analyze_one_track(row, values, self.waves, True)
        self.assertFalse(outcome)
        self.consistent()


class UnknownOutcome(Interrupted, TransactionTestCase):
    """The reply to COMMIT, and the server's answer about it, can both be lost."""

    def setUp(self):
        self.station()
        self.track = self.last_good()
        self.before = self.state()
        self.source = self.new()
        pause = patch.object(mp, "OUTCOME_RETRY_SECONDS", (0.0, 0.0))
        pause.start()
        self.addCleanup(pause.stop)

    def lost_reply(self, committed=True):
        real = connection.commit

        def commit():
            real() if committed else connection.rollback()
            raise OperationalError("server closed the connection unexpectedly")
        return patch.object(connection, "commit", side_effect=commit)

    def test_a_commit_whose_reply_was_lost_is_a_success(self):
        real, calls = mp._transaction_state, []

        def second_time(*args):
            calls.append(args)
            return None if len(calls) == 1 else real(*args)
        with self.lost_reply(), patch.object(mp, "_transaction_state", second_time):
            result = mp.publish([(self.source, self.dest())])
        self.assertEqual(result[0]["track_id"], self.track.pk)
        self.assertEqual(self.state()["bytes"], mp._digest(self.source))
        self.consistent()
        self.settled()

    def unknown(self, committed):
        out = StringIO()
        offline = OperationalError("the receipt cannot be read yet")
        with self.lost_reply(committed), patch.object(mp, "_receipt", side_effect=offline), \
                self.assertRaises(CommandError):
            call_command("publish_media", "--item", str(self.source), str(self.dest()), "--program", "Night Show",
                         stdout=out)
        facts = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertIsNone(facts["published"])
        self.assertEqual((facts["code"], facts["last_good_state"]), ("unknown", "uncertain"))
        self.assertIn("Night Show UPDATE NOT CONFIRMED", self.sent[-1][0])
        self.assertIn("New audio published: Not known yet", self.sent[-1][1])
        # Both states are still there, nothing was undone, no lease is held, and no deck opens the file.
        for suffix in ("json", "prev", "cache"):
            self.assertTrue(mp._file(self.dest(), suffix).is_file(), suffix)
        self.assertEqual(mp._digest(self.dest()), mp._digest(self.source))
        self.assertEqual(mp._digest(mp._file(self.dest(), "prev")), self.before["bytes"])
        payload, _failure = waveform_cache.read(waveform_cache.canonical_path(self.waves, self.track.pk))
        self.assertNotEqual(payload["envelope_db"], self.before["envelope"], "the canonical cache was undone")
        with waveform_cache.track_lock(self.waves, self.track.pk, timeout=0.2):
            pass
        self.assertIsInstance(self.admit()[1], mp.Busy)
        with patch.object(mp, "_receipt", side_effect=offline):
            self.assertEqual(list(mp.recover_all().values()), [mp.PENDING])
        self.assertIsInstance(self.admit()[1], mp.Busy)

    def test_unknown_and_in_fact_committed(self):
        self.unknown(True)
        self.assertEqual(list(mp.recover_all().values()), [mp.COMPLETED])
        self.assertEqual(self.state()["bytes"], mp._digest(self.source))
        self.consistent()
        self.settled()
        self.assertIsNone(self.admit()[1])
        self.assertIn("Night Show delivery recovered", self.sent[-1][0])

    def test_unknown_and_in_fact_aborted(self):
        self.unknown(False)
        self.assertEqual(list(mp.recover_all().values()), [mp.RESTORED])
        self.assertEqual(self.state(), self.before)
        self.settled()
        self.assertIsNone(self.admit()[1])
        self.assertIn("Night Show NOT UPDATED", self.sent[-1][0], "the promised result is not hidden by the cooldown")
        self.assertIn("put back and verified", self.sent[-1][1])

    def test_an_interruption_that_stays_undecided_is_reported(self):
        self.interrupt()
        with patch.object(mp, "_transaction_state", return_value="in progress"):
            self.assertEqual(list(mp.recover_all().values()), [mp.PENDING])
            self.assertEqual(self.sent, [])
            with patch.object(mp, "PENDING_REPORT_SECONDS", 0):
                mp.recover_all(), mp.recover_all()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("UPDATE NOT CONFIRMED", self.sent[0][0])

    def test_uninstalled_receipt_migration_refuses_before_any_journal_or_rename(self):
        with patch.object(MediaPublicationReceipt.objects, "using",
                          side_effect=ProgrammingError("receipt table is missing")), \
                self.assertRaises(mp.PublicationFailed) as refused:
            mp.publish([(self.source, self.dest())])
        self.assertIs(refused.exception.published, False)
        self.assertEqual(self.state(), self.before)
        self.settled()

    def test_a_reused_transaction_number_is_not_taken_for_this_commit(self):
        """A reused XID and even an ordinary Track save cannot confirm publication."""
        self.interrupt()
        self.track.title = "Operator title edit after the abort"
        self.track.save(update_fields=["title", "updated_at"])
        name = mp.key(self.dest())
        before_cache = waveform_cache.canonical_path(self.waves, self.track.pk).read_bytes()
        self.assertFalse(MediaPublicationReceipt.objects.filter(
            path_key=name, token=mp._read_json(mp._file(name, "json"))["publication"]).exists())
        with patch.object(mp, "_transaction_state", return_value="committed"):
            self.assertEqual(mp.recover_all(), {name: mp.UNRESOLVED})
        self.assertIsInstance(self.admit()[1], mp.Busy)
        self.assertNotEqual(self.state()["bytes"], self.before["bytes"])
        self.assertEqual(waveform_cache.canonical_path(self.waves, self.track.pk).read_bytes(), before_cache)
        self.assertEqual(mp.recover_all(), {name: mp.RESTORED})
        self.assertEqual(self.state(), {**self.before, "title": self.track.title})

    def test_a_committed_redelivery_that_changes_no_marker_is_still_recognised(self):
        """The same audio again, with approvals that stay valid: the receipt proves the commit."""
        revision = waveform_cache.current_audio_revision(Track.objects.get(pk=self.track.pk))
        done = cue_markers.operator_edit(self.track.pk, expected_revision=self.before["revision"], user=None,
                                         approve=["cue_in_seconds", "next_start_seconds"], audio_revision=revision)
        self.assertTrue(done.ok, done.error)
        again = self.src / "again.mp3"
        shutil.copyfile(self.src / "old-seg1.mp3", again)
        timing = mp._timing(self.track.pk)
        with patch.object(mp, "_finish", side_effect=SystemExit), self.assertRaises(SystemExit):
            mp.publish([(again, self.dest())])
        self.assertEqual(mp._timing(self.track.pk), timing)
        inode = self.dest().stat().st_ino
        name = mp.key(self.dest())
        with patch.object(mp, "_transaction_state", return_value=None):
            self.assertEqual(mp.recover_all(), {name: mp.COMPLETED})
        self.assertEqual(self.dest().stat().st_ino, inode)
        self.consistent()
        with mp._exclusive([self.dest()], "lock", 0):
            mp.recover_all()
            self.assertTrue(MediaPublicationReceipt.objects.filter(path_key=name).exists())
        mp.recover_all()
        self.assertFalse(MediaPublicationReceipt.objects.filter(path_key=name).exists())

    def test_an_overdue_journal_alerts_while_its_publisher_owns_the_lock(self):
        prepared = mp._prepare(self.source, self.dest(), self.src / "staged")
        name = mp.key(self.dest())
        kept = mp._keep_cache(prepared)
        with mp._exclusive([self.dest()], "lock", 0), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_current_xact_id()::text")
                xid = cursor.fetchone()[0]
            mp._journal(prepared, xid, kept)
            with patch.object(mp, "PENDING_REPORT_SECONDS", 0):
                for _ in range(2):
                    self.assertEqual(mp.recover_all(), {name: mp.PENDING})
            self.assertTrue(mp._file(name, "json").is_file())
            self.assertEqual(len(self.sent), 1)
            self.assertIn("UPDATE NOT CONFIRMED", self.sent[0][0])
            self.assertIn("New audio published: Not known yet", self.sent[0][1])
            transaction.set_rollback(True)
        self.assertEqual(mp.recover_all(), {name: mp.RESTORED})
        self.assertIn("NOT UPDATED", self.sent[-1][0])
        self.assertEqual(self.state(), self.before)


class Durability(Interrupted, TransactionTestCase):
    def setUp(self):
        self.station()

    def trace(self, action):
        """Every fsync, link and rename of ``action``, in order, by the names they concern."""
        events = []
        real = {name: getattr(os, name) for name in ("fsync", "replace", "link")}

        def fsync(fd):
            events.append(("fsync", os.readlink(f"/proc/self/fd/{fd}")))
            return real["fsync"](fd)

        def pair(name):
            def call(a, b, **kw):
                done = real[name](a, b, **kw)
                events.append((name, str(a), str(b)))
                return done
            return call
        with patch.object(os, "fsync", fsync), patch.object(os, "replace", pair("replace")), \
                patch.object(os, "link", pair("link")):
            action()
        return events

    @staticmethod
    def first(events, wanted, start=0):
        return next(i for i, event in enumerate(events) if i >= start and wanted(event))

    def test_recovery_material_is_durable_before_the_journal_and_the_journal_before_the_rename(self):
        self.last_good()
        source, control, dest = self.new(), str(self.lib / mp.CONTROL_DIRNAME), str(self.dest())
        files = {suffix: str(mp._file(self.dest(), suffix)) for suffix in ("json", "prev", "cache", "done")}
        events = self.trace(lambda: mp.publish([(source, self.dest())]))
        journal = self.first(events, lambda e: e[0] == "replace" and e[2] == files["json"])
        renamed = self.first(events, lambda e: e[0] == "replace" and e[2] == dest)
        ended = self.first(events, lambda e: e[0] == "replace" and e[2] == files["done"])
        staged = self.first(events, lambda e: e[0] == "fsync" and "/staging/" in e[1] and e[1].endswith("seg1.mp3"))
        copied = self.first(events, lambda e: e[0] == "replace" and e[2] == files["cache"])
        self.assertTrue(events[copied - 1][0] == "fsync" and ".cache." in events[copied - 1][1])
        linked = self.first(events, lambda e: e[0] == "link" and e[2] == files["prev"])
        last_good = self.first(events, lambda e: e == ("fsync", dest))
        named = self.first(events, lambda e: e == ("fsync", control), max(linked, copied))
        self.assertLess(max(staged, copied, linked, last_good, named), journal)
        self.assertLess(self.first(events, lambda e: e == ("fsync", control), journal), renamed)
        self.assertLess(self.first(events, lambda e: e == ("fsync", str(self.dest().parent)), renamed), ended)

    def test_the_restored_state_is_durable_before_the_journal_goes(self):
        self.last_good()
        self.interrupt()
        control, dest = str(self.lib / mp.CONTROL_DIRNAME), str(self.dest())
        events = self.trace(mp.recover_all)
        back = self.first(events, lambda e: e[0] == "replace" and e[2] == dest)
        ended = self.first(events, lambda e: e[0] == "replace" and e[2].endswith(".done"))
        self.assertLess(self.first(events, lambda e: e == ("fsync", str(self.dest().parent)), back), ended)
        self.assertLess(self.first(events, lambda e: e == ("fsync", str(self.waves)), back), ended)
        self.assertIn(("fsync", control), events[ended:])

    def test_a_new_control_folder_is_durable_before_it_is_used(self):
        events = self.trace(lambda: mp._control("staging"))
        self.assertEqual(events, [("fsync", str(self.lib)), ("fsync", str(self.lib / mp.CONTROL_DIRNAME))])
        self.assertEqual(self.trace(lambda: mp._control("staging")), [])

    def test_the_commit_waits_for_the_disk_and_a_database_without_fsync_is_refused(self):
        seen, real = [], mp._journal

        def journal(*args):
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('synchronous_commit')")
                seen.append(cursor.fetchone()[0])
            return real(*args)
        with patch.object(mp, "_journal", journal):
            self.last_good()
        self.assertEqual(seen, ["on"])
        before = self.state()
        with override_settings(ISADORAAIR_TEST_ISOLATION=None), self.assertRaises(mp.PublicationFailed) as caught:
            mp.publish([(self.new(), self.dest())])        # the disposable cluster runs with fsync off
        self.assertIn("fsync off", str(caught.exception))
        self.assertEqual(self.state(), before)

    def damage(self, suffix, how):
        path = mp._file(self.dest(), suffix)
        if how == "missing":
            path.unlink()
        else:
            info, data = path.stat(), bytearray(path.read_bytes())
            data[len(data) // 2] ^= 0xFF
            path.write_bytes(data)
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))

    def test_missing_or_damaged_recovery_material_keeps_the_file_fenced(self):
        for suffix in ("prev", "cache"):
            for how in ("missing", "damaged"):
                with self.subTest(f"{suffix} {how}"):
                    self.last_good()
                    self.interrupt()
                    canonical = waveform_cache.canonical_path(self.waves, Track.objects.get().pk)
                    canonical.unlink()           # as a killed publisher leaves it: no longer the last-good one
                    self.damage(suffix, how)
                    for _ in range(2):
                        self.assertEqual(list(mp.recover_all().values()), [mp.UNRESOLVED])
                        self.assertIsInstance(self.admit()[1], mp.Busy)
                    self.assertIn("UPDATE NOT CONFIRMED", self.sent[-1][0])
                    # The documented way out: an explicit recall, then a new delivery.
                    call_command("remove_track_file", str(self.dest()), stdout=StringIO())
                    self.assertFalse(self.dest().exists())
                    self.assertEqual(mp.recover_all(), {})
                    self.last_good()
                    self.consistent()
                    call_command("remove_track_file", str(self.dest()), stdout=StringIO())
                    mp._file(self.dest(), "incident").unlink(missing_ok=True)

    def test_a_missing_copy_is_not_needed_while_the_canonical_waveform_is_still_the_last_good_one(self):
        self.last_good()
        before = self.state()
        self.interrupt()
        self.damage("cache", "missing")
        self.assertEqual(list(mp.recover_all().values()), [mp.RESTORED])
        self.assertEqual(self.state(), before)


class PrivateStaging(Fixture, TransactionTestCase):
    def setUp(self):
        self.station()
        self.staged = self.lib / mp.CONTROL_DIRNAME / "staging" / "token" / "0" / "seg1.mp3"
        self.staged.parent.mkdir(parents=True)
        shutil.copyfile(self.new(), self.staged)

    def test_no_entry_point_accepts_a_staged_file_under_any_name(self):
        from library.management.commands.sync_track_file import sync_track_file
        alias, deep = self.lib / "alias", self.src / "deep"
        alias.symlink_to(self.staged.parent)
        deep.symlink_to(self.lib / mp.CONTROL_DIRNAME)
        link = self.dest("link.mp3")
        link.symlink_to(self.staged)
        for root in (self.staged.parent, self.lib / mp.CONTROL_DIRNAME, alias, deep, deep / "staging" / "token",
                     self.lib / "Show" / ".." / mp.CONTROL_DIRNAME / "staging"):
            with self.subTest(str(root)), self.assertRaises(CommandError):
                call_command("import_songs", str(root), category="Show", stdout=StringIO(), stderr=StringIO())
        call_command("import_songs", str(self.lib), category="Show", stdout=StringIO(), stderr=StringIO())
        for path in (self.staged, alias / "seg1.mp3", link):
            with self.subTest(str(path)):
                with self.assertRaises(CommandError):
                    sync_track_file(str(path))
                with self.assertRaises(mp.PublicationFailed) as caught:
                    mp.publish([(path, self.dest())])
                self.assertEqual(caught.exception.code, "configuration")
                with self.assertRaises(CommandError):
                    call_command("remove_track_file", str(path), stdout=StringIO())
                with self.assertRaises(mp.PublicationFailed):
                    mp.publish([(self.new(), path)])
        self.assertEqual(Track.objects.count(), 0)
        self.assertTrue(self.staged.is_file())

    def test_a_track_that_already_names_a_staged_file_is_neither_created_nor_analyzed(self):
        artist = self.last_good().artist
        fields = {"filename": "seg1.mp3", "title": "x", "artist": artist}
        with self.assertRaises(source_paths.PathFenced):
            Track.objects.create(filepath=str(self.staged), **fields)
        with patch.object(mp, "blocked", return_value=None):
            track = Track.objects.create(filepath=str(self.staged), **fields)
        out = StringIO()
        call_command("analyze_tracks", stdout=out)
        track.refresh_from_db()
        self.assertIsNone(track.next_start_seconds)


class Recall(Interrupted, TransactionTestCase):
    def setUp(self):
        self.station()

    def recall(self, name="seg1.mp3"):
        call_command("remove_track_file", str(self.dest(name)), stdout=StringIO())

    def gone(self, name="seg1.mp3"):
        self.assertFalse(self.dest(name).exists())
        self.assertFalse(Track.objects.filter(filepath=str(self.dest(name))).exists())

    def test_a_recall_settles_an_interrupted_delivery_for_good(self):
        self.last_good()
        self.interrupt()
        self.recall()
        self.gone()
        self.settled()
        self.assertEqual(mp.recover_all(), {})
        self.last_good()
        self.consistent()

    def test_an_unregistered_last_file_is_not_resurrected(self):
        shutil.copyfile(self.new("old.mp3"), self.dest())
        self.interrupt()
        self.recall()
        self.assertEqual(mp.recover_all(), {})
        self.gone()

    def test_a_recall_that_dies_is_finished_by_recovery(self):
        from library.management.commands.remove_track_file import Command
        shutil.copyfile(self.new("old.mp3"), self.dest())
        self.interrupt()
        with patch.object(Command, "_recall_unregistered", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.recall()
        self.assertEqual(list(mp.recover_all().values()), [mp.DISCARDED])
        self.gone()

    def test_an_unreadable_journal_ends_with_the_recalled_file(self):
        self.last_good()
        mp._file(self.dest(), "json").write_text("{", encoding="utf-8")
        self.assertEqual(list(mp.recover_all().values()), [mp.UNRESOLVED])
        self.recall()
        self.gone()
        self.settled()

    def test_deleting_only_the_track_keeps_a_published_file_and_drops_an_unpublished_one(self):
        self.last_good()
        with patch.object(mp, "_finish", side_effect=SystemExit), self.assertRaises(SystemExit):
            mp.publish([(self.new(), self.dest())])
        Track.objects.filter(filepath=str(self.dest())).delete()
        self.assertEqual(list(mp.recover_all().values()), [mp.DISCARDED])
        self.assertTrue(self.dest().is_file())
        self.last_good()
        self.interrupt()
        Track.objects.filter(filepath=str(self.dest())).delete()
        self.assertEqual(list(mp.recover_all().values()), [mp.DISCARDED])
        self.gone()

    def test_a_recall_waits_for_a_running_delivery_and_then_removes_it(self):
        self.last_good()
        source, real, threads = self.new(), cue_markers.apply_calculation, []

        def apply(*args, **kwargs):
            thread = threading.Thread(target=lambda: (self.recall(), connections.close_all()))
            threads.append(thread)
            thread.start()
            thread.join(0.5)
            self.assertTrue(thread.is_alive(), "the recall did not wait")
            return real(*args, **kwargs)
        with patch.object(cue_markers, "apply_calculation", apply):
            mp.publish([(source, self.dest())])
        threads[0].join(20)
        self.gone()
        self.settled()


class UnsettledReports(Interrupted, TransactionTestCase):
    """What is said about a file whose last delivery is not settled, and about how that ended (r0170)."""

    def setUp(self):
        self.station()
        self.track = self.last_good()
        self.before = self.state()

    def deliver(self, source=None):
        out = StringIO()
        with self.assertRaises(CommandError):
            call_command("publish_media", "--item", str(source or self.new()), str(self.dest()), "--program",
                         "Night Show", stdout=out)
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def offline(self):
        return patch.object(mp, "_require_durable_database", side_effect=OperationalError("connection refused"))

    def overdue(self):
        """The recovery scan has told the operator that an interrupted delivery is not confirmed."""
        self.interrupt()
        with patch.object(mp, "_transaction_state", return_value="in progress"), \
                patch.object(mp, "PENDING_REPORT_SECONDS", 0):
            mp.recover_all()
        self.assertEqual([subject for subject, _body in self.sent],
                         ["[IsadoraAir] CRITICAL: The Weekly Show UPDATE NOT CONFIRMED"])

    def test_a_retry_that_fails_early_does_not_vouch_for_an_unsettled_file(self):
        self.interrupt()                                    # the interrupted delivery's audio is at the path
        self.assertNotEqual(mp._digest(self.dest()), self.before["bytes"])
        with self.offline():
            facts = self.deliver()
        self.assertIs(facts["published"], False)            # this attempt certainly was not
        self.assertEqual(facts["last_good_state"], "uncertain")
        self.assertIn("Not confirmed; the engine will not play this file until it is settled", self.sent[0][1])
        self.assertNotIn("not touched", self.sent[0][1])
        mp.recover_all()
        with self.offline():
            self.assertEqual(self.deliver()["last_good_state"], "retained")     # settled: it can be vouched for
        self.assertEqual(self.state(), self.before)

    def test_a_disk_error_after_the_commit_is_not_a_failure(self):
        source = self.new()
        with patch.object(mp, "_finish", side_effect=OSError("I/O error")):
            [published] = mp.publish([(source, self.dest())])
        self.assertEqual((published["track_id"], self.state()["bytes"]), (self.track.pk, mp._digest(source)))
        self.assertEqual(self.sent, [])
        self.assertEqual(list(mp.recover_all().values()), [mp.COMPLETED])
        self.consistent()

    def test_the_final_failure_of_an_overdue_delivery_is_not_hidden_by_the_cooldown(self):
        self.overdue()
        mp._resolve(mp.key(self.dest()))                    # its publisher settles it itself, and then reports
        failure = mp.PublicationFailed("storage", "publishing failed after validation: OSError", path=self.dest(),
                                       last_good="restored")
        failure.stage = "publishing the validated audio"
        facts = mp.failure_facts(failure, [self.dest()], "Night Show")
        self.assertEqual(mp.report_failure(failure, facts, [self.dest()]), "sent")
        self.assertIn("Night Show NOT UPDATED", self.sent[-1][0])
        self.assertIn("put back and verified", self.sent[-1][1])
        self.assertEqual(mp.report_failure(failure, facts, [self.dest()]), "suppressed")        # once
        self.deliver(corrupt(self.new(tone=905)))
        self.assertEqual(len(self.sent), 2)                 # an ordinary later failure waits for the cooldown

    def test_a_retry_while_it_is_still_unsettled_is_not_a_final_result(self):
        self.overdue()
        for _ in range(3):
            with self.offline():
                self.deliver()
        self.assertEqual(len(self.sent), 1)                 # nothing new is known: no alert storm
        self.assertEqual(list(mp.recover_all().values()), [mp.RESTORED])
        self.assertIn("NOT UPDATED", self.sent[-1][0])
        self.assertEqual(len(self.sent), 2)


class TruthfulReports(Fixture, TransactionTestCase):
    def setUp(self):
        self.station()

    def refused(self, *names, program="", bad=0):
        items = []
        for number, name in enumerate(names):
            source = self.new(f"r{number}.mp3", tone=500 + number)
            items += ["--item", str(corrupt(source) if number == bad else source), str(self.dest(name))]
        out = StringIO()
        with self.assertRaises(CommandError):
            call_command("publish_media", *items, "--program", program, stdout=out)
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def test_each_outcome_is_named_and_nothing_is_said_to_air(self):
        facts = self.refused("seg1.mp3", program="Grateful Dead Hour")
        self.assertEqual((facts["program"], facts["last_good_state"]), ("Grateful Dead Hour", "none"))
        self.assertIn("no previous audio", facts["last_good"])
        self.assertIn("Grateful Dead Hour NOT UPDATED", self.sent[0][0])
        self.last_good()
        self.assertIn("still marked Ready to Air", self.refused("seg1.mp3")["last_good"])
        Track.objects.update(ready2air=False)
        facts = self.refused("seg1.mp3")
        self.assertIn("not touched; but it is not marked Ready to Air", facts["last_good"])
        for _subject, body in self.sent:
            self.assertNotIn("airs", body)

    def test_the_failed_segment_of_several_is_the_one_described(self):
        self.last_good("seg1.mp3")
        facts = self.refused("seg1.mp3", "seg2.mp3", bad=1)
        self.assertEqual((facts["segment"], facts["last_good_state"]), ("seg2.mp3", "none"))
        self.assertEqual((facts["segments"], facts["stage"]), (["seg1.mp3", "seg2.mp3"], "validating the new audio"))
        self.assertIn("Segments of this delivery: 2, published together or not at all", self.sent[0][1])

    def test_concurrent_reports_of_one_incident_send_once(self):
        name, calls = mp.key(self.dest()), []

        def send(*args):
            calls.append(args)
            time.sleep(0.5)
            return "sent"

        def report():
            try:
                statuses.append(mp._alert(name, "validation:abc", "Incident", ["x"], {}))
            finally:
                connections.close_all()
        statuses, threads = [], [threading.Thread(target=report) for _ in range(4)]
        with patch.object(mp, "_send", side_effect=send):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertEqual((len(calls), sorted(statuses)), (1, ["sent"] + ["suppressed"] * 3))

    def test_a_published_delivery_is_a_success_even_if_its_notice_fails(self):
        self.refused("seg1.mp3")
        out = StringIO()
        with patch.object(mp, "_send", side_effect=RuntimeError("smtp")):
            call_command("publish_media", "--item", str(self.new()), str(self.dest()), stdout=out)
        self.assertIs(json.loads(out.getvalue().strip().splitlines()[-1])["published"], True)


class EngineAdmission(Fixture, claim.ClaimFixture, TransactionTestCase):
    """The real queue path and the real deck-open authority; only GStreamer construction is a stand-in."""
    def setUp(self):
        claim.ClaimFixture.setUp(self)
        del self.state                       # the swap fixture's engine state hides Fixture.state
        self.station()
        self.track = self.last_good()
        LogItem.objects.filter(pk=self.items[1].pk).update(track=self.track)
        self.engine.log_items = list(self.log.items.select_related("track", "category", "category__kind").order_by("position"))
        stand_in, engine = self.engine._create_deck, self.engine

        @eng._require_deck_open_authority
        def create(self_, slot, item, resume_position_ns=None, **kwargs):
            return stand_in(slot, item)
        engine._create_deck = MethodType(create, engine)

    def test_a_busy_file_is_retried_as_the_same_occurrence_with_the_new_timing(self):
        wanted = self.items[1].pk
        stale = self.engine.log_items[1].track
        with mp._exclusive([self.dest()], "lock", 1):
            self.start()
            self.assertEqual(self.opened, [])
            self.assertEqual(self.engine.log_items[self.engine._queue_cursor].pk, wanted)
        self.assertIsNone(LogItem.objects.get(pk=wanted).playback_claimed_at)
        mp.publish([(self.new(), self.dest())])
        self.start()
        self.assertEqual(self.opened[0][1], wanted)
        deck = self.engine.decks["B"]
        self.assertEqual(deck.log_item.track.cue_in_seconds, self.state()["cue"])
        self.assertNotEqual(deck.log_item.track.cue_in_seconds, stale.cue_in_seconds)

    def test_a_refused_episode_leaves_the_approved_log_playing_the_last_good_one(self):
        before = self.state()
        with self.assertRaises(mp.PublicationFailed):
            mp.publish([(corrupt(self.new()), self.dest())])
        self.start()
        self.assertEqual(self.opened[0][1:3], (self.items[1].pk, self.track.pk))
        self.assertEqual(self.engine.decks["B"].log_item.track.cue_in_seconds, before["cue"])

    def test_normal_guarded_admission_logs_the_running_process_once(self):
        item = self.engine.log_items[1]
        output = StringIO()
        line = f"Media publication admission fence exercised on a normal deck open (pid={os.getpid()})"
        with patch.object(eng, "_publication_fence_logged_pid", None), redirect_stdout(output):
            with patch.object(mp, "_shared", return_value=nullcontext(None)):
                self.engine._create_deck("B", item)
            self.assertNotIn(line, output.getvalue())
            self.assertIsNotNone(self.engine._create_deck("B", item))
            self.assertIsNotNone(self.engine._create_deck("B", item))
        self.assertEqual(output.getvalue().count(line), 1)

    def test_an_unrecovered_interruption_is_skipped_after_the_bounded_retries(self):
        mp._write_json(mp._file(self.dest(), "json"), {"path": str(self.dest())})
        for _ in range(eng.CLAIM_CONTENTION_MAX_ATTEMPTS + 1):
            self.start()
        self.assertEqual(self.opened[0][1], self.items[2].pk)
