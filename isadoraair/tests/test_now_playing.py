"""r0157 (roadmap 1.27): Now Playing publication and the reader contract.

Every test writes into its own temporary directory; nothing names the
station's /run/isadoraair.
"""
import json
import os
import stat
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase

from isadoraair import now_playing


class RuntimeDirMixin:
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.v2 = self.dir / "now_playing_v2.json"
        self.legacy = self.dir / "now_playing.json"

    def temporaries(self):
        return sorted(p.name for p in self.dir.iterdir() if p.name.startswith("."))

    def publish(self, title, artist="Artist", now=None):
        snapshot = now_playing.make_snapshot(title, artist, now=now)
        outcome = now_playing.publish(snapshot, authoritative_path=self.v2, legacy_path=self.legacy)
        return snapshot, outcome


class SnapshotShapeTests(SimpleTestCase):
    def test_all_three_values_are_strings_and_one_timestamp(self):
        snapshot = now_playing.make_snapshot("Song", "Artist", now=1796877151.123456)
        self.assertEqual(snapshot, {"title": "Song", "artist": "Artist", "timestamp": "1796877151.123456"})
        self.assertTrue(all(isinstance(v, str) for v in snapshot.values()))

    def test_validate_accepts_the_contract_and_ignores_extra_keys(self):
        self.assertEqual(now_playing.validate({"title": "", "artist": "", "timestamp": "0", "x": 1}),
                         {"title": "", "artist": "", "timestamp": "0"})

    def test_validate_rejects_wrong_shapes(self):
        for data in (None, [], "text", 3, {"title": "T", "artist": "A"},
                     {"title": "T", "artist": None, "timestamp": "1"},
                     {"title": 1, "artist": "A", "timestamp": "1"},
                     {"title": "T", "artist": "A", "timestamp": 1.0},
                     {"title": "T", "artist": "A", "timestamp": ""},
                     {"title": "T", "artist": "A", "timestamp": "nan"},
                     {"title": "T", "artist": "A", "timestamp": "inf"},
                     {"title": "T", "artist": "A", "timestamp": "-5"},
                     {"title": "T", "artist": "A", "timestamp": "soon"}):
            with self.subTest(data=data):
                self.assertIsNone(now_playing.validate(data))


class ReadAndSelectTests(RuntimeDirMixin, SimpleTestCase):
    def test_read_rejects_missing_empty_torn_malformed_and_oversized(self):
        self.assertIsNone(now_playing.read(self.v2))
        for content in (b"", b'{"title": "Tom', b"not json", b"\xff\xfe", b"[]",
                        b'{"title": "T", "artist": "A", "timestamp": "' + b"9" * (70 * 1024) + b'"}'):
            with self.subTest(content=content[:20]):
                self.v2.write_bytes(content)
                self.assertIsNone(now_playing.read(self.v2))

    def test_read_preserves_unicode(self):
        self.v2.write_text(json.dumps({"title": "Señor — “Live”", "artist": "Björk", "timestamp": "1"},
                                      ensure_ascii=False), encoding="utf-8")
        self.assertEqual(now_playing.read(self.v2)["title"], "Señor — “Live”")

    def test_legacy_is_used_only_while_v2_is_absent(self):
        self.assertEqual(now_playing.read_current(self.v2, self.legacy), (None, None))
        legacy = now_playing.make_snapshot("Legacy", "Artist", now=1000)
        now_playing.publish_legacy(legacy, self.legacy)
        self.assertEqual(now_playing.read_current(self.v2, self.legacy), (legacy, "compatibility"))
        for stamp in (1000, 1100, 10):
            current = now_playing.make_snapshot("Current", "Artist", now=stamp)
            now_playing.publish_authoritative(current, self.v2)
            self.assertEqual(now_playing.read_current(self.v2, self.legacy), (current, "authoritative"))
        self.v2.write_text("malformed")
        self.assertEqual(now_playing.read_current(self.v2, self.legacy), (None, None))

    def test_first_authoritative_publication_wins_during_legacy_read(self):
        legacy = now_playing.make_snapshot("Legacy", "", now=1000)
        current = now_playing.make_snapshot("Current", "", now=100)
        now_playing.publish_legacy(legacy, self.legacy)

        def legacy_read(path):
            self.assertEqual(path, self.legacy)
            now_playing.publish_authoritative(current, self.v2)
            return legacy

        with mock.patch.object(now_playing, "read", side_effect=legacy_read):
            self.assertEqual(now_playing.read_current(self.v2, self.legacy), (current, "authoritative"))


class AuthoritativePublicationTests(RuntimeDirMixin, SimpleTestCase):
    def test_publication_replaces_the_inode_and_leaves_no_temporary(self):
        snapshot, outcome = self.publish("One")
        self.assertEqual(outcome, {"authoritative": None, "compatibility": None})
        first = self.v2.stat().st_ino
        self.publish("Two")
        self.assertNotEqual(self.v2.stat().st_ino, first)
        self.assertEqual(now_playing.read(self.v2)["title"], "Two")
        self.assertEqual(self.temporaries(), [])

    def test_both_files_carry_the_same_snapshot(self):
        snapshot, _ = self.publish("Same event", now=1796877151.25)
        self.assertEqual(json.loads(self.v2.read_text(encoding="utf-8")), snapshot)
        self.assertEqual(json.loads(self.legacy.read_text(encoding="utf-8")), snapshot)

    def test_legacy_file_is_written_in_place(self):
        self.publish("One")
        inode = self.legacy.stat().st_ino
        self.publish("Two")
        self.assertEqual(self.legacy.stat().st_ino, inode)

    def test_reader_mode_is_0644_under_a_restrictive_umask(self):
        previous = os.umask(0o077)
        try:
            self.publish("One")
        finally:
            os.umask(previous)
        self.assertEqual(stat.S_IMODE(self.v2.stat().st_mode), 0o644)

    def test_failed_replace_preserves_previous_file_and_removes_temporary(self):
        self.publish("Good", now=10)
        with mock.patch("isadoraair.now_playing.os.replace", side_effect=OSError(28, "No space left")):
            _, outcome = self.publish("Lost", now=20)
        self.assertIsInstance(outcome["authoritative"], OSError)
        self.assertIsNone(outcome["compatibility"])                    # still attempted
        self.assertEqual(now_playing.read(self.v2)["title"], "Good")
        self.assertEqual(now_playing.read(self.legacy)["title"], "Lost")
        self.assertEqual(self.temporaries(), [])
        self.assertEqual(now_playing.read_current(self.v2, self.legacy),
                         (now_playing.read(self.v2), "authoritative"))
        recovered, _ = self.publish("Recovered", now=9)
        self.assertEqual(now_playing.read_current(self.v2, self.legacy), (recovered, "authoritative"))

    def test_failed_write_preserves_previous_file_and_removes_temporary(self):
        self.publish("Good", now=10)
        with mock.patch("isadoraair.now_playing.os.write", side_effect=OSError(5, "EIO")):
            _, outcome = self.publish("Lost", now=20)
        self.assertIsInstance(outcome["authoritative"], OSError)
        self.assertEqual(now_playing.read(self.v2)["title"], "Good")
        self.assertEqual(self.temporaries(), [])

    def test_compatibility_failure_does_not_prevent_authoritative(self):
        self.legacy.mkdir()                                             # in-place write will fail
        _, outcome = self.publish("Only v2")
        self.assertIsInstance(outcome["compatibility"], OSError)
        self.assertIsNone(outcome["authoritative"])
        self.assertEqual(now_playing.read(self.v2)["title"], "Only v2")

    def test_concurrent_readers_never_see_a_partial_authoritative_document(self):
        stop = threading.Event()
        bad = []
        self.publish("seed " + "x" * 4000)

        def reader():
            while not stop.is_set():
                with open(self.v2, "rb") as handle:
                    raw = handle.read()
                try:
                    if now_playing.validate(json.loads(raw)) is None:
                        bad.append(raw[:40])
                except ValueError:
                    bad.append(raw[:40])

        threads = [threading.Thread(target=reader) for _ in range(2)]
        for t in threads:
            t.start()
        try:
            for i in range(400):
                self.publish(f"song {i} " + "y" * (i * 10 % 4000))
        finally:
            stop.set()
            for t in threads:
                t.join()
        self.assertEqual(bad, [])

    def test_stale_temporaries_are_swept_but_placeholder_temporaries_are_not(self):
        (self.dir / ".now_playing_v2.abc.tmp").write_text("x")
        (self.dir / ".now_playing_placeholder.abc.tmp").write_text("x")
        self.assertEqual(now_playing.remove_stale_temporaries(self.dir), 1)
        self.assertEqual(self.temporaries(), [".now_playing_placeholder.abc.tmp"])


class LegacyPlaceholderTests(RuntimeDirMixin, SimpleTestCase):
    def test_creates_a_complete_placeholder_that_never_outranks_a_publication(self):
        self.assertTrue(now_playing.ensure_legacy_placeholder(self.legacy))
        self.assertEqual(json.loads(self.legacy.read_text()), {"title": "", "artist": "", "timestamp": "0"})
        self.assertEqual(stat.S_IMODE(self.legacy.stat().st_mode), 0o644)
        self.assertEqual(self.temporaries(), [])

    def test_never_overwrites_an_engine_publication(self):
        snapshot, _ = self.publish("Real")
        self.assertFalse(now_playing.ensure_legacy_placeholder(self.legacy))
        self.assertEqual(json.loads(self.legacy.read_text()), snapshot)

    def test_publication_landing_between_check_and_create_wins(self):
        """The r0156 race: the engine publishes after the existence check but
        before the placeholder is created. link() refuses to replace it."""
        real_exists = Path.exists
        state = {}

        def exists_then_publish(path):
            result = real_exists(path)
            if path == self.legacy and not state:
                state["snapshot"], _ = self.publish("Published in the window")
            return result

        with mock.patch.object(Path, "exists", exists_then_publish):
            self.assertFalse(now_playing.ensure_legacy_placeholder(self.legacy))
        self.assertEqual(json.loads(self.legacy.read_text()), state["snapshot"])
        self.assertEqual(self.temporaries(), [])

    def test_concurrent_startup_and_publication_always_end_with_the_publication(self):
        for i in range(150):
            self.legacy.unlink(missing_ok=True)
            barrier = threading.Barrier(2)
            published = {}

            def engine():
                barrier.wait()
                published["s"], _ = self.publish(f"Real {i}")

            t = threading.Thread(target=engine)
            t.start()
            barrier.wait()
            now_playing.ensure_legacy_placeholder(self.legacy)
            t.join()
            self.assertEqual(json.loads(self.legacy.read_text()), published["s"], f"iteration {i}")


class EnginePublicationTests(RuntimeDirMixin, SimpleTestCase):
    """PlaybackEngine._write_now_playing: one resolved snapshot to both files,
    failures contained and logged once per distinct failure."""

    def setUp(self):
        super().setUp()
        from library.services import engine as engine_module

        self.engine_module = engine_module
        for name, value in (("NOW_PLAYING_PATH", self.legacy), ("NOW_PLAYING_V2_PATH", self.v2)):
            patcher = mock.patch.object(engine_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.stub = SimpleNamespace()

    def write(self, track):
        self.engine_module.PlaybackEngine._write_now_playing(self.stub, track)

    @staticmethod
    def track(title="Song", artist="Artist", alt=""):
        return SimpleNamespace(title=title, artist=SimpleNamespace(name=artist) if artist else None,
                               alt_send_enabled=bool(alt), alt_send_text=alt)

    def test_one_snapshot_to_both_files(self):
        self.write(self.track("Tom Sawyer", "Rush"))
        v2 = json.loads(self.v2.read_text(encoding="utf-8"))
        self.assertEqual(v2, json.loads(self.legacy.read_text(encoding="utf-8")))
        self.assertEqual((v2["title"], v2["artist"]), ("Tom Sawyer", "Rush"))
        self.assertIsInstance(v2["timestamp"], str)
        self.assertIsNotNone(now_playing.timestamp_value(v2["timestamp"]))

    def test_alt_send_empty_artist_and_unicode(self):
        self.write(self.track("Ignored", "Ignored", alt="Señor — Live & Loud"))
        self.assertEqual(now_playing.read(self.v2)["title"], "Señor — Live & Loud")
        self.assertEqual(now_playing.read(self.v2)["artist"], "")
        self.write(self.track("Instrumental", None))
        self.assertEqual(now_playing.read(self.v2)["artist"], "")

    def test_failures_never_raise_and_are_logged_once_until_recovery(self):
        with mock.patch("isadoraair.now_playing.os.replace", side_effect=OSError(28, "No space left")), \
             mock.patch("builtins.print") as printed:
            self.write(self.track("A"))
            self.write(self.track("B"))
        self.assertEqual(printed.call_count, 1)
        self.assertIn("authoritative", printed.call_args.args[0])
        self.assertEqual(now_playing.read(self.legacy)["title"], "B")       # compatibility still written
        with mock.patch("builtins.print") as printed:
            self.write(self.track("C"))
            self.write(self.track("D"))
        self.assertEqual(printed.call_count, 1)
        self.assertIn("recovered", printed.call_args.args[0])

    def test_unexpected_exception_is_contained(self):
        with mock.patch("isadoraair.now_playing.publish", side_effect=RuntimeError("boom")), \
             mock.patch("builtins.print"):
            self.write(self.track("A"))                                     # must not raise

    def test_first_publication_sweeps_stale_temporaries(self):
        (self.dir / ".now_playing_v2.dead.tmp").write_text("x")
        self.write(self.track("A"))
        self.assertEqual(self.temporaries(), [])
