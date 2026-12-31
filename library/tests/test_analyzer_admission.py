"""The analyzer's own part in an update: one lock for every way in, and nothing at all under a hold."""
import fcntl
import json
import os
from io import StringIO
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import OperationalError, connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from library.management.commands import analyze_tracks
from library.models import Artist, Track, TrackAnalysisJob
from isadoraair import test_runner
from library.services import analysis_jobs, analysis_worker, analyzer_admission, media_publication
from library.tests.test_media_publication import Interrupted


class _Lock:
    """A protected updater of the test's own: its folder with the lock file it has made."""

    def updater(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.hold, self.wake = Path(folder.name) / "analyzer.hold", Path(folder.name) / "analysis.wake"
        self.lock = self.hold.with_name(analyzer_admission.LOCK_NAME)
        self.lock.touch(0o644)
        self.enterContext(patch.object(analyzer_admission, "HOLD", self.hold))
        self.enterContext(patch.object(analyzer_admission, "LOCK_OWNER", os.getuid()))
        self.enterContext(patch.object(analyzer_admission, "LOCK_PATIENCE_SECONDS", 0.1))
        self.enterContext(patch.object(analysis_jobs, "WAKE_PATH", self.wake))

    def lock_is_free(self):
        """As the updater looks at it."""
        with open(self.lock, "rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True


class _Station(_Lock):
    """The same with a record of what recovery did."""

    def setUp(self):
        super().setUp()
        self.updater()
        self.recover = self.enterContext(patch.object(media_publication, "recover_all", return_value={}))

    def analyze(self, **options):
        output = StringIO()
        call_command("analyze_tracks", stdout=output, **options)
        return output.getvalue()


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
        self.assertEqual(str(test_runner.STATION_HOLD), str(analyzer.HOLD))
        self.assertNotEqual(analyzer_admission.HOLD, test_runner.STATION_HOLD)     # tests never take the station's lock
        self.assertEqual(analyzer_admission.LOCK_NAME, analyzer.ANALYZER.lock_name)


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

    def test_workers_and_an_updater_at_the_same_time(self):
        """The real files, many times: while the updater believes it is quiet, no worker is at work."""
        self.enterContext(patch.object(analyzer_admission, "LOCK_PATIENCE_SECONDS", 0))
        working, wrong, runs, end = [], [], [0], time.monotonic() + 3

        def worker():
            while time.monotonic() < end:
                try:
                    with analyzer_admission.admitted():
                        working.append(1)
                        runs[0] += 1
                        if len(working) > 1:
                            wrong.append("two workers")
                        time.sleep(0.0005)
                        working.pop()
                except analyzer_admission.NotAdmitted:
                    time.sleep(0.0001)

        workers = [threading.Thread(target=worker) for _ in range(3)]
        for thread in workers:
            thread.start()
        quiet = 0
        while time.monotonic() < end:
            self.hold.touch()
            while not self.lock_is_free():
                time.sleep(0.0002)
            for _ in range(5):
                if working:
                    wrong.append("work while quiet")
                time.sleep(0.0002)
            quiet += 1
            self.hold.unlink()
            time.sleep(0.003)
        for thread in workers:
            thread.join()
        self.assertEqual(wrong, [])
        self.assertGreater(min(quiet, runs[0]), 50)


class LockFileTests(_Lock, SimpleTestCase):
    """Only the one protected file will do, and only on a station without an updater is none needed."""

    def setUp(self):
        super().setUp()
        self.updater()

    def refused(self, words):
        with self.assertRaisesMessage(analyzer_admission.NoLock, words), analyzer_admission.admitted():
            self.fail("admitted")

    def test_missing_malformed_and_inaccessible(self):
        self.lock.unlink()
        self.refused("is missing")
        self.assertFalse(self.lock.exists())                                  # it is not the application's to make
        self.lock.symlink_to("/dev/null")
        self.refused("cannot be opened")
        self.lock.unlink()
        os.mkfifo(self.lock, 0o644)
        self.refused("not the protected file")
        self.lock.unlink()
        self.lock.mkdir()
        self.refused("not the protected file")
        self.lock.rmdir()
        self.lock.touch(0o600)
        self.lock.chmod(0)
        self.refused("cannot be opened")
        self.lock.chmod(0o666)
        self.refused("not the protected file")
        self.lock.chmod(0o644)
        os.link(self.lock, self.lock.with_name("second"))
        self.refused("not the protected file")
        self.lock.with_name("second").unlink()
        with patch.object(analyzer_admission, "LOCK_OWNER", os.getuid() + 1):
            self.refused("not the protected file")
        with analyzer_admission.admitted():
            pass

    def test_a_file_that_is_replaced_while_it_is_taken(self):
        real = fcntl.flock

        def flock(fd, how):
            real(fd, how)
            self.lock.rename(self.lock.with_name("before"))
            self.lock.touch(0o644)
        with patch.object(analyzer_admission.fcntl, "flock", flock):
            self.refused("was replaced")

    def test_installed_but_never_started(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(analyzer_admission, "HOLD", Path(folder) / "state" / "analyzer.hold"), \
                patch.object(analyzer_admission, "UPDATER_INSTALLED", Path(folder) / "updater-bootstrap.json"):
            with analyzer_admission.admitted():                               # no updater on this station
                with self.assertRaises(analyzer_admission.Busy), analyzer_admission.admitted():
                    self.fail("two workers")
            analyzer_admission.UPDATER_INSTALLED.touch()
            self.refused("is missing")

    def test_a_run_without_the_lock_fails_visibly_and_does_not_wake_itself(self):
        self.lock.unlink()
        self.wake.touch()
        with self.assertRaisesMessage(CommandError, "is missing"):
            call_command("analyze_tracks", stdout=StringIO())
        self.assertFalse(self.wake.exists())

    def test_a_killed_worker_leaves_the_lock(self):
        script = ("import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDONLY); fcntl.flock(fd, fcntl.LOCK_EX); "
                  "print('locked', flush=True); time.sleep(60)")
        with subprocess.Popen([sys.executable, "-c", script, str(self.lock)], stdout=subprocess.PIPE, text=True) as worker:
            self.assertEqual(worker.stdout.readline(), "locked\n")
            with self.assertRaises(analyzer_admission.Busy), analyzer_admission.admitted():
                self.fail("two workers")
            worker.send_signal(signal.SIGKILL)
            worker.wait()
        with analyzer_admission.admitted():
            self.assertFalse(self.lock_is_free())
        self.assertTrue(self.lock_is_free())

    def test_a_short_look_by_the_updater_turns_nobody_away(self):
        with patch.object(analyzer_admission, "LOCK_PATIENCE_SECONDS", 5), open(self.lock, "rb") as look:
            fcntl.flock(look, fcntl.LOCK_SH)
            timer = threading.Timer(0.2, lambda: fcntl.flock(look, fcntl.LOCK_UN))
            timer.start()
            with analyzer_admission.admitted():
                pass
            timer.join()


class ProcessLifetimeTests(_Lock, Interrupted, TransactionTestCase):
    """r0191 review, B1: the exclusion used to end with the database session it was taken in."""

    def setUp(self):
        self.station()
        self.updater()

    @staticmethod
    def session():
        connection.ensure_connection()
        return connection.connection.info.backend_pid

    def test_recovering_an_interrupted_publication(self):
        self.last_good()
        seen, resolve = [], media_publication._resolve

        def resolving(name):
            outcome = resolve(name)
            seen.append((self.session(), self.lock_is_free()))
            return outcome
        for command, options in (("analyze_tracks", {}), ("analyze_tracks", {"force": True}), ("publish_media", {"recover": True})):
            with self.subTest(command, **options), patch.object(media_publication, "_resolve", resolving):
                self.interrupt()
                before = self.session()
                call_command(command, stdout=StringIO(), **options)
                after, free = seen[0]
                self.assertNotEqual(before, after)                            # Django did replace the session
                self.assertFalse(free)
                self.assertTrue(self.lock_is_free())
                seen.clear()

    def test_the_database_goes_away_and_comes_back(self):
        with analyzer_admission.admitted():
            first = self.session()
            other = connection.copy()
            with other.cursor() as cursor:
                cursor.execute("SELECT pg_terminate_backend(%s)", [first])
            other.close()
            with self.assertRaises(OperationalError), connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            self.assertFalse(self.lock_is_free())
            connection.close()
            self.assertNotEqual(self.session(), first)
            self.assertFalse(self.lock_is_free())
        self.assertTrue(self.lock_is_free())
