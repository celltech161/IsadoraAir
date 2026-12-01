"""Roadmap 1.26-A: shared airtap first-opener admission.

Gate evidence rules run against a private fake of /proc and the ALSA tables.
Manager lifecycle tests use a controllable gate and the existing mocked Popen.
Native behaviour is verified separately in the integration guest.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import time
from io import StringIO
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from aircheck.manual import alsa
import encoders.services.encoder_manager as em
from encoders.admin import _describe_group_status
from encoders.services import lkg as lkg_module
from encoders.services import preflight as preflight_module
from encoders.services import source_admission as sa
from encoders.tests.test_candidate_qualification import CandidateFixtureMixin, FAKE_LKG_SCRIPT
from encoders.tests.test_encoder_manager import make_encoder
from hardware.models import AudioPipeline
from monitoring.services import probes

# The manager fixtures patch the module attribute, so the real class is bound at import.
REAL_ADMISSION = sa.AirtapAdmission
NODE = "/dev/snd/pcmC3D1c"
CHILD = 4242


class FakeKernel:
    """The producer and shared-capture substreams, and one child's /proc."""

    def __init__(self, root, rate=44100):
        self.root = Path(root)
        self.rate = rate
        self.config = {"dsnoop_pcm": "airtap", "ipc_key": 4711, "chain": [{"type": "dsnoop"}],
                       "hw": {"card": "Loopback_1", "device": 1, "subdevice": 0}}
        self.cards = {0: ("Loopback", "Loopback"), 3: ("Loopback_1", "Loopback")}
        self.producer = self.running(rate)
        self.slave = {"state": "closed"}

    @staticmethod
    def running(rate, fmt="FLOAT_LE", owner=1462, trigger="9.998118037"):
        return {"state": "RUNNING", "format": fmt, "rate": rate, "channels": 2, "period_size": 384,
                "buffer_size": 1920, "access": "MMAP_INTERLEAVED", "subformat": "STD", "owner_pid": owner,
                "owner_start_ticks": 100, "trigger_time": trigger}

    def reader(self, card_id, device, subdevice, direction):
        assert (card_id, subdevice) == ("Loopback_1", 0)
        return dict(self.producer if direction == "p" else self.slave)

    def guard(self, station_rate=None, resolver=None):
        """``resolver=alsa.resolve_dsnoop_slave`` parses a real ALSA configuration instead of the fixed one."""
        return REAL_ADMISSION("airtap", lambda: station_rate or self.rate,
                              resolver=resolver or (lambda pcm: self.config),
                              cards=lambda: self.cards, reader=self.reader, proc_root=str(self.root))

    def child(self, pid=CHILD, *, fd=True, mapped=True, thread=None, node=NODE):
        base = self.root / str(pid)
        (base / "fd").mkdir(parents=True, exist_ok=True)
        (base / "task" / str(thread or pid)).mkdir(parents=True, exist_ok=True)
        if fd:
            os.symlink(node, base / "fd" / "16")
        (base / "maps").write_text(
            f"7f00-7f01 rw-s 00000000 00:06 517    {node}\n" if mapped else "7f00-7f01 r-xp 0 0:0 0\n")

    def attach(self, *, owner=CHILD, rate=None, fmt="FLOAT_LE"):
        self.slave = {"state": "RUNNING", "format": fmt, "rate": rate or self.rate, "channels": 2,
                      "owner_pid": owner}


class AdmissionEvidenceTests(SimpleTestCase):
    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory(prefix="airtap-proc-"))
        self.kernel = FakeKernel(self.root)

    def test_ready_for_both_station_shapes(self):
        for rate in (44100, 48000):
            with self.subTest(rate=rate):
                kernel = FakeKernel(self.root, rate)
                admission = kernel.guard().check()
                self.assertEqual((admission.state, admission.node), (sa.READY, NODE), admission.reason)
                kernel.attach()
                self.assertEqual(kernel.guard().check().state, sa.READY)

    def test_defers_without_suitable_producer_evidence(self):
        cases = {
            "source_not_ready": {"state": "closed"},
            "rate_mismatch": FakeKernel.running(48000),
            "format_unexpected": FakeKernel.running(44100, "S32_LE"),
            "channels_mismatch": dict(FakeKernel.running(44100), channels=6),
            "source_unreadable": {"error": "PermissionError: denied"},
        }
        for verdict, producer in cases.items():
            with self.subTest(verdict=verdict):
                self.kernel.producer = producer
                admission = self.kernel.guard().check()
                self.assertEqual(admission.state, sa.DEFER)
                self.assertIn(verdict, admission.reason)
                self.assertFalse(self.kernel.guard().producer_ready()[0])

    def test_defers_for_incompatible_open_capture_absent_card_and_unreadable_evidence(self):
        self.kernel.attach(owner=99, fmt="S16_LE")
        admission = self.kernel.guard().check()
        self.assertEqual(admission.state, sa.DEFER)
        self.assertIn("slave_incompatible", admission.reason)
        # The producer alone is judged while a current child holds the capture.
        self.assertEqual(self.kernel.guard().producer_ready(), (True, ""))
        self.kernel.cards = {0: ("Loopback", "Loopback")}
        self.assertIn("not present", self.kernel.guard().check().reason)

        def broken():
            raise OSError("proc unavailable")

        guard = sa.AirtapAdmission("airtap", lambda: 44100, resolver=lambda pcm: self.kernel.config, cards=broken)
        self.assertEqual(guard.check().state, sa.DEFER)
        self.assertFalse(guard.producer_ready()[0])

    def test_other_topologies_are_not_applicable(self):
        self.kernel.cards = {3: ("Loopback_1", "HDA-Intel")}
        self.assertEqual(self.kernel.guard().check().state, sa.NOT_APPLICABLE)
        self.assertEqual(self.kernel.guard().producer_ready()[0], True)

        def unrelated(pcm):
            raise alsa.NotSharedCapture("pcm.airtap: type 'hw' is not a dsnoop capture")

        def unresolved(pcm):
            raise alsa.ConfigError("pcm.airtap: plug slave.pcm must name or define a PCM")

        self.assertEqual(sa.AirtapAdmission("airtap", lambda: 44100, resolver=unrelated).check().state,
                         sa.NOT_APPLICABLE)
        # An unresolved definition is never an exemption.
        waiting = sa.AirtapAdmission("airtap", lambda: 44100, resolver=unresolved)
        self.assertEqual(waiting.check().state, sa.DEFER)
        self.assertFalse(waiting.producer_ready()[0])

    def test_attachment_needs_this_childs_descriptor_and_mapping(self):
        guard = self.kernel.guard()
        admission = guard.check()
        # Another reader (Aircheck) holding the shared capture proves nothing about the child.
        self.kernel.attach(owner=777)
        self.kernel.child(pid=777)
        self.kernel.child(fd=False, mapped=False)
        self.assertEqual(guard.observe_attachment(admission, CHILD)[0], sa.PENDING)
        for name, shape in (("fd only", {"mapped": False}), ("map only", {"fd": False}),
                            ("other card", {"node": "/dev/snd/pcmC4D1c"})):
            with self.subTest(name):
                self.assertFalse(self.kernel.guard().holds(self.fresh_child(shape), NODE))
        verdict, detail = guard.observe_attachment(admission, self.fresh_child({}))
        self.assertEqual(verdict, sa.ATTACHED, detail)
        self.assertIn("joined reader", detail)

    def fresh_child(self, shape):
        self.counter = getattr(self, "counter", 5000) + 1
        self.kernel.child(pid=self.counter, **shape)
        return self.counter

    def test_first_opener_with_compatible_geometry_is_attached(self):
        guard = self.kernel.guard()
        admission = guard.check()
        self.kernel.child(thread=4300)
        self.kernel.attach(owner=4300)
        verdict, detail = guard.observe_attachment(admission, CHILD)
        self.assertEqual(verdict, sa.ATTACHED)
        self.assertIn("first opener", detail)

    def test_releases_on_incompatible_negotiation_or_producer_change(self):
        guard = self.kernel.guard()
        admission = guard.check()
        self.kernel.child(thread=4300)
        self.kernel.attach(owner=4300, fmt="S16_LE")
        verdict, detail = guard.observe_attachment(admission, CHILD)
        self.assertEqual(verdict, sa.RELEASE)
        self.assertIn("first opened by this child", detail)
        self.assertIn("slave_incompatible", guard.changed(admission))
        for name, producer in (("gone", {"state": "closed"}),
                               ("restarted", FakeKernel.running(44100, trigger="50.0")),
                               ("new rate", FakeKernel.running(48000))):
            with self.subTest(name):
                self.kernel.producer, self.kernel.slave = producer, {"state": "closed"}
                self.assertEqual(guard.observe_attachment(admission, CHILD)[0], sa.RELEASE)
                self.assertTrue(guard.changed(admission))

    def test_a_slave_still_being_opened_is_pending(self):
        guard = self.kernel.guard()
        admission = guard.check()
        self.kernel.child()
        self.kernel.slave = {"state": "OPEN", "owner_pid": CHILD}
        self.assertEqual(guard.observe_attachment(admission, CHILD)[0], sa.PENDING)
        self.assertEqual(guard.changed(admission), "")

    def test_watch_requires_sustained_evidence_and_has_a_deadline(self):
        guard = self.kernel.guard()
        now = [100.0]
        watch = sa.AttachmentWatch(guard, guard.check(), CHILD, "generation", clock=lambda: now[0])
        self.kernel.child()
        self.kernel.attach()
        self.assertEqual(watch.step()[0], sa.PENDING)
        self.kernel.slave = {"state": "closed"}
        now[0] += sa.ATTACH_CONFIRM_SECONDS + .1
        self.assertEqual(watch.step()[0], sa.PENDING)  # evidence lapsed; the confirmation restarts
        self.kernel.attach()
        self.assertEqual(watch.step()[0], sa.PENDING)
        now[0] += sa.ATTACH_CONFIRM_SECONDS
        self.assertEqual(watch.step()[0], sa.ATTACHED)
        self.assertFalse(watch.expired())
        now[0] = 100.0 + sa.ATTACH_DEADLINE_SECONDS
        self.assertTrue(watch.expired())


class ControlledGate:
    """The manager's gate, with every verdict set by the test."""

    def __init__(self):
        self.reason = ""           # non-empty: a launch is deferred
        self.producer = ""         # non-empty: the producer is not ready
        self.source_change = ""    # non-empty: a launched child's source changed
        self.verdict = (sa.PENDING, "not yet attached")
        self.checks = 0

    def check(self):
        self.checks += 1
        reason = self.reason or self.producer
        if reason:
            return sa.Admission(sa.DEFER, reason)
        return sa.Admission(sa.READY, node=NODE, producer={})

    def producer_ready(self):
        return not self.producer, self.producer

    def changed(self, admission):
        return self.source_change

    def observe_attachment(self, admission, pid):
        return self.verdict


class GatedManagerTests(CandidateFixtureMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.gate = ControlledGate()
        for patcher in (patch.object(em.source_admission, "AirtapAdmission", lambda *a, **k: self.gate),
                        patch.object(sa, "ATTACH_CONFIRM_SECONDS", 0),
                        patch.object(preflight_module, "run_preflight",
                                     return_value=preflight_module.PreflightResult(ok=True))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.manager = em.EncoderManager()
        # The fake Popen also saw the manager's own start-up version lookup.
        self._live_procs.clear()

    def attach(self):
        self.gate.verdict = (sa.ATTACHED, "joined reader")
        self.manager._check_source_attachments()
        self.gate.verdict = (sa.PENDING, "not yet attached")
        self.assertNotIn("airtap", self.manager._attaching)

    def due(self, device="airtap"):
        self.manager._retry_at[device] = 0
        with patch.object(self.manager, "_reconcile"):
            self.manager._check_health()

    def delay(self, device="airtap"):
        return round(self.manager._retry_at[device] - time.monotonic())

    def assert_not_a_failure(self):
        m = self.manager
        self.assertEqual(m._group_meta("airtap")["consecutive_failures"], 0)
        self.assertEqual(m._retry_index.get("airtap", 0), 0)
        self.assertFalse(m._rejected_fingerprints.get("airtap"))
        self.assertFalse(m._critical_stopped.get("airtap"))

    def accepted_lkg(self, encoders):
        fingerprint = lkg_module.compute_fingerprint("airtap", encoders, audio_gap_diagnostics_enabled=False)
        lkg_module.write_lkg("airtap", FAKE_LKG_SCRIPT, {
            "fingerprint": fingerprint, "destinations": [
                {"encoder_id": e.id, "name": e.name, "host": e.host, "port": e.port,
                 "shoutcast_sid": 1, "protocol": e.protocol, "mount": e.mount} for e in encoders]})
        return fingerprint

    def lkg_bytes(self):
        return lkg_module.read_lkg("airtap")

    def test_absent_source_defers_without_spawning_or_judging_then_launches_the_candidate(self):
        encoders = [make_encoder()]
        encoders[0].save()
        self.gate.reason = "source_not_ready"
        with patch.object(preflight_module, "run_preflight") as preflight:
            self.assertFalse(self.manager._launch_group("airtap", encoders))
            preflight.assert_not_called()
        self.manager._schedule_retry("airtap")
        self.assertEqual(self._live_procs, {})
        self.assertEqual(self.delay(), sa.SOURCE_RETRY_SECONDS)
        for _ in range(5):
            self.due()
            self.assertEqual(self.delay(), sa.SOURCE_RETRY_SECONDS)
        self.assert_not_a_failure()
        state = self.read_group_state()
        self.assertEqual((state["source_admission"]["state"], state["reconcile_status"], state["pid"]),
                         ("waiting", "source_deferred", None))
        self.assertIsNotNone(state["next_retry_at"])
        self.assertEqual(_describe_group_status("airtap", "airtap", encoders)["level"], "warning")
        self.assertIn("WAITING", _describe_group_status("airtap", "airtap", encoders)["message"])

        self.gate.reason = ""
        self.due()
        self.assertEqual(self.manager._launch_kind["airtap"], "candidate")
        self.assertEqual(self.read_group_state()["source_admission"]["state"], "attaching")

    def test_saved_script_paths_are_gated_and_leave_last_known_good_untouched(self):
        encoders = [make_encoder()]
        self.accepted_lkg(encoders)
        saved = self.lkg_bytes()
        self.gate.reason = "rate_mismatch"
        self.assertFalse(self.manager._launch_group("airtap", encoders))                      # fast path
        self.assertFalse(self.manager._start_group("airtap", encoders, script_override=saved[0]))  # direct
        self.assertFalse(self.manager._fallback_after_rejected_prelaunch_candidate("airtap", encoders, *saved))
        self.assertEqual(self._live_procs, {})
        self.assertFalse(list(self.script_dir.glob("*.liq")))
        self.assertEqual(self.lkg_bytes(), saved)
        self.gate.reason = ""
        self.assertTrue(self.manager._launch_group("airtap", encoders))
        self.assertEqual(self.manager._launch_kind["airtap"], "accepted")

    def test_custom_input_is_never_gated(self):
        self.gate.reason = "source_not_ready"
        self.assertTrue(self.manager._launch_group("plughw:3,1", [make_encoder(input_device="plughw:3,1")]))
        self.assertEqual(self.gate.checks, 0)
        self.assertEqual(self.manager._attaching, {})
        self.assertIsNone(self.read_group_state(em._slug("plughw:3,1"))["source_admission"])

    def test_source_lost_before_attachment_releases_only_that_child_and_keeps_the_candidate(self):
        other = [make_encoder(name="other", mount="/2", input_device="plughw:3,1")]
        self.assertTrue(self.manager._launch_group("plughw:3,1", other))
        bystander = self.manager._procs["plughw:3,1"]
        encoders = [make_encoder()]
        encoders[0].save()
        spacing = []
        for _ in range(3):
            self.assertTrue(self.manager._launch_group("airtap", encoders))
            child = self.manager._procs["airtap"]
            self.gate.verdict = (sa.RELEASE, "slave_incompatible: first opened by this child")
            self.manager._check_source_attachments()
            self.gate.verdict = (sa.PENDING, "")
            child.terminate.assert_called_once()
            self.assertNotIn("airtap", self.manager._procs)
            spacing.append(self.delay())
            self.assertEqual(self.manager._launch_kind["airtap"], "accepted")
        self.assertEqual(spacing, list(sa.RELEASE_BACKOFF_SECONDS[:3]))
        bystander.terminate.assert_not_called()
        bystander.kill.assert_not_called()
        self.assertIs(self.manager._procs["plughw:3,1"], bystander)
        self.assert_not_a_failure()
        self.assertEqual(self.lkg_bytes(), (None, None))
        self.due()  # the same, still unjudged, configuration is a candidate again
        self.assertEqual(self.manager._launch_kind["airtap"], "candidate")
        self.attach()
        self.assertEqual(self.manager._source_releases, {})

    def test_probation_and_its_deadline_begin_at_verified_attachment(self):
        self.assertTrue(self.manager._launch_group("airtap", [make_encoder()]))
        with patch("monitoring.services.probes.evaluate_encoder_group_health") as health:
            self.manager._qualify_deadline["airtap"] = 0  # long past
            self.manager._check_candidate_qualification("airtap")
            health.assert_not_called()
        self.assertIn("airtap", self.manager._procs)
        before = time.monotonic()
        self.attach()
        self.assertGreater(self.manager._qualify_deadline["airtap"],
                           before + em.CANDIDATE_QUALIFICATION_DEADLINE_SECONDS - 1)
        self.qualify_ok(self.manager, "airtap")
        self.assertEqual(self.manager._launch_kind["airtap"], "accepted")
        self.assertIsNotNone(self.lkg_bytes()[0])

    def test_attachment_timeout_cools_down_without_rejecting(self):
        self.assertTrue(self.manager._launch_group("airtap", [make_encoder()]))
        child = self.manager._procs["airtap"]
        self.manager._attaching["airtap"].started -= sa.ATTACH_DEADLINE_SECONDS
        self.manager._check_source_attachments()
        child.terminate.assert_called_once()
        self.assertEqual(self.delay(), sa.ATTACH_TIMEOUT_COOLDOWN_SECONDS)
        self.assertIn("no verified attachment", self.read_group_state()["source_admission"]["reason"])
        self.assert_not_a_failure()

    def test_stale_watch_never_touches_a_replaced_child(self):
        self.assertTrue(self.manager._launch_group("airtap", [make_encoder()]))
        child = self.manager._procs["airtap"]
        self.manager._current["airtap"]["generation"] = "someone-else"
        self.gate.verdict = (sa.RELEASE, "stale")
        self.manager._check_source_attachments()
        child.terminate.assert_not_called()
        self.assertEqual(self.manager._attaching, {})

    def test_exit_with_a_changed_source_is_a_deferral(self):
        for attached in (False, True):
            with self.subTest(attached=attached):
                self.manager = em.EncoderManager()
                self.assertTrue(self.manager._launch_group("airtap", [make_encoder()]))
                if attached:
                    self.attach()
                self.gate.source_change = "source_not_ready"
                self.exit_current_child(self.manager, "airtap")
                self.manager._handle_exit("airtap", 1)
                self.gate.source_change = ""
                self.assert_not_a_failure()
                self.assertEqual(self.delay(), sa.SOURCE_RETRY_SECONDS)

    def test_real_candidate_exit_with_a_good_source_is_still_rejected(self):
        for attached in (False, True):
            with self.subTest(attached=attached):
                self.manager = em.EncoderManager()
                self.assertTrue(self.manager._launch_group("airtap", [make_encoder()]))
                if attached:
                    self.attach()
                self.exit_current_child(self.manager, "airtap")
                self.manager._handle_exit("airtap", 1)
                self.assertTrue(self.manager._rejected_fingerprints["airtap"])
                self.assertNotIn("airtap", self.manager._source_wait)
                self.assertEqual(self.manager._retry_index["airtap"], 1)

    def test_accepted_child_exit_keeps_the_ordinary_failure_backoff(self):
        encoders = [make_encoder()]
        self.accepted_lkg(encoders)
        self.assertTrue(self.manager._launch_group("airtap", encoders))
        self.attach()
        self.gate.source_change = "source_not_ready"  # a running reader is 1.26-B
        self.exit_current_child(self.manager, "airtap")
        self.manager._handle_exit("airtap", 1)
        self.assertEqual(self.manager._group_meta("airtap")["consecutive_failures"], 1)
        self.assertEqual(self.manager._retry_index["airtap"], 1)

    def test_qualification_deadline_with_a_changed_source_is_a_deferral(self):
        self.assertTrue(self.manager._launch_group("airtap", [make_encoder()]))
        self.attach()
        self.gate.source_change = "producer_replaced"
        with patch("monitoring.services.probes.evaluate_encoder_group_health",
                   return_value=("critical", {"reason": "silent"})):
            self.manager._qualify_deadline["airtap"] = 0
            self.manager._check_candidate_qualification("airtap")
        self.assert_not_a_failure()
        self.assertNotIn("airtap", self.manager._procs)

    def test_source_deferred_rollback_is_not_a_failed_rollback(self):
        encoders = [make_encoder()]
        self.accepted_lkg(encoders)
        saved = self.lkg_bytes()
        changed = [make_encoder(bitrate_kbps=128)]
        self.assertTrue(self.manager._launch_group("airtap", changed))
        self.attach()
        rejected = self.manager._candidate_fingerprint["airtap"]

        def source_lost_during_rejection(*args, **kwargs):
            self.gate.reason = "source_not_ready"

        with patch.object(em, "emit_event", side_effect=source_lost_during_rejection):
            self.exit_current_child(self.manager, "airtap")
            self.manager._handle_exit("airtap", 1)  # a real failure, then the source goes away
        self.assertIn(rejected, self.manager._rejected_fingerprints["airtap"])
        self.assertFalse(self.manager._critical_stopped.get("airtap"))
        self.assertEqual(self.manager._launch_kind["airtap"], "accepted")
        self.assertEqual(self.delay(), sa.SOURCE_RETRY_SECONDS)
        self.assertEqual(self.lkg_bytes(), saved)
        self.gate.reason = ""
        with patch.object(em.Encoder.objects, "filter", return_value=changed):
            self.due()
        self.assertEqual(self.manager._launch_kind["airtap"], "accepted")
        self.assertEqual(self.manager._running_fingerprint["airtap"], saved[1]["fingerprint"])

    def running_accepted(self):
        encoder = make_encoder()
        encoder.save()
        self.accepted_lkg([encoder])
        self.assertTrue(self.manager._launch_group("airtap", [encoder]))
        self.attach()
        encoder.bitrate_kbps = 128
        encoder.save()
        return encoder, self.manager._procs["airtap"]

    def test_replacement_never_stops_a_running_child_while_the_producer_is_not_ready(self):
        _, child = self.running_accepted()
        self.gate.producer = "source_not_ready"
        for _ in range(3):
            self.manager._reconcile()
        child.terminate.assert_not_called()
        self.assertIs(self.manager._procs["airtap"], child)
        state = self.read_group_state()
        self.assertEqual(state["last_reconcile_result"], "source_deferred")
        self.assertIsNone(state["source_admission"])
        self.gate.producer = ""
        self.manager._reconcile()
        child.terminate.assert_called_once()
        self.assertEqual(self.manager._launch_kind["airtap"], "candidate")

    def test_producer_lost_during_preflight_keeps_the_running_child(self):
        """The producer-ready check passes, preflight runs and succeeds, and the producer goes away before the
        old child would be stopped: the running child must stay on air and the candidate stays pending."""
        _, child = self.running_accepted()
        saved = self.lkg_bytes()
        running_fingerprint = self.manager._running_fingerprint["airtap"]
        original = self.manager._static_check_candidate

        def lose_the_producer_during_preflight(*args, **kwargs):
            result = original(*args, **kwargs)
            self.assertTrue(result[0], result)
            self.gate.producer = "source_not_ready"
            return result

        with patch.object(self.manager, "_static_check_candidate", side_effect=lose_the_producer_during_preflight):
            self.manager._reconcile()
        child.terminate.assert_not_called()
        child.kill.assert_not_called()
        self.assertIs(self.manager._procs["airtap"], child)
        self.assertEqual(self.manager._running_fingerprint["airtap"], running_fingerprint)
        self.assertEqual(self.manager._launch_kind["airtap"], "accepted")
        self.assertEqual(self.read_group_state()["last_reconcile_result"], "source_deferred")
        self.assertIsNone(self.read_group_state()["source_admission"])
        self.assert_not_a_failure()
        self.assertEqual(self.lkg_bytes(), saved)
        # Existing retry semantics: the candidate is still pending and goes ahead once the producer is back.
        self.manager._reconcile()
        child.terminate.assert_not_called()
        self.gate.producer = ""
        self.manager._reconcile()
        child.terminate.assert_called_once()
        self.assertEqual(self.manager._launch_kind["airtap"], "candidate")
        # Protection after attachment is unchanged: a source lost before the new child verifies releases it.
        self.gate.verdict = (sa.RELEASE, "producer closed")
        self.manager._check_source_attachments()
        self.assertNotIn("airtap", self.manager._procs)
        self.assertEqual(self.lkg_bytes(), saved)

    def test_source_lost_between_stop_and_replacement_keeps_both_configurations(self):
        _, child = self.running_accepted()
        saved = self.lkg_bytes()
        self.gate.reason = "source_not_ready"  # the producer check passes; the launch gate does not
        self.manager._reconcile()
        child.terminate.assert_called_once()
        self.assertEqual(self.manager._procs, {})
        self.assert_not_a_failure()
        self.assertEqual(self.lkg_bytes(), saved)
        self.assertEqual(self.read_group_state()["last_reconcile_result"], "source_deferred")
        self.gate.reason = ""
        self.due()
        self.assertEqual(self.manager._launch_kind["airtap"], "candidate")

    def test_removed_group_forgets_its_source_wait(self):
        self.gate.reason = "source_not_ready"
        self.manager._launch_group("airtap", [make_encoder()])
        self.manager._schedule_retry("airtap")
        self.manager._remove_group_intentionally("airtap")
        self.assertEqual((self.manager._source_wait, self.manager._retry_at), ({}, {}))

    def test_waiting_group_keeps_reporting_through_a_long_cooldown(self):
        self.assertTrue(self.manager._launch_group("airtap", [make_encoder()]))
        self.manager._release_for_source("airtap", "source_not_ready", delay=120)
        before = self.read_group_state()["timestamp"]
        time.sleep(.02)
        with patch.object(self.manager, "_reconcile"):
            self.manager._check_health()
        state = self.read_group_state()
        self.assertGreater(state["timestamp"], before)
        self.assertAlmostEqual(state["next_retry_at"] - time.time(), 120, delta=5)

    def test_wait_between_health_ticks_polls_only_while_a_child_is_unverified(self):
        self.manager.running = True
        with patch.object(em, "HEALTH_CHECK_SECONDS", .35), patch.object(sa, "ATTACH_POLL_SECONDS", .05):
            with patch.object(self.manager, "_check_source_attachments") as poll:
                self.manager._wait_for_health_tick()
                poll.assert_not_called()
            self.assertTrue(self.manager._launch_group("airtap", [make_encoder()]))
            child = self.manager._procs["airtap"]
            self.gate.verdict = (sa.PENDING, "")
            timer = __import__("threading").Timer(.12, lambda: setattr(
                self.gate, "verdict", (sa.RELEASE, "producer gone")))
            timer.start()
            began = time.monotonic()
            self.manager._wait_for_health_tick()
            timer.join()
            child.terminate.assert_called_once()
            self.assertLess(time.monotonic() - began, 1)


_config_files = iter(range(10**6))


def alsa_config_file(directory, text):
    """libasound re-reads a configuration only when its file identity changes, so every definition under test
    gets a file of its own."""
    path = Path(directory) / f"asound-{next(_config_files)}.conf"
    path.write_text(text)
    return path


ALSA_DEFINITIONS = {
    "named": 'pcm.airtap { type plug slave.pcm shared_airtap }\n'
             'pcm.shared_airtap { type dsnoop ipc_key 40162 slave.pcm "hw:Loopback_1,1,0" }\n',
    "station": 'pcm.airtap { type plug slave.pcm "airtap_ds" }\n'
               'pcm.airtap_ds { type dsnoop ipc_key 4711 slave { pcm "hw:Loopback_1,1,0" rate 44100 channels 2 '
               'format S16_LE period_size 16384 buffer_size 131072 } }\n',
    "inline": 'pcm.airtap { type plug slave.pcm { type dsnoop ipc_key 40162 slave.pcm "hw:Loopback_1,1,0" } }\n',
    "inline block": 'pcm.airtap { type plug slave { pcm { type dsnoop ipc_key 40162 slave { pcm "hw:Loopback_1,1,0" '
                    'rate 44100 } } } }\n',
    "inline with a hw slave definition": 'pcm.airtap { type plug slave.pcm { type dsnoop ipc_key 40162 slave { pcm '
                                         '{ type hw card Loopback_1 device 1 subdevice 0 } } } }\n',
}
# Resolves completely and is conclusively not a dsnoop capture.
UNRELATED_DEFINITIONS = {
    "direct hardware": "pcm.airtap { type hw card 0 device 0 }\n",
    "plug over null": "pcm.airtap { type plug slave.pcm { type null } }\n",
}
# Cannot be followed or is absent: an unresolved definition proves nothing, so it must wait.
UNRESOLVED_DEFINITIONS = {
    "wrapper over the dsnoop": 'pcm.airtap { type route slave.pcm shared_airtap }\n'
                               'pcm.shared_airtap { type dsnoop ipc_key 40162 slave.pcm "hw:Loopback_1,1,0" }\n',
    "plug over a plug that is not defined": "pcm.airtap { type plug slave.pcm nowhere }\n",
    "no airtap at all": "pcm.something_else { type null }\n",
    "dsnoop over a slave that is not hw": "pcm.airtap { type dsnoop ipc_key 7 slave.pcm other }\npcm.other { type null }\n",
}


class SharedAlsaDefinitionTests(SimpleTestCase):
    """Real libasound parsing of the configuration under test."""

    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory(prefix="airtap-alsa-"))
        self.kernel = FakeKernel(self.root)

    def guard(self, config):
        path = alsa_config_file(self.root, config)
        self.enterContext(patch.dict(os.environ, {"ALSA_CONFIG_PATH": str(path)}))
        return self.kernel.guard(resolver=alsa.resolve_dsnoop_slave)

    def test_named_and_inline_definitions_resolve_to_the_same_capture(self):
        seen = {}
        for shape, config in ALSA_DEFINITIONS.items():
            with self.subTest(shape):
                config_path = alsa_config_file(self.root, config)
                with patch.dict(os.environ, {"ALSA_CONFIG_PATH": str(config_path)}):
                    resolved = alsa.resolve_dsnoop_slave("airtap")
                self.assertEqual(resolved["hw"], {"card": "Loopback_1", "device": 1, "subdevice": 0}, shape)
                seen[shape] = [item["type"] for item in resolved["chain"]]
        self.assertEqual(seen["named"], ["plug", "dsnoop"])
        self.assertEqual(seen["inline"], ["plug", "dsnoop"])

    def test_every_spelling_defers_while_the_producer_is_absent_and_is_ready_when_compatible(self):
        for shape, config in ALSA_DEFINITIONS.items():
            with self.subTest(shape):
                guard = self.guard(config)
                self.kernel.producer, self.kernel.slave = {"state": "closed"}, {"state": "closed"}
                absent = guard.check()
                self.assertEqual(absent.state, sa.DEFER, (shape, absent))
                self.assertIn("source_not_ready", absent.reason)
                self.assertFalse(guard.producer_ready()[0])
                self.kernel.producer = FakeKernel.running(44100)
                ready = guard.check()
                self.assertEqual((ready.state, ready.node), (sa.READY, NODE), (shape, ready.reason))
                self.assertTrue(guard.producer_ready()[0])

    def test_post_attachment_protection_covers_every_spelling(self):
        for shape, config in ALSA_DEFINITIONS.items():
            with self.subTest(shape):
                guard = self.guard(config)
                self.kernel.producer, self.kernel.slave = FakeKernel.running(44100), {"state": "closed"}
                admission = guard.check()
                self.assertEqual(admission.state, sa.READY)
                pid = self.fresh_pid()
                self.kernel.child(pid=pid, thread=pid + 1)
                self.kernel.attach(owner=pid + 1)
                self.assertEqual(guard.observe_attachment(admission, pid)[0], sa.ATTACHED)
                self.kernel.slave = {"state": "RUNNING", "format": "S16_LE", "rate": 44100, "channels": 2,
                                     "owner_pid": pid + 1}
                self.assertEqual(guard.observe_attachment(admission, pid)[0], sa.RELEASE)
                self.kernel.producer = {"state": "closed"}
                self.assertTrue(guard.changed(admission))

    def fresh_pid(self):
        self.pids = getattr(self, "pids", 7000) + 10
        return self.pids

    def test_confirmed_unrelated_inputs_are_exempt_and_unresolved_ones_wait(self):
        for shape, config in UNRELATED_DEFINITIONS.items():
            with self.subTest(shape):
                admission = self.guard(config).check()
                self.assertEqual(admission.state, sa.NOT_APPLICABLE, (shape, admission.reason))
        self.kernel.producer = {"state": "closed"}
        for shape, config in UNRESOLVED_DEFINITIONS.items():
            with self.subTest(shape):
                guard = self.guard(config)
                admission = guard.check()
                self.assertEqual(admission.state, sa.DEFER, (shape, admission.reason))
                self.assertIn("could not be resolved", admission.reason)
                self.assertFalse(guard.producer_ready()[0])

    def test_a_dsnoop_over_another_card_is_exempt(self):
        self.kernel.cards = {0: ("Loopback", "Loopback"), 3: ("Loopback_1", "HDA-Intel")}
        self.assertEqual(self.guard(ALSA_DEFINITIONS["inline"]).check().state, sa.NOT_APPLICABLE)


class InlineAirtapManagerTests(CandidateFixtureMixin, TransactionTestCase):
    """The same behaviour through the real manager when `airtap` is defined inline."""

    def setUp(self):
        super().setUp()
        self.root = self.enterContext(tempfile.TemporaryDirectory(prefix="airtap-inline-"))
        self.kernel = FakeKernel(self.root)
        config = alsa_config_file(self.root, ALSA_DEFINITIONS["inline"])
        self.enterContext(patch.dict(os.environ, {"ALSA_CONFIG_PATH": str(config)}))
        guard = self.kernel.guard(resolver=alsa.resolve_dsnoop_slave)
        for patcher in (patch.object(em.source_admission, "AirtapAdmission", lambda *a, **k: guard),
                        patch.object(sa, "ATTACH_CONFIRM_SECONDS", 0),
                        patch.object(preflight_module, "run_preflight",
                                     return_value=preflight_module.PreflightResult(ok=True))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.manager = em.EncoderManager()
        self._live_procs.clear()

    def test_absent_producer_defers_then_a_compatible_one_launches_and_is_watched(self):
        encoders = [make_encoder()]
        self.kernel.producer, self.kernel.slave = {"state": "closed"}, {"state": "closed"}
        self.assertFalse(self.manager._launch_group("airtap", encoders))
        self.assertEqual((self._live_procs, self.manager._attaching), ({}, {}))
        self.assertEqual(self.read_group_state()["source_admission"]["state"], "waiting")
        self.kernel.producer = FakeKernel.running(44100)
        self.assertTrue(self.manager._launch_group("airtap", encoders))
        self.assertIn("airtap", self.manager._attaching)
        pid = self.manager._current["airtap"]["pid"]
        self.kernel.child(pid=pid, thread=pid + 1)
        self.kernel.attach(owner=pid + 1)
        self.manager._check_source_attachments()
        self.assertEqual(self.manager._attaching, {})
        self.assertIsNone(self.read_group_state()["source_admission"])
        # And the protection after attachment: a second launch whose source vanishes is released.
        self.manager._stop_group_intentionally("airtap", "test")
        self.kernel.slave = {"state": "closed"}
        self.assertTrue(self.manager._launch_group("airtap", encoders))
        child = self.manager._procs["airtap"]
        self.kernel.producer = {"state": "closed"}
        self.manager._check_source_attachments()
        child.terminate.assert_called_once()
        self.assertNotIn("airtap", self.manager._procs)

    def test_a_custom_input_is_unaffected(self):
        self.kernel.producer = {"state": "closed"}
        self.assertTrue(self.manager._launch_group("plughw:3,1", [make_encoder(input_device="plughw:3,1")]))
        self.assertEqual(self.manager._attaching, {})
        self.assertIsNone(self.read_group_state(em._slug("plughw:3,1"))["source_admission"])


class LaunchOrderAndStandaloneCheckTests(SimpleTestCase):
    def test_the_shared_capture_group_is_launched_last(self):
        groups = {"airtap": ["a"], "plughw:3,1": ["b"], "plughw:9,9": ["c"]}
        self.assertEqual([device for device, _ in em._launch_order(groups)], ["plughw:3,1", "plughw:9,9", "airtap"])

    def test_standalone_check_exit_status_and_report(self):
        for admission, status in ((sa.Admission(sa.READY, node=NODE), 0), (sa.Admission(sa.NOT_APPLICABLE, "x"), 0),
                                  (sa.Admission(sa.DEFER, "source_not_ready"), 1)):
            rates = []

            class Guard:
                def __init__(self, pcm, rate):
                    rates.append((pcm, rate()))

                def check(self):
                    return admission

            output = StringIO()
            with patch("sys.stdout", output):
                self.assertEqual(sa.main(["--rate", "48000"], guard_class=Guard), status)
            self.assertEqual(rates, [("airtap", 48000)])
            self.assertIn(f"verdict: {admission.state}", output.getvalue())


class SourceWaitHealthTests(SimpleTestCase):
    def evaluate(self, waited):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="wait-state-")))
        path = root / "group.json"
        path.write_text(json.dumps({
            "timestamp": time.time(), "pid": None, "generation": None,
            "source_admission": {"state": "waiting", "reason": "source_not_ready", "since": time.time() - waited}}))
        with patch.object(em, "_group_state_path_for_slug", return_value=path), \
                patch.object(probes, "probe_systemd", return_value=("ok", {})):
            return probes.evaluate_encoder_group_health("airtap", [object()], "unit")

    def test_source_wait_warns_then_becomes_critical(self):
        status, detail = self.evaluate(5)
        self.assertEqual(status, "warning")
        self.assertIn("waiting for the shared capture source", detail["reason"])
        self.assertEqual(self.evaluate(probes.ENCODER_SOURCE_WAIT_WARNING_SECONDS + 5)[0], "critical")


class ReadinessCommandTests(TestCase):
    def run_command(self, admission):
        AudioPipeline.objects.update_or_create(pk=1, defaults={"sample_rate": 48000})
        output = StringIO()
        with patch.object(sa.AirtapAdmission, "check", return_value=admission):
            call_command("check_airtap_admission", stdout=output)
        return output.getvalue()

    def test_reports_ready_and_not_applicable_and_fails_when_deferred(self):
        ready = sa.Admission(sa.READY, node=NODE, producer=FakeKernel.running(48000))
        self.assertIn("verdict: ready", self.run_command(ready))
        self.assertIn("not_applicable", self.run_command(sa.Admission(sa.NOT_APPLICABLE, "bare hardware")))
        with self.assertRaises(CommandError):
            self.run_command(sa.Admission(sa.DEFER, "source_not_ready"))
