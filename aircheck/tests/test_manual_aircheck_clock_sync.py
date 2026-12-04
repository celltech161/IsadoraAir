"""r0155: a reboot continuation waits a bounded time for this boot's clock.

Before r0155 a recording interrupted by an abrupt reboot was refused
``continuation_clock_uncertain`` whenever the recorder started before time
synchronization (native qualification of 2.1-B Release A, case D2). The intent is
now kept, with nothing staged, until the clock is verified and settled, or until
``restart.CLOCK_WAIT_NS`` after boot. Every existing check then runs unchanged.

All time is synthetic. Durable cases use the disposable PostgreSQL database and
private staging, through the Release A remediation harness.
"""

from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase

from aircheck.manual import encoder, maintenance, restart
from aircheck.manual.authority import RELEASED_OWNER
from aircheck.models import ManualRecording as Recording
from aircheck.tests import test_manual_aircheck_remediation as remediation
from aircheck.tests.test_manual_aircheck_release_a import EPOCH, SECOND

BOOTED = remediation.BOOTED


def sample(boot="b", mono=10 * SECOND, offset=EPOCH, synced=None):
    """One ``restart.sample_clock`` result: time since boot is ``mono``."""
    utc = mono + offset
    verified = synced is not None and offset <= synced <= utc
    return {"boot_id": boot, "mono_ns": mono, "utc_ns": utc, "boot_utc_ns": offset,
            "utc_verified": verified, "sync_utc_ns": synced}


class ClockPendingTests(SimpleTestCase):
    WITNESS = sample("a", synced=EPOCH)

    def test_waits_only_for_an_unverified_clock_shortly_after_boot(self):
        now = EPOCH + 3600 * SECOND
        self.assertTrue(restart.clock_pending(self.WITNESS, sample(offset=now)))
        self.assertTrue(restart.clock_pending(self.WITNESS, sample(mono=restart.CLOCK_WAIT_NS - 1, offset=now)))
        self.assertFalse(restart.clock_pending(self.WITNESS, sample(mono=restart.CLOCK_WAIT_NS, offset=now)))
        # The bound is time since boot, so a wall clock far behind or ahead does not move it.
        for offset in (EPOCH - 10**6 * SECOND, EPOCH + 10**6 * SECOND):
            self.assertTrue(restart.clock_pending(self.WITNESS, sample(offset=offset)))

    def test_a_just_synchronized_clock_settles_first(self):
        now = EPOCH + 60 * SECOND                    # rebooted a minute after the witness
        just = sample(offset=now, synced=now + 10 * SECOND - restart.CLOCK_SETTLE_NS + 1)
        settled = sample(offset=now, synced=now + 10 * SECOND - restart.CLOCK_SETTLE_NS)
        self.assertTrue(restart.clock_pending(self.WITNESS, just))
        self.assertFalse(restart.clock_pending(self.WITNESS, settled))
        self.assertIsNone(restart.timing_refusal(self.WITNESS, settled))

    def test_never_waits_without_a_verified_witness_or_within_one_boot(self):
        now = sample(offset=EPOCH + 3600 * SECOND)
        for witness in (sample("a"), dict(self.WITNESS, boot_utc_ns=None), {}, None, dict(self.WITNESS, boot_id="b")):
            with self.subTest(witness=witness):
                self.assertFalse(restart.clock_pending(witness, now))
        self.assertFalse(restart.clock_pending(self.WITNESS, dict(now, boot_utc_ns=None)))
        # Unchanged: without the wait the same evidence is refused.
        self.assertEqual(restart.timing_refusal(self.WITNESS, now), "continuation_clock_uncertain")


class SyncClock(remediation.Clock):
    """The remediation clock, with time synchronization that may not have happened yet."""

    def __init__(self):
        super().__init__()
        self.synced_at = self.offset + 1      # UTC of the last synchronization, None before the first

    def clock(self):
        utc = self.time_ns()
        return {"boot_id": self.boot, "mono_ns": self.mono, "utc_ns": utc, "boot_utc_ns": self.offset,
                "utc_verified": self.synced_at is not None and self.offset <= self.synced_at <= utc,
                "sync_utc_ns": self.synced_at}


class ClockSyncContinuationTests(remediation.Durable):
    def setUp(self):
        self.enterContext(patch.object(remediation, "Clock", SyncClock))
        super().setUp()

    # ------------------------------------------------------------ helpers
    def interrupted(self, played=5, *, publishable=False):
        if publishable:
            self.r.pump = encoder.Pump               # a real source, so the first leg can be published
        root = self.start()
        self.true_start = self.clock.mono
        self.play(played)
        self.interrupt()
        self.before = self.clock.mono
        return root

    def reboot_unsynchronized(self, downtime, *, error=0, synchronized_first=False):
        """A power loss; the new boot's wall clock is ``error`` seconds off until synchronized."""
        wall = self.clock.time_ns() + round(downtime * SECOND)
        self.clock.boot = f"boot-{uuid4().hex[:6]}"
        self.clock.mono = BOOTED
        self.clock.offset = wall + round(error * SECOND) - BOOTED
        self.clock.synced_at = self.clock.offset if synchronized_first else None
        self.boot()
        self.authority.initialize()

    def synchronize(self, step=0):
        self.clock.offset += round(step * SECOND)
        self.clock.synced_at = self.clock.time_ns()

    def tick(self):
        self.r.try_continuation()
        return self.r.active

    def root(self, root):
        return Recording.objects.get(pk=root)

    def assert_waiting(self, root, legs=1):
        row = self.root(root)
        self.assertEqual((row.open, row.state, row.cancelled), (True, "waiting", {}))
        self.assertIsNone(self.r.active)
        self.assertEqual(len(self.legs(root)), legs)

    def stop(self, root):
        self.assertTrue(self.r.command(str(uuid4()), "stop", root)["accepted"])
        self.finished()

    # ------------------------------------------------------------ cases
    def test_clock_already_trustworthy_at_startup(self):
        root = self.interrupted()
        self.reboot_unsynchronized(10, synchronized_first=True)   # synchronized at boot, before the recorder
        self.assert_waiting(root)
        self.play(1)
        self.assertIsNotNone(self.tick())
        self.assertEqual(len(self.legs(root)), 2)
        self.stop(root)

    def test_clock_becomes_trustworthy_after_startup(self):
        for error in (3, -3600):
            with self.subTest(error=error):
                root = self.interrupted()
                self.reboot_unsynchronized(2, error=error)
                self.assert_waiting(root)
                before = self.directories()
                for _ in range(3):                   # the recorder keeps checking; nothing is staged
                    self.new_generation()
                    self.assertIsNone(self.tick())
                    self.idle(1)
                self.assert_waiting(root)
                self.assertEqual(self.directories(), before)
                waited = self.clock.mono - BOOTED
                self.synchronize(step=-error)
                self.new_generation()                # capture dated at the corrected offset
                session = self.tick()
                self.assertIsNotNone(session)
                self.assertEqual(session.first_sample_utc["status"], "witnessed")
                # Duration protection: the wait is charged; the reboot allowance once.
                actual = (self.before - self.true_start) + 2 * SECOND + (self.clock.mono - BOOTED)
                self.assertGreater(self.clock.mono - BOOTED, waited)
                self.assertEqual(session.span["offset_ns"], actual + restart.CLOCK_TOLERANCE_NS)
                self.assertEqual(len(self.legs(root)), 2)
                self.stop(root)

    def test_a_step_is_left_to_settle_before_a_leg_is_staged(self):
        root = self.interrupted()
        self.reboot_unsynchronized(10, error=3)
        self.new_generation()                        # capture dated before the correction
        self.synchronize(step=-3)
        self.assertIsNone(self.tick())               # just synchronized: still waiting, not refused
        self.assert_waiting(root)
        self.play(1)
        self.assertIsNotNone(self.tick())
        self.stop(root)

    def test_without_the_settle_time_the_step_would_end_the_recording(self):
        # Negative control for the settle time: the 50 ms clock check, unchanged,
        # refuses a first sample dated before the step.
        root = self.interrupted()
        self.reboot_unsynchronized(10, error=3)
        self.new_generation()
        self.synchronize(step=-3)
        with patch.object(restart, "CLOCK_SETTLE_NS", 0):
            self.assertIsNone(self.tick())
        self.closed(root, "continuation_clock_uncertain")

    def test_clock_remains_untrustworthy(self):
        root = self.interrupted(publishable=True)
        self.reboot_unsynchronized(10)
        self.new_generation()
        self.clock.mono = restart.CLOCK_WAIT_NS - SECOND
        self.assertIsNone(self.tick())
        self.assert_waiting(root)
        # Recorded audio is not held back by the wait.
        worker = maintenance.Worker(self.authority, self.staging, self.destination)
        for _ in range(4):
            worker.tick()
        leg = self.legs(root)[0]
        self.assertEqual((leg.state, leg.recovered), ("published", True), leg.problem)
        self.assertGreaterEqual(leg.publication["frames"], 4 * remediation.RATE)
        before = self.directories()
        self.clock.mono = restart.CLOCK_WAIT_NS
        self.assertIsNone(self.tick())
        self.closed(root, "continuation_clock_uncertain")
        self.assertEqual((len(self.legs(root)), self.directories()), (1, before))
        self.synchronize()                           # too late: the refusal is final
        self.play(1)
        self.assertIsNone(self.tick())
        self.assertEqual(len(self.legs(root)), 1)

    def test_a_witness_that_was_never_verified_is_refused_at_startup(self):
        self.clock.synced_at = None                  # this boot never synchronized either
        root = self.interrupted()
        self.reboot_unsynchronized(10)
        self.closed(root, "continuation_clock_uncertain")

    def test_operator_stop_while_waiting_and_manual_recording_availability(self):
        root = self.interrupted()
        self.reboot_unsynchronized(10)
        reply = self.r.command(str(uuid4()), "start")
        self.assertEqual((reply["accepted"], reply["reason"]), (False, "manual_recording_busy"))
        self.assertTrue(self.r.command(str(uuid4()), "stop", root)["accepted"])
        self.closed(root, "operator_stop")
        fresh = self.start()                         # available at once, clock still unverified
        self.play(1)
        self.stop(fresh)
        self.synchronize()
        self.play(1)
        self.assertIsNone(self.tick())               # the stopped recording does not come back
        self.assertEqual(len(self.legs(root)), 1)

    def test_an_unsynchronized_boot_does_not_delay_a_new_recording(self):
        self.clock.synced_at = None
        root = self.start()
        self.play(1)
        self.stop(root)
        self.assertEqual(self.root(root).cancelled["reason"], "operator_stop")

    def test_a_same_boot_continuation_does_not_wait(self):
        root = self.interrupted()
        self.clock.synced_at = None
        self.idle(1)
        self.new_generation()
        self.assertIsNotNone(self.tick())
        self.stop(root)

    def test_the_duration_limit_still_applies_after_the_wait(self):
        root = self.interrupted()                    # 5 s of a 30 s limit
        self.reboot_unsynchronized(10)
        self.idle(14)
        self.new_generation()
        self.assertIsNone(self.tick())
        self.assert_waiting(root)
        self.synchronize()
        self.play(1)
        self.assertIsNone(self.tick())               # about 30 s spent, with the reboot allowance
        self.closed(root, "duration_limit")
        self.assertEqual(len(self.legs(root)), 1)

    def test_a_recorder_restart_while_waiting_keeps_ownership_evidence(self):
        root = self.interrupted()
        self.reboot_unsynchronized(2)
        row = self.root(root)
        held = (row.interruption, row.applied, row.current_leg_id)
        self.idle(2)
        self.boot()                                  # unclean recorder restart in the same boot
        self.authority.initialize()
        self.assert_waiting(root)
        row = self.root(root)
        self.assertEqual((row.interruption, row.applied, row.current_leg_id), held)
        self.assertEqual(row.owner, self.authority.owner)
        self.authority.release_waiting()             # a clean stop while waiting releases, not refuses
        row = self.root(root)
        self.assertEqual((row.open, row.owner), (True, RELEASED_OWNER))
        self.boot()
        self.authority.initialize()
        self.synchronize()
        self.play(1)
        self.assertIsNotNone(self.tick())
        self.assertEqual(len(self.legs(root)), 2)
        self.stop(root)

    def test_a_commit_after_the_clock_changed_closes_nothing(self):
        root = self.interrupted()
        self.reboot_unsynchronized(10)
        self.synchronize()
        self.play(1)
        original = self.authority.continue_recording

        def resynchronized(manifest):
            self.synchronize()                       # re-synchronized between reservation and commit
            return original(manifest)

        before = self.directories()
        with patch.object(self.authority, "continue_recording", side_effect=resynchronized):
            self.assertIsNone(self.tick())
        self.assert_waiting(root)
        self.assertEqual(self.directories(), before)
        self.play(1)
        self.assertIsNotNone(self.tick())
        self.stop(root)
