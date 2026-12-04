"""r0155 integration: the continuation restart marker is written at an attempt, not at ownership.

Operator decision (r0155 preparatory integration): the slow-storage rule is kept
(one unclean recorder exit is recovered; a second within ten minutes in one boot
ends the recording), but the marker of a recovery is written when its first
continuation attempt begins, before staging that can block, instead of when
ownership is taken. Holding an interrupted recording before an attempt begins
(for example after a reboot, before capture or the encoder check is ready) is not
an attempt, so restarts then do not count.

Synthetic clocks through the reboot harness of test_manual_aircheck_clock_sync;
the real-process cases are in test_manual_aircheck_m2 (repeat-restart and
admission-deadline tests).
"""

from unittest.mock import patch
from uuid import uuid4

from aircheck.manual import maintenance
from aircheck.manual.authority import RECOVERY_SPACING_NS, REPEATED_RESTART
from aircheck.tests.test_manual_aircheck_clock_sync import BOOTED, ClockSyncContinuationTests
from aircheck.tests import test_manual_aircheck_remediation as remediation
from aircheck.tests.test_manual_aircheck_release_a import SECOND


class RecorderGone(BaseException):
    """The recorder process ends where this is raised."""


class RestartMarkerTests(ClockSyncContinuationTests):
    def marker(self, root):
        return self.root(root).applied.get("recovered")

    def crash_and_restart(self):
        """An unclean recorder exit: a new process takes over without a release."""
        self.boot()
        self.authority.initialize()

    def die_while_staging(self):
        with patch.object(self.staging, "open_recording", side_effect=RecorderGone):
            with self.assertRaises(RecorderGone):
                self.tick()

    # ------------------------------------------------------------ held, not attempted
    def test_restarts_before_an_attempt_do_not_end_the_recording(self):
        root = self.interrupted()
        self.reboot_unsynchronized(2)
        for _ in range(3):                           # three unclean exits within seconds, none attempted
            self.idle(1)
            self.crash_and_restart()
            self.assert_waiting(root)
        self.assertIsNone(self.marker(root))         # holding is not an attempt
        self.play(1)
        self.assertIsNotNone(self.tick())
        self.assertEqual(self.marker(root)["boot_id"], self.clock.boot)
        self.stop(root)

    def test_restarts_do_not_extend_the_continuation_window(self):
        self.enterContext(patch.object(remediation.manual_config, "SECONDS_PER_MINUTE", 60))
        self.boot()                                  # a 30-minute limit, so the window decides
        root = self.interrupted(publishable=True)
        self.reboot_unsynchronized(2)
        for minutes in (10, 20):
            self.clock.mono = BOOTED + minutes * 60 * SECOND
            self.crash_and_restart()
            self.assert_waiting(root)
        self.clock.mono = BOOTED + 31 * 60 * SECOND   # 30 minutes since the interruption, not since a restart
        self.crash_and_restart()
        self.closed(root, "continuation_expired")
        worker = maintenance.Worker(self.authority, self.staging, self.destination)
        for _ in range(4):
            worker.tick()
        leg = self.legs(root)[0]
        self.assertEqual((leg.state, leg.recovered), ("published", True), leg.problem)

    def test_operator_stop_after_a_restart_before_an_attempt(self):
        root = self.interrupted()
        self.reboot_unsynchronized(2)
        self.crash_and_restart()
        self.assertTrue(self.r.command(str(uuid4()), "stop", root)["accepted"])
        self.closed(root, "operator_stop")
        self.play(1)
        self.assertIsNone(self.tick())

    # ------------------------------------------------------------ attempts
    def test_the_first_unclean_exit_is_still_continued(self):
        root = self.interrupted()
        self.new_generation()
        self.assertIsNotNone(self.tick())            # an ordinary continuation writes no marker
        self.assertIsNone(self.marker(root))
        self.play(1)
        self.interrupt()
        self.crash_and_restart()                     # first unclean exit
        self.assert_waiting(root, legs=2)
        self.new_generation()
        self.assertIsNotNone(self.tick())            # the recovery's first attempt writes the marker
        self.assertEqual(self.marker(root)["mono_ns"], self.clock.mono)
        self.stop(root)

    def test_failed_staging_then_restart_is_suppressed_and_audio_kept(self):
        root = self.interrupted(publishable=True)
        self.crash_and_restart()                     # first unclean exit: recovered
        self.assertIsNone(self.marker(root))         # ownership alone writes nothing
        self.new_generation()
        self.die_while_staging()                     # the marker was durable before staging began
        self.assertEqual(self.marker(root)["mono_ns"], self.clock.mono)
        self.idle(5)
        self.crash_and_restart()                     # second, within ten minutes
        self.closed(root, REPEATED_RESTART)
        worker = maintenance.Worker(self.authority, self.staging, self.destination)
        for _ in range(4):
            worker.tick()
        leg = self.legs(root)[0]
        self.assertEqual((leg.state, leg.recovered), ("published", True), leg.problem)
        fresh = self.start()                         # ordinary recording is available again
        self.play(1)
        self.stop(fresh)

    def test_a_restart_after_the_spacing_is_a_new_fault(self):
        self.enterContext(patch.object(remediation.manual_config, "SECONDS_PER_MINUTE", 60))
        self.boot()                                  # a 30-minute limit, so ten minutes can pass
        root = self.interrupted()
        self.crash_and_restart()
        self.new_generation()
        self.die_while_staging()
        self.clock.mono += RECOVERY_SPACING_NS
        self.crash_and_restart()
        self.assert_waiting(root)
        self.new_generation()
        self.assertIsNotNone(self.tick())
        self.stop(root)

    def test_an_existing_same_boot_marker_is_preserved(self):
        self.enterContext(patch.object(remediation.manual_config, "SECONDS_PER_MINUTE", 60))
        self.boot()
        root = self.interrupted()
        self.crash_and_restart()
        self.new_generation()
        self.assertIsNotNone(self.tick())            # recovery attempt succeeds: marker written
        first = self.marker(root)
        self.play(2)
        self.interrupt()
        self.idle(60)
        self.new_generation()
        self.assertIsNotNone(self.tick())            # a later attempt leaves it
        self.assertEqual(self.marker(root), first)
        self.play(1)
        self.interrupt()
        self.authority.release_waiting()             # orderly restart: kept
        self.boot()
        self.authority.initialize()
        self.assert_waiting(root, legs=3)
        self.assertEqual(self.marker(root), first)
        self.crash_and_restart()                     # an unclean exit still inside the spacing
        self.closed(root, REPEATED_RESTART)
        self.assertEqual(self.marker(root), first)

    def test_a_changed_boot_recovery_is_eligible(self):
        root = self.interrupted()
        self.crash_and_restart()
        self.new_generation()
        self.die_while_staging()                     # a marker in the old boot
        self.reboot_unsynchronized(2)                # power loss seconds later
        self.assert_waiting(root)
        self.play(1)
        self.assertIsNotNone(self.tick())
        self.assertEqual(self.marker(root)["boot_id"], self.clock.boot)
        self.stop(root)

    def test_ownership_and_duration_still_decide_first(self):
        root = self.interrupted()
        self.crash_and_restart()
        other = remediation.Authority(self.clock.boot, staging=self.staging, station_zone="America/Chicago",
                                      destination=self.destination.binding.scope(), clock=self.clock.clock)
        self.assertFalse(other.begin_attempt(root))  # not this authority's recording
        self.assertIsNone(self.marker(root))
        self.idle(30)                                # past the 30 s test limit
        self.new_generation()
        self.assertIsNone(self.tick())
        self.closed(root, "duration_limit")
        self.assertIsNone(self.marker(root))         # a refused recording is not an attempt


# Run only the cases defined here, not the inherited clock-synchronization ones twice.
for _name in [n for n in dir(ClockSyncContinuationTests) if n.startswith("test_")]:
    if _name not in RestartMarkerTests.__dict__:
        setattr(RestartMarkerTests, _name, None)
del ClockSyncContinuationTests
