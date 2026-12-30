"""r0194: the rolling history in RAM, silences at the mixer output, interruption triggers and the engine's hooks."""
import gzip
import json
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from gi.repository import GLib, Gst

import library.services.engine as eng
from library.services import audio_gap_events as events
from library.services import audio_gap_history as history

Gst.init(None)


class Clock:
    """Starts in the past: the real times of files then never lie before it."""
    def __init__(self):
        self.now = time.time() - 6 * 3600

    def __call__(self):
        return self.now


class RollingHistoryTests(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name) / "run" / "history"
        self.clock = Clock()

    def writer(self, **options):
        made = history.RollingHistory(self.dir, **{"require_ram": False, "clock": self.clock, **options})
        self.assertTrue(made.open(), made.error)
        self.addCleanup(made.close)
        return made

    def fill(self, writer, seconds, size=40, step=1.0):
        # Files get their age from the fake clock, as the real ones get it from the real clock.
        for _ in range(int(seconds / step)):
            self.clock.now += step
            writer.append({"wall_ts": self.clock.now, "x": "x" * size})
            for path in history.segments(self.dir)[-1:]:
                os.utime(path, (self.clock.now, self.clock.now))

    def test_twenty_minutes_are_kept_and_no_more(self):
        writer = self.writer()
        self.fill(writer, 45 * 60)
        writer.flush()
        records = [r for r in history.read_records(self.dir) if "kind" not in r]
        covered = records[-1]["wall_ts"] - records[0]["wall_ts"]
        self.assertGreaterEqual(covered, 19.9 * 60)
        self.assertLessEqual(covered, 22.1 * 60)       # whole segments of a minute are dropped
        stamps = [r["wall_ts"] for r in records]
        self.assertEqual(stamps, sorted(stamps))
        self.assertEqual(len(stamps), len(set(stamps)))
        steps = {round(b - a, 3) for a, b in zip(stamps, stamps[1:])}
        self.assertEqual(steps, {1.0}, "a record was lost at a rotation")

    def test_memory_limit_wins_over_the_time(self):
        limit = 1024 * 1024
        writer = self.writer(max_bytes=limit)
        peak = 0
        for block in range(120):
            self.clock.now += 1
            writer.append({"wall_ts": self.clock.now, "x": os.urandom(20000).hex()})
            peak = max(peak, sum(p.stat().st_size for p in self.dir.iterdir()))
        self.assertLessEqual(peak, limit)
        self.assertGreater(len(history.read_records(self.dir)), 10)
        self.assertLess(history.read_status(self.dir, self.clock.now)["history_s"], 119)

    def test_reader_survives_a_growing_and_a_torn_segment(self):
        writer = self.writer()
        self.fill(writer, 10)
        writer.flush()
        path = history.segments(self.dir)[-1]
        whole = history.read_records(self.dir)
        self.assertEqual(len(gzip.decompress(path.read_bytes()).splitlines()), len(whole))
        path.write_bytes(path.read_bytes()[:-7])
        torn = history.read_records(self.dir)
        self.assertLess(len(torn), len(whole))
        self.assertEqual(torn, whole[:len(torn)])

    def test_digital_silence_is_recorded(self):
        writer = self.writer()
        writer.append({"wall_ts": self.clock.now, "peak_db": [float("-inf"), float("nan")]})
        writer.flush()
        self.assertEqual(history.read_records(self.dir)[-1]["peak_db"][0], float("-inf"))

    def test_a_restart_begins_a_new_session_beside_the_old_one(self):
        first = self.writer()
        self.fill(first, 5)
        first.close()
        self.assertEqual(history.read_status(self.dir, self.clock.now)["state"], "stopped")
        self.clock.now += 20
        second = self.writer()
        self.fill(second, 5)
        second.flush()
        marks = [r for r in history.read_records(self.dir) if r.get("kind") == "session"]
        self.assertEqual([m["session"] for m in marks], [first.session, second.session])

    def test_disk_storage_is_refused_and_reported(self):
        with mock.patch.object(history, "filesystem_type", return_value="ext4"):
            writer = history.RollingHistory(self.dir, clock=self.clock)
            self.assertFalse(writer.open())
            writer.append({"wall_ts": 1})
            writer.flush()
        self.assertEqual(history.segments(self.dir), [])
        status = history.read_status(self.dir, self.clock.now)
        self.assertEqual(status["state"], "not_ram_backed")
        self.assertIn("ext4", status["error"])

    def test_filesystem_type_uses_the_longest_mount_point(self):
        mounts = Path(self.dir.parent.parent) / "mounts"
        mounts.write_text("/dev/sda / ext4 rw 0 0\ntmpfs /run tmpfs rw 0 0\nx /runner xfs rw 0 0\n")
        self.assertEqual(history.filesystem_type("/run/none/such", mounts), "tmpfs")
        self.assertEqual(history.filesystem_type("/runner-x/none", mounts), "ext4")
        self.assertIsNone(history.filesystem_type("/run", mounts.with_name("missing")))

    def test_a_full_filesystem_costs_the_oldest_minute_not_the_thread(self):
        writer = self.writer()
        self.fill(writer, 130)
        before = history.segments(self.dir)
        with mock.patch.object(history.os, "write", side_effect=OSError(28, "No space left on device")):
            self.fill(writer, 3)
        self.assertLess(len(set(before) & set(history.segments(self.dir))), len(before))
        self.fill(writer, 3)
        writer.flush()
        self.assertIsNone(history.read_status(self.dir, self.clock.now)["error"])

    def test_a_status_grows_stale(self):
        writer = self.writer()
        self.fill(writer, 3)
        self.assertTrue(history.read_status(self.dir, self.clock.now)["fresh"])
        self.assertFalse(history.read_status(self.dir, self.clock.now + 30)["fresh"])

    def test_the_ring_of_r0193_goes_when_it_is_too_old(self):
        self.dir.mkdir(parents=True)
        old = self.dir.parent / "audio_gap_diagnostics.jsonl.1"
        old.write_text("x")
        os.utime(old, (self.clock.now, self.clock.now))
        writer = self.writer()
        self.fill(writer, 60)
        self.assertTrue(old.exists())
        self.fill(writer, 21 * 60)
        self.assertFalse(old.exists())

    def test_discarding_frees_only_diagnostic_files(self):
        writer = self.writer()
        self.fill(writer, 3)
        writer.close()
        (self.dir.parent / "audio_gap_diagnostics.jsonl.1").write_text("x")
        (self.dir.parent / "engine_state.json").write_text("{}")
        history.discard_history(self.dir)
        self.assertEqual(sorted(p.name for p in self.dir.parent.rglob("*") if p.is_file()), ["engine_state.json"])

    def test_r0193_files_are_still_readable(self):
        old = self.dir.parent / "gap.jsonl"
        old.parent.mkdir(parents=True)
        old.write_text('{"wall_ts": 3}\nbroken\n')
        Path(f"{old}.1").write_text('{"wall_ts": 1}\n{"wall_ts": 2}\n')
        self.assertEqual([r["wall_ts"] for r in history.read_records(old)], [1, 2, 3])

    def test_host_sample_on_this_kernel_and_on_one_that_offers_nothing(self):
        sampler = history.HostSampler()
        sampler.sample()
        time.sleep(0.05)
        record = json.loads(json.dumps(sampler.sample()))
        self.assertEqual(record["kind"], "host")
        self.assertGreaterEqual(record["engine"]["threads"], 1)
        self.assertGreaterEqual(record["cpu"]["procs_running"], 1)
        bare = history.HostSampler(proc=self.dir / "none", cgroups=self.dir / "none").sample()
        self.assertEqual({bare[k] for k in ("pressure_us", "cpu", "memory", "engine", "units_cpu_ms")}, {None})


class SilenceTests(SimpleTestCase):
    def feed(self, detector, levels, at=0.0):
        found = []
        for level in levels:
            result = detector.observe([level, level], at, 0.01)
            if result:
                found.append(result)
            at += 0.01
        return found

    def test_minimum_duration_and_threshold(self):
        quiet, loud = float("-inf"), -20.0
        self.assertEqual(self.feed(events.SilenceDetector(), [loud, *[quiet] * 8, loud]), [])
        found = self.feed(events.SilenceDetector(), [loud, *[quiet] * 12, loud])
        self.assertEqual([f[0] for f in found], ["started", "ended"])
        self.assertAlmostEqual(found[1][2] - found[1][1], 0.12, places=6)
        self.assertEqual(self.feed(events.SilenceDetector(), [-59.0] * 50), [])
        self.assertEqual(len(self.feed(events.SilenceDetector(), [-61.0] * 50)), 1)

    def test_one_loud_channel_is_not_silence(self):
        detector = events.SilenceDetector()
        self.assertEqual([detector.observe([-90, -30], i / 100, 0.01) for i in range(30)], [None] * 30)

    def deck(self, occurrence="1:2", paused=False, position=5.0):
        return {"occurrence": occurrence, "paused": paused, "title": "T", "position": position}

    def state(self, *decks, **changes):
        return {"mode": "auto", "decks": list(decks), "starting": False, "stopping": False, "fade_to_stop": False, **changes}

    def test_circumstances(self):
        one, two = self.deck("1:1"), self.deck("2:2")
        for before, after, expected in (
            (self.state(one), self.state(one), ("within_item", False)),
            (self.state(one), self.state(two), ("at_transition", False)),
            (self.state(one, two), self.state(two), ("at_transition", False)),
            (self.state(), self.state(one), ("nothing_playing", False)),
            (self.state(mode="manual"), self.state(one), ("manual_idle", True)),
            (self.state(self.deck(paused=True)), self.state(one), ("deck_paused", True)),
            (self.state(one, fade_to_stop=True), self.state(), ("fade_to_stop", True)),
            (self.state(starting=True), self.state(one), ("engine_startup", True)),
            (self.state(one), self.state(stopping=True), ("engine_shutdown", True)),
        ):
            with self.subTest(expected=expected[0]):
                self.assertEqual(events.classify_silence(before, after), expected)

    def test_log_is_bounded_in_rate_and_size(self):
        with tempfile.TemporaryDirectory() as folder:
            log = events.SilenceLog(folder, max_bytes=2000, per_minute=5)
            for i in range(12):
                log.add({"started": i, "ended": i + 0.2})
            log.write_pending(now=0)
            self.assertEqual(len(events.read_silence_events(folder)), 5)
            for minute in range(1, 40):
                log.add({"started": 100 + minute, "ended": 100 + minute, "pad": "x" * 100})
                log.write_pending(now=minute * 61)
            found = events.read_silence_events(folder)
            self.assertLessEqual(sum(p.stat().st_size for p in Path(folder).iterdir()), 4400)
            self.assertEqual(found[-1]["started"], 139)
            log.path = Path(folder) / "no" / "x"
            Path(folder, "no").write_text("a file")
            log.add({"started": 1, "ended": 1})
            log.write_pending(now=9999)             # does not raise
            self.assertTrue(log.last_error)

    def test_monitor_logs_one_record_and_reports_an_open_silence(self):
        with tempfile.TemporaryDirectory() as folder:
            state = self.state(self.deck())
            monitor = events.AudioGapMonitor(lambda: state, log=events.SilenceLog(folder))
            sink = SimpleNamespace(extra={}, append=lambda record: None)
            for i in range(30):
                monitor.on_level([-90.0], i / 100, 0.01, 1000.0)
            monitor.housekeeping(sink)
            self.assertEqual(sink.extra["silence"]["since"], 1000.0)
            monitor.on_level([-10.0], 0.30, 0.01, 1000.0)
            monitor.housekeeping(sink)
            (event,) = events.read_silence_events(folder)
            self.assertEqual((event["duration_ms"], event["started"], event["circumstance"]), (300, 1000.0, "within_item"))
            for i in range(30):
                monitor.on_level([-90.0], 1 + i / 100, 0.01, 1000.0)
            state = self.state(stopping=True)
            monitor.finish(1000.0)
            monitor.housekeeping(sink)
            self.assertEqual(events.read_silence_events(folder)[-1]["circumstance"], "engine_shutdown")

    def test_main_loop_lateness(self):
        monitor = events.AudioGapMonitor(dict, host_sampler=SimpleNamespace(sample=dict), log=mock.Mock(last_error=None))
        for now in (10.0, 10.1, 10.45, 10.55):
            self.assertTrue(monitor.on_loop_tick(now))
        records = []
        monitor.housekeeping(SimpleNamespace(append=records.append))
        self.assertAlmostEqual(records[0]["main_loop_late_ms"], 250, delta=1)


class RealAudioTests(SimpleTestCase):
    """GStreamer's own meter on known samples: exactly what the engine installs, at both rates, mono and stereo."""

    def run_audio(self, rate, channels, gaps, seconds=2.0, bits="F32LE", level_db=-20.0):
        import array
        import math
        frames = array.array("f")
        amplitude = 10 ** (level_db / 20)
        for n in range(int(rate * seconds)):
            t = n / rate
            silent = any(start <= t < start + length for start, length in gaps)
            frames.extend([0.0 if silent else amplitude * math.sin(2 * math.pi * 1000 * t)] * channels)
        pipeline = Gst.parse_launch(f"appsrc name=src format=time caps=audio/x-raw,format={bits},rate={rate},channels={channels},"
                                    "layout=interleaved ! level name=silence_level interval=10000000 post-messages=true ! fakesink sync=false")
        source, detector, found, bus = pipeline.get_by_name("src"), events.SilenceDetector(), [], pipeline.get_bus()
        pipeline.set_state(Gst.State.PLAYING)
        # Buffers of an odd size: windows and buffers do not coincide.
        chunk = 441 * channels * 4
        data = frames.tobytes()
        for offset in range(0, len(data), chunk):
            piece = data[offset:offset + chunk]
            buffer = Gst.Buffer.new_wrapped(piece)
            buffer.pts = offset // (4 * channels) * Gst.SECOND // rate
            buffer.duration = len(piece) // (4 * channels) * Gst.SECOND // rate
            source.emit("push-buffer", buffer)
        source.emit("end-of-stream")
        while True:
            message = bus.timed_pop_filtered(5 * Gst.SECOND, Gst.MessageType.ELEMENT | Gst.MessageType.EOS | Gst.MessageType.ERROR)
            self.assertIsNotNone(message)
            if message.type != Gst.MessageType.ELEMENT:
                self.assertEqual(message.type, Gst.MessageType.EOS)
                break
            item = message.get_structure()
            result = detector.observe(list(item.get_value("peak")), item.get_value("running-time") / Gst.SECOND,
                                      item.get_value("duration") / Gst.SECOND)
            if result and result[0] == "ended":
                found.append(result[1:])
        pipeline.set_state(Gst.State.NULL)
        return found

    def test_known_gaps_are_measured_and_music_is_not(self):
        for rate in (44100, 48000):
            for channels in (1, 2):
                with self.subTest(rate=rate, channels=channels):
                    gaps = [(0.303, 0.110), (0.707, 0.250), (1.301, 0.060)]
                    found = self.run_audio(rate, channels, gaps)
                    self.assertEqual(len(found), 2, found)      # 60 ms is below the minimum
                    for (start, end), (at, length) in zip(found, gaps):
                        self.assertAlmostEqual(start, at, delta=0.0105)
                        self.assertAlmostEqual(end - start, length, delta=0.0205)
                    self.assertEqual(self.run_audio(rate, channels, []), [])

    def test_quiet_audio_above_the_threshold_is_not_silence(self):
        self.assertEqual(self.run_audio(44100, 2, [], level_db=-55), [])
        self.assertEqual(self.run_audio(44100, 2, [], seconds=1.0, level_db=-65), [])   # never ends: still open


class TriggerTests(SimpleTestCase):
    def record(self, continuity=0, **boundaries):
        healthy = {"samples": 10, "state": "RUNNING", "non_running_count": 0, "pointer_reset_count": 0, "hw_ptr_stall_max_ms": 9.0}
        chain = {"A_pre_playback": {"state": "RUNNING"}, "B_pre_capture": healthy, "C_post_playback": healthy, "D_post_capture": healthy}
        for name, change in boundaries.items():
            chain[name] = {**chain[name], **change}
        return {"pre": {"continuity_event_delta": continuity, "last_continuity_pts_gap_ns": 12_000_000}, "alsa_boundaries": chain}

    def settled(self, **options):
        trigger = events.InterruptionTrigger(**options)
        self.assertIsNone(trigger.observe(self.record(), now=0))
        return trigger

    def test_only_transport_facts_trigger(self):
        for change in (dict(continuity=1), dict(A_pre_playback={"state": "XRUN"}), dict(B_pre_capture={"non_running_count": 1}),
                       dict(C_post_playback={"pointer_reset_count": 1}), dict(B_pre_capture={"hw_ptr_stall_max_ms": 140.0})):
            with self.subTest(change=change):
                self.assertTrue(self.settled().observe(self.record(**change), now=60))
        for change in (dict(D_post_capture={"non_running_count": 5, "pointer_reset_count": 1}), dict(B_pre_capture={"hw_ptr_stall_max_ms": 40.0}),
                       dict(B_pre_capture={"samples": 0, "read_errors": 10})):
            with self.subTest(harmless=change):
                self.assertIsNone(self.settled().observe(self.record(**change), now=60))
        silent = self.record()
        silent["pre"]["peak_db"] = [-120, -120]
        silent["pre"]["arrival_jitter_delta"] = 3
        self.assertIsNone(self.settled().observe(silent, now=60))

    def test_nothing_counts_until_the_chain_has_settled(self):
        self.assertIsNone(self.settled().observe(self.record(continuity=1), now=10))

    def test_one_incident_fires_once_and_the_rate_is_limited(self):
        trigger = self.settled(min_interval_s=100, per_day=2)
        bad = self.record(continuity=1)
        self.assertTrue(trigger.observe(bad, now=60))
        for now in (60.05, 60.1, 61):
            self.assertIsNone(trigger.observe(bad, now=now))
        trigger.observe(self.record(), now=62)
        self.assertIsNone(trigger.observe(bad, now=100))         # settled again, but too soon after the last
        self.assertEqual(trigger.suppressed, 1)
        trigger.observe(self.record(), now=101)
        self.assertTrue(trigger.observe(bad, now=200))
        trigger.observe(self.record(), now=201)
        self.assertIsNone(trigger.observe(bad, now=5000))        # the day's limit
        trigger.observe(self.record(), now=5001)
        self.assertTrue(trigger.observe(bad, now=90000))


class EngineHookTests(SimpleTestCase):
    def engine(self, enabled=True):
        obj = eng.PlaybackEngine.__new__(eng.PlaybackEngine)
        obj._audio_gap_diagnostics_enabled = enabled
        obj.decks, obj.manual_mode, obj.running = {"A": None, "B": None}, False, True
        return obj

    def test_no_meter_when_diagnostics_are_off(self):
        obj = self.engine(False)
        self.assertIsNone(obj._make_silence_meter())
        self.assertIsNone(obj._audio_gap_monitor)

    def test_the_meter_reports_through_the_real_bus_handler(self):
        """tone -> silence -> tone through the engine's own meter, message handler and log."""
        obj = self.engine()
        level = obj._make_silence_meter()
        obj.output_level, obj.remote_dj_session = object(), None
        with tempfile.TemporaryDirectory() as folder:
            obj._audio_gap_monitor.log = events.SilenceLog(folder)
            pipeline = obj.main_pipeline = Gst.Pipeline.new(None)
            source, volume = Gst.ElementFactory.make("audiotestsrc"), Gst.ElementFactory.make("volume")
            source.set_property("is-live", True)
            sink = Gst.ElementFactory.make("fakesink")
            sink.set_property("sync", True)
            for element in (source, volume, level, sink):
                pipeline.add(element)
            self.assertTrue(source.link(volume) and volume.link(level) and level.link(sink))
            bus = pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect("message::element", obj._on_element_message)
            pipeline.set_state(Gst.State.PLAYING)
            loop, began = GLib.MainContext.default(), time.time()
            muted = False
            while time.time() - began < 1.6:
                now = time.time() - began
                if 0.5 < now < 0.8 and not muted:
                    volume.set_property("mute", True)
                    muted = True
                elif now >= 0.8 and muted:
                    volume.set_property("mute", False)
                loop.iteration(False)
                time.sleep(0.002)
            pipeline.set_state(Gst.State.NULL)
            bus.remove_signal_watch()
            obj._audio_gap_monitor.log.write_pending()
            found = events.read_silence_events(folder)
        self.assertTrue(obj._audio_gap_heard_program)
        self.assertEqual(len(found), 1, found)
        self.assertAlmostEqual(found[0]["duration_ms"], 300, delta=60)
        self.assertAlmostEqual(found[0]["started"], began + 0.5, delta=0.15)
        self.assertEqual(found[0]["circumstance"], "nothing_playing")

    def test_automatic_capture_never_waits_and_never_doubles(self):
        obj = self.engine()
        child = mock.Mock(**{"poll.return_value": None})
        with mock.patch.object(eng.subprocess, "Popen", return_value=child) as started:
            obj._launch_audio_gap_capture("C stood still", 12.5)
            obj._launch_audio_gap_capture("again", 13.0)
            self.assertEqual(started.call_count, 1)
            self.assertEqual(started.call_args.args[0][2:], ["collect_audio_gap", "--automatic", "C stood still", "--at", "12.5"])
            child.poll.return_value = 0
            obj._launch_audio_gap_capture("later", 99.0)
            self.assertEqual(started.call_count, 2)
        child.wait.assert_not_called()

    def test_ring_thread_hands_records_on_and_closes(self):
        with tempfile.TemporaryDirectory() as folder:
            store = history.RollingHistory(Path(folder) / "h", require_ram=False)
            seen, slow = [], []
            ring = eng.AudioGapDiagnosticRing(lambda _now: {"wall_ts": time.time()}, history=store, record_fn=seen.append,
                                              slow_fn=slow.append, interval_s=0.01, slow_interval_s=0.05)
            ring.start()
            time.sleep(0.4)
            ring.stop()
            records = [r for r in history.read_records(store.directory) if "kind" not in r]
            self.assertEqual(len(records), len(seen))
            self.assertGreater(len(records), 15)
            self.assertGreater(len(slow), 3)
            self.assertEqual(history.read_status(store.directory)["state"], "stopped")
