"""The file of a deleted Track is not forgotten (docs/TRACK_DELETION.md), and files no Track has can be deleted from Library Reconciliation.

Synthetic files in per-test folders, real commits, and a real process that is killed between a commit and its cleanup."""
import os
import signal
from contextlib import nullcontext
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.db import DatabaseError, ProgrammingError, connections, transaction
from django.test import Client, TransactionTestCase
from django.utils import timezone

from library.models import DeletedTrackFile, FXCart, Track, TrackIntegrityCheck
from library.services import audio_identity, guarded_deletion, library_reconciliation, source_paths, track_deletion
from library.tests.test_guarded_deletion import _Deletions
from library.tests.test_library_registration import APPLY as REGISTER, _Registration
from library.tests.test_upload_history import RestoresOverContentTypes
from monitoring.models import SystemEvent

S = DeletedTrackFile.State


def on_record(track):
    """A check has recorded which file the Track had, and with it the device it was on."""
    TrackIntegrityCheck.objects.create(track=track, state="done", requested_at=timezone.now(), finished_at=timezone.now(),
                                       source=audio_identity.stat_source(track.filepath))


class _Notes(_Deletions):
    serialized_rollback = True

    def commit(self):
        return nullcontext()

    def recent(self):
        return patch.object(track_deletion, "SOURCE_FRESHNESS_GRACE_SECONDS", 60)

    def delete(self, track):
        cleanup, reasons = guarded_deletion.delete(track.pk, check=guarded_deletion.operator_check(), user=self.user)
        self.assertEqual(reasons, [])
        return cleanup

    def note(self):
        return DeletedTrackFile.objects.get()

    def later(self, seconds=86400):
        """The waiting time of every note is over."""
        DeletedTrackFile.objects.filter(state=S.PENDING).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        return track_deletion.run_due()


class DurableCleanupTests(RestoresOverContentTypes, _Notes, TransactionTestCase):
    def test_a_clean_deletion_is_settled_at_once(self):
        track = self.track("clean")
        self.assertEqual(self.delete(track).outcome, "deleted")
        note = self.note()
        self.assertEqual((note.state, note.outcome, note.deleted_track_id, note.requested_by_name, note.next_attempt_at),
                         (S.DONE, "removed", track.pk, "guard-op", None))

    def test_a_deletion_that_is_undone_leaves_no_note_and_the_file(self):
        track = self.track("undone")
        with self.assertRaises(RuntimeError), transaction.atomic():
            track_deletion.delete_track(track, remove_source=True)
            raise RuntimeError
        self.assertEqual(DeletedTrackFile.objects.count(), 0)
        self.assertTrue(Path(track.filepath).exists())

    def test_a_file_that_changed_a_moment_ago_goes_when_its_minute_is_over(self):
        """The three files found at a station: edited or uploaded, and deleted within the same minute."""
        track = self.track("edited")
        with self.recent():
            cleanup = self.delete(track)
            self.assertEqual((cleanup.outcome, cleanup.status), ("pending", "retained_recent"))
            self.assertEqual(track_deletion.run_due(), 0, "not before its time")
            self.assertGreaterEqual((self.note().next_attempt_at - self.note().created_at).total_seconds(), 60)
            self.later()                                 # it is still recent: the safeguard holds whenever it is looked at
            self.assertTrue(Path(track.filepath).exists())
            self.assertEqual((self.note().state, self.note().attempts), (S.PENDING, 2))
        self.later()
        self.assertFalse(Path(track.filepath).exists())
        self.assertEqual((self.note().state, self.note().outcome), (S.DONE, "removed"))

    def test_the_background_analyzer_does_it(self):
        track = self.track("worker")
        with self.recent():
            self.delete(track)
        DeletedTrackFile.objects.update(next_attempt_at=timezone.now())
        call_command("analyze_tracks", stdout=StringIO())
        self.assertFalse(Path(track.filepath).exists())

    def test_the_process_ends_between_the_commit_and_the_cleanup(self):
        track = self.track("killed")
        wave = Path(track.waveform_path)
        connections.close_all()
        pid = os.fork()
        if not pid:
            try:
                with patch.object(track_deletion, "_remove", side_effect=lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)), \
                        patch.object(track_deletion, "_remove_waveform_after_commit", side_effect=lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)):
                    self.delete(track)
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), -signal.SIGKILL)
        self.assertFalse(Track.objects.filter(pk=track.pk).exists())
        self.assertTrue(Path(track.filepath).exists() and wave.exists(), "r0196 forgets both here")
        self.assertEqual((self.note().state, self.note().attempts), (S.PENDING, 0))
        self.assertEqual(track_deletion.run_due(), 0, "the request may still be at work")
        self.later()
        self.assertFalse(Path(track.filepath).exists() or wave.exists())
        self.assertEqual(self.note().state, S.DONE)

    def test_a_refused_removal_is_tried_a_few_times_and_then_needs_someone(self):
        track = self.track("refused")
        with patch.object(Path, "unlink", side_effect=PermissionError("no")):
            self.assertEqual(self.delete(track).outcome, "failed")
            tries = 1
            while self.note().state == S.PENDING:
                self.later()
                tries += 1
                self.assertLess(tries, 20)
        self.assertEqual((self.note().state, self.note().attempts, tries), (S.ATTENTION, 6, 6))
        self.assertEqual(self.later(), 0, "never for ever")
        event = SystemEvent.objects.get(title__contains="refused.flac")
        self.assertIn("was kept", event.title)
        [row] = self.client.get("/api/tracks/reconciliation/").json()["left"]
        self.assertEqual((row["rel"], row["track_id"], row["retry"], row["by"]), ("refused.flac", track.pk, True, "guard-op"))
        self.assertIn("PermissionError", row["reason"])
        self.decide(row["id"], "retry")
        self.assertEqual(track_deletion.run_due(), 1)
        self.assertFalse(Path(track.filepath).exists())

    def decide(self, pk, action, status=200):
        answer = self.client.post("/api/tracks/reconciliation/left/", {"id": pk, "action": action}, content_type="application/json")
        self.assertEqual(answer.status_code, status, answer.content)
        return answer.json()

    def test_a_busy_path_is_tried_again(self):
        track = self.track("busy")
        with patch.object(source_paths, "acquire", side_effect=track_deletion.OperationalError("locked")):
            cleanup = self.delete(track)
        self.assertEqual((cleanup.outcome, cleanup.status), ("pending", "retained_busy"))
        self.later()
        self.assertFalse(Path(track.filepath).exists())

    def test_another_file_at_the_same_place_is_never_removed(self):
        for name, change in (("rewritten", lambda p: p.write_bytes(b"a new delivery")),
                             ("replaced", lambda p: (p.unlink(), p.write_bytes(p.name.encode()))),
                             ("linked", lambda p: (p.rename(p.with_suffix(".old")), p.symlink_to(p.with_suffix(".old"))))):
            with self.subTest(name):
                track = self.track(name)
                path = Path(track.filepath)
                with self.recent():
                    self.delete(track)
                change(path)
                self.later()
                self.assertTrue(path.exists())
                note = DeletedTrackFile.objects.get(filepath=str(path))
                self.assertEqual(note.state, S.ATTENTION)
                self.assertIn(note.outcome, ("retained_replaced", "retained_invalid_path"))
                [row] = [r for r in self.client.get("/api/tracks/reconciliation/").json()["left"] if r["id"] == note.pk]
                self.assertEqual((row["exact"], row["retry"]), (False, False))
                self.decide(note.pk, "retry", 409)
                self.decide(note.pk, "keep")
                self.assertTrue(path.exists())

    def test_a_track_that_has_the_file_again_keeps_it(self):
        track = self.track("again")
        with self.recent():
            self.delete(track)
        Track.objects.create(title="again", artist=self.artist, category=self.category, filepath=track.filepath, filename="again.flac")
        self.later()
        self.assertTrue(Path(track.filepath).exists())
        self.assertEqual((self.note().state, self.note().outcome), (S.DONE, "retained_live_owner"))
        self.assertEqual(self.client.get("/api/tracks/reconciliation/").json()["left"], [])

    def test_a_cart_that_plays_the_file_keeps_it(self):
        track = self.track("cart")
        with self.recent():
            self.delete(track)
        FXCart.objects.create(name="late", filepath=track.filepath)
        self.later()
        self.assertTrue(Path(track.filepath).exists())
        self.assertEqual((self.note().state, self.note().outcome), (S.ATTENTION, "retained_in_use"))

    def test_an_unsafe_path_is_never_followed(self):
        track, real = self.track("alias"), self.library / "real.flac"
        real.write_bytes(b"real")
        Path(track.filepath).unlink()
        Path(track.filepath).symlink_to(real)
        cleanup = self.delete(track)
        self.assertEqual((cleanup.outcome, cleanup.status), ("retained", "retained_invalid_path"))
        self.assertTrue(real.exists())
        self.assertEqual(self.note().state, S.ATTENTION)

    def test_keeping_a_file_ends_it(self):
        track = self.track("keep")
        with self.recent():
            self.delete(track)
        self.decide(self.note().pk, "keep")
        self.later()
        self.assertTrue(Path(track.filepath).exists())
        self.assertEqual((self.note().state, self.note().outcome, self.note().settled_by_name), (S.DONE, "kept", "guard-op"))
        self.decide(self.note().pk, "keep", 409)

    def test_trying_twice_does_nothing_twice(self):
        track = self.track("twice")
        with self.recent():
            self.delete(track)
        self.later()
        path = Path(track.filepath)
        path.write_bytes(b"new")
        DeletedTrackFile.objects.update(next_attempt_at=timezone.now())
        self.assertEqual(track_deletion.run_due(), 0)
        self.assertTrue(path.exists())

    def test_an_import_does_not_bring_a_deleted_track_back(self):
        track = self.track("comeback")
        with self.recent():
            self.delete(track)
        said = StringIO()
        call_command("import_songs", str(self.library), stdout=said, stderr=said)
        self.assertIn(f"it was to be deleted with Track {track.pk}", said.getvalue())
        self.assertFalse(Track.objects.filter(filepath=track.filepath).exists())
        track_deletion.decide(self.note().pk, keep=True, by="x")
        self.assertIsNone(track_deletion.left_behind(track.filepath))

    def test_without_its_table_a_deletion_works_as_before(self):
        """A command that runs while an update is between its code and its migration."""
        track = self.track("early")
        with patch.object(DeletedTrackFile._base_manager.__class__, "bulk_create", side_effect=ProgrammingError("no table"), create=True), \
                patch.object(track_deletion, "_records") as records:
            records.return_value.bulk_create.side_effect = ProgrammingError("no table")
            cleanup = self.delete(track)
        self.assertEqual((cleanup.outcome, cleanup.record_id), ("deleted", None))
        self.assertFalse(Path(track.filepath).exists())

    def test_a_note_that_cannot_be_written_does_not_undo_what_is_done(self):
        track = self.track("late trouble")
        with patch.object(track_deletion, "_settle", side_effect=DatabaseError("gone")):
            cleanup = self.delete(track)
        self.assertEqual(cleanup.outcome, "deleted")
        self.later()
        self.assertEqual((self.note().state, self.note().outcome), (S.DONE, "missing"))

    def test_old_notes_are_forgotten_and_those_that_settled_themselves_are_settled(self):
        track, other = self.track("old"), self.track("gone by hand")
        self.delete(track)
        DeletedTrackFile.objects.update(settled_at=timezone.now() - timedelta(days=91))
        Path(other.filepath).rename(self.library / "real")
        Path(other.filepath).symlink_to(self.library / "real")
        self.delete(other)
        Path(other.filepath).unlink()
        track_deletion.tidy()
        self.assertEqual((self.note().filepath, self.note().state, self.note().outcome), (other.filepath, S.DONE, "missing"))


DELETE, DELETE_APPLY = "/api/tracks/reconciliation/delete/preview/", "/api/tracks/reconciliation/delete/apply/"


class UnregisteredFileTests(RestoresOverContentTypes, _Registration, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(track_deletion, "SOURCE_FRESHNESS_GRACE_SECONDS", 0))

    def put(self, rel):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rel.encode())
        return path

    def shown(self, *rels, status=200):
        return self.ask(DELETE, {"scan_id": self.report["scan_id"], "finding_ids": self.ids(*rels)}, status)

    def apply(self, shown, status=200, confirm=True, client=None):
        return self.ask(DELETE_APPLY, {"token": shown["token"], "confirm": confirm}, status, client=client)

    def test_a_file_is_deleted_after_it_was_named_and_confirmed(self):
        path, other = self.put("ROCK/stray.flac"), self.put("ROCK/other.flac")
        self.scanned()
        shown = self.shown("ROCK/stray.flac")
        self.assertEqual([(f["rel"], "error" in f) for f in shown["files"]], [("ROCK/stray.flac", False)])
        self.assertTrue(path.exists())
        self.apply(shown, 400, confirm=None)
        self.assertTrue(path.exists())
        done = self.apply(shown)
        self.assertEqual((done["deleted"], done["results"][0]["outcome"], done["results"][0]["message"]), (1, "deleted", "Audio file deleted."))
        self.assertFalse(path.exists())
        self.assertTrue(other.exists())
        self.assertEqual(self.listed(), ["ROCK/other.flac"])                                  # without a new scan
        self.assertEqual(self.client.get("/api/tracks/reconciliation/").json()["report"]["counts"]["unregistered"], 1)
        event = SystemEvent.objects.get(title__contains="deleted from the disk")
        self.assertEqual(event.detail["files"], [{"file": "ROCK/stray.flac", "outcome": "deleted"}])
        again = self.apply(shown)
        self.assertEqual((again["deleted"], again["results"][0]["outcome"]), (0, "blocked"))

    def test_what_changed_since_the_scan_or_the_preview_stays(self):
        def rewrite(path):
            path.write_bytes(b"something else")

        def link(path):
            os.link(path, path.with_suffix(".bak"))

        def symlink(path):
            path.rename(path.with_suffix(".bak"))
            path.symlink_to(path.with_suffix(".bak"))

        def cart(path):
            FXCart.objects.create(name="c", filepath=str(path))
        for change in (rewrite, link, symlink, cart):
            for when in ("scan", "preview"):
                with self.subTest(change.__name__, when=when):
                    rel = f"ROCK/{change.__name__}-{when}.flac"
                    path = self.put(rel)
                    self.scanned()
                    if when == "scan":
                        change(path)
                        shown = self.shown(rel)
                        self.assertTrue(shown["files"][0]["error"])
                        self.assertIsNone(shown["token"])
                    else:
                        shown = self.shown(rel)
                        change(path)
                        self.assertEqual(self.apply(shown)["results"][0]["outcome"], "blocked")
                    self.assertTrue(path.exists())

    def test_a_registration_wins(self):
        self.audio("ROCK/wanted.flac")
        self.scanned()
        shown, form = self.shown("ROCK/wanted.flac"), self.preview("ROCK/wanted.flac")
        self.assertEqual(self.ask(REGISTER, {"token": form["token"], "files": self.values(form)})["registered"], 1)
        answer = self.apply(shown)
        self.assertEqual(answer["results"][0]["outcome"], "blocked")
        self.assertIn("registered already", answer["results"][0]["message"])
        self.assertTrue((self.root / "ROCK/wanted.flac").exists())

    def test_a_registration_after_the_last_look_wins_too(self):
        """Between the check and the removal, which takes the path's lock again after the commit."""
        path = self.put("ROCK/raced.flac")
        self.scanned()
        shown = self.shown("ROCK/raced.flac")
        real = track_deletion._remove

        def first(target, *args, **kwargs):
            Track.objects.create(title="x", artist=self.artist, category=self.rock, filepath=str(path), filename=path.name)
            return real(target, *args, **kwargs)
        with patch.object(track_deletion, "_remove", side_effect=first):
            answer = self.apply(shown)
        self.assertEqual(answer["results"][0]["outcome"], "retained")
        self.assertIn("another Track uses it", answer["results"][0]["message"])
        self.assertTrue(path.exists())

    def test_a_file_that_may_be_arriving_and_one_of_another_part_of_the_system_stay(self):
        self.put("ROCK/new.flac")
        self.put("ROCK/theirs.flac")
        self.scanned()
        with patch.object(library_reconciliation, "FRESH_SECONDS", 60):
            self.assertIn("may still be arriving", self.shown("ROCK/new.flac")["files"][0]["error"])
        with patch.object(library_reconciliation, "_protection_predicates", return_value=(lambda *a: "spoken audio", None)):
            self.assertIn("another part of the system", self.shown("ROCK/theirs.flac")["files"][0]["error"])

    def test_only_a_track_manager_and_only_ones_own_preview(self):
        self.put("ROCK/mine.flac")
        self.scanned()
        shown = self.shown("ROCK/mine.flac")
        other = User.objects.create_superuser("second", "second@example.invalid", "pw")
        client = Client()
        client.force_login(other)
        self.apply(shown, 403, client=client)
        reader = User.objects.create_user("reader", password="pw")
        reader.groups.add(Group.objects.get_or_create(name="Contributor")[0])
        client.force_login(reader)
        for url in (DELETE, DELETE_APPLY, "/api/tracks/reconciliation/left/"):
            self.assertIn(client.post(url, {}, content_type="application/json").status_code, (302, 403), url)
        self.apply({"token": shown["token"][:-3] + "abc"}, 400)
        self.assertTrue((self.root / "ROCK/mine.flac").exists())
        self.shown("ROCK/not there.flac", status=400)

    def test_a_path_from_outside_is_not_accepted(self):
        path = self.put("ROCK/inside.flac")
        self.scanned()
        self.ask(DELETE, {"scan_id": self.report["scan_id"], "finding_ids": [str(path)]}, 400)
        self.ask(DELETE, {"scan_id": "another", "finding_ids": self.ids("ROCK/inside.flac")}, 409)

    def test_a_leftover_is_told_from_a_file_that_never_had_a_track(self):
        path = self.put("ROCK/left.flac")
        self.put("ROCK/never.flac")
        track = Track.objects.create(title="Left", artist=self.artist, category=self.rock, filepath=str(path), filename=path.name)
        with patch.object(track_deletion, "SOURCE_FRESHNESS_GRACE_SECONDS", 60):
            track_deletion.delete_track(track, remove_source=True, requested_by="somebody")
        self.scanned()
        items = {f["file"]["rel"]: f.get("deleted_track") for f in
                 self.client.get("/api/tracks/reconciliation/findings/?type=unregistered").json()["items"]}
        self.assertIsNone(items["ROCK/never.flac"])
        self.assertEqual((items["ROCK/left.flac"]["title"], items["ROCK/left.flac"]["by"], items["ROCK/left.flac"]["waiting"]),
                         ("Left", "somebody", True))
        self.apply(self.shown("ROCK/left.flac"))
        self.assertFalse(path.exists())
        self.assertEqual(self.client.get("/api/tracks/reconciliation/").json()["left"], [])
