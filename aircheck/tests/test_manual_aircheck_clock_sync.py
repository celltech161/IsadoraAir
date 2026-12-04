"""r0155 recovery policy: a plausible RTC-derived clock is enough to continue after a reboot.

Network time synchronization is reported (``utc_verified``), never required. A
recording interrupted by a power loss is continued as soon as the recorder can,
on the clock the new boot has, provided that clock is consistent: this boot began
after the interruption. Durations are charged conservatively. A synchronization
step while a continuation starts is charged, never credited, and does not end the
recording. A clock that is clearly wrong ends the intent and keeps the audio.

All time is synthetic. Durable cases use the disposable PostgreSQL database and
private staging, through the Release A remediation harness.
"""

from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase

from aircheck.manual import encoder, maintenance, restart
from aircheck.manual.authority import RELEASED_OWNER
from aircheck.models import ManualRecording as Recording, ManualRecordingLeg as Leg
from aircheck.tests import test_manual_aircheck_remediation as remediation
from aircheck.tests.test_manual_aircheck_release_a import EPOCH, SECOND

BOOTED = remediation.BOOTED
MINUTE = 60 * SECOND


def sample(boot="b", mono=10 * SECOND, offset=EPOCH, synced=None):
    """One ``restart.sample_clock`` result: time since boot is ``mono``."""
    utc = mono + offset
    verified = synced is not None and offset <= synced <= utc
    return {"boot_id": boot, "mono_ns": mono, "utc_ns": utc, "boot_utc_ns": offset,
            "utc_verified": verified, "sync_utc_ns": synced}


class TimingRefusalTests(SimpleTestCase):
    WITNESS = sample("a", synced=EPOCH)

    def test_an_unsynchronized_clock_after_a_reboot_is_enough(self):
        rebooted = EPOCH + 3 * MINUTE                # 2 min 50 s after the witness
        for witness in (self.WITNESS, sample("a")):  # verified or not, the interruption counts
            with self.subTest(verified=witness["utc_verified"]):
                self.assertIsNone(restart.timing_refusal(witness, sample(offset=rebooted)))
                self.assertIsNone(restart.timing_refusal(witness, sample(offset=rebooted, synced=rebooted)))

    def test_a_clock_reset_to_before_the_interruption_is_refused(self):
        for offset in (EPOCH - 3600 * SECOND, EPOCH, 10**9):    # an hour back, the same instant, 1970
            with self.subTest(offset=offset):
                self.assertEqual(restart.timing_refusal(self.WITNESS, sample(offset=offset)),
                                 restart.CLOCK_UNCERTAIN)

    def test_missing_or_impossible_boot_time_is_refused(self):
        now = sample(offset=EPOCH + MINUTE)
        for broken in (dict(now, boot_utc_ns=None), dict(now, boot_utc_ns=now["utc_ns"] + 1), {}, None):
            with self.subTest(now=broken):
                self.assertEqual(restart.timing_refusal(self.WITNESS, broken), restart.CLOCK_UNCERTAIN)

    def test_a_clock_far_ahead_expires_the_intent(self):
        late = sample(offset=EPOCH + 3600 * SECOND)
        self.assertEqual(restart.timing_refusal(self.WITNESS, late), "continuation_expired")
        # The allowed skew is charged: a borderline age is withheld.
        edge = EPOCH + restart.CONTINUATION_NS - restart.CLOCK_TOLERANCE_NS
        self.assertEqual(restart.timing_refusal(self.WITNESS, sample(offset=edge)), "continuation_expired")
        self.assertIsNone(restart.timing_refusal(self.WITNESS, sample(offset=edge - 1)))

    def test_the_same_boot_rule_is_unchanged(self):
        witness = sample("a")
        self.assertIsNone(restart.timing_refusal(witness, sample("a", mono=20 * SECOND)))
        stepped = sample("a", mono=20 * SECOND, offset=EPOCH + 6 * SECOND)
        self.assertEqual(restart.timing_refusal(witness, stepped), restart.CLOCK_UNCERTAIN)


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
        """A power loss; the new boot's wall clock (from the RTC) is ``error`` seconds off until synchronized."""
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

    def actual(self, downtime):
        """Real time spent: the first leg, the downtime and this boot so far."""
        return (self.before - self.true_start) + round(downtime * SECOND) + (self.clock.mono - BOOTED)

    def assert_recovered(self, root):
        worker = maintenance.Worker(self.authority, self.staging, self.destination)
        for _ in range(4):
            worker.tick()
        leg = self.legs(root)[0]
        self.assertEqual((leg.state, leg.recovered), ("published", True), leg.problem)

    # ------------------------------------------------------------ continuing on the RTC
    def test_an_unsynchronized_clock_continues_at_once(self):
        root = self.interrupted()
        self.reboot_unsynchronized(10)
        self.assert_waiting(root)
        session = self.tick()                        # no wait for time synchronization
        self.assertIsNotNone(session)
        self.assertEqual(session.span["offset_ns"], self.actual(10) + restart.CLOCK_TOLERANCE_NS)
        # Confidence is reported truthfully: verified before the reboot, not after it.
        manifest = Leg.objects.get(pk=session.recording_id).manifest
        self.assertIs(manifest["interruption_before"]["utc_verified"], True)
        self.assertIs(manifest["restart_admission_clock"]["utc_verified"], False)
        self.assertEqual(len(self.legs(root)), 2)
        self.stop(root)

    def test_a_clock_already_synchronized_at_startup(self):
        root = self.interrupted()
        self.reboot_unsynchronized(10, synchronized_first=True)
        session = self.tick()
        self.assertIsNotNone(session)
        manifest = Leg.objects.get(pk=session.recording_id).manifest
        self.assertIs(manifest["restart_admission_clock"]["utc_verified"], True)
        self.stop(root)

    def test_a_witness_that_was_never_verified_still_continues(self):
        self.clock.synced_at = None                  # the interrupted boot never synchronized either
        root = self.interrupted()
        self.reboot_unsynchronized(10)
        session = self.tick()
        self.assertIsNotNone(session)
        manifest = Leg.objects.get(pk=session.recording_id).manifest
        self.assertIs(manifest["interruption_before"]["utc_verified"], False)
        self.stop(root)

    def test_synchronization_after_continuing_changes_nothing(self):
        for step in (3, -3):
            with self.subTest(step=step):
                root = self.interrupted()
                self.reboot_unsynchronized(10, error=-step)
                session = self.tick()
                self.assertIsNotNone(session)
                self.play(1)
                self.synchronize(step=step)
                self.play(2)
                self.assertIs(self.r.active, session)
                self.stop(root)
                self.assertEqual(len(self.legs(root)), 2)

    def test_a_step_while_a_continuation_starts_is_charged_not_refused(self):
        # Before r0155 the 50 ms agreement refused this leg (continuation_clock_uncertain).
        for error in (3, -3):
            with self.subTest(error=error):
                root = self.interrupted()
                self.reboot_unsynchronized(10, error=error)
                self.new_generation()                # capture dated at the RTC's offset
                self.synchronize(step=-error)        # then corrected before the leg is placed
                session = self.tick()
                self.assertIsNotNone(session)
                # The later dating is charged: a step costs time, never returns it.
                self.assertEqual(session.span["offset_ns"],
                                 self.actual(10) + max(error, 0) * SECOND + restart.CLOCK_TOLERANCE_NS)
                self.stop(root)

    def test_a_slow_rtc_can_overrun_by_at_most_its_error(self):
        # Accepted by the operator policy: the RTC said 8 s less than really passed.
        root = self.interrupted()
        self.reboot_unsynchronized(12, error=-8)
        session = self.tick()
        self.assertEqual(session.span["offset_ns"], self.actual(12) - 8 * SECOND + restart.CLOCK_TOLERANCE_NS)
        self.stop(root)

    def test_a_synchronization_between_reservation_and_commit(self):
        root = self.interrupted()
        self.reboot_unsynchronized(10, error=-2)
        original = self.authority.continue_recording

        def synchronized(manifest):
            self.synchronize(step=2)
            return original(manifest)

        with patch.object(self.authority, "continue_recording", side_effect=synchronized):
            self.assertIsNotNone(self.tick())
        self.assertEqual(len(self.legs(root)), 2)
        self.stop(root)

    # ------------------------------------------------------------ clearly wrong clocks
    def test_a_clock_behind_the_interruption_is_refused_and_audio_kept(self):
        root = self.interrupted(publishable=True)
        self.reboot_unsynchronized(10, error=-3600)  # an RTC reset an hour back
        self.closed(root, restart.CLOCK_UNCERTAIN)
        self.assert_recovered(root)
        self.synchronize(step=3600)                  # a later correction does not reopen it
        self.play(1)
        self.assertIsNone(self.tick())
        self.assertEqual(len(self.legs(root)), 1)

    def test_a_clock_far_ahead_expires_and_audio_kept(self):
        root = self.interrupted(publishable=True)
        self.reboot_unsynchronized(10, error=3600)
        self.closed(root, "continuation_expired")
        self.assert_recovered(root)

    # ------------------------------------------------------------ unchanged protections
    def test_the_duration_limit_still_applies(self):
        root = self.interrupted()                    # 5 s of a 30 s limit
        self.reboot_unsynchronized(10)
        self.idle(14)
        self.new_generation()
        self.assertIsNone(self.tick())               # about 30 s spent, with the reboot allowance
        self.closed(root, "duration_limit")
        self.assertEqual(len(self.legs(root)), 1)

    def test_operator_stop_after_a_reboot_and_manual_recording_availability(self):
        root = self.interrupted()
        self.reboot_unsynchronized(10)
        reply = self.r.command(str(uuid4()), "start")
        self.assertEqual((reply["accepted"], reply["reason"]), (False, "manual_recording_busy"))
        self.assertTrue(self.r.command(str(uuid4()), "stop", root)["accepted"])
        self.closed(root, "operator_stop")
        fresh = self.start()                         # available at once, clock unverified
        self.play(1)
        self.stop(fresh)
        self.assertIsNone(self.tick())               # the stopped recording does not come back
        self.assertEqual(len(self.legs(root)), 1)

    def test_an_unsynchronized_boot_does_not_delay_a_new_recording(self):
        self.clock.synced_at = None
        root = self.start()
        self.play(1)
        self.stop(root)
        self.assertEqual(self.root(root).cancelled["reason"], "operator_stop")

    def test_a_same_boot_continuation_does_not_depend_on_synchronization(self):
        root = self.interrupted()
        self.clock.synced_at = None
        self.idle(1)
        self.new_generation()
        self.assertIsNotNone(self.tick())
        self.stop(root)

    def test_a_recorder_restart_after_a_reboot_keeps_ownership_evidence(self):
        root = self.interrupted()
        self.reboot_unsynchronized(2)
        row = self.root(root)
        held = (row.interruption, row.applied, row.current_leg_id)
        self.idle(2)
        self.boot()                                  # unclean recorder restart before any attempt
        self.authority.initialize()
        self.assert_waiting(root)
        row = self.root(root)
        self.assertEqual((row.interruption, row.applied, row.current_leg_id), held)
        self.assertEqual(row.owner, self.authority.owner)
        self.authority.release_waiting()             # a clean stop releases, not refuses
        row = self.root(root)
        self.assertEqual((row.open, row.owner), (True, RELEASED_OWNER))
        self.boot()
        self.authority.initialize()
        self.play(1)
        self.assertIsNotNone(self.tick())
        self.assertEqual(len(self.legs(root)), 2)
        self.stop(root)


class AdmissionCorrectionTests(ClockSyncContinuationTests):
    """A correction while a continuation is admitted: the admitted budget is the corrected one.

    Codex review of c565b31: a forward correction between the reservation and the
    commit was seen by the commit's checks, but the leg kept the RTC-dated budget
    (20 minutes too much). The first three cases are Codex's admission probes.
    """

    def thirty_minute_recording(self, downtime, error, *, publishable=False):
        self.enterContext(patch.object(remediation.manual_config, "SECONDS_PER_MINUTE", 60))
        self.boot()
        root = self.interrupted(publishable=publishable)
        self.reboot_unsynchronized(downtime, error=error)
        self.assert_waiting(root)
        return root

    def correction_at_commit(self, correction):
        original = self.authority.continue_recording

        def corrected(manifest):
            self.synchronize(step=correction)
            return original(manifest)

        with patch.object(self.authority, "continue_recording", side_effect=corrected):
            return self.tick()

    def check_budget(self, root, session, charged):
        """The running limit, the database and staging all carry the same, corrected span."""
        self.assertIsNotNone(session)
        self.assertEqual(session.span["offset_ns"], charged)
        limit = session.span["limit_seconds"] * SECOND
        self.assertEqual(session.limit_sample - session.first_sample,
                         (limit - charged) * session.config.rate // SECOND)
        leg = Leg.objects.get(pk=session.recording_id)
        self.assertEqual(leg.manifest["span"], session.span)
        with self.staging.existing(leg.manifest) as stage:
            self.assertEqual(stage.read("start.json"), leg.manifest)
        self.assertIsNone(self.authority.span_refusal(self.root(root), leg.manifest["span"]))
        self.stop(root)

    # Codex's three admission probes
    def test_forward_correction_before_reservation_charges_corrected_time(self):
        root = self.thirty_minute_recording(1500, -1200)
        self.synchronize(step=1200)
        session = self.tick()
        self.check_budget(root, session, self.actual(1500) + restart.CLOCK_TOLERANCE_NS)

    def test_forward_correction_after_reservation_charges_corrected_time(self):
        root = self.thirty_minute_recording(1500, -1200)
        session = self.correction_at_commit(1200)
        self.check_budget(root, session, self.actual(1500) + restart.CLOCK_TOLERANCE_NS)

    def test_forward_correction_that_exhausts_budget_at_commit_refuses(self):
        root = self.thirty_minute_recording(1790, -1200)
        self.assertIsNone(self.correction_at_commit(1200))
        self.closed(root, "duration_limit")
        self.assertEqual(len(self.legs(root)), 1)

    def test_forward_correction_during_commit_cannot_admit_an_exhausted_budget(self):
        root = self.thirty_minute_recording(1790, -1200, publishable=True)
        self.r.pump = encoder.Pump
        before = self.directories()
        admitted = self.authority.admitted

        def corrected(row, manifest):
            self.synchronize(step=1200)  # after the refusal checks, before the final budget
            return admitted(row, manifest)

        with patch.object(self.authority, "admitted", side_effect=corrected), \
                patch.object(self.r, "launch", wraps=self.r.launch) as launch:
            self.tick()
            if launch.called:
                self.finished()
        launch.assert_not_called()
        self.closed(root, "duration_limit")
        self.assertEqual((len(self.legs(root)), self.directories()), (1, before))
        self.assert_recovered(root)
        self.assertGreaterEqual(self.legs(root)[0].publication["frames"], 4 * self.rate)

    # The allowance established before staging is never increased
    def test_backward_correction_during_staging_keeps_the_established_charge(self):
        root = self.thirty_minute_recording(1500, 120)     # the RTC is 2 minutes ahead
        original = self.staging.open_recording

        def corrected(*args):
            self.synchronize(step=-120)                     # corrected while staging
            self.play(1)                                    # capture now dated by the corrected clock
            return original(*args)

        with patch.object(self.staging, "open_recording", side_effect=corrected):
            session = self.tick()
        # The 2 minutes charged before staging stay charged.
        self.check_budget(root, session, self.actual(1500) + 120 * SECOND + restart.CLOCK_TOLERANCE_NS)

    def test_backward_correction_at_commit_keeps_the_reserved_charge(self):
        root = self.thirty_minute_recording(1500, 120)
        session = self.correction_at_commit(-120)
        self.check_budget(root, session, self.actual(1500) + 120 * SECOND + restart.CLOCK_TOLERANCE_NS)


for _name in [n for n in dir(ClockSyncContinuationTests) if n.startswith("test_")]:
    if _name not in AdmissionCorrectionTests.__dict__:
        setattr(AdmissionCorrectionTests, _name, None)
