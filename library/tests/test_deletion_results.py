"""What an operator is told when a Track goes and its file does not: the same on every page (docs/TRACK_DELETION.md).

Synthetic files in per-test folders, and real commits: the file is removed after the deletion has been committed."""
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.core.management import call_command
from django.test import TransactionTestCase
from django.urls import reverse

from library.models import Track, VoiceTrack
from library.services import track_deletion
from library.tests.test_deleted_track_files import on_record
from library.tests.test_guarded_deletion import _Deletions
from library.tests.test_upload_history import RestoresOverContentTypes


class SayingSoTests(RestoresOverContentTypes, _Deletions, TransactionTestCase):
    serialized_rollback = True                           # the pages need the capabilities that the migrations seed

    def commit(self):
        return nullcontext()

    def recent(self):
        """Files changed within the last minute are kept, as outside of these tests."""
        return patch.object(track_deletion, "SOURCE_FRESHNESS_GRACE_SECONDS", 60)

    def refused(self):
        return patch.object(Path, "unlink", side_effect=PermissionError("no"))

    def replaced(self, track):
        """Another file is there by the time the first is to be removed."""
        real = track_deletion.transaction.on_commit

        def after(run, *args, **kwargs):
            def late():
                Path(track.filepath).write_bytes(b"another one")
                run()
            return real(late, *args, **kwargs)
        return patch.object(track_deletion.transaction, "on_commit", side_effect=after)

    def admin_delete(self, track):
        return self.client.post(reverse("admin:library_track_delete", args=[track.pk]), {"post": "yes"})

    def admin_delete_selected(self, *tracks):
        return self.client.post(reverse("admin:library_track_changelist"), {
            "action": "delete_selected", "_selected_action": [t.pk for t in tracks], "post": "yes"})

    def said(self, response):
        return " ".join(str(m) for m in get_messages(response.wsgi_request))

    def test_track_detail_answers_with_one_of_the_outcomes_and_why(self):
        cases = {
            "deleted": (lambda t: nullcontext(), "Track and audio file deleted."),
            "missing": (lambda t: on_record(t) or Path(t.filepath).unlink() or nullcontext(), "no audio file any more"),
            "pending": (lambda t: self.recent(), "changed within the last minute"),
            "retained": (self.replaced, "another file has taken its place"),
        }
        for outcome, (around, text) in cases.items():
            with self.subTest(outcome):
                track = self.track(outcome)
                with around(track):
                    answer = self.remove(track)
                self.assertEqual(answer.status_code, 200)
                self.assertFalse(Track.objects.filter(pk=track.pk).exists())
                self.assertEqual(answer.json().get("outcome"), outcome)
                self.assertIn(text, answer.json()["message"])
                self.assertEqual(Path(track.filepath).exists(), outcome in ("pending", "retained"))

    def test_the_track_page_says_it(self):
        page = self.client.get(reverse("library:track-detail", args=[self.track("page").pk])).content.decode()
        script = page[page.index("async function deleteTrack()"):]
        self.assertIn("answer.outcome === 'deleted'", script)
        self.assertIn("answer.message", script)

    def test_the_library_says_for_every_track_why_its_file_is_still_there(self):
        kept, gone, clean = self.track("kept"), self.track("gone"), self.track("clean")
        shown = self.preview(kept, gone, clean)
        on_record(gone)
        Path(gone.filepath).unlink()
        shown = self.preview(kept, gone, clean)
        with self.replaced(kept):
            body = self.post({"action": "delete", "token": shown["token"]})
        self.assertEqual(body["deleted"], 3)
        self.assertEqual({row["id"]: row["outcome"] for row in body["cleanup_warnings"]}, {kept.pk: "retained", gone.pk: "missing"})
        self.assertEqual(body["cleanup"], {"deleted": 1, "missing": 1, "pending": 0, "retained": 1, "failed": 0})

    def test_admin_says_that_a_file_is_still_there(self):
        for name, around, text in (("recent", self.recent, "changed within the last minute"), ("refused", self.refused, "PermissionError")):
            with self.subTest(name):
                track = self.track(name)
                with around():
                    answer = self.admin_delete(track)
                self.assertTrue(Path(track.filepath).exists())
                self.assertFalse(Track.objects.filter(pk=track.pk).exists())
                self.assertIn(text, self.said(answer))

    def test_admin_says_it_for_each_of_several(self):
        tracks = [self.track("first"), self.track("second")]
        with self.recent():
            answer = self.admin_delete_selected(*tracks)
        said = self.said(answer)
        self.assertIn("first", said)
        self.assertIn("second", said)

    def test_admin_has_the_safeguards_of_the_library(self):
        used, _ = self.uses()
        for name, track in used.items():
            with self.subTest(name):
                self.admin_delete(track)
                self.assertTrue(Track.objects.filter(pk=track.pk).exists())
                self.assertTrue(Path(track.filepath).exists())
        free = self.track("free")
        self.admin_delete_selected(used["loaded"], free)          # as Django has it: one that is protected stops them all
        self.assertEqual(Track.objects.filter(pk__in=[used["loaded"].pk, free.pk]).count(), 2)
        self.admin_delete_selected(free)
        self.assertFalse(Track.objects.filter(pk=free.pk).exists())

    def test_admin_keeps_a_track_that_has_voice_tracks(self):
        """As the Library does: they would be deleted with it."""
        track = self.track("voiced")
        VoiceTrack.objects.create(track=track, position="intro", filepath="/nonexistent/take.wav", source="browser")
        self.assertContains(self.admin_delete(track), "it has voice tracks, which would be deleted with it")
        self.assertTrue(Track.objects.filter(pk=track.pk).exists() and VoiceTrack.objects.exists() and Path(track.filepath).exists())

    def test_the_orphan_command_leaves_what_is_in_use(self):
        used, _ = self.uses()
        lost = self.track("lost")
        for track in (*used.values(), lost):
            Path(track.filepath).unlink()
        said = StringIO()
        call_command("find_orphaned_tracks", "--apply", stdout=said, stderr=said)
        self.assertEqual(Track.objects.filter(pk__in=[t.pk for t in used.values()]).count(), len(used), said.getvalue())
        self.assertFalse(Track.objects.filter(pk=lost.pk).exists())
