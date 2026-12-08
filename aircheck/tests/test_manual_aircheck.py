"""M1 deterministic acceptance and real offline codecs, without opening ALSA."""
from array import array
from dataclasses import replace
import errno
import hashlib
import json
from types import SimpleNamespace
import math
import os
from pathlib import Path
import resource
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase

from aircheck.manual import capture, encoder, protocol, restart, runtime, source, storage
from aircheck.manual.config import Config, FRAME_BYTES, Preset
from aircheck.manual.pcm import Ring
from aircheck.manual.recorder import CAPTURE_CLOSE_WAIT, Recorder, boot_identity


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(0.005)
    raise AssertionError("manual recorder did not reach expected state")


class FixtureStages:
    """Test-only disposable writable root. Production mount checks are separate."""
    def __init__(self, path):
        self.path = Path(path)

    def check(self):
        pass

    def open_recording(self, recording_id, extension, growth):
        path = self.path / recording_id
        path.mkdir()
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        return storage.Stage(fd, extension, self.check)

    def discard(self, recording_id, stage, notes=()):
        root = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            storage.discard_reservation(root, recording_id, stage, notes)
        finally:
            os.close(root)


class CollectPCM:
    def __init__(self, plan, stage, session):
        self.session = session
        self.input_bytes = 0
        self.input_sha = hashlib.sha256()
        self.exit_code = 0
        self.stderr = b""

    def run(self):
        while True:
            if self.session.aborted:
                raise encoder.EncoderError(self.session.aborted)
            data, done = self.session.input_block()
            if data:
                if not self.input_bytes:
                    self.session.first_packet()
                self.input_bytes += len(data)
                self.input_sha.update(data)
            elif done:
                if not self.input_bytes:
                    raise encoder.EncoderError("recording contains no accepted program frames")
                return {}
            else:
                time.sleep(0.005)


class FixtureAuthority:
    """Lightweight stand-in for M1 PCM and worker tests without PostgreSQL."""

    def __init__(self):
        self.receipts = {}
        self.active = None
        self.boot_id = boot_identity()

    def clock(self):
        return restart.sample_clock(self.boot_id)

    def witness_cancellation(self, reason, *, target=None, evidence=None, fallback=None):
        return self.active is not None and target in (None, self.active)

    def lookup(self, command, action, target, actor, parameters=None, control=None):
        return self.receipts.get(command)

    def refuse(self, command, action, target, actor, arrival, reason):
        reply = {"accepted": False, "reason": reason, "command_id": command}
        self.receipts[command] = reply
        return reply

    def start(self, command, actor, arrival, manifest):
        self.active = manifest["recording_id"]
        reply = {"accepted": True, "recording_id": self.active, "leg_id": self.active, "command_id": command,
                 "acceptance_ns": time.monotonic_ns() - arrival["mono_ns"]}
        self.receipts[command] = reply
        return reply

    def opening_authority(self, target):
        return "local-service-account" if target == self.active else None

    def stop(self, command, target, actor, arrival, evidence, *, action="stop", effects=None):
        if target != self.active:
            return self.refuse(command, action, target, actor, arrival, "manual_recording_is_not_active")
        if effects is not None:
            # Corrections D7: a signed user command's witness and cut run inside the authority's decision. This
            # in-memory double has no ownership records; the real decision is tested against PostgreSQL.
            effects(SimpleNamespace(pk=target, authority=actor))
        self.active = None
        reply = {"accepted": True, "recording_id": target, "command_id": command,
                 "acceptance_ns": time.monotonic_ns() - arrival["mono_ns"]}
        self.receipts[command] = reply
        return reply

    def source_closed(self, leg, result, interruption):
        if not interruption and self.active == leg:
            self.active = None

    def cancel(self, reason):
        self.active = None

    def status(self, focus_root=None):
        return {"intent": None}


class RecorderFixture(SimpleTestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="m1-manual-"))
        self.stages = FixtureStages(self.tmp)
        self.plan = Mock(extension="flac")
        self.plan.identity.return_value = {"fixture": True}

    def setup_recorder(self, config, *, real=False, prepare=None, pump=None):
        self.rate = config.rate
        self.recorder = Recorder(config, {"pcm": "fixture"}, self.stages, FixtureAuthority(),
                                 prepare=prepare or (encoder.prepare if real else lambda c: self.plan),
                                 pump=pump or (encoder.Pump if real else CollectPCM))
        self.generation = str(uuid4())
        self.position = 0
        self.recorder.capture_event("generation_start", generation=self.generation, granted={"rate": self.rate})
        self.addCleanup(self.finish_worker, self.recorder)

    def finish_worker(self, recorder):
        with recorder.lock:
            active = recorder.active
            if active:
                active.fail_input("test cleanup")
        if active:
            active.thread.join(3)

    def pcm(self, data):
        frames = len(data) // FRAME_BYTES
        anchor = {"htstamp_ns": time.monotonic_ns(), "sample": self.position + frames}
        self.recorder.put_nowait(capture.Chunk(self.generation, self.position, frames, data, anchor))
        self.position += frames

    def start(self, command_id=None):
        return self.recorder.command(command_id or str(uuid4()), "start")

    def stop(self, recording_id, command_id=None):
        return self.recorder.command(command_id or str(uuid4()), "stop", recording_id)

    def complete(self):
        return wait_for(lambda: self.recorder.last if self.recorder.active is None else None)


class RingTests(SimpleTestCase):
    def test_wrap_reconfigure_generation_and_complete_stereo_frames(self):
        ring = Ring(4)
        for first, data in ((0, b"aaaabbbbcccc"), (3, b"ddddeeeeffff")):
            ring.append("g", first, 3, data)
        start, data = ring.snapshot(4)
        self.assertEqual((start, b"".join(data)), (2, b"ccccddddeeeeffff"))
        ring.resize(2)
        self.assertEqual((ring.frames, ring.end), (2, 6))
        with self.assertRaisesRegex(ValueError, "contiguous"):
            ring.append("g", 8, 1, b"oops")
        with self.assertRaisesRegex(ValueError, "frame count"):
            ring.append("g", 6, 1, b"xx")
        ring.append("next", 0, 1, b"new!")
        self.assertEqual(ring.snapshot(3), (0, (b"new!",)))
        ring.resize(0)
        ring.append("next", 1, 1, b"new!")
        self.assertEqual(ring.snapshot(1), (2, ()))

    def test_idle_payload_is_bounded_after_many_wraps(self):
        ring = Ring(48_000 * 15)
        for step in range(4000):
            ring.append("native", step * 16384, 16384, bytes(16384 * FRAME_BYTES))
        self.assertEqual(ring.frames, 720000)
        self.assertEqual(sum(map(len, ring.blocks)), 2_880_000)
        self.assertEqual(ring.end, 65_536_000)


class LifecycleTests(RecorderFixture):
    def test_delayed_start_exact_pre_live_and_partial_postroll(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        class Delayed(CollectPCM):
            def run(self):
                if not gate.wait(2):
                    raise encoder.EncoderError("test delayed encoder timed out")
                return super().run()

        rate = 44100
        self.setup_recorder(Config(rate), pump=Delayed)
        prior = b"aaaabbbb" * 100    # less than the five-second requested pre-roll
        self.pcm(prior)
        command = str(uuid4())
        start = self.start(command)
        target = start["recording_id"]
        self.assertEqual(start, self.start(command))
        self.assertEqual(self.recorder.status()["state"], "starting")
        self.assertEqual(self.start()["reason"], "manual_recording_busy")
        live = b"CCCC" * 100
        self.pcm(live)
        stop_id = str(uuid4())
        stop = self.stop(target, stop_id)
        self.assertEqual(stop, self.stop(target, stop_id))
        self.assertFalse(self.recorder.status()["intent_active"])
        self.assertEqual(self.recorder.status()["state"], "post_roll")
        self.assertEqual(self.start()["reason"], "manual_recording_busy")
        post = b"DDDD" * (rate * 5)
        for offset in range(0, len(post), 16384 * 4):
            self.pcm(post[offset:offset + 16384 * 4] + (b"XXXX" if offset + 16384 * 4 >= len(post) else b""))
            gate.set()
            time.sleep(.006)
        result = self.complete()
        self.assertEqual(result["state"], "staged", result)
        self.assertEqual(result["pcm_sha256"], hashlib.sha256(prior + live + post).hexdigest())
        self.assertEqual((result["pre_roll_frames"], result["post_roll_frames"]), (200, rate * 5))
        self.assertEqual(result["accepted_end_sample"], 300 + rate * 5)
        self.assertFalse(self.stop(target)["accepted"])

    def test_preset_and_handles_frozen_and_max_postroll(self):
        rate = 48000
        self.setup_recorder(Config(rate, Preset.FLAC, pre_roll=0, post_roll=15))
        self.pcm(b"pppp" * 120)
        first = self.start()["recording_id"]
        self.recorder.configure(Config(rate, Preset.MP3_320, pre_roll=15, post_roll=0))
        self.pcm(b"aaaa" * 64)
        self.assertTrue(self.stop(first)["accepted"])
        for _ in range(60):
            self.pcm(b"bbbb" * 12000)
            time.sleep(.006)
        result = self.complete()
        self.assertEqual(result["post_roll_frames"], rate * 15)
        self.assertEqual(result["pre_roll_frames"], 0)
        self.assertEqual(result["state"], "staged", result)
        manifest = json.loads((Path(self.tmp) / first / "start.json").read_text())
        self.assertEqual(manifest["configuration"]["preset"], "flac")
        second = self.start()["recording_id"]
        self.assertFalse(self.stop(first)["accepted"])
        self.assertTrue(self.stop(second)["accepted"])
        result = self.complete()
        self.assertEqual(result["pre_roll_frames"], rate * 15)
        self.assertEqual(result["post_roll_frames"], 0)
        manifest = json.loads((Path(self.tmp) / second / "start.json").read_text())
        self.assertEqual(manifest["configuration"]["preset"], "mp3-320")

    def test_immediate_stop_without_program_is_truthful_and_leaves_staging(self):
        self.setup_recorder(Config(48000, pre_roll=0, post_roll=0))
        self.pcm(b"\0" * 4)
        recording = self.start()["recording_id"]
        self.assertTrue(self.stop(recording)["accepted"])
        self.assertEqual(self.complete()["state"], "failed")
        self.assertTrue((Path(self.tmp) / recording / "source.flac").exists())

    def test_restart_generation_and_cancel_parked_continuation(self):
        self.setup_recorder(Config(44100, post_roll=0))
        self.pcm(b"ssss" * 360)
        first = self.start()["recording_id"]
        self.recorder.end_capture(capture.GenerationEnd(self.generation, self.position, "source_lost", {}))
        prior = self.complete()
        self.assertTrue(prior["continuation_eligible"])
        self.assertEqual(prior["state"], "interrupted")
        self.assertTrue(self.stop(first)["accepted"])
        self.assertFalse(self.recorder.last["continuation_eligible"])
        self.generation = str(uuid4())
        self.position = 0
        self.recorder.capture_event("generation_start", generation=self.generation)
        self.pcm(b"nnnn" * 22)
        later = self.start()["recording_id"]
        self.stop(later)
        result = self.complete()
        self.assertEqual(result["pcm_sha256"], hashlib.sha256(b"nnnn" * 22).hexdigest())
        self.assertEqual(result["pre_roll_frames"], 22)

    def test_source_loss_during_startup_and_postroll_does_not_borrow_new_generation_pcm(self):
        for stop_first in (False, True):
            with self.subTest(stop_first=stop_first):
                self.setup_recorder(Config(44100))
                self.pcm(b"abcd" * 400)
                target = self.start()["recording_id"]
                if stop_first:
                    self.stop(target)
                self.pcm(b"efgh" * 700)
                self.recorder.end_capture(capture.GenerationEnd(self.generation, self.position, "source_lost", {}))
                result = self.complete()
                self.assertEqual(result["state"], "interrupted")
                self.assertEqual(result["continuation_eligible"], not stop_first)
                self.assertEqual(result["input_bytes"], 1100 * 4)
                self.assertEqual(self.recorder.status()["ring_frames"], 0)

    def test_command_socket_routes_manual_namespace_and_refuses_conflicting_use(self):
        self.setup_recorder(Config(48000, post_roll=0))
        self.pcm(b"xxxx" * 300)
        path = Path(self.tmp) / "runtime"
        path.mkdir(mode=0o700)
        with runtime.lease(path) as pathname, runtime.Control(pathname, self.recorder) as control:
            with self.assertRaises(BlockingIOError):
                with runtime.lease(path):
                    self.fail("a duplicate service obtained the same lease")
            for obj in ({"action": "status"}, protocol.signed_command("start", uuid4(), None, "user:1")):
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(str(pathname))
                    client.sendall(json.dumps(obj).encode() + b"\n")
                    control.handle_request()
                    answer = json.loads(client.recv(65536))
                if obj.get("action") == "status":
                    self.assertEqual(answer["namespace"], "manual-aircheck")
                else:
                    self.assertTrue(answer["accepted"])


class FailureTests(RecorderFixture):
    def test_invalid_config_missing_encoder_and_missing_stage_refuse_start(self):
        for kwargs in ({"rate": 32000}, {"preset": "aac"}, {"pre_roll": True}, {"post_roll": 16}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                Config(**({"rate": 44100} | kwargs))
        with patch.object(encoder, "FDKAAC", ("/nonexistent/fdkaac",)):
            self.setup_recorder(Config(44100), real=True)
        self.pcm(b"x" * 4)
        self.assertIn("stock fdkaac", self.start()["reason"])
        self.assertEqual(self.recorder.status()["state"], "unavailable")
        self.assertFalse(list(Path(self.tmp).iterdir()))
        self.setup_recorder(Config(44100))
        self.pcm(b"x" * 4)
        with patch.object(self.stages, "open_recording", side_effect=FileNotFoundError("staging unavailable")):
            self.assertIn("staging unavailable", self.start()["reason"])
        with self.assertRaises(OSError):
            storage.Staging(Path(self.tmp) / "does-not-exist", "test-device")
        with self.assertRaisesRegex(OSError, "is under /run"):
            storage.Staging("/run", "test-device")

    def test_short_write_and_failed_write_preserve_prefix(self):
        stage = self.stages.open_recording("failed", "flac", 0)
        self.addCleanup(stage.close)
        native_write = os.write

        def short_write(fd, data):
            return native_write(fd, data[:2])

        with patch.object(storage.os, "write", side_effect=short_write) as writes:
            stage.append(b"abcde")
        self.assertEqual(writes.call_count, 3)
        with patch.object(storage.os, "write", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                stage.append(b"rejected")
            with self.assertRaises(OSError):
                stage.note("result.json", {"state": "staged"})
        self.assertEqual((Path(self.tmp) / "failed" / "source.flac").read_bytes(), b"abcde")
        self.assertFalse((Path(self.tmp) / "failed" / "result.json").exists())
        self.assertTrue((Path(self.tmp) / "failed" / "result.json.pending").exists())

    def test_reserve_growth_hysteresis_and_cancellation_preserve_source(self):
        mount = object.__new__(storage.Staging)
        mount.binding, mount.latched = Mock(), False
        mount.binding.free.return_value = storage.RESERVE_BYTES
        with self.assertRaisesRegex(OSError, "reserve low"):
            mount.check(1, starting=True)
        mount.binding.free.return_value += storage.HYSTERESIS_BYTES
        with self.assertRaisesRegex(OSError, "reserve low"):
            mount.check(1, starting=True)
        mount.binding.free.return_value += 1
        mount.check(1, starting=True)
        self.assertFalse(mount.latched)
        self.setup_recorder(Config(44100))
        self.pcm(b"abcd")
        accepted = self.start()
        with patch.object(self.stages, "check", side_effect=OSError("reserve low")):
            self.recorder.check_storage()
        result = self.complete()
        self.assertEqual((result["state"], result["reason"]), ("failed", "storage_unavailable"))
        self.assertFalse(result["continuation_eligible"])
        self.assertTrue((Path(self.tmp) / accepted["recording_id"] / "source.flac").exists())

    def test_live_queue_limit_and_malformed_pcm_fail_without_staging_success(self):
        for overflow in (True, False):
            with self.subTest(overflow=overflow):
                release = threading.Event()

                class Paused(CollectPCM):
                    def run(self):
                        release.wait(2)
                        return super().run()

                self.setup_recorder(Config(44100), pump=Paused)
                self.pcm(b"abcd")
                self.assertTrue(self.start()["accepted"])
                try:
                    if overflow:
                        for _ in range(6):
                            self.pcm(b"abcd" * self.rate)
                    else:
                        self.recorder.put_nowait(capture.Chunk(self.generation, 1, 1, b"abc", {}))
                finally:
                    release.set()
                result = self.complete()
                self.assertEqual(result["state"], "failed")
                self.assertEqual(result["error"], "capture_queue_overflow" if overflow else "invalid_capture_pcm")
                self.assertLessEqual(result["queue_high_water_frames"], self.rate * 5)

    def test_encoder_exec_failure_and_real_pipe_failures(self):
        config = Config(44100, Preset.FLAC, pre_roll=1, post_roll=0)
        bad = Mock(path="/nonexistent/manual-encoder", sha256="test", version="test")
        python = encoder.inspect_executable(sys.executable, ["--version"], "Python ")
        fixtures = (
            (bad, (), "No such file", None),
            (python, ("-c", "import sys; sys.exit(19)"), "encoder", 19),
            (python, ("-c", "import os,time; os.close(0); time.sleep(4)"), "Broken pipe", -9),
            (python, ("-c", "import time; time.sleep(4)"), "stopped making progress", -9),
            (python, ("-c", "import sys; sys.stdin.buffer.read()"), "without timely encoded output", -9),
        )
        for exe, args, message, exit_code in fixtures:
            with self.subTest(message=message):
                plan = encoder.Plan(Preset.FLAC, config.rate, exe, args, "flac", "flac", None)
                with patch.object(encoder, "TRANSPORT_TIMEOUT", .25):
                    self.setup_recorder(config, real=True, prepare=lambda c: plan)
                    self.pcm(b"abcd" * config.rate)
                    target = self.start()["recording_id"]
                    result = self.complete()
                self.assertEqual(result["state"], "failed", result)
                self.assertIn(message, result["error"])
                self.assertEqual(result["encoder_exit"], exit_code)
                self.assertTrue((Path(self.tmp) / target / "source.flac").exists())

    def test_incomplete_codec_output_is_preserved_but_never_staged_as_healthy(self):
        python = encoder.inspect_executable(sys.executable, ["--version"], "Python ")
        script = "import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b'fLa')"
        plan = encoder.Plan(Preset.FLAC, 44100, python, ("-c", script), "flac", "flac", None)
        self.setup_recorder(Config(44100, Preset.FLAC, pre_roll=1, post_roll=0), real=True,
                            prepare=lambda c: plan)
        self.pcm(b"abcd" * 20000)
        target = self.start()["recording_id"]
        self.stop(target)
        result = self.complete()
        self.assertEqual((result["state"], result["encoder_exit"], result["encoded_bytes"]), ("failed", 0, 0))
        self.assertEqual((Path(self.tmp) / target / "source.flac").read_bytes(), b"fLa")

    def test_source_loss_withholds_last_read_and_capture_owner_closes(self):
        self.setup_recorder(Config(44100))
        station = source.CaptureSource("airtap", "fixture", 1, "Loopback", 1, 0, 44100)
        good = dict(state="RUNNING", format="FLOAT_LE", rate=44100, channels=2, owner_pid=12,
                    owner_start_ticks=15, trigger_time="1.2", period_size=1024, buffer_size=8192, access="RW")
        slave = dict(good)
        observe = Mock(side_effect=[{"producer": good, "slave": slave}, {"producer": good, "slave": slave},
                                    {"producer": {"state": "closed"}}])
        pcm = Mock(geometry_matches=True, granted={"rate": 44100}, opened_ns=time.monotonic_ns())
        pcm.wait.return_value = True
        pcm.read_into.return_value = (b"abcd", 1)
        pcm.status.return_value = {"htstamp_ns": 0, "avail": 0, "delay": 0}
        owners, ends = [], []
        pcm.close.side_effect = lambda: (owners.append(threading.get_ident()) or time.monotonic_ns())

        def ended(end):
            ends.append(end)
            self.recorder.end_capture(end)
            worker.stop()

        worker = capture.CaptureThread(station, self.recorder, self.recorder.capture_event,
                                       pcm_factory=Mock(return_value=pcm), observe=observe, terminal=ended)
        self.recorder.capture = worker
        worker.start()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(owners, [worker.ident])
        self.assertEqual((ends[0].reason, ends[0].frames), (capture.SOURCE_LOST, 0))
        self.assertEqual(ends[0].detail["withheld_unverified_frames"], 1)
        self.assertEqual(self.recorder.status()["ring_frames"], 0)

    def test_exact_capture_closure_status_on_essential_worker_failure(self):
        self.setup_recorder(Config(44100))
        self.pcm(b"abcd")
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                worker = Mock(progress_ns=0, pcm_release=("open", None, None))
                worker.is_alive.return_value = True

                def join(timeout):
                    self.assertEqual(timeout, CAPTURE_CLOSE_WAIT)
                    self.assertFalse(self.recorder.status()["ready"])
                    if not blocked:
                        worker.is_alive.return_value = False
                        worker.pcm_release = ("closed", time.monotonic_ns(), None)

                worker.join.side_effect = join
                self.recorder.capture = worker
                problem = self.recorder.worker_fault()
                report = self.recorder.shutdown(problem)
                worker.stop.assert_called_once_with(capture.WORKER_UNHEALTHY)
                self.assertEqual(report["pcm_close_result"], "close_unverified_at_deadline" if blocked else "closed")

    def test_service_terminates_owned_encoder_when_orderly_shutdown_times_out(self):
        recorder = Mock()
        recorder.shutdown.return_value = {"capture_thread_alive": False, "pcm_close_result": "closed"}
        recorder.active.thread.is_alive.return_value = True
        stopped = Mock()
        stopped.wait.return_value = True
        with (patch.object(runtime.threading, "Event", return_value=stopped),
              patch.object(runtime.threading, "Thread"), patch.object(runtime.capture, "CaptureThread"),
              patch.object(runtime.signal, "signal"), patch.object(runtime, "Control"),
              self.assertRaisesRegex(runtime.ManualServiceError, "encoder did not stop in time")):
            runtime.run(recorder, Mock(), self.tmp)
        recorder.active.thread.join.assert_called_once_with(runtime.encoder_shutdown_limit())
        recorder.active.kill_child.assert_called_once_with()


def tone(rate, frames, frequency):
    pcm = array("h")
    for i in range(frames):
        angle = 2 * math.pi * frequency * i / rate
        pcm.extend((int(11000 * math.sin(angle)), int(9000 * math.sin(angle + .32))))
    return pcm.tobytes()


def energy(samples, frequency, rate):
    count = len(samples)
    angle = 2 * math.pi * frequency / rate
    a = sum(value * math.sin(i * angle) for i, value in enumerate(samples))
    b = sum(value * math.cos(i * angle) for i, value in enumerate(samples))
    return (a * a + b * b) / max(1, count * sum(value * value for value in samples))


class RealEncoderTests(RecorderFixture):
    def decode(self, path):
        args = ["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1",
                "-err_detect", "explode", "-i", str(path), "-c:a", "pcm_s16le", "-f", "s16le", "-"]
        return subprocess.run(args, capture_output=True, check=True, timeout=10).stdout

    def one_recording(self, rate, preset, runs, *, extra_report=False):
        self.setup_recorder(Config(rate, preset, pre_roll=1, post_roll=1), real=True)
        chunks = tuple(tone(rate, rate, frequency) for frequency in (440, 730, 1150))
        measurements = []
        for repeat in range(runs):
            self.pcm(chunks[0])
            accepted = self.start()
            self.assertTrue(accepted["accepted"], accepted)
            target = accepted["recording_id"]
            self.pcm(chunks[1])
            stop = self.stop(target)
            self.assertTrue(stop["accepted"])
            process = self.recorder.active
            self.pcm(chunks[2])
            rss = 0

            def terminal():
                nonlocal rss
                try:
                    for line in Path(f"/proc/{process.process.pid}/status").read_text().splitlines():
                        if line.startswith("VmHWM:"):
                            rss = max(rss, int(line.split()[1]))
                except (FileNotFoundError, AttributeError, ProcessLookupError):
                    pass
                return self.recorder.last if self.recorder.active is None else None

            result = wait_for(terminal)
            self.assertEqual((result["state"], result["encoder_exit"]), ("staged", 0), result)
            self.assertEqual(result["input_bytes"], 3 * rate * FRAME_BYTES)
            self.assertEqual(result["pcm_sha256"], hashlib.sha256(b"".join(chunks)).hexdigest())
            stage = Path(self.tmp) / target
            manifest = json.loads((stage / "start.json").read_text())
            path = stage / manifest["source_file"]
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), result["source_sha256"])
            self.assertEqual(path.stat().st_size, result["encoded_bytes"])
            decoded = self.decode(path)
            self.assertEqual(len(decoded) // FRAME_BYTES, result["encoded_frames"])
            if preset is Preset.FLAC:
                self.assertEqual(decoded, b"".join(chunks))
            else:
                pcm = array("h", decoded)
                for i, expected in enumerate((440, 730, 1150)):
                    at = int((i + .43) * rate)
                    length = rate // 8
                    window = pcm[at * 2:(at + length) * 2:2]
                    self.assertGreater(energy(window, expected, rate), .40)
            if extra_report and path.suffix == ".adts" and repeat == 0:
                m4a = stage / "offline-verification.m4a"
                subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-xerror", "-threads", "1",
                                "-f", "aac", "-i", str(path), "-c:a", "copy", "-bsf:a", "aac_adtstoasc", str(m4a)],
                               capture_output=True, check=True, timeout=10)
                self.assertEqual(self.decode(m4a), decoded)
            measurements.append({"preset": preset.value, "rate": rate, "run": repeat + 1,
                                 "start_accept_ms": accepted["acceptance_ns"] / 1e6,
                                 "stop_accept_ms": stop["acceptance_ns"] / 1e6,
                                 "first_output_ms": (result["first_output_mono_ns"]
                                                     - manifest["start_accepted_mono_ns"]) / 1e6,
                                 "stop_to_closed_ms": (result["completed_mono_ns"] -
                                                       result["stop_request"]["mono_ns"]) / 1e6,
                                 "encoder_rss_sample_kib": rss, "live_queue_peak_frames": result["queue_high_water_frames"],
                                 "input_frames": result["input_bytes"] // FRAME_BYTES,
                                 "encoded_frames": result["encoded_frames"], "source_bytes": result["encoded_bytes"],
                                 "output": result["observed_codec"], "exit": result["encoder_exit"],
                                 "config": manifest["encoder"] if repeat == 0 else None})
        return measurements

    def test_all_stock_presets_at_both_native_rates(self):
        for rate in (44100, 48000):
            for preset in Preset:
                with self.subTest(rate=rate, preset=preset.value):
                    before = resource.getrusage(resource.RUSAGE_CHILDREN)
                    results = self.one_recording(rate, preset, 4, extra_report=True)
                    after = resource.getrusage(resource.RUSAGE_CHILDREN)
                    print("M1_CONFORMANCE", json.dumps({
                        "matrix": results, "subprocess_cpu_s_with_validation":
                        (after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime),
                    }), flush=True)

    def test_paced_native_periods_with_zero_pre_roll(self):
        for rate in (44100, 48000):
            for preset in Preset:
                with self.subTest(rate=rate, preset=preset.value):
                    self.setup_recorder(Config(rate, preset, pre_roll=0, post_roll=0), real=True)
                    frames = source.CAPTURE_PERIOD
                    # Silence is valid program. Distinct stereo tone and a final
                    # transient make coded duration and sample order observable.
                    chunks = (bytes(frames * FRAME_BYTES), tone(rate, frames, 730),
                              tone(rate, frames, 1150), b"\x00\x58\x00\xb1" + bytes((frames - 1) * FRAME_BYTES))
                    self.pcm(chunks[0])  # source ready, excluded by zero pre-roll
                    start = self.start()
                    self.assertTrue(start["accepted"], start)
                    anchor = self.recorder.active.accepted_ns
                    for chunk in chunks:
                        time.sleep(frames / rate)
                        self.pcm(chunk)
                    stop = self.stop(start["recording_id"])
                    self.assertTrue(stop["accepted"], stop)
                    result = self.complete()
                    self.assertEqual(result["state"], "staged", result)
                    self.assertEqual(result["pcm_sha256"], hashlib.sha256(b"".join(chunks)).hexdigest())
                    path = next((Path(self.tmp) / start["recording_id"]).glob("source.*"))
                    decoded = self.decode(path)
                    self.assertEqual(len(decoded) // FRAME_BYTES, result["encoded_frames"])
                    if preset is Preset.FLAC:
                        self.assertEqual(decoded, b"".join(chunks))
                    print("M1_PACED", json.dumps({"preset": preset.value, "rate": rate, "period_frames": frames,
                                                 "start_accept_ms": start["acceptance_ns"] / 1e6,
                                                 "first_output_ms": (result["first_output_mono_ns"] - anchor) / 1e6,
                                                 "stop_to_closed_ms": (result["completed_mono_ns"] -
                                                                       result["stop_request"]["mono_ns"]) / 1e6,
                                                 "live_queue_peak_frames": result["queue_high_water_frames"]}),
                          flush=True)

    def test_idle_paced_ring_has_no_encoder_or_persistent_recording(self):
        self.setup_recorder(Config(48000, pre_roll=15), real=True)
        block_bytes = source.CAPTURE_PERIOD * FRAME_BYTES
        for chunk in range(45):
            self.pcm(bytes([chunk]) * block_bytes)
        wall, cpu = time.monotonic(), time.process_time()
        rss_names = ("VmRSS:", "RssAnon:")
        before = {k: int(v.split()[0]) for k, _, v in (line.partition("\t") for line in
                  Path("/proc/self/status").read_text().splitlines()) if k in rss_names}
        for chunk in range(8):
            time.sleep(source.CAPTURE_PERIOD / self.rate)
            self.pcm(bytes([chunk]) * block_bytes)
        after = {k: int(v.split()[0]) for k, _, v in (line.partition("\t") for line in
                 Path("/proc/self/status").read_text().splitlines()) if k in rss_names}
        self.assertTrue(self.recorder.status()["ready"])
        self.assertIsNone(self.recorder.active)
        self.assertFalse(list(Path(self.tmp).iterdir()))
        print("M1_IDLE", json.dumps({"wall_s": time.monotonic() - wall, "cpu_s": time.process_time() - cpu,
                                     "rss_kib_before": before, "rss_kib_after": after,
                                     "ring_bytes": self.recorder.ring.frames * FRAME_BYTES}), flush=True)


class EncoderStartupTests(SimpleTestCase):
    def test_valid_slow_ffmpeg_prepares_the_requested_preset(self):
        def run(argv, *, timeout, **kwargs):
            observed_seconds = 9.522 if argv[-1] == "-version" else 4
            if observed_seconds > timeout:
                raise subprocess.TimeoutExpired(argv, timeout)
            answer = b"ffmpeg version fixture" if argv[-1] == "-version" else b"Encoder flac fixture"
            return subprocess.CompletedProcess(argv, 0, stdout=answer, stderr=b"")

        with tempfile.TemporaryDirectory() as scratch:
            binary = Path(scratch) / "ffmpeg"
            binary.write_bytes(b"fixture")
            with patch.object(encoder, "FFMPEG", str(binary)), patch.object(encoder.subprocess, "run", side_effect=run):
                plan = encoder.prepare(Config(48000, Preset.FLAC))
        self.assertEqual((plan.codec, plan.rate, plan.executable.path), ("flac", 48000, str(binary)))

    def test_missing_bad_or_hung_dependency_is_reported(self):
        with tempfile.TemporaryDirectory() as scratch:
            binary = Path(scratch) / "ffmpeg"
            with patch.object(encoder, "FFMPEG", str(binary)):
                with self.assertRaisesRegex(encoder.EncoderError, "unavailable executable"):
                    encoder.prepare(Config(44100, Preset.FLAC))
                binary.write_bytes(b"fixture")
                bad_version = subprocess.CompletedProcess([], 0, stdout=b"unrecognized executable", stderr=b"")
                with patch.object(encoder.subprocess, "run", return_value=bad_version):
                    with self.assertRaisesRegex(encoder.EncoderError, "did not identify as ffmpeg version"):
                        encoder.prepare(Config(44100, Preset.FLAC))
                with patch.object(encoder.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 15)) as run:
                    with self.assertRaisesRegex(encoder.EncoderError, "timed out after 15"):
                        encoder.prepare(Config(44100, Preset.FLAC))
                    self.assertEqual(run.call_args.kwargs["timeout"], 15)
