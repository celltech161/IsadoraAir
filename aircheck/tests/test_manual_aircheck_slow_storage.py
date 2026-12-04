"""Slow, failed and stalled staging syncs against the real pump and FFmpeg.

Latency is injected into ``os.fsync`` inside the test process; nothing loads the
host or its storage.
"""

import errno
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
from unittest.mock import patch

from aircheck.manual import storage
from aircheck.manual.config import Config, FRAME_BYTES, Preset
from aircheck.manual.recorder import WORKER_STALL
from aircheck.tests.test_manual_aircheck import RecorderFixture, tone, wait_for

RATE = 44100
# One checkpoint makes three syncs, so it outlasts the 2 s transport deadline.
SLOW_SYNC = 0.8


class SlowStagingSyncTests(RecorderFixture):
    def begin(self):
        self.setup_recorder(Config(RATE, Preset.FLAC, pre_roll=0, post_roll=0), real=True)
        self.fed = bytearray()
        self.block = tone(RATE, RATE // 10, 730)
        self.pcm(self.block)                            # source ready, excluded by zero pre-roll
        started = self.start()
        self.assertTrue(started["accepted"], started)
        return started["recording_id"], self.recorder.active

    def pace(self, seconds=0.0, until=None, timeout=20):
        """Offer audio at real time, for ``seconds`` or until ``until()`` is true."""
        began = due = time.monotonic()
        while (time.monotonic() - began < seconds) if until is None else not until():
            self.assertLess(time.monotonic() - began, timeout, "recording did not reach the expected state")
            due += 0.1
            time.sleep(max(0, due - time.monotonic()))
            self.pcm(self.block)
            self.fed += self.block

    def ended(self):
        return self.recorder.active is None

    def test_slow_syncs_neither_starve_the_encoder_nor_lose_audio(self):
        native, source_syncs = os.fsync, []

        def slow(fd):
            if os.readlink(f"/proc/self/fd/{fd}").endswith("source.flac"):
                source_syncs.append(time.monotonic())
            time.sleep(SLOW_SYNC)
            native(fd)

        with patch.object(storage.os, "fsync", side_effect=slow):
            target, session = self.begin()
            self.pace(9)
            self.assertIs(self.recorder.active, session, self.recorder.last)
            self.assertTrue(self.stop(target)["accepted"])
            self.pace(until=self.ended)
        result = self.recorder.last
        self.assertEqual((result["state"], result["reason"], result["error"]), ("staged", "operator_stop", None))
        accepted = result["input_bytes"]
        self.assertGreaterEqual(accepted, 8 * RATE * FRAME_BYTES)
        self.assertEqual(result["pcm_sha256"], hashlib.sha256(self.fed[:accepted]).hexdigest())
        # The queue stayed far inside its 5 s bound.
        self.assertLess(result["queue_high_water_frames"], 2 * RATE)

        stage = Path(self.tmp) / target
        coded = (stage / "source.flac").read_bytes()
        decoded = subprocess.run(
            ["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1", "-i",
             str(stage / "source.flac"), "-c:a", "pcm_s16le", "-f", "s16le", "-"],
            capture_output=True, check=True, timeout=10).stdout
        self.assertEqual(decoded, bytes(self.fed[:accepted]))
        # Checkpoints kept being made durable, and each still names a true prefix.
        self.assertGreaterEqual(len(source_syncs), 3)        # at least two checkpoints and the final sync
        checkpoint = json.loads((stage / "checkpoint.json").read_text())
        self.assertGreater(checkpoint["encoded_bytes"], 0)
        self.assertEqual(checkpoint["verified_prefix_sha256"],
                         hashlib.sha256(coded[:checkpoint["encoded_bytes"]]).hexdigest())
        self.assertEqual(json.loads((stage / "result.json").read_text())["state"], "staged")

    def test_a_failed_checkpoint_sync_is_never_reported_as_staged(self):
        """The kernel reports a writeback error once; a later successful sync proves nothing."""
        native = os.fsync
        # With a Stop accepted while the sync is outstanding, and with none.
        for number, stopping, reason in ((errno.EIO, True, "operator_stop"),
                                         (errno.ENOSPC, False, "storage_unavailable")):
            with self.subTest(reason=reason):
                entered, release = threading.Event(), threading.Event()

                def fail_once(fd):
                    if os.readlink(f"/proc/self/fd/{fd}").endswith("source.flac") and not entered.is_set():
                        entered.set()
                        release.wait(5)
                        raise OSError(number, "injected checkpoint failure")
                    native(fd)

                with patch.object(storage.os, "fsync", side_effect=fail_once):
                    target, _ = self.begin()
                    self.pace(until=entered.is_set)
                    if stopping:
                        self.assertTrue(self.stop(target)["accepted"])
                    threading.Timer(0.5, release.set).start()
                    self.pace(until=self.ended)
                result = self.recorder.last
                self.assertEqual((result["state"], result["reason"]), ("failed", reason), result)
                self.assertIn("injected checkpoint failure", result["error"])
                self.assertEqual(json.loads((Path(self.tmp) / target / "result.json").read_text())["state"],
                                 "failed")

    def test_closing_on_slow_storage_is_not_a_stalled_worker(self):
        """Syncs that each finish in time are progress, however many follow one another."""
        native = os.fsync
        limit = 1.5

        def slow(fd):
            time.sleep(SLOW_SYNC)               # each inside the limit; a checkpoint is not
            native(fd)

        for ending in ("operator_stop", "encoder_failure"):
            with self.subTest(ending=ending), patch.object(storage.os, "fsync", side_effect=slow), \
                    patch("aircheck.manual.recorder.WORKER_STALL", limit):
                target, session = self.begin()
                faults = []
                with patch.object(self.recorder, "capture") as capture_thread:
                    capture_thread.is_alive.return_value = True

                    def watch():
                        capture_thread.progress_ns = time.monotonic_ns()
                        if fault := self.recorder.worker_fault():
                            faults.append(fault)

                    def watched(done):
                        watch()
                        return done()

                    self.pace(4)
                    watch()
                    if ending == "operator_stop":
                        self.assertTrue(self.stop(target)["accepted"])
                    else:
                        os.kill(session.process.pid, signal.SIGSTOP)
                    self.pace(until=lambda: watched(self.ended))
                self.assertEqual(faults, [])
                expected = "staged" if ending == "operator_stop" else "failed"
                self.assertEqual(self.recorder.last["state"], expected, self.recorder.last)
                self.assertEqual(json.loads((Path(self.tmp) / target / "result.json").read_text())["state"], expected)

    def test_a_stalled_checkpoint_sync_still_trips_the_worker_stall_limit(self):
        native = os.fsync
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def stall(fd):
            if os.readlink(f"/proc/self/fd/{fd}").endswith("source.flac"):
                entered.set()
                release.wait(20)
            native(fd)

        with patch.object(storage.os, "fsync", side_effect=stall):
            target, session = self.begin()
            self.pace(until=entered.is_set)
            stalled = time.monotonic()
            self.pace(1.5)
            # The watchdog dates the encoder worker from before the unfinished sync.
            self.assertGreaterEqual(time.monotonic() - session.progress, 1.4)
            self.assertLessEqual(session.progress, stalled + 0.1)
            with patch.object(self.recorder, "capture") as capture_thread:
                capture_thread.is_alive.return_value = True
                capture_thread.progress_ns = time.monotonic_ns()
                self.assertIsNone(self.recorder.worker_fault())
                session_age = time.monotonic() - session.progress
                with patch("aircheck.manual.recorder.WORKER_STALL", session_age / 2):
                    self.assertEqual(self.recorder.worker_fault(),
                                     "manual encoder or storage worker stopped or stalled")
            self.assertLess(session_age, WORKER_STALL)
            release.set()
            self.assertTrue(self.stop(target)["accepted"])
            self.pace(until=self.ended)
        self.assertEqual(self.recorder.last["state"], "staged", self.recorder.last)
