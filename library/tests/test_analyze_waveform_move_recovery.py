"""A Track's file that is moved while it is analyzed (a change of Category renames it and corrects the path).

Until r0197 the legacy analysis decoded twice and tried the second decode again at the new place. There is one decode now, bound to
the exact file it began with: such an analysis is given up without a trace, the request stays, and the next one finds the file."""
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from library.management.commands import analyze_tracks
from library.models import Artist, Track
from library.services import stereo_analysis, waveform_cache


class MovedWhileAnalyzedTests(TestCase):
    CFG = (8000, 0.05, 200, -26.0, -40.0, 0.1)

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.waves = self.dir / "waves"
        self.enterContext(override_settings(WAVEFORMS_DIR=str(self.waves)))
        for name in ("old", "new", "waves"):
            (self.dir / name).mkdir()
        self.old, self.new = self.dir / "old/track.flac", self.dir / "new/track.flac"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=440:duration=1", str(self.old)], check=True)
        self.track = Track.objects.create(filepath=str(self.old), filename=self.old.name, title="T",
                                          artist=Artist.get_or_create_ci("A")[0], analysis_requested_at=timezone.now())

    def analyze(self, path):
        return analyze_tracks.analyze_one_track((self.track.pk, str(path), path.name, None, "T", "A", ""), self.CFG, self.waves, True)

    def test_a_move_after_the_decode_publishes_nothing_and_the_next_analysis_succeeds(self):
        real = stereo_analysis.analyze

        def then_move(*args, **kwargs):
            result = real(*args, **kwargs)
            os.rename(self.old, self.new)
            Track.objects.filter(pk=self.track.pk).update(filepath=str(self.new))
            return result
        with patch.object(stereo_analysis, "analyze", side_effect=then_move):
            outcome = self.analyze(self.old)
        self.assertEqual((bool(outcome), outcome.code), (False, "source_changed"))
        self.track.refresh_from_db()
        self.assertEqual((self.track.next_start_seconds, self.track.waveform_path), (None, ""))
        self.assertIsNotNone(self.track.analysis_requested_at)
        self.assertTrue(self.analyze(self.new))
        self.track.refresh_from_db()
        self.assertEqual(waveform_cache.validate(self.track).status, waveform_cache.TRUSTED)
        self.assertIsNone(self.track.analysis_requested_at)

    def test_a_path_from_before_the_move_changes_nothing(self):
        os.rename(self.old, self.new)
        Track.objects.filter(pk=self.track.pk).update(filepath=str(self.new))
        self.assertFalse(self.analyze(self.old))
        self.track.refresh_from_db()
        self.assertEqual((self.track.next_start_seconds, self.track.waveform_path), (None, ""))
        self.assertIsNotNone(self.track.analysis_requested_at)
