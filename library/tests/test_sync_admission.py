"""``sync_track_file`` as a command does the analyzer's work, so it takes the analyzer's lock (r0197).

Generated audio in per-test folders and a protected updater of the test's own."""
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from library.management.commands import sync_track_file as command
from library.models import Track, TrackIntegrityCheck
from library.services import analyzer_admission, cue_markers, stereo_analysis, waveform_cache
from library.tests.test_analysis_jobs_r7 import _Jobs
from library.tests.test_analyzer_admission import _Lock
from library.tests.test_waveform_integrity_package_b import _audio

NEXT = "next_start_seconds"


class SyncAdmissionTests(_Lock, _Jobs):
    def setUp(self):
        super().setUp()
        self.updater()
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.media)))
        self.enterContext(patch.object(command, "LOCK_PATIENCE_SECONDS", 0.1))
        (self.media / "WAVETEST").mkdir()

    def put(self, name="show.flac", **audio):
        return _audio(self.media / "WAVETEST" / name, **audio)

    def sync(self, path):
        said = StringIO()
        call_command("sync_track_file", str(path), stdout=said)
        return said.getvalue(), Track.objects.get(filepath=str(path))

    def facts(self, track):
        track.refresh_from_db()
        state = {name: (entry["protection"], entry["source"], entry["audio_revision"]) for name, entry in track.cue_marker_state.items()}
        return (track.cue_in_seconds, track.next_start_seconds, track.cue_out_seconds, state, track.ready2air,
                waveform_cache.validate(track).status)

    def approve(self, track):
        track.refresh_from_db()
        done = cue_markers.operator_edit(track.pk, expected_revision=track.cue_marker_revision, user=self.user, values={NEXT: 1.7},
                                         approve=[NEXT], audio_revision=waveform_cache.current_audio_revision(track))
        self.assertTrue(done.ok, done.error)

    def test_an_update_sees_it_and_it_ends_with_the_command(self):
        real, seen = stereo_analysis.analyze, []

        def analyze(*args, **kwargs):
            seen.append(self.lock_is_free())
            return real(*args, **kwargs)
        with patch.object(stereo_analysis, "analyze", side_effect=analyze):
            said, track = self.sync(self.put())
        self.assertEqual((seen, self.lock_is_free()), ([False], True))
        self.assertIn("and refreshed analysis.", said)
        self.assertEqual(waveform_cache.validate(track).status, waveform_cache.TRUSTED)
        self.assertIsNone(track.analysis_requested_at)

    def test_during_an_update_nothing_is_analyzed_and_the_result_is_the_same_in_the_end(self):
        """A second delivery of other audio at a path whose cue points an operator had approved, with and without the update."""
        ends = []
        for name, update in (("now.flac", False), ("later.flac", True)):
            _, track = self.sync(self.put(name))
            self.approve(track)
            self.put(name, freq=700, seconds=3.6)
            if update:
                self.hold.touch()
                with patch.object(stereo_analysis, "analyze", side_effect=AssertionError("analyzed during an update")):
                    said, again = self.sync(self.media / "WAVETEST" / name)
                self.assertEqual(again.pk, track.pk)
                self.assertIn("left its analysis to the background analyzer. An update holds the analyzer.", said)
                self.assertEqual((again.cue_in_seconds, again.next_start_seconds, again.cue_out_seconds, again.ready2air),
                                 (0.0, None, None, True))
                self.assertFalse(waveform_cache.validate(again).measurable)
                self.assertIsNotNone(again.analysis_requested_at)
                self.hold.unlink()
                self.run_worker()
                self.assertEqual(self.job(again).state, "completed")
            else:
                self.sync(self.media / "WAVETEST" / name)
            ends.append(self.facts(track))
        self.assertEqual(ends[0], ends[1])
        self.assertGreater(ends[0][1], 2)
        self.assertEqual(track.cue_marker_state[NEXT]["previous_approval"]["value"], 1.7)          # the operator's, on record

    def test_an_analyzer_at_work_does_not_delay_a_delivery(self):
        with analyzer_admission.admitted():
            analyzer_admission._mine, mine = 0, analyzer_admission._mine      # as in another process
            try:
                said, track = self.sync(self.put())
            finally:
                analyzer_admission._mine = mine
        self.assertIn("Another analysis worker is running.", said)
        self.assertIsNotNone(track.analysis_requested_at)

    def test_a_file_that_does_not_decode_still_fails_the_command(self):
        for update in (False, True):
            with self.subTest(update=update):
                path = self.put(f"bad-{update}.flac")
                path.write_bytes(path.read_bytes()[:-9000])
                if update:
                    self.hold.touch()
                with self.assertRaisesRegex(CommandError, r"Track row synced \(id=\d+\) but analysis failed"):
                    self.sync(path)
                self.assertTrue(TrackIntegrityCheck.objects.filter(track__filepath=str(path)).exists())

    def test_the_same_file_again_during_an_update_keeps_its_analysis(self):
        path = self.put()
        _, track = self.sync(path)
        before = self.facts(track)
        self.hold.touch()
        self.sync(path)
        self.assertEqual(self.facts(track), before)
        self.assertIsNone(track.analysis_requested_at)

    def test_a_wav_is_converted_later(self):
        path = self.put("jingle.wav")
        self.hold.touch()
        _, track = self.sync(path)
        self.assertEqual((track.format, path.exists()), ("wav", True))
        self.assertIsNotNone(track.analysis_requested_at)

    def test_callers_of_the_function_are_unchanged(self):
        """Active Messages, spoken audio and the recorder have reasons of their own (docs/ANALYSIS_JOBS.md)."""
        self.hold.touch()
        path = self.put()
        track, created = command.sync_track_file(str(path), ready2air=False)
        self.assertEqual((created, waveform_cache.validate(Track.objects.get(pk=track.pk)).status), (True, waveform_cache.TRUSTED))
        self.assertTrue(Path(track.waveform_path or Track.objects.get(pk=track.pk).waveform_path).exists())
