"""Refresh Waveform (docs/WAVEFORM_REFRESH.md): one Track and many. Real audio is generated into per-test temporary directories;
no station media, database or service is touched."""
import json
import os
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.test import Client, override_settings
from django.utils import timezone

from library.models import AnalysisConfig, IntegrityCensus, MediaRemediation, Track, TrackAnalysisJob, TrackIntegrityCheck
from library.services import (analysis_jobs, analyzer_admission, audio_identity, cue_markers, integrity_census, media_analysis,
                              media_publication, media_remediation, native_flac, stereo_analysis, waveform_cache, waveform_refresh)
from library.tests import media_integrity_fixtures
from library.tests.test_integrity_evidence import _Census
from library.tests.test_native_flac import edit
from library.tests.test_waveform_integrity_package_b import _audio


class _Refresh(_Census):
    @staticmethod
    def refresh(track_id, **options):
        """Directly, as the analyzer does it."""
        with analyzer_admission.admitted():
            return waveform_refresh.refresh(track_id, **options)

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(media_remediation, "loaded", return_value=""))

    def old(self, name="song.flac", **audio):
        """A Track with a legacy waveform and cue points of every kind, unset ones among them."""
        track = self.track(name, **audio)
        with cue_markers._authorized():
            Track.objects.filter(pk=track.pk).update(
                cue_in_seconds=0.25, next_start_seconds=2.5, intro_until_seconds=1.0, hook_in_seconds=None, outro_starts_seconds=2.0,
                cue_marker_revision=4, cue_marker_state={
                    "next_start_seconds": {"protection": "locked", "source": "operator"}, "cue_in_seconds": {"source": "analysis"}})
        return Track.objects.get(pk=track.pk)

    def ask_refresh(self, track, status=202):
        response = self.client.post(f"/api/tracks/{track.pk}/refresh-waveform/")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def result(self, track):
        return self.status(track)["result"]

    def untouched(self, track):
        """Everything about a Track that a refresh must leave alone, with its file."""
        path = Path(track.filepath)
        row = self.full_row(track)
        row.pop("waveform_path")
        return row, path.read_bytes(), audio_identity.stat_source(path)

    def refresh_now(self, track):
        self.ask_refresh(track)
        self.run_worker()
        return self.result(track)


class OneTrackTests(_Refresh):
    def test_an_older_waveform_is_replaced_and_nothing_else_changes(self):
        track = self.old()
        self.assertEqual(self.verdict(track).status, waveform_cache.LEGACY)
        before = self.untouched(track)
        self.assertEqual(self.ask_refresh(track)["analysis"]["state"], "pending")
        with patch.object(stereo_analysis, "analyze", wraps=stereo_analysis.analyze) as decode:
            self.run_worker()
            decode.assert_called_once()
        self.assertEqual(self.untouched(track), before)
        verdict = self.verdict(track)
        self.assertEqual(verdict.status, waveform_cache.TRUSTED)
        self.assertEqual(native_flac.current(Track.objects.get(pk=track.pk), verdict)["checksum"], native_flac.VERIFIED)
        self.assertEqual(verdict.payload["markers"]["next_start_seconds"], 2.5)
        result = self.result(track)
        self.assertEqual((result["refresh"], result["outcome"], result["differences"]), ("refreshed", "verified", []))
        self.assertTrue(self.status(track)["refresh_only"])

    def test_it_measures_with_d4p_whatever_the_category_uses(self):
        with override_settings(TRACK_ANALYSIS_BACKEND="legacy"):
            track = self.old()
            self.refresh_now(track)
            self.assertEqual(self.verdict(track).status, waveform_cache.TRUSTED)
            self.assertEqual(self.job(track).backend, "d4p")

    def test_audio_verified_only_as_a_range(self):
        track = self.old("tagged.mp3")
        path = Path(track.filepath)
        path.write_bytes(path.read_bytes() + media_integrity_fixtures.lyrics3v2() + media_integrity_fixtures.id3v1())
        before = self.untouched(track)
        result = self.refresh_now(track)
        self.assertEqual((result["refresh"], result["outcome"]), ("refreshed", "range_verified"))
        self.assertEqual((self.verdict(track).status, self.untouched(track)), (waveform_cache.RANGE_VERIFIED, before))

    def test_damaged_audio_keeps_the_earlier_waveform_and_is_reported(self):
        track = self.old()
        self.damage(track)
        cache, before = self.cache(track).read_bytes(), self.untouched(track)
        self.ask_refresh(track)
        self.run_worker()
        self.assertEqual(self.status(track)["state"], "failed")
        self.assertEqual((self.cache(track).read_bytes(), self.untouched(track)), (cache, before))
        self.assertEqual(TrackIntegrityCheck.objects.get(track=track).report["completeness"], "incomplete_or_damaged")

    def test_a_length_that_contradicts_the_track_is_reported_and_nothing_is_replaced(self):
        track = self.old()
        Track.objects.filter(pk=track.pk).update(duration_seconds=60)
        cache, before = self.cache(track).read_bytes(), self.untouched(track)
        result = self.refresh_now(track)
        self.assertEqual(result["refresh"], "kept")
        self.assertIn("audio is 0:0", result["differences"][0])
        self.assertIn("Reanalyze Track corrects", result["differences"][0])
        self.assertEqual((self.cache(track).read_bytes(), self.untouched(track)), (cache, before))

    def test_cue_points_that_do_not_fit_are_reported_and_kept(self):
        track = self.old()
        with cue_markers._authorized():
            state = {"cue_out_seconds": {"protection": "locked", "audio_revision": "0" * 64}}
            Track.objects.filter(pk=track.pk).update(cue_out_seconds=3.6, cue_marker_state=state)
        before = self.untouched(track)
        result = self.refresh_now(track)
        self.assertEqual(result["refresh"], "refreshed")
        self.assertEqual(result["differences"], ["Behind the end of the audio: Cue Out.",
                                                 "Approved for other audio: Cue Out. Check them by listening."])
        self.assertEqual(self.untouched(track), before)

    def test_other_audio_than_before_is_reported(self):
        track = self.old()
        self.refresh_now(track)
        _audio(Path(track.filepath), freq=880)
        result = self.refresh_now(track)
        self.assertEqual((result["refresh"], result["differences"]),
                         ("refreshed", ["The audio is not the audio the earlier waveform was made from."]))

    def test_a_replacement_during_the_measurement_is_not_published(self):
        track = self.old()
        cache = self.cache(track).read_bytes()
        path, real = Path(track.filepath), stereo_analysis.analyze
        kept = path.stat()

        def replaced(*args, **kwargs):
            answer = real(*args, **kwargs)
            data = bytearray(path.read_bytes())                      # in place, same size and modification time
            data[-9] ^= 1
            with open(path, "r+b") as f:
                f.write(data)
            os.utime(path, ns=(kept.st_atime_ns, kept.st_mtime_ns))
            return answer
        with patch.object(stereo_analysis, "analyze", side_effect=replaced):
            found = self.refresh(track.pk)
        self.assertEqual((found.state, found.code), ("failed", "source_changed"))
        self.assertEqual(self.cache(track).read_bytes(), cache)

    def test_what_begins_meanwhile_wins(self):
        """A replacement after the decode, a repair, a deck, a moved or deleted Track, and an edited cue point."""
        real = media_analysis.measure

        def after(change):
            def measure(path, **kwargs):
                answer = real(path, **kwargs)
                change()
                return answer
            return measure
        track = self.old("a.flac")
        cache = self.cache(track).read_bytes()
        found = self.refresh(track.pk, measure=after(lambda: _audio(Path(track.filepath), freq=700)))
        self.assertEqual((found.state, found.code), ("failed", "source_changed"))
        busy = []
        found = self.refresh(track.pk, loaded=lambda _t: "it is loaded on a playback deck" if busy else "",
                                         measure=after(lambda: busy.append(1)))
        self.assertEqual((found.state, found.code), ("skipped", "on_air"))
        with patch.object(media_remediation, "_open", side_effect=[None, object()]):
            found = self.refresh(track.pk)
        self.assertEqual((found.state, found.code), ("skipped", "not_refreshable"))
        self.assertEqual(self.cache(track).read_bytes(), cache)

        def edited():
            row = cue_markers.snapshot(track.pk)
            with cue_markers._authorized():
                Track.objects.filter(pk=track.pk).update(intro_until_seconds=1.5, cue_marker_revision=row["cue_marker_revision"] + 1)
        found = self.refresh(track.pk, measure=after(edited))
        self.assertEqual(found.state, "refreshed")
        self.assertEqual(Track.objects.get(pk=track.pk).intro_until_seconds, 1.5)
        self.assertEqual(self.verdict(track).status, waveform_cache.TRUSTED)
        found = self.refresh(track.pk, measure=after(lambda: Track.objects.filter(pk=track.pk).delete()))
        self.assertEqual(found.code, "track_gone")

    def test_a_failure_while_publishing_puts_the_earlier_waveform_back(self):
        track = self.old()
        cache = self.cache(track).read_bytes()

        def fails(*_args):
            raise RuntimeError("stopped")
        with self.assertRaisesRegex(RuntimeError, "stopped"):
            self.refresh(track.pk, finish=fails)
        self.assertEqual(self.cache(track).read_bytes(), cache)
        self.assertFalse([p for p in self.waves.iterdir() if ".prev" in p.name])
        self.assertEqual(self.refresh(track.pk).state, "refreshed")      # its lock is free again

    def test_a_track_on_a_deck_waits_without_being_read(self):
        track = self.old()
        self.ask_refresh(track)
        with patch.object(media_remediation, "loaded", return_value="it is loaded on a playback deck"), \
                patch.object(stereo_analysis, "analyze") as decode:
            self.run_worker()
            decode.assert_not_called()
        self.assertEqual((self.status(track)["state"], self.job(track).attempts), ("retry", 0))
        self.due_now(track)
        self.run_worker()
        self.assertEqual(self.result(track)["refresh"], "refreshed")

    def test_requests_that_are_refused(self):
        new = self.track("new.flac", analyzed=False)
        self.assertIn("first complete analysis", self.ask_refresh(new, 409)["error"])
        wav = self.old("old.flac")
        Track.objects.filter(pk=wav.pk).update(filepath=str(self.media / "x.wav"))
        self.assertIn("converted", self.ask_refresh(wav, 409)["error"])
        track = self.old("managed.flac")
        with patch("library.services.media_review.owner", return_value="Aircheck"):
            self.assertIn("Aircheck", self.ask_refresh(track, 409)["error"])
        with patch.object(media_remediation, "_open", return_value=object()):
            self.assertIn("not finished", self.ask_refresh(track, 409)["error"])
        plain = User.objects.create_user("plain", password="pw")
        client = Client()
        client.force_login(plain)
        self.assertIn(client.post(f"/api/tracks/{track.pk}/refresh-waveform/").status_code, (302, 403))
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post(f"/api/tracks/{track.pk}/refresh-waveform/").status_code, 403)
        self.assertFalse(TrackAnalysisJob.objects.exists())

    def test_a_complete_analysis_is_never_lost_to_a_refresh(self):
        track = self.old()
        self.post(track)
        self.ask_refresh(track)                                      # the complete one waits, and stays complete
        self.assertFalse(self.job(track).refresh_only)
        self.run_worker()
        self.assertNotIn("refresh", self.result(track))
        self.ask_refresh(track)                                      # the other way round, it becomes complete
        self.post(track)
        self.assertFalse(self.job(track).refresh_only)
        self.run_worker()
        self.ask_refresh(track)                                      # a category's request while a refresh waits
        cue_markers.request_analysis(Track.objects.filter(pk=track.pk))
        analysis_jobs.intake()
        self.assertFalse(self.job(track).refresh_only)
        self.run_worker()
        real = stereo_analysis.analyze                               # and one that comes while it runs

        def asked(*args, **kwargs):
            if self.job(track).refresh_only:
                cue_markers.request_analysis(Track.objects.filter(pk=track.pk))
            return real(*args, **kwargs)
        self.ask_refresh(track)
        with patch.object(stereo_analysis, "analyze", side_effect=asked):
            self.run_worker()
        self.assertEqual((self.job(track).state, self.job(track).refresh_only), ("completed", False))

    def test_an_interrupted_refresh_starts_again(self):
        track = self.old()
        cache = self.cache(track).read_bytes()
        self.ask_refresh(track)
        analysis_jobs.claim()                                        # the analyzer was killed here
        self.run_worker()
        self.assertEqual(self.result(track)["refresh"], "refreshed")
        self.assertNotEqual(self.cache(track).read_bytes(), cache)


class ManyTracksTests(_Refresh):
    def begin_refresh(self, **body):
        return self.post_census(**{"action": "start", "kind": "refresh", "max_files": 50, "max_minutes": 60, **body})["census"]

    def census_row(self):
        return IntegrityCensus.objects.order_by("-pk").first()

    def test_only_what_needs_it_is_read_and_everything_else_stays(self):
        old, fresh, cut = self.old("old.flac"), self.old("fresh.flac"), self.old("cut.flac")
        contradicts, gone = self.old("long.flac"), self.old("gone.flac")
        self.refresh(fresh.pk)
        Track.objects.filter(pk=contradicts.pk).update(duration_seconds=60)
        self.damage(cut)
        Path(gone.filepath).unlink()
        keep = {t.pk: self.untouched(t) for t in (old, fresh, cut, contradicts)}
        caches = {t.pk: self.cache(t).read_bytes() for t in (fresh, cut, contradicts, gone)}
        begun = self.begin_refresh(track_ids=[t.pk for t in (old, fresh, cut, contradicts, gone)])
        self.assertEqual((begun["kind"], begun["total"]), ("refresh", 5))
        with patch.object(media_analysis, "measure", wraps=media_analysis.measure) as measure:
            self.run_worker()
            self.assertEqual(measure.call_count, 3)
        done = self.client.get("/api/tracks/integrity-census/").json()["census"]
        self.assertEqual((done["state"], {o["code"]: o["count"] for o in done["outcomes"]}, done["files_used"]),
                         ("done", {"refreshed": 1, "current": 1, "refused": 1, "kept": 1, "missing": 1}, 3))
        self.assertEqual({u["track"] for u in done["unanswered"]}, {cut.pk, contradicts.pk})
        self.assertEqual({t.pk: self.untouched(t) for t in (old, fresh, cut, contradicts)}, keep)
        self.assertEqual({t.pk: self.cache(t).read_bytes() for t in (fresh, cut, contradicts, gone)}, caches)
        self.assertEqual(self.verdict(old).status, waveform_cache.TRUSTED)
        with patch.object(media_analysis, "measure") as measure:     # again: the damaged one is known, too
            self.begin_refresh(track_ids=[old.pk, fresh.pk, cut.pk])
            self.run_worker()
            measure.assert_not_called()

    def test_an_allowance_pauses_it_and_it_goes_on(self):
        tracks = [self.old(f"{n}.flac") for n in "abc"]
        self.begin_refresh(track_ids=[t.pk for t in tracks], max_files=2)
        self.run_worker()
        row = self.census_row()
        self.assertEqual((row.state, row.position, self.verdict(tracks[2]).status), ("paused", 2, waveform_cache.LEGACY))
        self.post_census(action="resume", census=row.pk, max_files=2)
        self.run_worker()
        self.assertEqual((self.census_row().state, self.verdict(tracks[2]).status), ("done", waveform_cache.TRUSTED))

    def test_an_analyzer_that_was_killed_goes_on_at_the_same_track(self):
        track = self.old()
        self.begin_refresh(track_ids=[track.pk])

        class Killed(BaseException):
            pass
        with patch.object(stereo_analysis, "analyze", side_effect=Killed), self.assertRaises(Killed):
            integrity_census.run_next()
        self.assertEqual((self.census_row().attempts, self.verdict(track).status), (1, waveform_cache.LEGACY))
        self.run_worker()
        self.assertEqual((self.census_row().state, self.verdict(track).status), ("done", waveform_cache.TRUSTED))

    def test_other_work_a_hold_and_a_missing_priority_come_first(self):
        track, other = self.old("a.flac"), self.old("b.flac")
        self.begin_refresh(track_ids=[track.pk])
        with patch.object(media_analysis, "measure") as measure:
            with patch.object(analyzer_admission, "held", return_value=True):
                integrity_census.run_next()
            self.post(other)
            integrity_census.run_next()                              # an operator's request waits
            measure.assert_not_called()
            TrackAnalysisJob.objects.all().delete()
            analysis_jobs.consume_wake()
            with patch.object(integrity_census, "_lower_priority", return_value="The low disk priority was not granted."):
                self.assertFalse(integrity_census.run_next())
            measure.assert_not_called()
        self.assertEqual(self.census_row().state, "paused")

    def test_there_is_one_open_run_of_either_kind(self):
        track = self.old()
        self.begin_refresh(track_ids=[track.pk])
        self.assertIn("already", self.post_census(409, action="start", track_ids=[track.pk])["error"])
        self.post_census(400, action="start", kind="other", track_ids=[track.pk])

    def test_nothing_asks_for_a_refresh_by_itself(self):
        self.old()
        self.scan()
        self.run_worker()
        self.assertFalse(IntegrityCensus.objects.exists() or TrackAnalysisJob.objects.filter(refresh_only=True).exists())

    def test_a_filter_selects_what_the_page_lists(self):
        old, fresh = self.old("old.flac"), self.old("fresh.flac")
        self.refresh(fresh.pk)
        self.scan()
        self.assertEqual(self.begin_refresh(filters={"condition": "legacy"})["total"], 1)

    def test_a_failed_analysis_stays_outstanding(self):
        track = self.old()
        self.post(track)
        with self.failing("unreadable"):
            self.run_worker()
            self.due_now(track)
            self.run_worker()
        self.assertEqual(self.job(track).state, "failed")
        self.begin_refresh(track_ids=[track.pk])
        self.run_worker()
        self.assertEqual((self.job(track).state, self.job(track).refresh_only, self.result(track)["refresh"]), ("failed", False, "refreshed"))
