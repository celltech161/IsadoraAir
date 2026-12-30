"""r0194: audio-gap captures: the request, the collector, the store, and who may do what."""
import fcntl
import io
import json
import os
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from hardware.models import AudioPipeline
from library.management.commands import collect_audio_gap
from library.services import audio_gap_events, audio_gap_history
from monitoring.services import gap_captures


class CaptureSetup:
    """A history, an engine state and a captures folder of its own; the collector is started by the test."""

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.history = self.base / "history"
        self.captures = self.base / "state" / "captures"
        post = self.base / "post.json"
        post.write_text('{"frame_count": 9}')
        for target, name, value in (
            (audio_gap_history, "HISTORY_DIR", self.history), (gap_captures, "CAPTURES_DIR", self.captures),
            (gap_captures, "POST_AUDIO_PATH", post), (collect_audio_gap, "RUN", self.base), (gap_captures, "MIN_FREE_BYTES", 0),
        ):
            self.enterContext(mock.patch.object(target, name, value))
        # Defaults bound at definition time.
        for function in (audio_gap_history.segments, audio_gap_history.read_status, audio_gap_history.read_records):
            self.enterContext(mock.patch.object(function, "__defaults__", (self.history, *function.__defaults__[1:])))
        self.popen = self.enterContext(mock.patch.object(gap_captures, "subprocess")).Popen
        pipeline = AudioPipeline.load()
        pipeline.audio_gap_diagnostics_enabled = True
        pipeline.save()
        (self.base / "engine_state.json").write_text(json.dumps({
            "transport": "PLAYING", "manual_mode": False, "decks": {"A": {"title": "Song", "track_id": 5}}, "queue": [{"title": str(i)} for i in range(20)],
            "remote_dj_owner": {"username": "somebody"}, "remote_dj_connection": {"ip": "203.0.113.9"}}))
        self.writer = audio_gap_history.RollingHistory(self.history, require_ram=False)
        self.writer.open()
        self.addCleanup(self.writer.close)
        self.record(60)

    def record(self, seconds, **more):
        now = time.time()
        for i in range(seconds):
            self.writer.append({"wall_ts": now - seconds + i, "post": {"frame_count": i}, **more})
        self.writer.flush()

    def settings(self, **values):
        AudioPipeline.objects.filter(pk=1).update(**values)

    def collect(self, capture_id, **patches):
        with mock.patch.object(collect_audio_gap.time, "sleep"), mock.patch.object(collect_audio_gap.os, "nice"), \
                mock.patch.object(collect_audio_gap, "run", return_value="a line\n"):
            call_command("collect_audio_gap", capture_id)
        return gap_captures.load(capture_id)


class CaptureCase(CaptureSetup, TestCase):
    pass


class StoreTests(CaptureCase):
    def test_the_history_is_safe_before_anything_else_happens(self):
        capture, created = gap_captures.start()
        self.assertTrue(created)
        folder = self.captures / capture["id"]
        self.assertEqual(len(audio_gap_history.read_records(folder / "history")), len(audio_gap_history.read_records(self.history)))
        self.assertEqual(self.popen.call_args.args[0][2:], ["collect_audio_gap", capture["id"]])
        self.assertTrue(self.popen.call_args.kwargs["start_new_session"])
        self.assertEqual(capture["state"], "collecting")
        self.assertAlmostEqual(capture["requested_at"], time.time(), delta=2)
        for path in (self.history, ):       # the engine restarts and its RAM history goes: the capture stays
            for segment in path.iterdir():
                segment.unlink()
        self.assertTrue(audio_gap_history.read_records(folder / "history"))

    def test_a_second_press_joins_the_running_capture(self):
        first, _ = gap_captures.start()
        second, created = gap_captures.start()
        self.assertFalse(created)
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(len(second["presses"]), 2)
        self.assertEqual(self.popen.call_count, 1)

    def test_a_late_second_press_extends_the_collection_within_a_limit(self):
        first, _ = gap_captures.start()
        real = time.time()
        with mock.patch.object(gap_captures.time, "time", return_value=real + 40), \
                mock.patch.object(gap_captures, "availability", return_value=("ready", "", {})):
            second, created = gap_captures.start()
        self.assertFalse(created)
        self.assertAlmostEqual(second["collect_until"], real + 85, delta=1)
        self.assertEqual(second["requested_at"], first["requested_at"])
        gap_captures.update(self.captures / first["id"], lambda value: value.update(collect_until=real + 149))
        with mock.patch.object(gap_captures.time, "time", return_value=real + 148), \
                mock.patch.object(gap_captures, "availability", return_value=("ready", "", {})):
            self.assertAlmostEqual(gap_captures.start()[0]["collect_until"], real + 150, delta=1)

    def test_simultaneous_presses_make_one_capture(self):
        # Threads share no test transaction: the availability query is answered here.
        status = audio_gap_history.read_status()
        results = []
        with mock.patch.object(gap_captures, "availability", return_value=("ready", "", status)), \
                mock.patch.object(gap_captures, "_storage_limit", return_value=10 ** 9):
            threads = [threading.Thread(target=lambda: results.append(gap_captures.start())) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(created for _capture, created in results), [False] * 7 + [True])
        self.assertEqual(len({capture["id"] for capture, _created in results}), 1)
        self.assertEqual(len(gap_captures.listing()), 1)
        self.assertEqual(len(gap_captures.listing()[0]["presses"]), 8)

    def test_refusals_say_why_and_leave_nothing(self):
        def refused(text):
            with self.assertRaisesRegex(gap_captures.CaptureRefused, text):
                gap_captures.start()
            self.assertEqual([p for p in self.captures.glob("*") if not p.name.startswith(".adm")] if self.captures.exists() else [], [])
        with mock.patch.object(gap_captures.shutil, "disk_usage", return_value=mock.Mock(free=10)):
            refused("disk is almost full")
        with mock.patch.object(gap_captures.shutil, "copyfile", side_effect=OSError(28, "No space left on device")):
            refused("No space left")
        self.settings(audio_gap_diagnostics_enabled=False)
        refused("switched off")
        self.settings(audio_gap_diagnostics_enabled=True)
        self.writer.close()
        refused("next engine restart")

    def test_states_of_the_page(self):
        self.assertEqual(gap_captures.availability()[0], "ready")
        self.assertEqual(gap_captures.availability(time.time() + 60)[0], "stale")
        (self.history / "status.json").write_text(json.dumps({"state": "not_ram_backed", "updated": time.time(), "error": "on ext4"}))
        state, message, _ = gap_captures.availability()
        self.assertEqual(state, "unavailable")
        self.assertIn("ext4", message)
        (self.history / "status.json").unlink()
        self.assertEqual(gap_captures.availability()[0], "waiting")

    def test_a_segment_that_expires_during_the_copy_is_skipped(self):
        real, segments = gap_captures.shutil.copyfile, audio_gap_history.segments()
        ghost = self.history / "h-0000000000001-aaaaaaaa-00001.jsonl.gz"
        with mock.patch.object(audio_gap_history, "segments", return_value=[ghost, *segments]):
            self.assertEqual(gap_captures.copy_history(self.base / "copy"), segments)
        self.assertIs(real, gap_captures.shutil.copyfile)

    def make(self, at, kind="manual", size=1000, state="complete", capture_id=None):
        folder = self.captures / (capture_id or f"20260101-000000-{at:08x}")
        folder.mkdir(parents=True)
        (folder / "blob.gz").write_bytes(b"x" * size)
        (folder / "capture.json").write_text(json.dumps({
            "id": folder.name, "kind": kind, "requested_at": at, "state": state, "collect_until": at, "unavailable": [],
            "presses": [{"at": at, "kind": kind}], "history": {"from": at, "to": at}, "source": "", "notes": ""}))
        return folder.name

    def test_pruning_takes_automatic_ones_first_then_the_oldest(self):
        megabyte = 1024 * 1024
        manual = [self.make(i, size=30 * megabyte) for i in (1, 2, 3)]
        automatic = [self.make(i, "automatic", size=30 * megabyte) for i in (4, 5)]
        self.settings(audio_gap_capture_storage_mb=100)
        gap_captures.prune()
        self.assertEqual({c["id"] for c in gap_captures.listing()}, set(manual))
        self.settings(audio_gap_capture_storage_mb=70)
        gap_captures.prune()
        self.assertEqual({c["id"] for c in gap_captures.listing()}, set(manual[1:]))
        self.assertTrue(automatic)

    def test_pruning_and_deleting_leave_a_capture_in_use(self):
        used = self.make(1, size=200 * 1024 * 1024 // 100)
        self.settings(audio_gap_capture_storage_mb=100)
        with gap_captures._flock(self.captures / used / ".busy", fcntl.LOCK_SH):
            with mock.patch.object(gap_captures, "_storage_limit", return_value=1):
                gap_captures.prune()
            self.assertEqual(gap_captures.delete([used]), ([], [used]))
        self.assertEqual(gap_captures.delete([used]), ([used], []))
        self.assertEqual(gap_captures.listing(), [])

    def test_number_of_captures_is_limited(self):
        with mock.patch.object(gap_captures, "MAX_CAPTURES", 3):
            for i in range(1, 6):
                self.make(i)
            gap_captures.start()
            self.assertEqual(len(gap_captures.listing()), 3)

    def test_an_interrupted_collection_ends_as_partial(self):
        capture, _ = gap_captures.start()
        later = capture["collect_until"] + gap_captures.OVERDUE_S + 1
        with gap_captures.collector_lock(capture["id"]):
            self.assertEqual(gap_captures.load(capture["id"], later)["state"], "collecting")     # slow, but alive
        value = gap_captures.load(capture["id"], later)
        self.assertEqual(value["state"], "partial")
        self.assertIn("interrupted", value["unavailable"][0]["reason"])
        self.assertTrue(audio_gap_history.read_records(self.captures / capture["id"] / "history"))

    def test_a_collector_that_cannot_start_is_reported(self):
        self.popen.side_effect = OSError(11, "Resource temporarily unavailable")
        capture, _ = gap_captures.start()
        self.assertEqual(capture["state"], "partial")

    def test_leftovers_of_a_killed_request_are_cleared(self):
        (self.captures / ".new-x").mkdir(parents=True)
        (self.captures / ".deleting-y").mkdir()
        gap_captures.prune()
        self.assertEqual(list(self.captures.glob(".[nd]*")), [])


class CollectorTests(CaptureCase):
    def test_a_complete_package(self):
        capture, _ = gap_captures.start()
        gap_captures.annotate(capture["id"], source="hd", notes="half a second")
        self.record(5)
        value = self.collect(capture["id"])
        self.assertEqual([i["item"] for i in value["unavailable"] if i["item"] != "state-at-press/alsa.txt"], [])
        self.assertIn(value["state"], ("complete", "partial"))
        self.assertEqual((value["source"], value["notes"]), ("hd", "half a second"))
        with gap_captures.package(capture["id"]) as content, zipfile.ZipFile(content) as archive:
            names = {name.split("/", 1)[1] for name in archive.namelist()}
            state = json.loads(archive.read(f"audio-gap-{capture['id']}/state-at-press/engine.json"))["content"]
            told = json.loads(archive.read(f"audio-gap-{capture['id']}/capture.json"))
        for wanted in ("capture.json", "README.txt", "summary.txt", "playout.json", "jobs.json", "events.json", "journal-audio.txt",
                       "journal-services.txt", "journal-kernel.txt", "silence-events.json", "sessions.json", "release.json", "host.txt"):
            self.assertIn(wanted, names)
        self.assertTrue(any(n.startswith("history/h-") for n in names) and any(n.startswith("history-after/h-") for n in names))
        self.assertFalse(any("/." in f"/{n}" for n in names), names)
        self.assertEqual(told["notes"], "half a second")
        self.assertEqual(len(state["queue"]), 6)
        self.assertNotIn("remote_dj_owner", state)
        self.assertNotIn("remote_dj_connection", state)

    def test_missing_evidence_is_named_and_the_rest_is_kept(self):
        capture, _ = gap_captures.start()
        (self.base / "engine_state.json").unlink()
        with mock.patch.object(collect_audio_gap.Command, "playout", side_effect=RuntimeError("database password=hunter2222 gone")):
            value = self.collect(capture["id"])
        self.assertEqual(value["state"], "partial")
        missing = {i["item"]: i["reason"] for i in value["unavailable"]}
        self.assertIn("state-at-press/engine.json", missing)
        self.assertNotIn("hunter2222", missing["playout.json"])
        self.assertTrue((self.captures / capture["id"] / "jobs.json").exists())

    def test_an_engine_restart_during_collection_is_marked(self):
        capture, _ = gap_captures.start()
        self.writer.close()
        again = audio_gap_history.RollingHistory(self.history, require_ram=False)
        again.open()
        self.addCleanup(again.close)
        again.append({"wall_ts": time.time() + 1, "post": {"frame_count": 1}})
        again.flush()
        self.collect(capture["id"])
        sessions = json.loads((self.captures / capture["id"] / "sessions.json").read_text())
        self.assertEqual([s["engine_session"] for s in sessions if "engine_session" in s], [self.writer.session, again.session])
        self.assertTrue(any(s.get("encoder_restarted") for s in sessions))

    @override_settings(SECRET_KEY="the-secret-key-of-this-test", SOME_API_TOKEN="abcdef123456")
    def test_text_is_stripped_of_secrets_and_addresses(self):
        text = collect_audio_gap.clean(
            "the-secret-key-of-this-test abcdef123456 postgres://u:pw@db/x PASSWORD=hunter22 'api_key': 'zzz' Bearer abcdefgh12345 "
            "a.b@example.org 203.0.113.7 2001:db8:0:1:2:3:4:5 127.0.0.1 12:34:56.789 delay=1.2.3 Track 32719")
        for gone in ("the-secret", "abcdef123456", "u:pw", "hunter22", "zzz", "abcdefgh12345", "example.org", "203.0.113.7", "2001:db8"):
            self.assertNotIn(gone, text)
        for kept in ("127.0.0.1", "12:34:56.789", "delay=1.2.3", "Track 32719"):
            self.assertIn(kept, text)

    def test_automatic_capture_obeys_the_switch(self):
        with mock.patch.object(collect_audio_gap.time, "sleep"), mock.patch.object(collect_audio_gap.os, "nice"), \
                mock.patch.object(collect_audio_gap, "run", return_value="x\n"):
            call_command("collect_audio_gap", "--automatic", "C stood still", "--at", str(time.time() - 3))
            self.assertEqual(gap_captures.listing(), [])
            self.settings(audio_gap_auto_capture_enabled=True)
            call_command("collect_audio_gap", "--automatic", "C stood still", "--at", str(time.time() - 3))
        (value,) = gap_captures.listing()
        self.assertEqual((value["kind"], value["reason"]), ("automatic", "C stood still"))
        self.assertNotEqual(value["state"], "collecting")
        self.popen.assert_not_called()

    def test_unknown_captures_are_refused(self):
        for name in ("../../etc", "20260101-000000-00000000", ""):
            with self.assertRaises(CommandError):
                call_command("collect_audio_gap", name)

    def test_command_output_is_bounded(self):
        with mock.patch.object(collect_audio_gap, "TEXT_MAX", 1000):
            self.assertLessEqual(len(collect_audio_gap.run("seq", "1", "100000")), 1000)
        with mock.patch.object(collect_audio_gap, "COMMAND_TIMEOUT_S", 0.2), self.assertRaises(Exception):
            collect_audio_gap.run("sleep", "5")


@override_settings(SECURE_SSL_REDIRECT=False)
class ViewTests(CaptureCase):
    def setUp(self):
        super().setUp()
        users = get_user_model().objects
        self.admin = users.create_superuser("chief", password="x")
        self.staff = users.create_user("helper", password="x")
        self.client.force_login(self.admin)

    def post(self, name, body=None, client=None, **kwargs):
        return (client or self.client).post(reverse(f"monitoring:{name}", kwargs=kwargs or None), json.dumps(body or {}), content_type="application/json")

    def test_capture_annotate_download_delete(self):
        answer = self.post("gap-capture")
        self.assertEqual(answer.status_code, 202, answer.content)
        capture_id = answer.json()["capture"]["id"]
        pressed = answer.json()["capture"]["requested_at"]
        self.assertFalse(self.post("gap-capture").json()["created"])
        notes = "<script>alert(1)</script>\nline two"
        answer = self.post("gap-notes", {"source": "fm", "notes": notes}, capture_id=capture_id)
        self.assertEqual((answer.json()["capture"]["notes"], answer.json()["capture"]["source_label"]), (notes, "FM"))
        self.assertEqual(answer.json()["capture"]["requested_at"], pressed)
        with gap_captures.collector_lock(capture_id):
            self.assertEqual(self.client.get(reverse("monitoring:gap-download", args=[capture_id])).status_code, 409)
            self.assertEqual(self.post("gap-delete", {"ids": [capture_id]}).json()["busy"], [capture_id])
        self.collect(capture_id)
        answer = self.client.get(reverse("monitoring:gap-download", args=[capture_id]))
        self.assertIn(f"audio-gap-{capture_id}.zip", answer["Content-Disposition"])
        with zipfile.ZipFile(io.BytesIO(b"".join(answer.streaming_content))) as archive:
            self.assertIsNone(archive.testzip())
        self.assertIn("samples=", self.client.get(reverse("monitoring:gap-detail", args=[capture_id])).json()["summary"])
        listed = self.client.get(reverse("monitoring:gap-status")).json()
        self.assertTrue(listed["ready"])
        self.assertGreater(listed["captures"][0]["bytes"], 0)
        self.assertEqual(self.post("gap-delete", {"ids": [capture_id]}).json(), {"deleted": [capture_id], "busy": []})
        self.assertEqual(self.client.get(reverse("monitoring:gap-detail", args=[capture_id])).status_code, 404)

    def test_every_action_needs_the_capability(self):
        capture_id = gap_captures.start()[0]["id"]
        client = Client()
        for user in (None, self.staff):
            if user:
                client.force_login(user)
            for answer in (self.post("gap-capture", client=client), self.post("gap-delete", {"ids": [capture_id]}, client=client),
                           self.post("gap-notes", {"notes": "x"}, client=client, capture_id=capture_id),
                           client.get(reverse("monitoring:gap-detail", args=[capture_id])),
                           client.get(reverse("monitoring:gap-download", args=[capture_id]))):
                self.assertIn(answer.status_code, (302, 403))
            status = client.get(reverse("monitoring:gap-status"))
            if status.status_code == 200:
                self.assertEqual(status.json(), {"visible": False, "captures": []})
        self.assertEqual(gap_captures.load(capture_id)["notes"], "")

    def test_csrf_and_methods(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(self.post("gap-capture", client=client).status_code, 403)
        for name in ("gap-capture", "gap-delete"):
            self.assertEqual(self.client.get(reverse(f"monitoring:{name}")).status_code, 405)
        self.assertEqual(gap_captures.listing(), [])

    def test_bad_input(self):
        capture_id = gap_captures.start()[0]["id"]
        for body in ({"source": "moon"}, {"notes": "x" * 2001}, {"notes": 5}, []):
            self.assertEqual(self.post("gap-notes", body or [1], capture_id=capture_id).status_code, 400, body)
        for ids in (None, [], "x", [1], ["x"] * 101):
            self.assertEqual(self.post("gap-delete", {"ids": ids}).status_code, 400)

    def test_names_never_leave_the_folder(self):
        outside = self.base / "state" / "precious"
        outside.mkdir(parents=True, exist_ok=True)
        (outside / "file").write_text("keep")
        self.captures.mkdir(exist_ok=True)
        os.symlink(outside, self.captures / "20260101-000000-0000abcd")
        answer = self.post("gap-delete", {"ids": ["../precious", "..", "/etc", ".", "20260101-000000-0000abcd", "20260101-000000-0000abcd\n"]})
        self.assertEqual(answer.json(), {"deleted": [], "busy": []})
        self.assertEqual((outside / "file").read_text(), "keep")
        for name in ("..%2Fprecious", "20260101-000000-0000abcd", "x"):
            self.assertEqual(self.client.get(f"/monitoring/api/audio-gaps/{name}/").status_code, 404)

    def test_hidden_when_switched_off_but_history_stays(self):
        capture_id = gap_captures.start()[0]["id"]
        self.settings(audio_gap_diagnostics_enabled=False)
        status = self.client.get(reverse("monitoring:gap-status")).json()
        self.assertFalse(status["visible"])
        self.assertEqual([c["id"] for c in status["captures"]], [capture_id])
        self.assertEqual(self.post("gap-capture").status_code, 409)

    def test_the_button_is_beside_the_release_line(self):
        page = self.client.get(reverse("monitoring:dashboard")).content.decode()
        self.assertRegex(page, r'id="monRelease" class="mon-release-line"></div>\s*<button type="button" id="gapCapture"[^>]*hidden')
        self.assertLess(page.index('id="gapCapture"'), page.index('id="monGroups"'))
        self.assertNotIn("alert(1)", page)

    def test_deleting_touches_no_station_record(self):
        from library.models import PlayEvent, Track
        from monitoring.models import SystemEvent
        capture_id = gap_captures.start()[0]["id"]
        before = (Track.objects.count(), PlayEvent.objects.count())
        self.post("gap-delete", {"ids": [capture_id]})
        self.assertEqual((Track.objects.count(), PlayEvent.objects.count()), before)
        self.assertTrue(SystemEvent.objects.filter(title="Audio-gap capture deleted").exists())
        self.assertEqual(audio_gap_events.STATE_DIR, Path("/var/lib/isadoraair/audio-gaps"))
