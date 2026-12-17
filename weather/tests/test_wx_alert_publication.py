"""Durable Weather/AMBER publication, recovery and pending generation admission."""

import json
import os
import signal
import threading
import time
from contextlib import ExitStack
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.db import connections, router

from isadoraair import wx_alert_state
from library.management.commands import sync_track_file
from library.models import Category, Track
from library.services import media_publication as mp, wx_alert_playout
from library.tests import wx_alert_support
from weather import provenance
from weather.publication import PublicationError, destination_lock_path, publish_weather_asset

from .test_publication import PublicationTestCase


class WxAlertFixture(PublicationTestCase):
    def setUp(self):
        super().setUp()
        Category.objects.get_or_create(code="WxAlert", defaults={"name": "WxAlert", "kind": self.kind})
        self.dest = wx_alert_state.audio_path(self.library_root)
        self.candidate = self.make_candidate("next.flac", tone=710, seconds=4)

    def publish(self, source):
        return publish_weather_asset(source, "WxAlert", "wx_alert.flac", producer="wx_alert.py",
                                     alert_family="combined")

    def refusal(self):
        with ExitStack() as scope:
            return wx_alert_playout.authorize_open(self.item, scope)

    def journal(self):
        return mp._file(self.dest, "json")

    def kill_publisher(self, boundary):
        connections.close_all()
        pid = os.fork()
        if pid == 0:
            try:
                def kill(*args, **kwargs):
                    os.kill(os.getpid(), signal.SIGKILL)

                hook = (patch.object(sync_track_file, "sync_track_file", side_effect=kill)
                        if boundary == "before commit" else patch.object(mp, "_finish", side_effect=kill))
                with hook:
                    self.publish(self.candidate)
            finally:
                os._exit(0)
        _pid, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL)
        if boundary == "before commit":
            xid = json.loads(self.journal().read_text())["xid"]
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if mp._transaction_state(xid, router.db_for_write(Track)) == "aborted":
                    break
                time.sleep(0.02)
            else:
                self.fail("PostgreSQL did not observe the killed session's abort")


class FirstAnnouncementTests(WxAlertFixture):
    def test_interrupted_first_creation_recovers_and_retries_from_silent_baseline(self):
        wx_alert_support.write_state(self.data_dir, self.library_root, generation=0, active=False, baseline=True)
        baseline, _ = wx_alert_playout.read_state()
        self.assertFalse(self.dest.exists())
        self.kill_publisher("before commit")
        self.assertTrue(self.journal().exists())
        self.assertFalse(Track.objects.filter(filepath=str(self.dest)).exists())
        with patch.object(mp, "_send", return_value="sent"):
            first = self.publish(self.candidate)  # settles the interrupted creation before retrying
        self.assertTrue(first.created)
        self.assertFalse(self.journal().exists())
        self.assertEqual(wx_alert_playout.read_state()[0], baseline)
        self.assertEqual(wx_alert_playout.audio_track().pk, first.track_id)
        self.item = SimpleNamespace(track_id=first.track_id, pk=0, playback_claimed_at=None)
        self.assertIn("no Weather/AMBER alert is active", self.refusal())
        wx_alert_support.write_state(self.data_dir, self.library_root, generation=1, audio=first.audio)
        self.assertIsNone(self.refusal())
        self.assert_trusted(first)


class WxAlertSingleFilePublicationTests(WxAlertFixture):
    def setUp(self):
        super().setUp()
        self.first = self.publish(self.make_candidate("first.flac"))
        wx_alert_support.write_state(self.data_dir, self.library_root, generation=4)
        self.old_state, _error = wx_alert_playout.read_state()
        self.item = SimpleNamespace(track_id=self.first.track_id, pk=0, playback_claimed_at=None)

    def test_record_ahead_of_live_file_and_clock_sets_the_timestamp_floor(self):
        now = time.time_ns()
        future = max(now, self.dest.stat().st_mtime_ns) + 10**15
        audio = {"size": self.candidate.stat().st_size, "mtime_ns": future}
        wx_alert_support.write_state(self.data_dir, self.library_root, generation=5, audio=audio)
        with patch.object(mp.time, "time_ns", return_value=now):
            result = self.publish(self.candidate)
        self.assertGreater(result.audio["mtime_ns"], future)
        self.assertEqual(result.audio, wx_alert_state.audio_identity(self.dest))
        self.assertEqual(result.audio["size"], audio["size"])
        self.assertIn("publication pending", self.refusal())
        self.assert_trusted(result)

    def test_unrepresentable_or_denied_timestamp_preserves_last_good(self):
        original = self.dest.stat()
        original_utime = os.utime

        def set_time(path, *, ns, **kwargs):
            # Let copy2 finish. Fault only the new timestamp assignment.
            if ns[1] > original.st_mtime_ns and not kwargs:
                if denied:
                    raise PermissionError(1, "timestamp denied")
                ns = (ns[0], original.st_mtime_ns)
            original_utime(path, ns=ns, **kwargs)

        for denied, reason in ((False, "distinct announcement timestamp"), (True, "could not be staged")):
            with self.subTest(denied=denied), patch.object(mp.os, "utime", side_effect=set_time):
                with self.assertRaisesRegex(PublicationError, reason):
                    self.publish(self.candidate)
            self.assertEqual(self.dest.stat().st_ino, original.st_ino)
            self.assertEqual(wx_alert_state.audio_identity(self.dest), self.old_state["audio"])
            self.assertFalse(self.journal().exists())
            self.assertIsNone(self.refusal())
            self.assert_trusted(self.first)

    def test_reused_candidate_cannot_reauthorize_the_previous_generation(self):
        # This exact input would collide in both size and mtime if the publisher merely copied it.
        same_size = self.make_candidate("second.flac")
        original_ns = self.old_state["audio"]["mtime_ns"]
        os.utime(same_size, ns=(original_ns, original_ns))
        self.assertEqual(same_size.stat().st_size, self.old_state["audio"]["size"])
        old_inode = self.dest.stat().st_ino
        out = StringIO()
        call_command("publish_weather_asset", str(same_size), "WxAlert", self.dest.name,
                     audio_identity=True, stdout=out)
        self.assertNotEqual(old_inode, self.dest.stat().st_ino)
        self.assertEqual(Track.objects.filter(filepath=str(self.dest)).count(), 1)
        confirmed = json.loads(out.getvalue())["audio"]
        self.assertEqual(confirmed, wx_alert_state.audio_identity(self.dest))
        self.assertGreater(confirmed["mtime_ns"], original_ns)
        self.assertIn("publication pending", self.refusal())
        self.assertEqual(sorted(p.name for p in self.dest.parent.iterdir()), [".wx_alert.flac.publish.lock", self.dest.name])

    def test_generic_command_cannot_skip_wxalert_timestamp_handoff(self):
        with self.assertRaisesRegex(mp.PublicationFailed, "requires publish_weather_asset"):
            mp.publish([(self.candidate, self.dest)])
        self.assertIsNone(self.refusal())

    def test_publish_cannot_replace_media_while_a_deck_is_opening(self):
        with ExitStack() as scope:
            self.assertIsNone(wx_alert_playout.authorize_open(self.item, scope))
            self.assertEqual(self.dest.read_bytes(), (self.root / "first.flac").read_bytes())
            with self.assertRaises(mp.PublicationFailed):
                with mp._exclusive([self.dest], "lock", 0):     # same exclusive lock as recovery
                    self.fail("recovery acquired the generic lock while the deck was opening")
        with mp._exclusive([self.dest], "lock", 0):
            self.assertIsInstance(self.refusal(), mp.Busy)     # never waits on the exclusive holder

    def test_concurrent_publishers_serialize_through_provenance(self):
        entered, resume, second_attempt, second_preparing = (threading.Event() for _ in range(4))
        results, errors = {}, []
        real_provenance, real_prepare = provenance.write_provenance, mp._prepare

        def block_first_provenance(*args, **kwargs):
            if threading.current_thread().name == "first":
                entered.set()
                if not resume.wait(10):
                    raise TimeoutError("test did not release the first publication")
            return real_provenance(*args, **kwargs)

        def observe_prepare(*args, **kwargs):
            if threading.current_thread().name == "second":
                second_preparing.set()
            return real_prepare(*args, **kwargs)

        def worker(label):
            try:
                if label == "second":
                    second_attempt.set()
                results[label] = self.publish(self.candidate)
            except Exception as exc:
                errors.append(exc)
            finally:
                connections.close_all()

        first = threading.Thread(name="first", target=worker, args=("first",))
        second = threading.Thread(name="second", target=worker, args=("second",))
        with patch.object(provenance, "write_provenance", side_effect=block_first_provenance), patch.object(
            mp, "_prepare", side_effect=observe_prepare,
        ):
            first.start()
            try:
                self.assertTrue(entered.wait(10))
                second.start()
                self.assertTrue(second_attempt.wait(10))
                with wx_alert_state.shared_publication_lock(destination_lock_path(self.dest)) as held:
                    self.assertFalse(held)
                self.assertFalse(second_preparing.wait(0.15))
            finally:
                resume.set()
                first.join(15)
                if second.ident is not None:
                    second.join(15)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results["first"].track_id, results["second"].track_id)
        self.assertGreater(results["second"].audio["mtime_ns"], results["first"].audio["mtime_ns"])

    def test_handled_apply_failure_restores_the_recorded_identity_and_trusted_waveform(self):
        with patch("library.services.waveform_cache.promote", side_effect=OSError("waveform storage failed")):
            with self.assertRaisesRegex(PublicationError, "waveform storage failed") as failure:
                self.publish(self.candidate)
        self.assertIs(failure.exception.published, False)
        self.assertEqual(wx_alert_state.audio_identity(self.dest), self.old_state["audio"])
        self.assertIsNone(self.refusal())
        self.assert_trusted(self.first)

    def test_killed_before_commit_recovers_old_identity_without_opening_mid_recovery(self):
        self.kill_publisher("before commit")
        self.assertTrue(self.journal().exists())
        self.assertNotEqual(wx_alert_state.audio_identity(self.dest), self.old_state["audio"])
        self.assertIsInstance(self.refusal(), mp.Busy)
        observed = []
        real_restore = mp._restore

        def observe_restored_file(*args, **kwargs):
            result = real_restore(*args, **kwargs)
            self.assertEqual(wx_alert_state.audio_identity(self.dest), self.old_state["audio"])
            observed.append(self.refusal())  # the identity matches, but the recovery lock still fences it
            return result

        with patch.object(mp, "_restore", side_effect=observe_restored_file):
            self.assertEqual(mp.recover_all(), {mp.key(self.dest): mp.RESTORED})
        self.assertEqual(len(observed), 1)
        self.assertIsInstance(observed[0], mp.Busy)
        self.assertEqual(wx_alert_playout.read_state()[0], self.old_state)
        self.assertIsNone(self.refusal())
        self.assert_trusted(self.first)

    def test_killed_after_commit_recovers_without_authorizing_pending_generation(self):
        self.kill_publisher("after commit")
        committed_identity = wx_alert_state.audio_identity(self.dest)
        self.assertNotEqual(committed_identity, self.old_state["audio"])
        self.assertIsInstance(self.refusal(), mp.Busy)
        self.assertEqual(mp.recover_all(), {mp.key(self.dest): mp.COMPLETED})
        self.assertEqual(wx_alert_state.audio_identity(self.dest), committed_identity)
        self.assertEqual(wx_alert_playout.read_state()[0], self.old_state)
        self.assertIn("publication pending", self.refusal())
        self.assert_trusted(self.first)
        wx_alert_support.write_state(self.data_dir, self.library_root, generation=5, audio=committed_identity)
        self.assertIsNone(self.refusal())

    def test_post_commit_cleanup_error_returns_known_success_and_keeps_the_fence(self):
        with patch.object(mp, "_finish", side_effect=OSError("disk full")), self.assertLogs(mp.__name__, "WARNING"):
            result = self.publish(self.candidate)
        self.assertEqual(result.track_id, self.first.track_id)
        self.assertEqual(result.audio, wx_alert_state.audio_identity(self.dest))
        self.assertTrue(self.journal().exists())
        wx_alert_support.write_state(self.data_dir, self.library_root, generation=5, audio=result.audio)
        self.assertIsInstance(self.refusal(), mp.Busy)
        self.assertEqual(mp.recover_all(), {mp.key(self.dest): mp.COMPLETED})
        self.assertIsNone(self.refusal())
        self.assert_trusted(result)

    def test_unknown_outcome_uses_existing_caller_reporting_without_rollback_or_provenance(self):
        prior_provenance = self.first.provenance_path.read_bytes()
        unknown = mp.PublicationFailed("unknown", "confirmation lost", published=None)
        with patch.object(mp, "publish", side_effect=unknown), patch.object(mp, "report_failure") as report:
            with self.assertRaisesRegex(PublicationError, "publication not confirmed") as failure:
                self.publish(self.candidate)
        self.assertIsNone(failure.exception.published)
        self.assertFalse(report.called)
        self.assertEqual(self.first.provenance_path.read_bytes(), prior_provenance)

    def test_recovery_incident_closes_once_and_another_abort_is_reportable(self):
        incident = mp._file(self.dest, "incident")
        with patch.object(mp, "_send", return_value="sent") as send:
            self.kill_publisher("before commit")
            self.assertEqual(mp.recover_all(), {mp.key(self.dest): mp.RESTORED})
            self.assertTrue(incident.exists())
            self.publish(self.candidate)
            self.assertFalse(incident.exists())
            self.publish(self.candidate)
            self.kill_publisher("before commit")
            self.assertEqual(mp.recover_all(), {mp.key(self.dest): mp.RESTORED})
            self.assertTrue(incident.exists())
        self.assertEqual([call.args[:2] for call in send.call_args_list], [
            ("critical", "wx_alert.py NOT UPDATED"),
            ("info", "wx_alert.py delivery recovered"),
            ("critical", "wx_alert.py NOT UPDATED"),
        ])
        self.assertEqual(send.call_args_list[1].args[3]["path"], self.dest.name)

    def test_refusal_unknown_and_unsettled_commit_leave_incident_for_recovery(self):
        incident = mp._file(self.dest, "incident")
        with patch.object(mp, "_send", return_value="sent") as send:
            self.kill_publisher("before commit")
            mp.recover_all()
            for published in (False, None):
                failure = mp.PublicationFailed("publication", "no confirmation", published=published)
                with patch.object(mp, "publish", side_effect=failure), self.assertRaises(PublicationError):
                    self.publish(self.candidate)
                self.assertTrue(incident.exists())
            with patch.object(mp, "_finish", side_effect=OSError("disk full")), self.assertLogs(mp.__name__):
                confirmed = self.publish(self.candidate)
            self.assertEqual(confirmed.audio, wx_alert_state.audio_identity(self.dest))
            self.assertTrue(self.journal().exists())
            self.assertTrue(incident.exists())
            self.assertEqual(send.call_count, 1)
            self.assertEqual(mp.recover_all(), {mp.key(self.dest): mp.COMPLETED})
            self.assertFalse(incident.exists())
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[:2], ("info", "wx_alert.py delivery recovered"))

    def test_reporting_failure_cannot_undo_a_confirmed_publication(self):
        with patch.object(mp, "report_success", side_effect=OSError("bookkeeping unavailable")), \
                self.assertLogs("weather.publication", "WARNING"):
            result = self.publish(self.candidate)
        self.assertEqual(result.audio, wx_alert_state.audio_identity(self.dest))
        self.assertEqual(self.dest.read_bytes(), self.candidate.read_bytes())
        self.assertEqual(result.track_id, self.first.track_id)
        self.assert_trusted(result)
        self.assertEqual(json.loads(result.provenance_path.read_text())["sha256"], provenance.sha256_of(self.dest))
