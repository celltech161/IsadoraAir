from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from library.management.commands import analyze_tracks
from library.models import Artist, Track


class AnalyzeTracksSelectionTests(TestCase):
    def setUp(self):
        self.artist = Artist.objects.create(name="Analysis Fixture")
        self.load = self.enterContext(patch.object(
            analyze_tracks, "load_existing_artist_names_casefolded",
            wraps=analyze_tracks.load_existing_artist_names_casefolded,
        ))
        self.analyze = self.enterContext(patch.object(analyze_tracks, "analyze_one_track", return_value=True))

    def make_track(self, name, **fields):
        return Track.objects.create(filename=name, filepath=f"/tmp/analysis-fixture/{name}", title=name,
                                    artist=self.artist, **fields)

    def run_command(self, **options):
        output = StringIO()
        call_command("analyze_tracks", stdout=output, **options)
        return output.getvalue()

    def test_empty_selection_skips_artist_lookup_and_reports_completion(self):
        self.make_track("complete.flac", next_start_seconds=25)
        output = self.run_command()
        self.assertIn("Found 0 tracks to analyze.", output)
        self.assertIn("Done. Analyzed: 0, skipped: 0", output)
        self.analyze.assert_not_called()
        self.load.assert_not_called()

    def test_requested_and_unanalyzed_tracks_share_one_lookup_and_the_unanalyzed_one_is_first(self):
        self.make_track("complete.flac", next_start_seconds=25)
        requested = self.make_track("requested.flac", next_start_seconds=25, analysis_requested_at=timezone.now())
        unanalyzed = self.make_track("unprocessed.flac")
        output = self.run_command()
        self.assertIn("Done. Analyzed: 2, skipped: 0", output)
        self.load.assert_called_once_with()
        first, second = self.analyze.call_args_list
        self.assertEqual([first.args[0][0], second.args[0][0]], [unanalyzed.pk, requested.pk])
        self.assertFalse(first.args[3])
        self.assertFalse(second.args[3])
        artist_names = first.kwargs["existing_artist_names_casefolded"]
        self.assertIn("analysis fixture", artist_names)
        self.assertIs(second.kwargs["existing_artist_names_casefolded"], artist_names)

    def test_force_and_limit_use_original_order_and_preserve_skip_reporting(self):
        first = self.make_track("complete.flac", next_start_seconds=25)
        self.make_track("unprocessed.flac")
        self.analyze.return_value = False
        output = self.run_command(force=True, limit=1)
        self.assertIn("Found 1 tracks to analyze.", output)
        self.assertIn("Done. Analyzed: 0, skipped: 1", output)
        self.load.assert_called_once_with()
        self.analyze.assert_called_once()
        self.assertEqual(self.analyze.call_args.args[0][0], first.pk)
        self.assertTrue(self.analyze.call_args.args[3])
