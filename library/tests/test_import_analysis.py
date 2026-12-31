"""import_songs with D4-P (docs/MEDIA_ANALYSIS.md): one decode, the analysis with it, and files that were replaced. Real audio is
generated into per-test temporary directories."""
import os
import shutil
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings

from library.models import AnalysisConfig, Track, TrackAnalysisJob, UploadItem
from library.services import (analyzer_admission, audio_identity, cue_markers, media_analysis, media_remediation, stereo_analysis,
                              waveform_cache)
from library.tests import media_integrity_fixtures
from library.tests.test_integrity_checks import _Checks
from library.tests.test_waveform_integrity_package_b import _audio


class _Import(_Checks):
    def setUp(self):
        super().setUp()
        self.folder = self.media / "WAVETEST"
        self.folder.mkdir()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.media)))

    def put(self, name="song.flac", **audio):
        path = self.folder / name
        _audio(path, **audio)
        return path

    def run_import(self, *args, **options):
        """``(output, whole-file decodes)``"""
        said, decodes = StringIO(), []
        whole, identity = stereo_analysis.analyze, audio_identity.compute_fd

        def analyze(*a, **k):
            decodes.append("analysis")
            return whole(*a, **k)

        def compute(*a, **k):
            decodes.append("identity")
            return identity(*a, **k)
        with patch.object(stereo_analysis, "analyze", side_effect=analyze), \
                patch.object(audio_identity, "compute_fd", side_effect=compute):
            call_command("import_songs", str(self.media), *args, stdout=said, stderr=said, **options)
            self.run_worker()
        return said.getvalue(), decodes

    def imported(self, path, **audio):
        self.put(path, **audio)
        self.run_import()
        return Track.objects.get(filepath=str(self.folder / path))

    def row(self, track):
        row = self.full_row(track)
        row.pop("updated_at", None)
        return row

    def lock(self, track, **values):
        state = {name: {"protection": "locked", "source": "operator",
                        "audio_revision": audio_identity.revision(self.verdict(track).payload["audio_identity"])} for name in values}
        with cue_markers._authorized():
            Track.objects.filter(pk=track.pk).update(cue_marker_state=state, cue_marker_revision=9, **values)
        return Track.objects.get(pk=track.pk)


class NewFileTests(_Import):
    def test_a_clean_file_is_decoded_once_and_complete(self):
        self.put()
        said, decodes = self.run_import()
        self.assertEqual(decodes, ["analysis"])
        track = Track.objects.get()
        self.assertFalse(track.ready2air)
        self.assertIsNotNone(track.next_start_seconds)
        self.assertEqual(self.verdict(track).status, waveform_cache.TRUSTED)
        job = self.job(track)
        self.assertEqual((job.state, job.backend, job.result["outcome"]), ("completed", "d4p", "verified"))
        item = UploadItem.objects.get()
        self.assertEqual((item.result, item.analysis, item.condition, item.session.source), ("imported", "complete", "excellent", "command"))

    def test_the_result_is_that_of_the_background_analyzer(self):
        one, two = self.imported("a.flac"), None
        with patch.object(analyzer_admission, "held", return_value=True):
            self.put("b.flac")
            call_command("import_songs", str(self.media), stdout=StringIO(), stderr=StringIO())
        two = Track.objects.get(filename="b.flac")
        self.assertIsNone(two.next_start_seconds)                    # an update holds the analyzer: registered only
        self.run_worker()
        two = Track.objects.get(pk=two.pk)
        names = ["duration_seconds", "sample_rate", "channels", "bit_depth", "related_artists", *cue_markers.MARKERS]
        self.assertEqual([getattr(one, n) for n in names], [getattr(two, n) for n in names])
        drop = ("audio_identity", "waveform_left", "waveform_right", "times", "envelope_db", "native_flac", "tail")
        self.assertEqual(*[[self.verdict(t).payload.get(k) for k in drop] for t in (one, two)])

    def test_a_dry_run_says_the_same_and_writes_nothing(self):
        self.put("good.flac")
        self.put("tagged.mp3")
        path = self.folder / "tagged.mp3"
        path.write_bytes(path.read_bytes() + media_integrity_fixtures.lyrics3v2() + media_integrity_fixtures.id3v1())
        (self.folder / "bad.mp3").write_bytes(bytes(9000))
        said, decodes = self.run_import(dry_run=True)
        self.assertIn("inserted: 2, updated: 0, skipped: 1", said)
        self.assertFalse(Track.objects.exists() or UploadItem.objects.exists())
        said, _ = self.run_import()
        self.assertIn("inserted: 2, updated: 0, skipped: 1", said)

    def test_a_file_whose_audio_is_verified_as_a_range_is_accepted_like_an_upload(self):
        path = self.put("tagged.mp3")
        path.write_bytes(path.read_bytes() + media_integrity_fixtures.lyrics3v2() + media_integrity_fixtures.id3v1())
        self.run_import()
        track = Track.objects.get()
        self.assertEqual((self.verdict(track).status, track.ready2air), (waveform_cache.RANGE_VERIFIED, False))
        self.assertEqual(self.result_of(track), "range_verified")
        self.assertIsNotNone(track.duration_seconds)

    def result_of(self, track):
        return self.job(track).result["outcome"]

    def test_a_damaged_file_makes_no_track(self):
        path = self.put()
        data = path.read_bytes()
        path.write_bytes(data[:len(data) // 2])
        said, _ = self.run_import()
        self.assertIn("not decodable audio", said)
        self.assertFalse(Track.objects.exists())
        self.assertEqual(UploadItem.objects.get().result, "rejected")

    def test_a_wav_file_and_legacy_analysis_go_the_earlier_way(self):
        self.put("old.wav")
        _, decodes = self.run_import()
        self.assertEqual(decodes, ["identity", "analysis"])          # and the conversion between them
        self.assertEqual(Track.objects.get().format, "flac")
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
            self.put("b.flac")
            _, decodes = self.run_import()
            self.assertNotIn("analysis", decodes)

    def test_a_missing_category_is_still_refused(self):
        other = self.media / "Nothing"
        other.mkdir()
        shutil.copy(self.put(), other / "x.flac")
        said, _ = self.run_import()
        self.assertIn("no Category exists for folder 'Nothing'", said)
        self.assertEqual(Track.objects.count(), 1)

    def test_a_failure_to_save_the_analysis_leaves_it_to_the_background(self):
        self.put()
        said = StringIO()
        with patch.object(media_analysis, "apply", side_effect=media_analysis.NotApplied("simulated")):
            call_command("import_songs", str(self.media), stdout=said, stderr=said)
        self.assertIn("its analysis was not saved (simulated)", said.getvalue())
        self.assertIsNone(Track.objects.get().next_start_seconds)
        self.run_worker()
        self.assertIsNotNone(Track.objects.get().next_start_seconds)

    def test_a_killed_import_leaves_no_half_track(self):
        self.put()

        class Killed(BaseException):
            pass
        with patch.object(media_analysis, "finish_job", side_effect=Killed), self.assertRaises(Killed):
            call_command("import_songs", str(self.media), stdout=StringIO(), stderr=StringIO())
        self.assertFalse(Track.objects.exists() or TrackAnalysisJob.objects.exists())
        self.assertFalse(list(self.waves.glob("*.json")))
        self.run_import()
        self.assertEqual(Track.objects.count(), 1)


class ExistingTrackTests(_Import):
    def test_an_unchanged_file_is_not_decoded(self):
        track = self.imported("song.flac")
        track = self.lock(track, intro_until_seconds=1.0)
        before, cache = self.row(track), self.cache(track).read_bytes()
        said, decodes = self.run_import()
        self.assertEqual((decodes, "updated: 1" in said, "WARN" in said), ([], True, False))
        self.assertEqual((self.row(track), self.cache(track).read_bytes()), (before, cache))

    def test_a_file_changed_in_place_with_its_old_time_is_decoded(self):
        track = self.imported("song.flac")
        path = Path(track.filepath)
        info = path.stat()
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))      # only the change time differs
        _, decodes = self.run_import()
        self.assertEqual(decodes, ["analysis"])

    def test_new_tags_only(self):
        track = self.lock(self.imported("song.flac"), intro_until_seconds=1.0, next_start_seconds=2.2)
        from mutagen.flac import FLAC
        audio = FLAC(track.filepath)
        audio["title"] = "Another title"
        audio.save()
        before = self.row(track)
        self.assertNotEqual(self.verdict(track).status, waveform_cache.TRUSTED)
        said, decodes = self.run_import()
        after = self.row(track)
        self.assertEqual((decodes, "WARN" in said, after["title"]), (["analysis"], False, "Another title"))
        self.assertEqual({k for k in after if after[k] != before[k]}, {"title"})
        self.assertEqual(self.verdict(track).status, waveform_cache.TRUSTED)

    def test_another_recording(self):
        track = self.imported("song.flac")
        Track.objects.filter(pk=track.pk).update(ready2air=True, rotation_weight=3)
        track = self.lock(track, intro_until_seconds=1.0, next_start_seconds=2.2)
        self.put(freq=880, seconds=5)
        said, decodes = self.run_import()
        self.assertEqual(decodes, ["analysis"])
        self.assertIn("is not the audio this Track had", said)
        after = Track.objects.get(pk=track.pk)
        self.assertEqual((after.ready2air, after.rotation_weight), (True, 3))      # an operator's decisions
        self.assertGreater(after.duration_seconds, 4.5)
        self.assertGreater(after.next_start_seconds, 2.4)
        self.assertEqual(self.verdict(after).status, waveform_cache.TRUSTED)
        self.assertEqual(cue_markers.protection_of("intro_until_seconds", self.full_row(after)), "review")

    def test_audio_that_cannot_be_compared(self):
        """A legacy waveform names no audio. The same length: refreshed with the cue points kept, and said. Another: left."""
        track = self.lock(self.imported("song.flac"), intro_until_seconds=1.0)
        cache = self.cache(track)

        def legacy():
            import json
            data = json.loads(cache.read_text())
            data.pop("audio_identity")
            cache.write_text(json.dumps(data))
        legacy()
        said, _ = self.run_import()
        self.assertIn("nothing on record tells", said)
        after = Track.objects.get(pk=track.pk)
        self.assertEqual((after.intro_until_seconds, self.verdict(after).status), (1.0, waveform_cache.TRUSTED))
        legacy()
        kept = cache.read_bytes()
        self.put(seconds=9)
        said, _ = self.run_import()
        self.assertIn("does not fit this Track", said)
        self.assertEqual((cache.read_bytes(), Track.objects.get(pk=track.pk).duration_seconds), (kept, after.duration_seconds))

    def test_during_a_repair_only_the_details_are_updated(self):
        track = self.imported("song.flac")
        cache = self.cache(track).read_bytes()
        self.put(freq=880)
        with patch.object(media_remediation, "_open", return_value=object()):
            said, _ = self.run_import()
        self.assertIn("is not finished", said)
        self.assertEqual(self.cache(track).read_bytes(), cache)
        self.run_import()                                            # the next import does it
        self.assertEqual(self.verdict(track).status, waveform_cache.TRUSTED)

    def test_a_file_replaced_after_it_was_measured(self):
        self.put()
        real = media_analysis.measure

        def measure(path, **kwargs):
            answer = real(path, **kwargs)
            self.put(freq=990)
            return answer
        with patch.object(media_analysis, "measure", side_effect=measure):
            said = StringIO()
            call_command("import_songs", str(self.media), stdout=said, stderr=said)
        self.assertIn("changed during validation", said.getvalue())
        self.assertFalse(Track.objects.exists())

    def test_the_analysis_settings_changed_meanwhile(self):
        self.put()
        real = media_analysis.measure

        def measure(path, **kwargs):
            answer = real(path, **kwargs)
            AnalysisConfig.objects.update(waveform_points=640)
            return answer
        with patch.object(media_analysis, "measure", side_effect=measure):
            said, decodes = self.run_import()
        self.assertIn("settings changed", said)
        self.assertEqual(self.verdict(Track.objects.get()).status, waveform_cache.TRUSTED)
