"""What an operator is told after a deletion, in a real browser. Synthetic files; there is no engine but a file that says so."""
import os
import time
from pathlib import Path
from unittest.mock import patch

from django.utils import timezone

from library.models import DeletedTrackFile, Playlist, PlaylistItem, Track
from library.services import library_reconciliation as reconciliation, track_deletion
from library.tests.engine_fixtures import fresh_engine
from library.tests.test_deleted_track_files import on_record
from library.tests.test_media_review_browser import OVERFLOW
from library.tests.test_media_workflow_browser import FILES, _Workflow


class DeletionBrowserTests(_Workflow):
    def setUp(self):
        super().setUp()
        fresh_engine(self)

    def song(self, name, age=300):
        path = self.root / "REVIEW" / f"{name}.flac"
        path.write_bytes(name.encode())
        os.utime(path, (time.time() - age,) * 2)
        return Track.objects.create(filepath=str(path), filename=path.name, title=name, artist=self.artist, category=self.category,
                                    duration_seconds=10.0, format="flac")

    def settled(self):
        """Writing sets a file's change time to now, whatever its age says; this looks at it five minutes from now."""
        return patch.object(track_deletion, "_now_ns", lambda: time.time_ns() + 300 * 10 ** 9)

    def delete_on_its_page(self, track, context=None):
        page = self.open(f"/track/{track.pk}/", context)
        page.once("dialog", lambda d: d.accept())
        page.get_by_role("button", name="Delete Track").click()
        return page

    def test_a_track_page(self):
        clean, edited, stuck = self.song("clean"), self.song("just edited"), self.song("stuck")
        with self.settled():
            self.delete_on_its_page(clean).wait_for_url("**/library/")
            with patch.object(Path, "unlink", side_effect=PermissionError("no")):
                page = self.delete_on_its_page(stuck)
                page.locator("#deletedNotice", has_text="could not be removed (PermissionError)").wait_for()
            self.shot(page, "track-failed")
        self.assertFalse(Path(clean.filepath).exists())
        page = self.delete_on_its_page(edited)
        page.locator("#deletedNotice", has_text="“just edited” was deleted").wait_for()
        self.assertIn("still there", page.locator("#deletedNotice").inner_text())
        self.assertTrue(Path(edited.filepath).exists())
        self.shot(page, "track-pending")
        page.set_viewport_size({"width": 360, "height": 800})
        self.assertLessEqual(page.evaluate(OVERFLOW), 0)
        page.get_by_role("link", name="Library Reconciliation").click()
        page.locator("#leftBox", has_text="Files of deleted Tracks that are still there: 2").wait_for()
        self.assertEqual(self.errors, [])

    def test_a_blocked_track_stays_on_its_page(self):
        track = self.song("in a playlist")
        PlaylistItem.objects.create(playlist=Playlist.objects.create(name="P"), position=0, track=track)
        page, said = self.open(f"/track/{track.pk}/"), []
        page.on("dialog", lambda d: (said.append(d.message), d.accept()))
        page.get_by_role("button", name="Delete Track").click()
        page.wait_for_function("document.getElementById('deleteTrackBtn').textContent === 'Delete Track'")
        self.assertIn("playlist", said[1].lower())
        self.assertTrue(Track.objects.filter(pk=track.pk).exists() and Path(track.filepath).exists())

    def test_several_from_the_library(self):
        clean, stuck, gone, held = (self.song(name) for name in ("clean", "stuck", "gone", "held"))
        on_record(gone)
        Path(gone.filepath).unlink()
        PlaylistItem.objects.create(playlist=Playlist.objects.create(name="P"), position=0, track=held)
        page = self.open("/library/")
        page.locator(f'tr[data-id="{clean.pk}"]').wait_for()
        page.locator("#selectAll").check()
        page.once("dialog", lambda d: d.accept())
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if str(path) == stuck.filepath:
                raise PermissionError("no")
            return real(path, *args, **kwargs)
        with self.settled(), patch.object(Path, "unlink", unlink):
            page.locator("#bulkDeleteBtn").click()
            page.get_by_text("3 Tracks deleted. Audio files: 1 deleted, 1 already missing, 0 pending, 0 kept, 1 not removable.").wait_for()
        result = page.locator("#beResultBody").inner_text()
        self.assertIn("stuck", result)
        self.assertIn("PermissionError", result)
        self.assertIn("1 Track(s) were not deleted, nor their files", result)
        self.shot(page, "bulk-result")
        self.assertEqual(self.errors, [])

    def test_deleting_files_that_no_track_has(self):
        for name in ("one", "two", "three"):
            (self.root / "REVIEW" / f"{name}.flac").write_bytes(name.encode())
        left = self.song("left behind")
        track_deletion.delete_track(left, remove_source=True, requested_by="operator")
        reconciliation.run_scan()
        page = self.open(FILES)
        page.get_by_role("button", name="Unregistered file: 4", exact=True).click()
        page.locator("#findings").get_by_text("Its file is still there").wait_for()
        self.shot(page, "reconciliation-left")
        page.get_by_role("button", name="Delete REVIEW/one.flac", exact=False).click()
        go = page.locator("#deleteFilesGo")
        go.wait_for()
        self.assertIn("REVIEW/one.flac", page.locator("#registerPanel").inner_text())
        self.shot(page, "delete-one")
        page.get_by_role("button", name="Cancel", exact=True).click()
        self.assertTrue((self.root / "REVIEW/one.flac").exists())
        for name in ("one", "two"):
            page.get_by_label(f"Select REVIEW/{name}.flac", exact=True).check()
        with self.settled():
            page.get_by_role("button", name="Delete Selected…").click()
            page.get_by_role("button", name="Delete these 2 files permanently").click()
            page.get_by_text("2 of 2 deleted").wait_for()
        page.get_by_role("button", name="Unregistered file: 2", exact=True).wait_for()      # no new scan
        self.assertEqual(sorted(p.name for p in (self.root / "REVIEW").iterdir()), ["left behind.flac", "three.flac"])
        page.set_viewport_size({"width": 360, "height": 800})
        self.assertLessEqual(page.evaluate(OVERFLOW), 0)
        self.shot(page, "delete-result-360")
        page.locator("#leftBox summary").click()
        page.get_by_role("button", name="Keep REVIEW/left behind.flac").click()
        page.locator("#leftBox").wait_for(state="hidden")
        self.assertEqual(DeletedTrackFile.objects.get(filepath=left.filepath).outcome, "kept")
        # only its waveform is left
        note = DeletedTrackFile.objects.create(state="attention", outcome="removed", waveform=True, filepath=left.filepath,
                                               deleted_track_id=left.pk, title="left behind", created_at=timezone.now())
        page.reload()
        page.locator("#leftBox").get_by_text("its waveform could not be removed").wait_for()
        self.shot(page, "waveform-left")
        page.get_by_role("button", name="Dismiss REVIEW/left behind.flac").click()
        page.locator("#leftBox").wait_for(state="hidden")
        note.refresh_from_db()
        self.assertEqual((note.state, note.outcome), ("done", "removed"))
        self.assertEqual(self.errors, [])
