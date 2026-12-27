"""The analyzer's own part in an update: one lock for every way in, and nothing at all under a hold."""
import json
from io import StringIO
from pathlib import Path
import tempfile
import threading
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from library.management.commands import analyze_tracks
from library.models import Artist, Track, TrackAnalysisJob
from library.services import analysis_jobs, analysis_worker, analyzer_admission, media_publication


class _Station:
    """A hold and a wake file of the test's own, and a record of what recovery did."""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.hold, self.wake = Path(folder.name) / "analyzer.hold", Path(folder.name) / "analysis.wake"
        self.enterContext(patch.object(analyzer_admission, "HOLD", self.hold))
        self.enterContext(patch.object(analysis_jobs, "WAKE_PATH", self.wake))
        self.recover = self.enterContext(patch.object(media_publication, "recover_all", return_value={}))

    def analyze(self, **options):
        output = StringIO()
        call_command("analyze_tracks", stdout=output, **options)
        return output.getvalue()

    def lock_is_free(self):
        """As another session sees it: the lock is re-entrant in this one."""
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=%s AND objid=%s "
                           "AND database=(SELECT oid FROM pg_database WHERE datname=current_database())",
                           analyzer_admission.LOCK)
            return cursor.fetchone()[0] == 0


class HoldFileTests(SimpleTestCase):
    def test_absent_present_and_unreadable(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(analyzer_admission, "HOLD", Path(folder) / "x" / "hold"):
            self.assertFalse(analyzer_admission.held())                       # a station without this updater
            analyzer_admission.HOLD.parent.mkdir()
            self.assertFalse(analyzer_admission.held())
            analyzer_admission.HOLD.symlink_to("/nonexistent")
            self.assertTrue(analyzer_admission.held())                        # whatever it is, it is there
            with patch.object(Path, "lstat", side_effect=PermissionError):
                self.assertTrue(analyzer_admission.held())

    def test_the_updater_names_the_same_file_and_lock(self):
        from updatecenter.tests import phase_b_helpers  # noqa: F401 -- puts the runtime on the path
        try:
            from isadoraair_updater import analyzer
        except ImportError:
            self.skipTest("no analyzer lifecycle in this runtime")
        self.assertEqual(str(analyzer_admission.HOLD), str(analyzer.HOLD))
        self.assertEqual(analyzer_admission.LOCK, analyzer.WORKER_LOCK)


class HeldTests(_Station, TestCase):
    def setUp(self):
        super().setUp()
        self.one = self.enterContext(patch.object(analyze_tracks, "analyze_one_track", return_value=True))
        artist = Artist.objects.create(name="Held")
        self.tracks = [Track.objects.create(filename=f"{n}.flac", filepath=f"/nonexistent/{n}.flac", title=str(n), artist=artist)
                       for n in range(3)]

    def test_nothing_begins_under_a_hold(self):
        self.hold.touch()
        self.wake.touch()
        self.assertIn("An update holds the analyzer", self.analyze())
        with self.assertRaisesMessage(CommandError, "An update holds the analyzer"):
            self.analyze(force=True)
        with self.assertRaisesMessage(CommandError, "An update holds the analyzer"):
            call_command("publish_media", recover=True, stdout=StringIO())
        self.recover.assert_not_called()
        self.one.assert_not_called()
        self.assertTrue(self.wake.exists())                                   # it starts the first run afterwards
        self.assertEqual(TrackAnalysisJob.objects.count(), 0)
        self.assertTrue(self.lock_is_free())

    def test_a_hold_placed_between_the_look_and_the_lock(self):
        for options in ({}, {"force": True}):
            with self.subTest(**options), patch.object(analyzer_admission, "held", side_effect=[False] * (2 - bool(options))
                                                       + [True]):
                self.wake.touch()
                if options:
                    with self.assertRaises(CommandError):
                        self.analyze(**options)
                else:
                    self.assertIn("An update holds the analyzer", self.analyze())
                self.recover.assert_not_called()
                self.one.assert_not_called()
                self.assertTrue(self.wake.exists())
                self.assertTrue(self.lock_is_free())

    def test_the_worker_yields_after_the_operation_under_way(self):
        def analyzed(*args, **kwargs):
            self.hold.touch()
            return True
        with patch.object(analysis_worker._Worker, "one", autospec=True, side_effect=analyzed) as one:
            self.assertIn("the rest waits", self.analyze())
        self.assertEqual(one.call_count, 1)
        self.assertTrue(self.wake.exists())
        self.assertTrue(self.lock_is_free())
        self.assertGreaterEqual(TrackAnalysisJob.objects.count(), 2)          # nothing asked for is lost

    def test_force_yields_and_says_so(self):
        self.one.side_effect = lambda *args, **kwargs: self.hold.touch() or True
        with self.assertRaisesMessage(CommandError, "Stopped after 1 of 3 tracks"):
            self.analyze(force=True)
        self.assertEqual(self.one.call_count, 1)
        self.assertTrue(self.lock_is_free())

    def test_recovery_runs_under_the_lock(self):
        for options in ({}, {"force": True}):
            seen = []
            self.recover.side_effect = lambda **kwargs: seen.append(self.lock_is_free()) or {}
            self.analyze(**options)
            self.assertTrue(seen)
            self.assertNotIn(True, seen)
            self.assertTrue(self.lock_is_free())
        seen.clear()
        output = StringIO()
        call_command("publish_media", recover=True, stdout=output)
        self.assertEqual((seen, json.loads(output.getvalue())), ([False], {"recovered": {}}))

    def test_the_lock_is_given_back_after_a_failure(self):
        self.recover.side_effect = RuntimeError("damaged")
        for options in ({}, {"force": True}):
            with self.assertRaisesMessage(RuntimeError, "damaged"):
                self.analyze(**options)
            self.assertTrue(self.lock_is_free())


class LockTests(_Station, TransactionTestCase):
    def other(self, work):
        failure = []

        def body():
            try:
                work()
            except BaseException as exc:
                failure.append(exc)
            finally:
                connection.close()
        thread = threading.Thread(target=body)
        thread.start()
        thread.join(30)
        return failure

    def test_every_way_in_waits_for_the_same_lock(self):
        output = StringIO()
        with analyzer_admission.admitted():
            self.wake.touch()
            self.assertEqual(self.other(lambda: call_command("analyze_tracks", stdout=output)), [])
            self.assertIn("Another analysis worker is running", output.getvalue())
            self.assertFalse(self.wake.exists())                              # or the watcher would start it forever
            for command, options in (("analyze_tracks", {"force": True}), ("publish_media", {"recover": True})):
                [failure] = self.other(lambda: call_command(command, stdout=StringIO(), **options))
                self.assertIsInstance(failure, CommandError)
                self.assertIn("Another analysis worker", str(failure))
        self.recover.assert_not_called()
        self.assertEqual(self.other(lambda: call_command("analyze_tracks", force=True, stdout=StringIO())), [])
        self.assertTrue(self.wake.exists())                                   # for requests that came meanwhile

    def test_worker_and_updater_cannot_miss_each_other(self):
        """The updater writes the hold, then looks at the lock. Every interleaving of the two pairs of steps: never does
        a worker work while the updater believes it is quiet."""
        from itertools import permutations
        for order in permutations(("hold", "look", "lock", "check")):
            if order.index("hold") > order.index("look") or order.index("lock") > order.index("check"):
                continue
            state = {}
            hold = lock = False
            for step in order:
                if step == "hold":
                    hold = True
                elif step == "look":
                    state["quiet"] = not lock
                elif step == "lock":
                    lock = True
                else:
                    state["works"] = not hold
                    lock = state["works"]
            self.assertFalse(state["quiet"] and state["works"], order)

    def test_a_broken_connection_shows_its_own_failure(self):
        with self.assertRaisesMessage(RuntimeError, "what broke it"):
            with analyzer_admission.admitted():
                connection.connection.close()
                raise RuntimeError("what broke it")
        connection.close()
