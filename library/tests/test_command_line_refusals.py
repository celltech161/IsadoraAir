"""Command-line paths into the Library that told only a terminal that the file of a Track is damaged (docs/flac_ij/AUDIT.md):
they now ask for an integrity check, so that Media review lists the Track. Real audio in temporary directories."""
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from library.models import Track, TrackIntegrityCheck
from library.services import analysis_jobs
from library.tests.test_integrity_checks import _Checks


class CommandLinePathTests(_Checks):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.media)))
        self.enterContext(patch.object(analysis_jobs, "sweep"))      # the Tracks here never had an analysis; not the subject

    def review(self):
        return [row["id"] for row in self.client.get("/api/tracks/media-review/").json()["tracks"]]

    def test_an_import_over_a_track_whose_file_was_replaced_by_a_damaged_one(self):
        (self.media / "WAVETEST").mkdir()
        track = self.track("WAVETEST/song.flac")
        self.damage(track)
        before = self.full_row(track)
        for dry in (True, False, False):
            err = StringIO()
            call_command("import_songs", str(self.media), dry_run=dry, stdout=StringIO(), stderr=err)
            self.assertIn("left unchanged", err.getvalue())
            self.assertEqual(TrackIntegrityCheck.objects.count(), 0 if dry else 1)
            with self.inspections() as inspect:
                self.run_worker()
                first = not dry and self.review() == [track.pk] and inspect.call_count
        self.assertEqual(first, 0)                                   # the second import asks nothing again
        self.assertEqual(self.review(), [track.pk])
        self.assertEqual(self.full_row(track), before)

    def test_a_synced_file_that_cannot_be_analyzed(self):
        (self.media / "WAVETEST").mkdir()
        track = self.track("WAVETEST/show.flac")
        self.damage(track)
        with self.assertRaisesMessage(CommandError, "analysis failed"):
            call_command("sync_track_file", track.filepath, stdout=StringIO())
        self.assertTrue(Track.objects.get(pk=track.pk).ready2air)     # as before this release: an operator decides
        self.run_worker()
        self.assertEqual(self.review(), [track.pk])

    def test_a_sync_that_is_refused_before_it_registers_asks_for_nothing(self):
        with self.assertRaises(CommandError):
            call_command("sync_track_file", str(self.media / "WAVETEST" / "none.flac"), stdout=StringIO())
        self.assertFalse(TrackIntegrityCheck.objects.exists())
