"""Command-line paths into the Library that told only a terminal that the file of a Track is damaged (docs/flac_ij/AUDIT.md):
they now ask for an integrity check, so that Media review lists the Track. Real audio in temporary directories."""
import os
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from library.models import Track, TrackIntegrityCheck
from library.services import analysis_jobs, audio_identity, integrity_checks, media_analysis, media_integrity
from library.tests.test_integrity_checks import _Checks


class _Commands(_Checks):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.media)))
        self.enterContext(patch.object(analysis_jobs, "sweep"))      # the Tracks here never had an analysis; not the subject

    def review(self):
        return [row["id"] for row in self.client.get("/api/tracks/media-review/").json()["tracks"]]


class CommandLinePathTests(_Commands):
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
        self.assertFalse(Track.objects.get(pk=track.pk).ready2air)    # since r0197; before, an operator had to see it first
        self.run_worker()
        self.assertEqual(self.review(), [track.pk])

    def test_a_sync_that_is_refused_before_it_registers_asks_for_nothing(self):
        with self.assertRaises(CommandError):
            call_command("sync_track_file", str(self.media / "WAVETEST" / "none.flac"), stdout=StringIO())
        self.assertFalse(TrackIntegrityCheck.objects.exists())


class ContradictedAnswerTests(_Commands):
    """A command's own decode is newer than what an earlier integrity check said."""
    def setUp(self):
        super().setUp()
        (self.media / "WAVETEST").mkdir()
        self.one = self.track("WAVETEST/song.flac")

    def import_all(self, **options):
        err = StringIO()
        call_command("import_songs", str(self.media), stdout=StringIO(), stderr=err, **options)
        return err.getvalue()

    def check(self):
        integrity_checks.request_by_operator(self.one, self.user)
        self.run_worker()

    def found(self):
        rows = self.client.get("/api/tracks/media-review/").json()["tracks"]
        return [f["code"] for row in rows if row["id"] == self.one.pk for f in row["findings"]]

    def damage_in_place(self):
        """The same inode, size and modification time; only the change time tells."""
        path = Path(self.one.filepath)
        info = path.stat()
        with open(path, "r+b") as file:
            file.seek(info.st_size // 2)
            file.write(bytes(4000))
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        after = path.stat()
        self.assertEqual((info.st_ino, info.st_size, info.st_mtime_ns), (after.st_ino, after.st_size, after.st_mtime_ns))

    def failing(self):
        """Every check ends without an answer."""
        real = media_integrity.inspect

        def slow(path, **kwargs):
            report = real(path, **kwargs)
            report.status, report.reason = media_integrity.TIME_LIMIT, "simulated"
            return report
        return patch.object(media_integrity, "inspect", side_effect=slow)

    def test_a_damaged_replacement_with_the_same_size_and_time(self):
        self.check()
        self.damage_in_place()
        before = self.full_row(self.one)
        self.assertIn("left unchanged", self.import_all())
        with self.inspections() as inspect:
            self.run_worker()
            self.assertEqual(inspect.call_count, 1)
        self.assertEqual(self.review(), [self.one.pk])
        self.assertEqual(self.full_row(self.one), before)
        with self.inspections() as inspect:                          # now known: not looked at again
            self.import_all()
            self.run_worker()
            inspect.assert_not_called()
        self.assertEqual(self.review(), [self.one.pk])

    def test_a_refusal_after_a_clean_answer_about_the_same_file(self):
        self.check()
        refused = media_analysis.Measured(audio_identity.stat_source(self.one.filepath), code="undecodable", reason="simulated", certain=True)
        with patch.object(media_analysis, "measure", return_value=refused):
            self.import_all(dry_run=True)
            self.assertEqual(self.review(), [])
            self.import_all()
        self.assertEqual(self.review(), [self.one.pk])               # known at once, not only after the check
        with self.inspections() as inspect:
            self.run_worker()
            self.assertEqual(inspect.call_count, 1)
        self.assertEqual(self.review(), [])                          # the newer answer counts

    def test_a_follow_up_that_fails_leaves_the_refusal_standing(self):
        self.check()
        self.damage_in_place()
        self.import_all()
        with self.failing():
            self.run_worker()
        self.assertEqual(self.review(), [self.one.pk])
        self.assertTrue({"refused", "unchecked"} <= set(self.found()))
        self.import_all()                                            # no answer yet, so it is asked again
        self.run_worker()
        self.assertIn("damaged", self.found())

    def test_a_failed_check_leaves_an_earlier_adverse_answer_standing(self):
        self.damage(self.one)
        self.check()
        self.assertIn("damaged", self.found())
        integrity_checks.request_by_operator(self.one, self.user)
        self.assertIn("damaged", self.found())
        with self.failing():
            self.run_worker()
        self.assertIn("damaged", self.found())

    def test_a_refusal_while_a_check_of_the_earlier_file_runs(self):
        real, looked = media_integrity.inspect, []

        def inspect(path, **kwargs):
            report = real(path, **kwargs)
            looked.append(path)
            if len(looked) == 1:
                self.damage_in_place()
                self.import_all()
            return report
        integrity_checks.request_by_operator(self.one, self.user)
        with patch.object(media_integrity, "inspect", side_effect=inspect):
            self.run_worker()
        self.assertEqual(len(looked), 2)                             # the check, and the check again; a strict import has none
        self.assertIn("damaged", self.found())

    def test_a_command_keeps_an_operators_request_and_a_clean_import_asks_for_nothing(self):
        self.import_all()
        self.assertFalse(TrackIntegrityCheck.objects.exists())
        integrity_checks.request_by_operator(self.one, self.user)
        self.damage_in_place()
        self.import_all()
        row = TrackIntegrityCheck.objects.get()
        self.assertEqual((row.state, row.automatic, row.priority, row.requested_by), ("pending", False, 0, self.user))

    def test_a_sync_after_a_clean_answer(self):
        self.check()
        self.damage_in_place()
        with self.assertRaisesMessage(CommandError, "analysis failed"):
            call_command("sync_track_file", self.one.filepath, stdout=StringIO())
        self.assertEqual(self.review(), [self.one.pk])
        self.run_worker()
        self.assertIn("damaged", self.found())
