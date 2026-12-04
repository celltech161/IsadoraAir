"""M2 qualification on disposable PostgreSQL and a private filesystem."""

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import hashlib
import multiprocessing
import os
import stat
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.db import DatabaseError, OperationalError, connection, connections
from django.test import TransactionTestCase, override_settings, tag
from django.utils import timezone

from aircheck.manual import capture, encoder, maintenance, restart, storage
from aircheck.manual.authority import Authority, CommandConflict
from aircheck.manual.config import Config, FRAME_BYTES, Preset
from aircheck.manual.configuration import apply_admin_action
from aircheck.manual.recorder import RECEIPTS, Recorder, boot_identity
from aircheck.models import (AircheckSession, ManualCommandReceipt as Receipt, ManualOrphanStage,
                            ManualRecording as Recording, ManualRecordingLeg as Leg)
from aircheck.tests.test_manual_aircheck import tone, wait_for


class ScratchBinding:
    """Only storage identity/reserve admission is substituted in this private filesystem."""

    def __init__(self, path, name):
        self.output = str(path)
        self.root = str(path / name)
        os.mkdir(self.root, mode=0o700)
        self.output_fd = storage._directory_fd(self.output)
        self.root_fd = storage._directory_fd(self.root)
        self.root_identity = storage._identity(self.root_fd)
        self.output_identity = storage._identity(self.output_fd)
        self.available = 20 * storage.GiB

    def scope(self):
        return {"path": self.output, "mount": "private-fixture", "root_inode": self.root_identity[2]}

    def verify(self):
        for pathname, identity in ((self.output, self.output_identity), (self.root, self.root_identity)):
            fd = storage._directory_fd(pathname)
            try:
                if storage._identity(fd) != identity:
                    raise storage.StorageIdentityError("fixture mount replaced")
            finally:
                os.close(fd)

    def free(self):
        self.verify()
        return self.available

    def close(self):
        os.close(self.root_fd)
        os.close(self.output_fd)


class M2Tests(TransactionTestCase):
    capture_clock = None

    def setUp(self):
        super().setUp()
        path = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="m2-private-")))
        self.destination_path = path / "airchecks"
        self.destination_path.mkdir()
        scratch = path / "capture"
        scratch.mkdir()
        self.staging = object.__new__(storage.Staging)
        self.staging.binding = ScratchBinding(scratch, ".manual-aircheck-v1")
        self.staging.latched = False
        self.destination = object.__new__(storage.PublicationStore)
        self.destination.binding = ScratchBinding(self.destination_path, ".manual-aircheck-publish-v1")
        self.destination.lock = threading.Lock()
        self.destination.job = None
        self.destination.low = False
        self.staging.destination = self.destination
        self.addCleanup(self.destination.close)
        self.addCleanup(self.staging.close)
        self.authority = self.new_authority()
        self.worker = maintenance.Worker(self.authority, self.staging, self.destination)

    def new_authority(self, register=False, *, boot=None, clock=None):
        return Authority(boot or boot_identity(), staging=self.staging, station_zone="America/Chicago",
                         destination=self.destination.binding.scope(), register_library=register, clock=clock)

    def recorder(self, rate=44100, preset=Preset.FLAC, *, pre=1, post=0):
        self.r = Recorder(Config(rate, preset, pre, post), {"pcm": "isolated"}, self.staging, self.authority)
        self.rate = rate
        self.generation = str(uuid4())
        self.position = 0
        self.r.capture_event("generation_start", generation=self.generation, granted={"rate": rate})
        self.feed(tone(rate, rate // 2, 440))
        return self.r

    def feed(self, data):
        while self.r.active and self.r.active.queued_frames > self.rate:
            time.sleep(.002)
        frames = len(data) // FRAME_BYTES
        anchor = {"sample": self.position + frames, "htstamp_ns": time.monotonic_ns()}
        if self.capture_clock:
            # Wall-clock evidence as ALSA capture supplies it, on a simulated boot's clocks.
            mono = self.capture_clock["mono_ns"] + (self.position + frames) * 10**9 // self.rate
            anchor.update(htstamp_ns=mono, realtime_mono_ns=mono,
                          realtime_ns=mono + self.capture_clock["utc_ns"] - self.capture_clock["mono_ns"])
        self.r.put_nowait(capture.Chunk(self.generation, self.position, frames, data, anchor))
        self.position += frames

    def complete_recording(self, rate=44100, preset=Preset.FLAC, *, seconds=1):
        r = self.recorder(rate, preset)
        start = r.command(str(uuid4()), "start")
        self.assertTrue(start["accepted"], start)
        self.feed(tone(rate, rate // 2, 730))
        for _ in range(seconds - 1):
            self.feed(tone(rate, rate, 1150))
        self.assertTrue(r.command(str(uuid4()), "stop", start["recording_id"])["accepted"])
        result = wait_for(lambda: r.last if r.active is None else None)
        self.assertEqual(result["state"], "staged", result)
        return Leg.objects.get(pk=start["leg_id"]), result

    def test_eight_presets_and_rates_publish_only_validated_sources(self):
        for rate in (44100, 48000):
            for preset in Preset:
                with self.subTest(rate=rate, preset=preset):
                    leg, result = self.complete_recording(rate, preset, seconds=12 if rate == 48000 else 1)
                    source = Path(self.staging.binding.root) / str(leg.pk) / leg.manifest["source_file"]
                    self.assertTrue(source.exists())
                    self.worker.tick()
                    leg.refresh_from_db()
                    self.assertEqual(leg.state, "published", leg.problem)
                    plan = leg.publication
                    filename = Path(self.destination.binding.output) / plan["name"]
                    self.assertTrue(filename.is_file())
                    self.assertEqual(hashlib.sha256(filename.read_bytes()).hexdigest(), plan["sha256"])
                    self.assertEqual((plan["frames"], plan["excluded_tail_bytes"]), (result["encoded_frames"], 0))
                    self.assertTrue(source.exists(), "cleanup preceded the durable publish transaction")
                    self.worker.tick()
                    leg.refresh_from_db()
                    self.assertFalse(source.exists())
                    self.assertTrue(leg.publication["cleanup_complete"])
                    print("M2_FINAL", preset.value, rate, plan["source_bytes"], plan["bytes"], plan["frames"],
                          plan["duration_seconds"], plan["sha256"], flush=True)

    def test_acknowledgement_replay_and_cache_eviction(self):
        r = self.recorder(post=1)
        start_id = str(uuid4())
        first = r.command(start_id, "start", actor="operator:17")
        self.assertTrue(first["accepted"])
        root = Recording.objects.get(pk=first["recording_id"])
        self.assertTrue(root.open)
        leg = Leg.objects.get(pk=first["leg_id"])
        self.assertTrue((Path(self.staging.binding.root) / str(leg.pk) / "start.json").is_file())
        self.assertEqual(root.authority, "operator:17")
        for _ in range(RECEIPTS + 3):
            self.assertFalse(r.command(str(uuid4()), "start")["accepted"])
        self.assertEqual(len(r.receipts), RECEIPTS)
        self.assertNotIn(start_id, r.receipts)
        self.assertEqual(r.command(start_id, "start", actor="operator:17"), first)
        with self.assertRaises(CommandConflict):
            r.command(start_id, "start", actor="operator:18")
        stop_id = str(uuid4())
        stop = r.command(stop_id, "stop", first["recording_id"], actor="operator:17")
        self.assertTrue(stop["accepted"])
        root.refresh_from_db()
        self.assertFalse(root.open)
        self.assertEqual(root.cancelled["command_id"], stop_id)
        self.assertEqual(r.active.state, "post_roll")
        self.feed(tone(self.rate, self.rate, 730))
        wait_for(lambda: r.last if r.active is None else None)
        later = self.new_authority()
        later.initialize()
        self.assertEqual(later.lookup(start_id, "start", None, "operator:17"), first)
        self.assertEqual(later.lookup(stop_id, "stop", first["recording_id"], "operator:17"), stop)
        self.assertEqual(Leg.objects.filter(recording=root).count(), 1)

    def test_commit_uncertainty_and_stale_stop_remain_fail_closed(self):
        r = self.recorder()
        with patch.object(self.authority, "start", side_effect=DatabaseError("disconnected")):
            reply = r.command(str(uuid4()), "start")
        self.assertTrue(reply["uncertain"])
        self.assertFalse(reply["accepted"])
        self.assertEqual(Recording.objects.count(), 0)
        self.worker.inventory()
        self.assertEqual(ManualOrphanStage.objects.count(), 1)
        r = self.recorder()
        start = r.command(str(uuid4()), "start")
        with patch.object(self.authority, "stop", side_effect=DatabaseError("commit uncertain")):
            stop = r.command(str(uuid4()), "stop", start["recording_id"])
        self.assertTrue(stop["uncertain"])
        self.assertFalse(stop["accepted"])
        wait_for(lambda: r.last if r.active is None else None)
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertFalse(r.status()["ready"])
        self.assertFalse(root.open)
        self.assertEqual(root.cancelled["reason"], "operator_stop")
        self.assertNotIn("command_id", root.cancelled)
        late = self.new_authority()
        late.initialize()
        root.refresh_from_db()
        self.assertFalse(root.open)
        self.assertIsNone(late.waiting())

    @contextmanager
    def lost_commit_acknowledgement(self):
        """PostgreSQL really commits once, then its acknowledgement is lost."""
        wrapper = connections["default"]
        commit = wrapper._commit
        lost = []

        def committed_then_lost():
            commit()
            if not lost:
                lost.append(True)
                raise OperationalError("connection lost before the COMMIT acknowledgement")

        with patch.object(wrapper, "_commit", side_effect=committed_then_lost):
            yield lost

    def test_lost_start_commit_acknowledgement_never_resumes_after_restart(self):
        r = self.recorder()
        command = str(uuid4())
        with self.lost_commit_acknowledgement() as lost:
            reply = r.command(command, "start")
        self.assertEqual(lost, [True])
        self.assertEqual((reply["accepted"], reply["uncertain"]), (False, True))
        root = Recording.objects.get()
        self.assertTrue(root.open, "the Start did commit")
        self.assertIsNone(self.authority.incumbent)
        self.assertIsNone(r.active)
        marker = self.staging.cancellation(root.pk)
        self.assertEqual((marker["root_id"], marker["reason"], marker["evidence"]["leg_id"]),
                         (str(root.pk), "authority_uncertain", str(root.current_leg_id)))
        self.assertFalse(r.status()["ready"])

        self.authority = self.new_authority()
        self.authority.initialize()
        root.refresh_from_db()
        self.assertEqual((root.open, root.state, root.cancelled["reason"]),
                         (False, "ended", "continuation_cancellation_uncertain"))
        r = self.recorder()
        r.try_continuation()
        self.assertIsNone(r.active)
        self.assertEqual(Leg.objects.count(), 1)
        # The committed receipt still answers a replay of the same command.
        self.assertTrue(r.command(command, "start")["accepted"])
        self.assertIsNone(r.active)
        self.assertEqual(Leg.objects.count(), 1)

    def test_lost_continuation_commit_acknowledgement_never_resumes_again(self):
        r = self.recorder()
        start = r.command(str(uuid4()), "start")
        self.feed(tone(self.rate, self.rate, 730))
        r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        wait_for(lambda: r.last if r.active is None else None)
        self.generation, self.position = str(uuid4()), 0
        r.capture_event("generation_start", generation=self.generation, granted={"rate": self.rate})
        self.feed(tone(self.rate, self.rate // 2, 880))
        resume = self.authority.continue_recording

        def resume_then_lose(manifest):
            with self.lost_commit_acknowledgement():
                return resume(manifest)

        with patch.object(self.authority, "continue_recording", side_effect=resume_then_lose):
            r.try_continuation()
        self.assertEqual(Leg.objects.count(), 2, "the continuation did commit")
        self.assertIsNone(r.active)
        self.assertEqual(self.staging.cancellation(start["recording_id"])["reason"], "authority_uncertain")
        self.authority = self.new_authority()
        self.authority.initialize()
        self.assertIsNone(self.authority.waiting())
        self.assertFalse(Recording.objects.get(pk=start["recording_id"]).open)

    def test_uncertain_start_reports_an_unwritable_witness(self):
        r = self.recorder()
        with patch.object(self.authority, "start", side_effect=OperationalError("disconnected")), \
                patch.object(self.staging, "record_cancellation", side_effect=OSError("staging unwritable")):
            reply = r.command(str(uuid4()), "start")
        self.assertTrue(reply["uncertain"])
        self.assertEqual(r.status()["cancellation_witness_issue"], "staging unwritable")
        self.assertFalse(r.status()["ready"])
        self.assertIsNone(r.active)

    def test_conflicting_start_command_is_not_witnessed_as_uncertain(self):
        r = self.recorder()
        with patch.object(self.authority, "start", side_effect=CommandConflict("conflict")), \
                self.assertRaises(CommandConflict):
            r.command(str(uuid4()), "start")
        self.assertFalse(list(Path(self.staging.binding.root).glob(".cancel-*")))
        self.assertIsNone(r.active)

    def interrupted_source(self, *, keep_terminal_witness):
        """The durable state left when a recorder dies before closing its leg."""
        leg, _ = self.complete_recording()
        directory = Path(self.staging.binding.root) / str(leg.pk)
        if not keep_terminal_witness:
            (directory / "result.json").unlink()
        Leg.objects.filter(pk=leg.pk).update(state="writing", owner=uuid4(), result={}, due=None)
        source = directory / leg.manifest["source_file"]
        source.rename(directory / "held")
        self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual(leg.state, "missing", leg.problem)
        (directory / "held").rename(source)
        self.assertEqual(apply_admin_action([leg.pk], "retry_finalization"), 1)
        leg.refresh_from_db()
        self.assertEqual((leg.state, leg.attempts, leg.problem), ("writing", 0, ""))
        return leg, source

    def test_admin_retry_reconciles_an_interrupted_source_as_recovered(self):
        leg, source = self.interrupted_source(keep_terminal_witness=False)
        self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual((leg.state, leg.recovered), ("recovery", True), leg.problem)
        self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual(leg.state, "published", leg.problem)
        self.assertIn("-recovered.", leg.publication["name"])
        self.assertTrue(leg.publication["completeness_uncertain"])
        self.worker.tick()
        self.assertTrue(source.exists(), "recovered publication keeps its source")

    def test_admin_retry_keeps_a_proven_normal_completion_normal(self):
        leg, _ = self.interrupted_source(keep_terminal_witness=True)
        self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual((leg.state, leg.recovered), ("pending", False), leg.problem)
        self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual(leg.state, "published", leg.problem)
        self.assertNotIn("-recovered", leg.publication["name"])

    def test_admin_retry_still_applies_source_validation(self):
        leg, source = self.interrupted_source(keep_terminal_witness=False)
        replacement = source.with_name("replacement")
        replacement.write_bytes(source.read_bytes())
        os.replace(replacement, source)  # same bytes, different identity
        for _ in range(maintenance.MAX_FAILURES):
            Leg.objects.filter(pk=leg.pk).update(due=timezone.now())
            self.worker.tick()
        leg.refresh_from_db()
        self.assertIn(leg.state, ("writing", "quarantined"))
        self.assertEqual(leg.publication, {})
        self.assertFalse(list(self.destination_path.glob("*.flac")))
        self.assertTrue(source.exists())

    def test_ordinary_setting_changes_reuse_the_verified_encoder(self):
        calls = []

        def counting(config):
            calls.append(config.preset)
            return encoder.prepare(config)

        r = Recorder(Config(44100, Preset.FLAC, 1, 0), {"pcm": "isolated"}, self.staging, self.authority,
                     prepare=counting)
        plan = r.plan
        for changed in (Config(44100, Preset.FLAC, 2, 3), Config(44100, Preset.FLAC, 2, 3, enabled=False),
                        Config(44100, Preset.FLAC, 3, 1)):
            resolved = r.verifier.resolve(changed)
            self.assertIsNotNone(resolved)
            r.configure(changed, durable_disable=False, resolved=resolved)
        self.assertEqual(calls, [Preset.FLAC])
        self.assertIs(r.plan, plan)
        # A changed executable is verified again rather than reused.
        stale = replace(plan, executable=replace(plan.executable, signature=(0,)))
        r.verifier.verified[(Preset.FLAC, 44100)] = stale
        self.assertIsNotNone(wait_for(lambda: r.verifier.resolve(r.config)))
        self.assertEqual(calls, [Preset.FLAC, Preset.FLAC])

    def test_dependency_check_runs_off_the_caller_and_reports_failures(self):
        release = threading.Event()
        threads = []

        def slow(config):
            if config.preset is Preset.MP3_320:
                threads.append(threading.current_thread().name)
                self.assertTrue(release.wait(20))
                raise encoder.EncoderError("FFmpeg does not supply libmp3lame")
            return encoder.prepare(config)

        r = Recorder(Config(44100, Preset.FLAC, 1, 0), {"pcm": "isolated"}, self.staging, self.authority,
                     prepare=slow)
        wanted = Config(44100, Preset.MP3_320, 1, 0)
        began = time.monotonic()
        self.assertIsNone(r.verifier.resolve(wanted))
        self.assertIsNone(r.verifier.resolve(wanted))
        self.assertLess(time.monotonic() - began, 2)
        self.assertFalse(r.commands.locked())
        self.assertEqual(threads, ["manual-dependency-check"])
        release.set()
        resolved = wait_for(lambda: r.verifier.resolve(wanted))
        self.assertEqual(resolved, (None, "FFmpeg does not supply libmp3lame"))

    def test_continuation_waits_for_verification_without_losing_intent(self):
        release = threading.Event()
        gate = []

        def gated(config):
            if gate and config.preset is Preset.FLAC:
                self.assertTrue(release.wait(20))
            return encoder.prepare(config)

        r = self.recorder()
        r.verifier.prepare = gated
        start = r.command(str(uuid4()), "start")
        self.feed(tone(self.rate, self.rate, 730))
        r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        wait_for(lambda: r.last if r.active is None else None)
        r.configure(Config(self.rate, Preset.MP3_320, 1, 0))
        r.verifier.verified.pop((Preset.FLAC, self.rate))
        gate.append(True)
        self.generation, self.position = str(uuid4()), 0
        r.capture_event("generation_start", generation=self.generation, granted={"rate": self.rate})
        self.feed(tone(self.rate, self.rate // 2, 880))
        r.try_continuation()
        self.assertIsNone(r.active)
        self.assertEqual(Recording.objects.get(pk=start["recording_id"]).state, "waiting")
        release.set()

        def resumed():
            r.try_continuation()
            return r.active

        self.assertEqual(wait_for(resumed).config.preset, Preset.FLAC)
        self.feed(tone(self.rate, self.rate, 880))
        self.assertTrue(r.command(str(uuid4()), "stop", start["recording_id"])["accepted"])
        wait_for(lambda: r.last if r.active is None else None)

    def test_recovered_tail_and_parked_link_preserve_cancellation(self):
        r = self.recorder(preset=Preset.AAC_LC_256, post=1)
        start = r.command(str(uuid4()), "start")
        self.feed(tone(self.rate, self.rate, 730))
        wait_for(lambda: r.active.first_output_ns)
        r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        wait_for(lambda: r.last if r.active is None else None)
        old = Leg.objects.get(pk=start["leg_id"])
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertEqual(root.state, "waiting")
        source = Path(self.staging.binding.root) / str(old.pk) / old.manifest["source_file"]
        with source.open("ab") as file:
            file.write(b"\xff\xf1\x50")
        self.worker.tick()
        old.refresh_from_db()
        self.assertEqual(old.state, "published", old.problem)
        self.assertTrue(old.recovered)
        self.assertEqual(old.publication["excluded_tail_bytes"], 3)
        self.assertIn("-recovered.m4a", old.publication["name"])
        self.generation = str(uuid4())
        self.position = 0
        r.capture_event("generation_start", generation=self.generation, granted={"rate": self.rate})
        self.feed(tone(self.rate, self.rate // 2, 1150))
        r.try_continuation()
        self.assertEqual(r.active.root_id, start["recording_id"])
        self.assertEqual(r.active.first_sample, r.active.start_sample)
        continuation = Leg.objects.get(pk=r.active.recording_id)
        self.assertEqual(continuation.ordinal, 1)
        self.assertEqual(continuation.predecessor_id, old.pk)
        self.assertEqual(continuation.manifest["configuration"]["preset"], "aac-lc-256")
        self.assertTrue(r.command(str(uuid4()), "stop", start["recording_id"])["accepted"])
        self.feed(tone(self.rate, self.rate, 880))
        wait_for(lambda: r.last if r.active is None else None)
        for _ in range(4):
            self.worker.tick()
        continuation.refresh_from_db()
        self.assertEqual(continuation.state, "published", continuation.problem)
        self.assertIn("-cont1.m4a", continuation.publication["name"])
        self.assertTrue(source.exists(), "recovered original must be retained")
        self.assertIsNone(self.authority.waiting())

    def recover(self, **clock_options):
        self.authority = self.new_authority(**clock_options)
        self.authority.initialize()
        self.worker = maintenance.Worker(self.authority, self.staging, self.destination)
        self.worker.initialize()

    @contextmanager
    def killed_at(self, job):
        # The child owns the callbacks, descriptors and transaction; only this
        # disposable child PID is killed after it reports the actual boundary.
        ctx = multiprocessing.get_context("fork")
        recv, send = ctx.Pipe(duplex=False)
        connections.close_all()

        def child():
            recv.close()

            def pause(payload):
                send.send(payload)
                time.sleep(12)
                raise AssertionError("parent did not terminate controlled child")

            job(pause)

        process = ctx.Process(target=child)
        process.start()
        send.close()
        try:
            self.assertTrue(recv.poll(8), "child did not reach crash boundary")
            payload = recv.recv()
            process.kill()
            process.join(3)
            self.assertEqual(process.exitcode, -9)
            yield payload
        finally:
            recv.close()
            if process.is_alive():
                process.kill()
                process.join(3)
            process.close()

    def test_real_proc_death_before_and_after_start_acknowledgement(self):
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                command = str(uuid4())

                def child(pause):
                    r = self.recorder()
                    start = self.authority.start

                    def stop_here(*args):
                        manifest = args[-1]
                        if accepted:
                            result = start(*args)
                            pause(result["leg_id"])
                        else:
                            pause(manifest["recording_id"])

                    self.authority.start = stop_here
                    r.command(command, "start")

                with self.killed_at(child) as leg_id:
                    self.recover()
                    self.worker.inventory()
                    stage = Path(self.staging.binding.root) / leg_id
                    self.assertTrue((stage / "start.json").is_file())
                    self.assertEqual(Receipt.objects.filter(pk=command).exists(), accepted)
                    if accepted:
                        self.assertEqual(Leg.objects.get(pk=leg_id).state, "writing")
                        self.worker.tick()
                        self.worker.tick()
                        self.assertEqual(Leg.objects.get(pk=leg_id).state, "quarantined")
                        root = Recording.objects.get(pk=leg_id)
                        self.assertTrue(root.open)
                        self.assertEqual(root.interruption["age_basis"], "accepted_empty_leg")
                        self.resume_and_stop(leg_id, leg_id)
                    else:
                        self.assertTrue(ManualOrphanStage.objects.filter(pk=leg_id).exists())
                    self.assertTrue(stage.is_dir())

    def test_real_proc_death_after_checkpoint_and_stop_transaction(self):
        for phase in ("checkpoint", "stop_committed", "result_manifest"):
            with self.subTest(phase=phase):
                def child(pause):
                    r = self.recorder()
                    start = r.command(str(uuid4()), "start")
                    leg_id = start["leg_id"]
                    if phase == "checkpoint":
                        # Change the active source's method before offering the
                        # 1.5 s live burst. Its next checkpoint sync is real.
                        stage = r.active.stage
                        checkpoint = stage.checkpoint
                        stage.next_sync = 0

                        def checkpoint_and_pause(witness):
                            checkpoint(witness)
                            stage.settle()
                            pause(leg_id)

                        stage.checkpoint = checkpoint_and_pause
                        self.feed(tone(self.rate, self.rate, 730))
                        time.sleep(6)
                    else:
                        self.feed(tone(self.rate, self.rate, 730))
                        if phase == "result_manifest":
                            stage = r.active.stage
                            finish = stage.finish

                            def finish_and_pause(witness):
                                finish(witness)
                                pause(leg_id)

                            stage.finish = finish_and_pause
                        command = str(uuid4())
                        response = r.command(command, "stop", start["recording_id"])
                        if phase == "stop_committed":
                            assert response["accepted"], response
                            pause(leg_id)
                        time.sleep(6)

                with self.killed_at(child) as leg_id:
                    self.recover()
                    # The post-commit fault may precede any usable encoder output;
                    # it must still leave a disposed root and retained evidence.
                    leg = Leg.objects.get(pk=leg_id)
                    self.assertEqual(leg.recording.open, phase == "checkpoint")
                    if phase != "checkpoint":
                        self.assertEqual(leg.recording.cancelled["reason"], "operator_stop")
                    self.worker.tick()
                    self.worker.tick()
                    leg.refresh_from_db()
                    if phase == "checkpoint":
                        self.assertEqual(leg.state, "published", leg.problem)
                        self.assertTrue(leg.recovered)
                        self.assertGreater(leg.publication["checkpoint_bytes"], 0)
                        self.assertLess(leg.publication["duration_seconds"], 1.5)
                        print("M2_KILL_CHECKPOINT", leg.publication, flush=True)
                        root = Recording.objects.get(pk=leg_id)
                        self.assertEqual(root.interruption["age_basis"], "last_synchronized_audio")
                        self.resume_and_stop(leg_id, leg_id, requested_preset=Preset.MP3_320)
                        self.assertTrue((Path(self.staging.binding.root) / leg_id / "source.flac").exists())
                    elif phase == "result_manifest":
                        self.assertEqual(leg.state, "published", leg.problem)
                        self.assertFalse(leg.recovered)
                    else:
                        self.assertIn(leg.state, ("published", "quarantined", "recovery"), leg.problem)
                    if phase != "checkpoint":
                        r = self.recorder()
                        r.try_continuation()
                        self.assertIsNone(r.active)
                    # Complete any publication cleanup before the next scenario.
                    for _ in range(3):
                        self.worker.tick()

    def test_real_proc_death_at_candidate_promotion_database_and_cleanup(self):
        for phase in ("candidate", "promoted", "committed", "cleaned"):
            with self.subTest(phase=phase):
                leg, _ = self.complete_recording()
                path = Path(self.staging.binding.root) / str(leg.pk) / "source.flac"
                if phase == "cleaned":
                    self.worker.tick()
                    leg.refresh_from_db()
                    self.assertEqual(leg.state, "published", leg.problem)

                def child(pause):
                    if phase == "cleaned":
                        cleanup = storage.ExistingStage.cleanup

                        def cleanup_and_pause(stage):
                            cleanup(stage)
                            pause(True)

                        storage.ExistingStage.cleanup = cleanup_and_pause
                    else:
                        update = self.worker.update

                        def update_and_pause(job, **values):
                            state = values.get("state")
                            if phase == "candidate" and state == "publishing" or phase == "promoted" and state == "published":
                                pause(True)
                            update(job, **values)
                            if phase == "committed" and state == "published":
                                pause(True)

                        self.worker.update = update_and_pause
                    self.worker.tick()

                with self.killed_at(child):
                    self.recover()
                    self.assertEqual(path.exists(), phase != "cleaned")
                    before = list(self.destination_path.glob(f"*{leg.pk.hex}*"))
                    self.assertEqual(len(before), int(phase != "candidate"))
                    self.worker.tick()
                    self.worker.tick()
                    leg.refresh_from_db()
                    self.assertEqual(leg.state, "published", leg.problem)
                    self.assertTrue(leg.publication["cleanup_complete"])
                    files = list(self.destination_path.glob(f"*{leg.pk.hex}*"))
                    self.assertEqual(len(files), 1)
                    if before:
                        self.assertEqual(before, files)
                    self.assertFalse(path.exists())
                    print("M2_KILL_PUBLISH", phase, leg.publication["bytes"], leg.publication["sha256"], flush=True)

    def test_recording_slot_is_independent_of_claimed_candidate_work(self):
        first, _ = self.complete_recording()
        hold, waiting = threading.Event(), threading.Event()
        failures = []
        prepare = self.worker.finalizer.prepare

        def delayed(job):
            waiting.set()
            if not hold.wait(4):
                raise RuntimeError("finalization test barrier expired")
            return prepare(job)

        def run():
            try:
                self.worker.tick()
            except Exception as exc:
                failures.append(exc)
            finally:
                connections.close_all()

        with patch.object(self.worker.finalizer, "prepare", side_effect=delayed):
            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(waiting.wait(3))
                self.assertTrue(Leg.objects.filter(pk=first.pk, claim__isnull=False).exists())
                recorder = self.r
                t0 = time.monotonic_ns()
                base = self.position
                with recorder.lock:
                    recorder.generation["granted"]["period"] = 16384
                    recorder.anchor = {"sample": base, "htstamp_ns": t0, "read_return_ns": t0}
                    _, prefix = recorder.ring.snapshot(self.rate)

                def command_at(offset, command, action, target=None):
                    clock = SimpleNamespace(monotonic=time.monotonic, monotonic_ns=lambda: t0 + offset,
                                            time_ns=time.time_ns)
                    with patch("aircheck.manual.recorder.time", clock):
                        return recorder.command(command, action, target)

                start = command_at(120_000_000, str(uuid4()), "start")
                self.assertTrue(start["accepted"], start)
                target = start["recording_id"]
                stop_id = str(uuid4())
                stop = command_at(620_000_000, stop_id, "stop", target)
                self.assertTrue(stop["accepted"], stop)
                root = Recording.objects.get(pk=target)
                self.assertFalse(root.open)
                self.assertEqual(root.cancelled["command_id"], stop_id)
                self.assertEqual(root.cancelled["placement"]["method"], "projected_pcm_boundary")
                self.assertEqual(self.new_authority().lookup(stop_id, "stop", target, "local-service-account"), stop)
                self.assertEqual(Leg.objects.get(pk=target).state, "writing")
                self.assertFalse(recorder.status()["intent_active"])
                self.assertTrue(Leg.objects.filter(pk=first.pk, claim__isnull=False).exists())

                live = tone(self.rate, 32768, 730)
                for index, heard in enumerate((self.rate * 66 // 100, 32768)):
                    part = live[index * 65536:(index + 1) * 65536]
                    when = t0 + heard * 10**9 // self.rate
                    recorder.put_nowait(capture.Chunk(self.generation, base + index * 16384, 16384, part,
                                                      {"sample": base + heard, "htstamp_ns": when,
                                                       "read_return_ns": when}))
                result = wait_for(lambda: recorder.last if recorder.active is None else None)
                included = self.rate * 62 // 100
                self.assertEqual(result["state"], "staged", result)
                self.assertEqual(result["accepted_end_sample"], base + included)
                self.assertEqual(result["pcm_sha256"], hashlib.sha256(b"".join(prefix) + live[:included * 4]).hexdigest())
                self.assertFalse(result["continuation_eligible"])
                second = Leg.objects.get(pk=target)
                self.assertNotEqual(first.pk, second.pk)
                challenger = maintenance.Worker(self.authority, self.staging, self.destination)
                claim = challenger.claim()
                self.assertEqual(claim.pk, second.pk)
                challenger.update(claim)
            finally:
                hold.set()
                thread.join(5)
        self.assertFalse(failures)
        first.refresh_from_db()
        self.assertEqual(first.state, "published", first.problem)
        for _ in range(4):
            self.worker.tick()
        second.refresh_from_db()
        self.assertEqual(second.state, "published", second.problem)

    def test_collision_local_damage_and_scratch_deferral(self):
        damaged, _ = self.complete_recording()
        target = Path(self.staging.binding.root) / str(damaged.pk) / "source.flac"
        os.truncate(target, 50)
        healthy, _ = self.complete_recording()
        name = self.worker.finalizer.name(healthy)
        colliding = self.destination_path / name
        colliding.write_bytes(b"unrelated")
        self.worker.tick()
        damaged.refresh_from_db()
        self.assertEqual(damaged.state, "quarantined")
        self.assertTrue(target.exists())
        self.destination.binding.available = storage.RESERVE_BYTES + storage.GROWTH_ALLOWANCE
        self.worker.tick()
        healthy.refresh_from_db()
        self.assertEqual(healthy.state, "pending")
        self.assertIn("reserve low", healthy.problem)
        self.destination.binding.available = 20 * storage.GiB
        Leg.objects.filter(pk=healthy.pk).update(due=timezone.now())
        self.worker.tick()
        healthy.refresh_from_db()
        self.assertEqual(healthy.state, "quarantined")
        self.assertEqual(colliding.read_bytes(), b"unrelated")
        self.assertTrue((Path(self.staging.binding.root) / str(healthy.pk) / "source.flac").is_file())

    def test_retains_low_storage_leg_and_cancels_future_continuation(self):
        r = self.recorder()
        start = r.command(str(uuid4()), "start")
        self.feed(tone(self.rate, self.rate, 730))
        wait_for(lambda: r.active.first_output_ns)
        self.staging.binding.available = storage.RESERVE_BYTES - 1
        r.check_storage()
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertFalse(root.open)
        self.assertEqual(root.cancelled["reason"], "storage_unavailable")
        wait_for(lambda: r.last if r.active is None else None)
        self.assertTrue((Path(self.staging.binding.root) / str(root.pk) / "source.flac").is_file())
        self.assertIsNone(self.authority.waiting())

    def test_continuation_fences_pending_stop_clock_and_quota(self):
        for cause in ("stop", "clock", "expired", "quota"):
            with self.subTest(cause=cause):
                r = self.recorder()
                start = r.command(str(uuid4()), "start")
                self.feed(tone(self.rate, self.rate, 730))
                r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
                wait_for(lambda: r.last if r.active is None else None)
                root = self.authority.waiting()
                self.assertIsNotNone(root)
                if cause == "stop":
                    self.assertTrue(r.command(str(uuid4()), "stop", start["recording_id"])["accepted"])
                    expected = "operator_stop"
                elif cause in ("clock", "expired"):
                    if cause == "clock":
                        root.interruption["boot_id"] = "untrusted"
                    else:
                        root.interruption["mono_ns"] -= 31 * 60 * 10**9
                        root.interruption["utc_ns"] -= 31 * 60 * 10**9
                    root.save(update_fields=["interruption"])
                    expected = "continuation_clock_uncertain" if cause == "clock" else "continuation_expired"
                    self.authority.expire(root.pk)
                else:
                    for ordinal in range(1, 11):
                        Leg.objects.create(id=uuid4(), recording=root, ordinal=ordinal, manifest={}, owner=self.authority.owner,
                                           started_at=timezone.now())
                    self.authority.expire(root.pk)
                    expected = "continuation_limit"
                root.refresh_from_db()
                self.assertFalse(root.open)
                self.assertEqual(root.cancelled["reason"], expected)

    def test_library_failure_retry_and_process_death_after_track_registration(self):
        from library.models import Category, CategoryKind, PlayEvent, Track

        kind = CategoryKind.objects.create(code="ARCHIVE", name="Archive")
        Category.objects.create(code=self.destination_path.name, name="Aircheck", kind=kind)
        self.authority = self.new_authority(register=True)
        self.worker = maintenance.Worker(self.authority, self.staging, self.destination)
        initial_plays = PlayEvent.objects.count()
        leg, _ = self.complete_recording(seconds=3)
        with override_settings(LIBRARY_ROOT=self.destination_path.parent):
            self.worker.tick()
            leg.refresh_from_db()
            self.assertEqual(leg.state, "published", leg.problem)
            self.assertEqual(leg.library_state, "pending")
            with patch("library.management.commands.sync_track_file.sync_track_file", side_effect=OSError("analysis fault")):
                self.worker.tick()
            leg.refresh_from_db()
            self.assertEqual(leg.state, "published")
            self.assertIn("analysis fault", leg.problem)
            self.assertEqual(Track.objects.count(), 0)
            Leg.objects.filter(pk=leg.pk).update(due=timezone.now())

            def child(pause):
                update = self.worker.update

                def library_update(job, **values):
                    if values.get("library_state") == "registered":
                        pause(values["library_track_id"])
                    update(job, **values)

                self.worker.update = library_update
                self.worker.tick()

            with self.killed_at(child) as track_id:
                self.recover()
                track = Track.objects.get(pk=track_id)
                self.assertFalse(track.ready2air)
                # Explicit human approval after the Track became available
                # must not be reset by retry of the same immutable file.
                Track.objects.filter(pk=track.pk).update(ready2air=True)
                self.worker.tick()
                leg.refresh_from_db()
                track.refresh_from_db()
                self.assertEqual(leg.library_state, "registered", leg.problem)
                self.assertEqual(leg.library_track_id, track.pk)
                self.assertEqual(Track.objects.filter(filepath=track.filepath).count(), 1)
                self.assertTrue(track.ready2air)
        self.assertEqual(PlayEvent.objects.count(), initial_plays)
        self.assertFalse(AircheckSession.objects.exists())

    def test_filesystem_crossing_is_confined_to_the_hidden_candidate(self):
        # Inside the sandbox /tmp is a private tmpfs, and TMPDIR is a
        # separately mounted per-run directory. Neither exposes station files.
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="m2-cross-device-", dir="/tmp")))
        self.assertNotEqual(os.stat(tmp).st_dev, self.staging.binding.root_identity[1])
        destination = object.__new__(storage.PublicationStore)
        destination.binding = ScratchBinding(tmp, ".manual-aircheck-publish-v1")
        destination.lock, destination.job, destination.low = threading.Lock(), None, False
        self.addCleanup(destination.close)
        self.destination = self.staging.destination = destination
        self.authority = self.new_authority()
        self.worker = maintenance.Worker(self.authority, self.staging, self.destination)
        leg, _ = self.complete_recording()
        self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual(leg.state, "published", leg.problem)
        final = tmp / leg.publication["name"]
        prepared = Path(self.destination.binding.root) / leg.publication["candidate"]
        self.assertEqual(os.stat(final).st_ino, os.stat(prepared).st_ino)
        self.assertEqual(os.stat(final).st_dev, self.destination.binding.root_identity[1])
        self.worker.tick()
        self.assertFalse(prepared.exists())
        self.assertTrue(final.exists())

    def test_only_one_durable_start_wins_concurrent_admission(self):
        r = self.recorder()
        begin = threading.Barrier(3)
        results = []

        def command():
            begin.wait(3)
            try:
                results.append(r.command(str(uuid4()), "start"))
            finally:
                connections.close_all()

        threads = [threading.Thread(target=command) for _ in range(2)]
        for thread in threads:
            thread.start()
        begin.wait(3)
        for thread in threads:
            thread.join(4)
        self.assertEqual(len(results), 2)
        self.assertEqual(sum(reply["accepted"] for reply in results), 1)
        self.assertEqual(Recording.objects.filter(open=True).count(), 1)
        self.assertEqual(Receipt.objects.count(), 2)
        accepted = next(result for result in results if result["accepted"])
        self.assertTrue(r.command(str(uuid4()), "stop", accepted["recording_id"])["accepted"])
        wait_for(lambda: r.last if r.active is None else None)

    def test_real_process_death_after_continuation_transaction_cannot_duplicate_leg(self):
        def child(pause):
            r = self.recorder()
            first = r.command(str(uuid4()), "start")
            self.feed(tone(self.rate, self.rate, 730))
            r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
            wait_for(lambda: r.last if r.active is None else None)
            self.generation = str(uuid4())
            self.position = 0
            r.capture_event("generation_start", generation=self.generation, granted={"rate": self.rate})
            self.feed(tone(self.rate, self.rate // 2, 1100))
            resume = self.authority.continue_recording

            def resume_and_pause(manifest):
                assert resume(manifest)
                pause((first["recording_id"], manifest["recording_id"]))

            self.authority.continue_recording = resume_and_pause
            r.try_continuation()

        with self.killed_at(child) as (root_id, leg_id):
            self.recover()
            root = Recording.objects.get(pk=root_id)
            self.assertTrue(root.open)
            original = Leg.objects.get(pk=leg_id).manifest["interruption_before"]
            self.assertEqual(root.interruption["mono_ns"], original["mono_ns"])
            leg = Leg.objects.get(pk=leg_id)
            self.assertEqual((leg.ordinal, str(leg.predecessor_id)), (1, root_id))
            self.assertTrue((Path(self.staging.binding.root) / leg_id / "start.json").exists())
            self.resume_and_stop(root_id, leg_id, ordinal=2)
            self.assertEqual(list(root.legs.order_by("ordinal").values_list("ordinal", flat=True)), [0, 1, 2])

    def test_sync_failure_and_missing_source_keep_truthful_disposition(self):
        leg, _ = self.complete_recording()
        with patch.object(os, "fsync", side_effect=OSError("synchronization fault")):
            self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual(leg.state, "pending")
        self.assertIn("synchronization fault", leg.problem)
        self.assertFalse(list(self.destination_path.glob("*.flac")))
        source = Path(self.staging.binding.root) / str(leg.pk) / "source.flac"
        self.assertTrue(source.exists())
        source.unlink()
        Leg.objects.filter(pk=leg.pk).update(due=timezone.now())
        self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual(leg.state, "missing")

    def test_clean_parked_handoff_keeps_original_continuation_deadline(self):
        r = self.recorder()
        start = r.command(str(uuid4()), "start")
        self.feed(tone(self.rate, self.rate, 730))
        r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        wait_for(lambda: r.last if r.active is None else None)
        old = self.authority.waiting().interruption["mono_ns"]
        r.admission_fenced = True
        r.finish_orderly_shutdown()
        self.recover()
        self.assertEqual(self.authority.waiting().interruption["mono_ns"], old)
        r = self.recorder()
        r.try_continuation()
        leg = Leg.objects.get(pk=r.active.recording_id)
        self.assertEqual((leg.ordinal, str(leg.recording_id)), (1, start["recording_id"]))
        self.feed(tone(self.rate, self.rate // 2, 990))
        self.assertTrue(r.command(str(uuid4()), "stop", start["recording_id"])["accepted"])
        wait_for(lambda: r.last if r.active is None else None)

    def interrupted_and_parked(self):
        """A recording waiting for continuation whose recorder then exits without releasing it."""
        r = self.recorder()
        start = r.command(str(uuid4()), "start")
        self.feed(tone(self.rate, self.rate, 730))
        r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        wait_for(lambda: r.last if r.active is None else None)
        return start["recording_id"]

    def die_while_staging_a_continuation(self):
        """The recorder ends during the first sync of the continuation's start.json."""

        class RecorderGone(BaseException):
            pass

        native = os.fsync

        def die(fd):
            if os.readlink(f"/proc/self/fd/{fd}").endswith("start.json.pending"):
                raise RecorderGone
            native(fd)

        r = self.recorder()
        with patch.object(os, "fsync", side_effect=die), self.assertRaises(RecorderGone):
            r.try_continuation()
        r.active.stage.close()

    def stages(self):
        return {path.name for path in Path(self.staging.binding.root).iterdir() if path.is_dir()}

    def test_a_continuation_that_keeps_ending_the_recorder_is_given_up(self):
        root_id = self.interrupted_and_parked()
        self.recover()                                      # the first unclean restart is continued
        self.assertIsNotNone(self.authority.waiting())
        self.die_while_staging_a_continuation()
        reservation, = self.stages() - {root_id}
        path = Path(self.staging.binding.root) / reservation
        kept = sorted(entry.name for entry in path.iterdir())

        # Startup decides the intent without changing anything in staging.
        with patch.object(os, "unlink", side_effect=AssertionError("startup removed a file")), \
                patch.object(os, "rmdir", side_effect=AssertionError("startup removed a directory")):
            self.recover()
        root = Recording.objects.get(pk=root_id)
        self.assertEqual((root.open, root.cancelled["reason"]), (False, "continuation_repeated_restart"))
        self.assertEqual(sorted(entry.name for entry in path.iterdir()), kept)
        self.worker.inventory()                             # the unused reservation is listed, not removed
        self.assertEqual(list(ManualOrphanStage.objects.values_list("id", flat=True)), [reservation])
        self.worker.tick()
        leg = Leg.objects.get(pk=root_id)
        self.assertEqual((leg.state, leg.recovered), ("published", True), leg.problem)
        r = self.recorder()
        r.try_continuation()
        self.assertIsNone(r.active)
        # Ordinary recording works again.
        again = r.command(str(uuid4()), "start")
        self.assertTrue(again["accepted"], again)
        self.feed(tone(self.rate, self.rate, 880))
        self.assertTrue(r.command(str(uuid4()), "stop", again["recording_id"])["accepted"])
        self.assertEqual(wait_for(lambda: r.last if r.active is None else None)["state"], "staged")

    def test_an_orderly_or_later_restart_still_continues(self):
        root_id = self.interrupted_and_parked()
        stamp = restart.sample_clock(self.authority.boot_id)

        def later(minutes):
            return lambda: dict(restart.sample_clock(self.authority.boot_id),
                                mono_ns=time.monotonic_ns() + minutes * 60 * 10**9,
                                utc_ns=time.time_ns() + minutes * 60 * 10**9)

        self.recover()
        self.die_while_staging_a_continuation()
        self.recover(boot=stamp["boot_id"], clock=later(11))
        self.assertIsNotNone(self.authority.waiting(), "an exit after the spacing is a new fault")
        r = self.recorder()
        r.admission_fenced = True
        r.finish_orderly_shutdown()
        self.recover(boot=stamp["boot_id"], clock=later(12))
        self.assertIsNotNone(self.authority.waiting(), "a released recording is not an unclean exit")

    def test_explicit_cancel_is_durable_without_finishing_a_normal_handle(self):
        r = self.recorder(post=15)
        start = r.command(str(uuid4()), "start")
        self.feed(tone(self.rate, self.rate // 2, 730))
        command = str(uuid4())
        response = r.command(command, "cancel", start["recording_id"])
        self.assertTrue(response["accepted"])
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertFalse(root.open)
        self.assertEqual((root.cancelled["reason"], root.cancelled["command_id"]), ("operator_cancel", command))
        result = wait_for(lambda: r.last if r.active is None else None)
        self.assertEqual(result["post_roll_frames"], 0)
        self.assertEqual(Leg.objects.get(pk=start["leg_id"]).state, "recovery")

    @tag("private_manual_reference")
    def test_private_reference_permanent_remux_and_lossless_publication(self):
        from io import BytesIO
        import sys
        import wave

        from aircheck.manual import finalize

        fixture = sys.stdin.buffer.read(8_000_000)
        self.assertEqual(hashlib.sha256(fixture).hexdigest(),
                         "991a04240c7e8bb1a7c0be5353fc053506116357ecd4fd4e7e319ae61d1099be")
        expected_frames = 1984500
        with wave.open(BytesIO(fixture), "rb") as audio:
            self.assertEqual((audio.getframerate(), audio.getnchannels(), audio.getsampwidth(), audio.getnframes()),
                             (44100, 2, 2, expected_frames))
            data = audio.readframes(expected_frames)
        for preset in (Preset.HE_AAC_V2_64, Preset.FLAC):
            r = self.recorder(preset=preset)
            self.generation = str(uuid4())
            self.position = 0
            r.capture_event("generation_start", generation=self.generation, granted={"rate": self.rate})
            self.feed(data[:44100 * FRAME_BYTES])
            reply = r.command(str(uuid4()), "start")
            self.assertTrue(reply["accepted"], reply)
            for offset in range(44100 * FRAME_BYTES, len(data), 16384 * FRAME_BYTES):
                self.feed(data[offset:offset + 16384 * FRAME_BYTES])
            self.assertTrue(r.command(str(uuid4()), "stop", reply["recording_id"])["accepted"])
            terminal = wait_for(lambda: r.last if r.active is None else None)
            self.assertEqual(terminal["pcm_sha256"], hashlib.sha256(data).hexdigest())
            self.worker.tick()
            leg = Leg.objects.get(pk=reply["leg_id"])
            self.assertEqual(leg.state, "published", leg.problem)
            out = self.destination_path / leg.publication["name"]
            with out.open("rb") as file:
                frames, sha = finalize.decoded(file.fileno(), "mov" if preset is Preset.HE_AAC_V2_64 else "flac")
            self.assertEqual(frames, terminal["encoded_frames"])
            if preset is Preset.FLAC:
                self.assertEqual((frames, sha), (expected_frames, terminal["pcm_sha256"]))
            print("M2_REFERENCE", preset.value, frames, leg.publication["bytes"], leg.publication["sha256"], flush=True)
            self.worker.tick()

    def test_cleanup_retains_changed_stage_after_verified_publication(self):
        leg, _ = self.complete_recording()
        self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual(leg.state, "published", leg.problem)
        stage = Path(self.staging.binding.root) / str(leg.pk) / leg.manifest["source_file"]
        with stage.open("ab") as file:
            file.write(b"disputed-after-publication")
        self.worker.tick()
        leg.refresh_from_db()
        self.assertEqual(leg.state, "published")
        self.assertIn("source differs", leg.problem)
        self.assertTrue(stage.is_file())
        self.assertFalse(leg.publication.get("cleanup_complete", False))

    def resume_and_stop(self, root_id, predecessor, *, ordinal=1, requested_preset=Preset.FLAC):
        r = self.recorder(preset=requested_preset)
        r.try_continuation()
        self.assertIsNotNone(r.active, r.durable_status())
        successor = r.active.recording_id
        r.try_continuation()
        self.assertEqual(r.active.recording_id, successor)
        self.assertEqual(r.active.start_sample, r.active.first_sample)
        self.assertEqual(r.active.config.preset, Preset.FLAC)
        leg = Leg.objects.get(pk=successor)
        self.assertEqual((str(leg.recording_id), str(leg.predecessor_id), leg.ordinal), (root_id, predecessor, ordinal))
        self.assertEqual(leg.manifest["boot_id"], self.authority.boot_id)
        self.feed(tone(self.rate, self.rate, 880))
        self.assertTrue(r.command(str(uuid4()), "stop", root_id)["accepted"])
        result = wait_for(lambda: r.last if r.active is None else None)
        self.assertEqual(result["state"], "staged", result)
        print("M2_R1_CONTINUATION", ordinal, leg.manifest["interruption_before"]["age_basis"],
              result["encoded_frames"], flush=True)

    def test_real_database_unavailability_during_stop_leaves_negative_witness(self):
        command = str(uuid4())

        def child(pause):
            r = self.recorder()
            start = r.command(str(uuid4()), "start")
            self.feed(tone(self.rate, self.rate, 730))
            wait_for(lambda: r.active and r.active.first_output_ns)
            connections.close_all()
            connection.settings_dict["HOST"] = str(self.destination_path / "absent-pg-socket")
            result = r.command(command, "stop", start["recording_id"])
            assert not result["accepted"] and result["uncertain"], result
            pause(start["recording_id"])

        with self.killed_at(child) as root_id:
            self.assertTrue(Recording.objects.get(pk=root_id).open)
            self.assertFalse(Receipt.objects.filter(pk=command).exists())
            marker = self.staging.cancellation(root_id)
            self.assertEqual((marker["root_id"], marker["reason"], marker["evidence"]["command_id"]),
                             (root_id, "operator_stop", command))
            self.recover()
            root = Recording.objects.get(pk=root_id)
            self.assertFalse(root.open)
            self.assertEqual(root.cancelled["reason"], "continuation_cancelled_by_witness")
            self.assertFalse(Receipt.objects.filter(pk=command).exists())
            self.assertEqual(root.legs.count(), 1)
            print("M2_R1_CANCELLATION", marker["reason"], root.cancelled["reason"], flush=True)

    def test_torn_negative_witness_withholds_an_otherwise_recent_restart(self):
        def child(pause):
            r = self.recorder()
            start = r.command(str(uuid4()), "start")
            self.feed(tone(self.rate, self.rate, 730))
            root_id = start["recording_id"]
            staged = Path(self.staging.binding.root) / root_id / "checkpoint.json"
            wait_for(staged.is_file)
            marker = staged.parent.parent / f".cancel-{root_id}.json"
            with marker.open("wb") as file:
                file.write(b'{"schema":1,')
                file.flush()
                os.fsync(file.fileno())
            pause(root_id)

        with self.killed_at(child) as root_id:
            self.recover()
            root = Recording.objects.get(pk=root_id)
            self.assertFalse(root.open)
            self.assertEqual(root.cancelled["reason"], "continuation_cancellation_uncertain")
            self.assertIn("torn", root.cancelled["problem"])
            self.assertEqual(root.legs.count(), 1)

    def test_database_stop_remains_authoritative_if_storage_witness_cannot_write(self):
        r = self.recorder()
        start = r.command(str(uuid4()), "start")
        self.feed(tone(self.rate, self.rate, 880))
        command = str(uuid4())
        with patch.object(self.staging, "record_cancellation", side_effect=OSError("witness offline")):
            self.assertTrue(r.command(command, "stop", start["recording_id"])["accepted"])
        wait_for(lambda: r.last if r.active is None else None)
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertEqual(root.cancelled["command_id"], command)
        self.assertTrue(Receipt.objects.get(pk=command).response["accepted"])
        self.assertIsNone(self.staging.cancellation(root.pk))
        self.recover()
        self.assertFalse(Recording.objects.get(pk=root.pk).open)

    def test_cross_boot_continuation_requires_recent_synchronized_utc(self):
        # r0155: an unsynchronized clock shortly after boot is waited for, then refused.
        for case, reason in (("recent", None), ("expired", "continuation_expired"),
                             ("unsynchronized", restart.CLOCK_PENDING),
                             ("inconsistent_boot", "continuation_clock_uncertain")):
            with self.subTest(case=case):
                def child(pause):
                    old_boot = self.authority.boot_id

                    def trusted_clock():
                        witness = restart.sample_clock(old_boot)
                        return dict(witness, utc_verified=True, sync_utc_ns=witness["boot_utc_ns"] + 1)

                    self.authority.clock = trusted_clock
                    r = self.recorder()
                    start = r.command(str(uuid4()), "start")
                    self.feed(tone(self.rate, self.rate, 730))
                    stage = Path(self.staging.binding.root) / start["recording_id"] / "checkpoint.json"
                    wait_for(stage.is_file)
                    pause(start["recording_id"])

                with self.killed_at(child) as root_id:
                    leg = Leg.objects.get(pk=root_id)
                    with self.staging.existing(leg.manifest) as stage:
                        old_clock = stage.read("checkpoint.json")["restart_clock"]
                    new_boot = str(uuid4())
                    timestamp = old_clock["utc_ns"] + (1810 if case == "expired" else 75) * 10**9
                    reboot_time = (old_clock["utc_ns"] - 1 if case == "inconsistent_boot" else timestamp - 30 * 10**9)
                    now = {"boot_id": new_boot, "utc_ns": timestamp, "mono_ns": 30 * 10**9,
                           "boot_utc_ns": reboot_time, "utc_verified": case != "unsynchronized"}
                    self.recover(boot=new_boot, clock=lambda: now)
                    root = Recording.objects.get(pk=root_id)
                    print("M2_R1_BOOT", case, root.state, root.cancelled.get("reason"), flush=True)
                    if reason == restart.CLOCK_PENDING:
                        self.assertEqual((root.open, root.state, root.legs.count()), (True, "waiting", 1))
                        # Still unverified when the wait ends: refused as before r0155.
                        now.update(mono_ns=restart.CLOCK_WAIT_NS, utc_ns=reboot_time + restart.CLOCK_WAIT_NS)
                        self.assertEqual(self.authority.expire(root.pk), "continuation_clock_uncertain")
                        root.refresh_from_db()
                        reason = "continuation_clock_uncertain"
                    if reason:
                        self.assertFalse(root.open)
                        self.assertEqual(root.cancelled["reason"], reason)
                        self.assertEqual(root.legs.count(), 1)
                    else:
                        self.assertTrue(root.open)
                        self.assertEqual(root.interruption["boot_id"], old_clock["boot_id"])
                        self.capture_clock = now
                        self.resume_and_stop(root_id, root_id)

    def test_repeated_restart_does_not_extend_the_admission_deadline(self):
        def child(pause):
            r = self.recorder()
            start = self.authority.start

            def stop_before_launch(*args):
                reply = start(*args)
                pause(reply["recording_id"])

            self.authority.start = stop_before_launch
            r.command(str(uuid4()), "start")

        with self.killed_at(child) as root_id:
            leg = Leg.objects.get(pk=root_id)
            anchor = leg.manifest["restart_admission_clock"]
            for minutes in (1, 13, 31):
                now = dict(anchor, mono_ns=anchor["mono_ns"] + minutes * 60 * 10**9,
                           utc_ns=anchor["utc_ns"] + minutes * 60 * 10**9)
                self.recover(boot=anchor["boot_id"], clock=lambda: now)
                root = Recording.objects.get(pk=root_id)
                self.assertEqual(root.open, minutes < 30)
                self.assertEqual(root.interruption["mono_ns"], anchor["mono_ns"])
                self.assertEqual(root.legs.count(), 1)
            self.assertEqual(root.cancelled["reason"], "continuation_expired")

    def test_same_boot_clock_step_prevents_continuation(self):
        stamp = restart.sample_clock(self.authority.boot_id)
        later = dict(stamp, utc_ns=stamp["utc_ns"] + 70 * 10**9, mono_ns=stamp["mono_ns"] + 30 * 10**9)
        self.assertEqual(restart.timing_refusal(stamp, later), "continuation_clock_uncertain")

    def test_supervisor_failure_does_not_cancel_a_healthy_durable_root(self):
        r = self.recorder()
        start = r.command(str(uuid4()), "start")
        self.feed(tone(self.rate, self.rate, 730))
        wait_for(lambda: r.active and r.active.first_output_ns)
        worker = Mock(pcm_release=("closed", time.monotonic_ns(), None))
        worker.is_alive.return_value = False
        r.capture = worker
        report = r.shutdown("isolated essential worker failure")
        worker.stop.assert_called_once_with(capture.WORKER_UNHEALTHY)
        self.assertEqual(report["pcm_close_result"], "closed")
        wait_for(lambda: r.last if r.active is None else None)
        root = Recording.objects.get(pk=start["recording_id"])
        self.assertTrue(root.open)
        self.assertEqual(root.interruption["reason"], capture.WORKER_UNHEALTHY)
        self.assertIsNone(self.staging.cancellation(root.pk))
        self.recover()
        self.resume_and_stop(start["recording_id"], start["leg_id"])

    def test_no_acknowledgement_when_postgres_and_negative_witness_both_fail(self):
        r = self.recorder()
        root_id = r.command(str(uuid4()), "start")["recording_id"]
        self.feed(tone(self.rate, self.rate, 730))
        command = str(uuid4())
        with (patch.object(self.authority, "lookup", side_effect=DatabaseError("postgres unreachable")),
              patch.object(self.authority, "source_closed", side_effect=DatabaseError("postgres unreachable")),
              patch.object(self.staging, "record_cancellation", side_effect=OSError("witness inaccessible"))):
            reply = r.command(command, "stop", root_id)
            self.assertTrue(reply["uncertain"])
            self.assertFalse(reply["accepted"])
            wait_for(lambda: r.last if r.active is None else None)
        self.assertIn("witness inaccessible", r.status()["cancellation_witness_issue"])
        self.assertFalse(Receipt.objects.filter(pk=command).exists())
        self.assertIsNone(self.staging.cancellation(root_id))
        self.assertTrue(Recording.objects.get(pk=root_id).open)

    def test_systemd_time_service_can_own_the_clock_marker(self):
        marker = Mock(st_mode=stat.S_IFREG | 0o644, st_uid=997, st_mtime_ns=time.time_ns() - 10**9)
        with (patch.object(restart, "os", wraps=os) as clock_os,
              patch.object(restart, "trusted_sync_uids", return_value=frozenset({0, 997}))):
            clock_os.stat.return_value = marker
            self.assertTrue(restart.sample_clock(self.authority.boot_id)["utc_verified"])
            marker.st_uid = 1000
            self.assertFalse(restart.sample_clock(self.authority.boot_id)["utc_verified"])
            marker.st_uid, marker.st_mode = 997, stat.S_IFREG | 0o664
            self.assertFalse(restart.sample_clock(self.authority.boot_id)["utc_verified"])
