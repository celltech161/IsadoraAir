"""Weather FLAC and MP3 remain distinct assets, including on failed replacement."""

import subprocess
from pathlib import Path
from unittest.mock import patch

from library.management.commands import sync_track_file
from library.models import Track
from weather.publication import PublicationError, publish_weather_asset

from .test_publication import PublicationTestCase


class FlacPublicationTests(PublicationTestCase):
    def test_flac_creation_and_regeneration_leave_the_legacy_mp3_untouched(self):
        old = publish_weather_asset(self.make_candidate(), "WxTemp", "current.mp3")
        old_bytes = old.final_path.read_bytes()
        old_mtime = old.final_path.stat().st_mtime_ns
        old_row = Track.objects.filter(pk=old.track_id).values().get()

        first = publish_weather_asset(self.make_candidate("first.flac"), "WxTemp", "current.flac")
        next_source = self.make_candidate("second.flac", tone=670)
        second = publish_weather_asset(next_source, "WxTemp", "current.flac")
        self.assertTrue(first.created)
        self.assertFalse(second.created)
        self.assertEqual(first.track_id, second.track_id)
        self.assertNotEqual(first.track_id, old.track_id)
        self.assertEqual((second.track.format, second.track.filename), ("flac", "current.flac"))
        self.assertEqual(second.final_path.read_bytes(), next_source.read_bytes())
        self.assertEqual(Track.objects.filter(pk=old.track_id).values().get(), old_row)
        self.assertEqual((old.final_path.read_bytes(), old.final_path.stat().st_mtime_ns), (old_bytes, old_mtime))
        self.assert_trusted(second)

    def test_failed_first_flac_leaves_the_mp3_alone_and_no_flac_track(self):
        old = publish_weather_asset(self.make_candidate(), "WxTemp", "current.mp3")
        candidate = self.make_candidate("fresh.flac")
        with patch.object(sync_track_file, "analyze_one_track", side_effect=OSError("analysis apply failed")):
            with self.assertRaisesRegex(PublicationError, "analysis apply failed"):
                publish_weather_asset(candidate, "WxTemp", "current.flac")
        self.assertFalse((self.library_root / "WxTemp/current.flac").exists())
        self.assertEqual(list(Track.objects.values_list("pk", flat=True)), [old.track_id])
        self.assert_trusted(old)

    def test_flac_vorbis_comments_populate_the_track(self):
        source = self.make_candidate("source.flac")
        tagged = self.root / "tagged.flac"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-c", "copy",
                        "-metadata", "ARTIST=Oak Grove Radio", "-metadata", "TITLE=Current Temp (Max)",
                        str(tagged)], check=True)

        result = publish_weather_asset(tagged, "WxTemp", "current.flac")
        self.assertEqual(result.track.title, "Current Temp (Max)")
        self.assertEqual(result.track.artist.name, "Oak Grove Radio")
        self.assertAlmostEqual(result.track.duration_seconds, 3.0, delta=0.1)
        self.assertTrue(Path(result.track.waveform_path).is_file())
        self.assert_trusted(result)
