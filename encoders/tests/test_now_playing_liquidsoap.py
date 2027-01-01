"""r0157 (roadmap 1.27): Now Playing through REAL Liquidsoap to a REAL stream
client.

The sender is the exact script build_liquidsoap_script renders (format v7),
or the format v6 fixture (test_now_playing_reader.render_v6), with only the
capture line replaced by a synthetic sine() and, in a v6 script, the state-write temp_dir
redirected. Its one destination is an icecast output to a second Liquidsoap
running input.harbor on 127.0.0.1 -- the isolated stream client whose log
records every metadata update it receives ("New metadata chunk <artist> --
<title>."). Publications are made with isadoraair.now_playing.publish, the
function the engine calls, into this test's own directory. Nothing names
/run/isadoraair, no ALSA device is opened, and both processes run at nice 19
for a few seconds each.

Timing tolerances are generous (polling is 1 s); the measured latencies are
printed as R0157-METRIC lines for the evidence record.
"""
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

import encoders.services.encoder_manager as em
from encoders.tests.test_encoder_manager import make_encoder
from encoders.tests.test_now_playing_reader import render_v6
from isadoraair import now_playing

CHUNK = re.compile(r"New metadata chunk (?P<artist>.*) -- (?P<title>.*)\.$")
PASSWORD = "r0157-test-only"
RECEIPT_TIMEOUT = 5.0


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Process:
    """A niced Liquidsoap child whose output lines are timestamped on arrival."""

    def __init__(self, script_path):
        self.lines = []
        self.lock = threading.Lock()
        self.proc = subprocess.Popen(["nice", "-n", "19", "liquidsoap", str(script_path)],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.proc.stdout:
            with self.lock:
                self.lines.append((time.time(), line.rstrip("\n")))

    def snapshot(self):
        with self.lock:
            return list(self.lines)

    def cpu_seconds(self):
        fields = Path(f"/proc/{self.proc.pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self.reader.join(timeout=5)


class StreamClient(Process):
    def __init__(self, workdir, port):
        path = Path(workdir) / "client.liq"
        path.write_text(
            'settings.harbor.bind_addrs := ["127.0.0.1"]\n'
            f'live = input.harbor("live", port={port}, password="{PASSWORD}")\n'
            'output.dummy(fallible=true, live)\n', encoding="utf-8")
        super().__init__(path)

    def chunks(self):
        out = []
        for at, line in self.snapshot():
            match = CHUNK.search(line)
            if match:
                artist = "" if match["artist"] == "?" else match["artist"]
                out.append((at, artist, match["title"]))
        return out

    def feeding_stopped(self):
        return [line for _, line in self.snapshot() if "Feeding stopped" in line]

    def decoding(self):
        return any("Decoding..." in line for _, line in self.snapshot())


class NowPlayingStreamTests(TestCase):
    def setUp(self):
        super().setUp()
        if shutil.which("liquidsoap") is None:
            self.skipTest("liquidsoap not installed on this box")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.v2 = self.dir / "now_playing_v2.json"
        self.legacy = self.dir / "now_playing.json"
        for patcher in (patch.object(em, "STATE_DIR", self.dir),
                        patch.object(em, "NOW_PLAYING_PATH", str(self.legacy)),
                        patch.object(em, "NOW_PLAYING_V2_PATH", str(self.v2))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.port = free_port()
        self.processes = []
        self.addCleanup(self._stop_all)

    def _stop_all(self):
        for process in reversed(self.processes):
            process.stop()

    # -- helpers --------------------------------------------------------
    def sender_script(self, fmt="v7"):
        encoders = [make_encoder(protocol="icecast", format="mp3", bitrate_kbps=64, host="127.0.0.1",
                                 port=self.port, password=PASSWORD, mount="/live", username="source")]
        device = "plughw:9,9"
        script = (em.build_liquidsoap_script(device, encoders, generation="np-int") if fmt == "v7"
                  else render_v6(device, encoders, generation="np-int"))
        alsa_line = f'source = input.alsa(buffer_size=1.0, device="{device}")'
        self.assertEqual(script.count(alsa_line), 1, "fixture assumption broken -- can't substitute the source")
        script = script.replace(alsa_line, "source = sine(440.)", 1)
        script = script.replace('temp_dir="/run/isadoraair"', f"temp_dir={em._liq_string(str(self.dir))}")
        self.assertNotIn("/run/isadoraair", script)
        self.assertNotIn("input.alsa", script)
        self.assertNotIn("output.alsa", script)
        return script

    def start(self, fmt="v7"):
        client = StreamClient(self.dir, self.port)
        self.processes.append(client)
        time.sleep(1.0)
        path = self.dir / f"sender_{fmt}.liq"
        path.write_text(self.sender_script(fmt), encoding="utf-8")
        sender = Process(path)
        self.processes.append(sender)
        deadline = time.time() + 15
        while time.time() < deadline and not client.decoding():
            self.assertIsNone(sender.proc.poll(), self.tail(sender))
            time.sleep(0.1)
        self.assertTrue(client.decoding(), self.tail(client) + self.tail(sender))
        return client, sender

    @staticmethod
    def tail(process, n=25):
        return "\n" + "\n".join(line for _, line in process.snapshot()[-n:])

    def publish(self, title, artist="Artist", now=None):
        snapshot = now_playing.make_snapshot(title, artist, now=now)
        outcome = now_playing.publish(snapshot, authoritative_path=self.v2, legacy_path=self.legacy)
        return time.time(), snapshot, outcome

    def atomic_write(self, path, text):
        temporary = path.with_name(path.name + ".test-tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)

    def wait_receipt(self, client, title, artist="Artist", since_count=0, timeout=RECEIPT_TIMEOUT):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for at, a, t in client.chunks()[since_count:]:
                if (a, t) == (artist, title):
                    return at
            time.sleep(0.05)
        self.fail(f"stream client never received {artist!r} -- {title!r}; got {client.chunks()[since_count:]}")

    def assert_no_new_receipt(self, client, count, hold=2.6):
        time.sleep(hold)
        self.assertEqual(client.chunks()[count:], [], "metadata was re-inserted")

    # -- scenarios ------------------------------------------------------
    def test_v7_reader_end_to_end(self):
        client, sender = self.start("v7")
        latencies = []

        # Start-up with the authoritative file absent: no metadata, audio flows.
        self.assert_no_new_receipt(client, 0, hold=2.2)
        self.assertIn("now_playing: no valid snapshot", "\n".join(l for _, l in sender.snapshot()))

        # Initial valid publication, then repeated atomic replacement (new inodes).
        inodes = set()
        for title in ("Song A", "Song B", "Song C"):
            published, _, outcome = self.publish(title)
            self.assertEqual(outcome, {"authoritative": None, "compatibility": None})
            inodes.add(self.v2.stat().st_ino)
            latencies.append(self.wait_receipt(client, title) - published)
        self.assertEqual(len(inodes), 3)

        # Re-writing the identical document (new inode, same publication): no re-insertion.
        count = len(client.chunks())
        self.atomic_write(self.v2, self.v2.read_text(encoding="utf-8"))
        self.assert_no_new_receipt(client, count)

        # A new occurrence with identical text is a distinct publication.
        published, _, _ = self.publish("Song C")
        latencies.append(self.wait_receipt(client, "Song C", since_count=count) - published)

        # Unicode, punctuation and an alternate-send style empty artist.
        for title, artist in (("Señor — “Live” (Remix) & Co.", "Björk/Ø"), ("Station ID: 98.5 FM!", "")):
            count = len(client.chunks())
            published, _, _ = self.publish(title, artist)
            latencies.append(self.wait_receipt(client, title, artist, since_count=count) - published)

        # Invalid input on BOTH files keeps the last metadata; audio continues.
        count = len(client.chunks())
        for bad in ("", '{"title": "Tru', "not json at all", '["title", "artist"]',
                    '{"title": 5, "artist": "A", "timestamp": "1"}',
                    '{"title": "T", "artist": "A", "timestamp": 1796877151.5}'):
            self.legacy.write_text(bad, encoding="utf-8")
            self.atomic_write(self.v2, bad)
            time.sleep(1.2)
        self.v2.unlink()
        self.legacy.unlink()
        time.sleep(1.5)
        self.assertEqual(client.chunks()[count:], [])
        self.assertIsNone(sender.proc.poll())
        self.assertEqual(client.feeding_stopped(), [])
        # ... and recovers automatically.
        published, _, _ = self.publish("Recovered D")
        latencies.append(self.wait_receipt(client, "Recovered D", since_count=count) - published)

        # A failed authoritative replacement leaves the previous v2 intact.
        # Neither a newer legacy timestamp nor malformed v2 can switch sources.
        count = len(client.chunks())
        with patch("isadoraair.now_playing.os.replace", side_effect=OSError(28, "No space left")):
            published, _, outcome = self.publish("Written only in place E")
        self.assertIsInstance(outcome["authoritative"], OSError)
        self.assertEqual(now_playing.read(self.v2)["title"], "Recovered D")
        self.assertEqual([p.name for p in self.dir.glob(".now_playing_v2.*")], [])
        self.assert_no_new_receipt(client, count)
        self.atomic_write(self.v2, "invalid")
        self.assert_no_new_receipt(client, count)
        published, _, _ = self.publish("Back to authoritative F")
        self.wait_receipt(client, "Back to authoritative F", since_count=count)

        # Rapid consecutive changes coalesce; the latest is always delivered.
        count = len(client.chunks())
        for title in ("Rapid 1", "Rapid 2", "Rapid 3"):
            self.publish(title)
            time.sleep(0.15)
        self.wait_receipt(client, "Rapid 3", since_count=count)
        time.sleep(1.5)
        rapid = [t for _, _, t in client.chunks()[count:]]
        self.assertEqual(rapid[-1], "Rapid 3")
        self.assertEqual(rapid, sorted(rapid))                          # never reordered
        self.assertEqual(len(rapid), len(set(rapid)))                   # never repeated

        # A same-boot restore clears volatile state before the older writer starts.
        count = len(client.chunks())
        self.legacy.unlink()
        self.v2.unlink()
        now_playing.publish_legacy(now_playing.make_snapshot("Old engine G", "Artist"), self.legacy)
        self.wait_receipt(client, "Old engine G", since_count=count)

        self.assertIsNone(sender.proc.poll())
        self.assertEqual(client.feeding_stopped(), [])
        # No metadata was ever delivered twice for one publication.
        log = "\n".join(l for _, l in sender.snapshot())
        self.assertNotIn("metadata insertion failed", log)
        print(f"\nR0157-METRIC v7 publish->client latency s: n={len(latencies)} "
              f"min={min(latencies):.3f} median={statistics.median(latencies):.3f} max={max(latencies):.3f}")
        self.assertLess(max(latencies), 2.5)

    def test_v6_lkg_stream_advances_and_v7_stream_recovers(self):
        """Use the frozen v6 reader and then the v7 reader on the same publications."""
        self.assertTrue(now_playing.ensure_legacy_placeholder(self.legacy))   # what _start_group does
        client, sender = self.start("v6")
        latencies = []
        for i in range(6):
            count = len(client.chunks())
            published, _, outcome = self.publish(f"Fallback {i}")
            self.assertEqual(outcome, {"authoritative": None, "compatibility": None})
            latencies.append(self.wait_receipt(client, f"Fallback {i}", since_count=count) - published)
            time.sleep(0.6)
        self.assertIsNone(sender.proc.poll())
        self.assertEqual(client.feeding_stopped(), [])
        print(f"\nR0157-METRIC v6 fallback publish->client latency s: n={len(latencies)} "
              f"min={min(latencies):.3f} median={statistics.median(latencies):.3f} max={max(latencies):.3f}")

        # The manager's separate lifecycle tests verify the exact fallback and
        # promotion decisions. Here both scripts actually deliver to a receiver.
        self._stop_all()
        self.processes.clear()
        self.port = free_port()
        client, sender = self.start("v7")
        self.wait_receipt(client, "Fallback 5")
        count = len(client.chunks())
        self.publish("Promoted v7")
        self.wait_receipt(client, "Promoted v7", since_count=count)
        self.assertIsNone(sender.proc.poll())
        self.assertEqual(client.feeding_stopped(), [])

    def test_clock_correction_and_restoration_follow_file_authority(self):
        corrected = time.time()
        self.publish("Before correction", now=corrected + 3600)
        client, sender = self.start("v7")
        self.wait_receipt(client, "Before correction")
        count = len(client.chunks())
        for number in range(3):
            title = f"Legacy-only track {number}"
            with patch.object(now_playing, "publish_authoritative", side_effect=OSError(28, "No space left")):
                _, _, outcome = self.publish(title, now=corrected + number)
            self.assertIsInstance(outcome["authoritative"], OSError)
            self.assertEqual(now_playing.read(self.legacy)["title"], title)
            self.assert_no_new_receipt(client, count, hold=1.3)
        for number in range(3):
            title = f"Clock corrected {number}"
            self.publish(title, now=corrected + 3 + number)
            self.wait_receipt(client, title, since_count=count)
            count = len(client.chunks())
        self.assertIsNone(sender.proc.poll())
        self.assertEqual(client.feeding_stopped(), [])

        # Start fresh readers with the restored, v2-free runtime and an older engine.
        self._stop_all()
        self.processes.clear()
        self.port = free_port()
        self.legacy.unlink()
        self.v2.unlink()
        now_playing.publish_legacy(now_playing.make_snapshot("Restored engine", "Artist", now=corrected + 4), self.legacy)
        client, sender = self.start("v7")
        self.wait_receipt(client, "Restored engine")
        count = len(client.chunks())
        self.publish("Authoritative engine", now=corrected + 2)
        self.wait_receipt(client, "Authoritative engine", since_count=count)
        self.assertIn("now_playing: using the authoritative file", "\n".join(line for _, line in sender.snapshot()))
        self.assertEqual(client.feeding_stopped(), [])

    def test_reader_overhead(self):
        """Idle CPU of the v7 sender (polling) against the v6 sender (file.watch),
        same synthetic source and destination, measured over the same window."""
        results = {}
        for fmt in ("v6", "v7"):
            if fmt == "v6":
                now_playing.ensure_legacy_placeholder(self.legacy)
            self.publish("Overhead")
            client, sender = self.start(fmt)
            time.sleep(2.0)
            before, started = sender.cpu_seconds(), time.time()
            time.sleep(8.0)
            results[fmt] = (sender.cpu_seconds() - before) / (time.time() - started)
            self._stop_all()
            self.processes = []
            self.port = free_port()
        print(f"\nR0157-METRIC sender CPU fraction of one core (sine + mp3 64k + metadata reader): "
              f"v6 file.watch={results['v6']:.4f} v7 1 s poll={results['v7']:.4f} "
              f"delta={results['v7'] - results['v6']:+.4f}")
        self.assertLess(results["v7"] - results["v6"], 0.05)
