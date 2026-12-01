"""A slow, valid dependency check against the real service loop and watchdog."""

import os
from pathlib import Path
import signal
import tempfile
import threading
import time
from unittest.mock import patch
from uuid import uuid4

from django.db import connections
from django.test import TransactionTestCase, override_settings

from aircheck.manual import capture, configuration, encoder, protocol, runtime, storage
from aircheck.manual.authority import Authority
from aircheck.manual.config import Config, Preset
from aircheck.manual.recorder import WORKER_STALL, Recorder, boot_identity
from aircheck.models import ManualAircheckConfig, ManualRecording, ManualRecordingLeg
from aircheck.tests.test_manual_aircheck import tone, wait_for
from aircheck.tests.test_manual_aircheck_m2 import ScratchBinding

# The cold FFmpeg time measured in the integration guest.
SLOW_CHECK = 9.522
RATE = 44100


class SlowDependencyServiceTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        path = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="slow-check-")))
        self.runtime_dir = path / "run"
        self.runtime_dir.mkdir(mode=0o700)
        staging = path / "staging"
        staging.mkdir()
        self.staging = object.__new__(storage.Staging)
        self.staging.binding = ScratchBinding(staging, ".manual-aircheck-v1")
        self.staging.latched, self.staging.destination = False, None
        self.addCleanup(self.staging.close)
        self.generation, self.position = str(uuid4()), 0
        for number in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, number, signal.getsignal(number))

    def row(self, **changes):
        values = dict(pk=1, enabled=True, preset="flac", pre_roll=1, post_roll=0, staging_directory="/x/s",
                      staging_mount="m", destination="/x/d")
        return ManualAircheckConfig(**dict(values, **changes))

    def feed(self, recorder, data):
        frames = len(data) // 4
        recorder.put_nowait(capture.Chunk(self.generation, self.position, frames, data,
                                          {"sample": self.position + frames, "htstamp_ns": time.monotonic_ns()}))
        self.position += frames

    def test_slow_check_neither_interrupts_the_recording_nor_blocks_stop(self):
        self.assertGreater(SLOW_CHECK, WORKER_STALL)
        test = self
        checks, seen, failures = [], {}, []
        current = {"row": self.row()}

        def prepare(config):
            checks.append(config.preset)
            if config.preset is Preset.MP3_320:
                time.sleep(SLOW_CHECK)
            return encoder.prepare(config)

        authority = Authority(boot_identity(), staging=self.staging, station_zone="America/Chicago", destination={})
        recorder = Recorder(Config(RATE, Preset.FLAC, 1, 0), {"pcm": "isolated"}, self.staging, authority,
                            prepare=prepare)
        live = configuration.LiveConfiguration(current["row"], RATE)
        authority.configuration_guard = live.guard

        class FakeCapture:
            def __init__(self, *args, **kwargs):
                self.capture_ready, self.generation = True, test.generation
                self.pcm_release = ("closed", 0, None)
                self.progress_ns = time.monotonic_ns()
                self.done = threading.Event()
                self.thread = threading.Thread(target=self.run, daemon=True)

            def run(self):
                recorder.capture_event("generation_start", generation=test.generation, granted={"rate": RATE})
                test.feed(recorder, tone(RATE, RATE // 2, 440))
                while not self.done.wait(.1):
                    self.progress_ns = time.monotonic_ns()
                    test.feed(recorder, tone(RATE, RATE // 10, 730))

            def start(self):
                self.thread.start()

            def stop(self, reason=None):
                self.done.set()

            def join(self, timeout=None):
                self.thread.join(timeout)

            def is_alive(self):
                return self.thread.is_alive()

            def request_end(self, *args, **kwargs):
                return False

        def send(action, target=None):
            began = time.monotonic()
            reply = protocol.request(protocol.signed_command(action, uuid4(), target, "user:1"), 5)
            return reply, time.monotonic() - began

        def scenario():
            try:
                wait_for(lambda: (self.runtime_dir / protocol.SOCKET_NAME).is_socket(), 10)
                wait_for(lambda: recorder.status()["ready"], 10)
                first, _ = send("start")
                seen["first"] = first
                session = wait_for(lambda: recorder.active, 5)
                # An ordinary change applies to the next recording without any new check.
                current["row"] = self.row(post_roll=2)
                wait_for(lambda: recorder.config.post_roll == 2, 5)
                seen["after_post_roll"] = (list(checks), session.config.post_roll, recorder.active is session)
                # A preset change needs a check that outlasts the worker stall limit.
                current["row"] = self.row(preset="mp3-320", post_roll=2)
                wait_for(lambda: len(checks) == 2, 5)
                time.sleep(WORKER_STALL + 1)
                seen["during"] = (recorder.active is session, session.eof, recorder.config.preset)
                seen["stop"], seen["stop_latency"] = send("stop", first["recording_id"])
                seen["result"] = wait_for(lambda: recorder.last if recorder.active is None else None, 5)
                seen["stale"], _ = send("start")
                wait_for(lambda: recorder.config.preset is Preset.MP3_320, 10)
                seen["next"], _ = send("start")
                seen["next_preset"] = wait_for(lambda: recorder.active, 5).config.preset
                send("stop", seen["next"]["recording_id"])
                wait_for(lambda: recorder.last if recorder.active is None else None, 10)
            except BaseException as exc:
                failures.append(exc)
            finally:
                os.kill(os.getpid(), signal.SIGTERM)

        loop = runtime.Control.loop

        def loop_then_close(control, stop):
            try:
                loop(control, stop)
            finally:
                connections.close_all()  # the real service exits with this thread's connection

        driver = threading.Thread(target=scenario, daemon=True)
        with override_settings(MANUAL_AIRCHECK_SOCKET=str(self.runtime_dir / protocol.SOCKET_NAME)), \
                patch.object(capture, "CaptureThread", FakeCapture), \
                patch.object(runtime.Control, "loop", loop_then_close), \
                patch.object(configuration, "requested_configuration", lambda: current["row"]), \
                patch.object(configuration, "native_rate", lambda: RATE):
            driver.start()
            runtime.run(recorder, None, self.runtime_dir, None, reconcile=live.reconcile)
            driver.join(20)
        self.assertEqual(failures, [])
        self.assertTrue(seen["first"]["accepted"], seen["first"])
        self.assertEqual(seen["after_post_roll"], ([Preset.FLAC], 0, True))
        self.assertEqual(seen["during"], (True, False, Preset.FLAC))
        self.assertTrue(seen["stop"]["accepted"], seen["stop"])
        self.assertLess(seen["stop_latency"], 1.5)
        self.assertEqual((seen["result"]["state"], seen["result"]["reason"]), ("staged", "operator_stop"))
        self.assertEqual(seen["stale"]["reason"], "manual_configuration_reconciling")
        self.assertTrue(seen["next"]["accepted"], seen["next"])
        self.assertEqual(seen["next_preset"], Preset.MP3_320)
        self.assertEqual(checks, [Preset.FLAC, Preset.MP3_320])
        self.assertEqual(ManualRecordingLeg.objects.count(), 2)
        self.assertFalse(ManualRecording.objects.filter(open=True).exists())
        print("N2_SLOW_CHECK seconds", SLOW_CHECK, "stop_latency", round(seen["stop_latency"], 3), flush=True)
