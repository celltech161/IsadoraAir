"""An import without the analyzer's lock never analyzes, and replaced audio needs its own analysis and its own approval
(docs/MEDIA_REVIEW.md). Generated audio in per-test folders, real decoding, no station media, database or service."""
import json
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from mutagen.flac import FLAC

from library import admin
from library.models import LogItem, MediaAdmissionConfig, MediaReview, PlaylistLog, Track, TrackAnalysisJob
from library.services import (analysis_jobs, analyzer_admission, audio_identity, media_import, media_review, stereo_analysis,
                              waveform_cache)
from library.tests.test_media_workflow_corrections import _Locked, idle_engine


class _Watched(_Locked):
    """Every full analysis is seen, with whether this process had the lock."""
    def setUp(self):
        super().setUp()
        self.analyses, real = [], stereo_analysis.analyze

        def analyze(*args, **kwargs):
            self.analyses.append(analyzer_admission.mine())
            return real(*args, **kwargs)
        self.enterContext(patch.object(stereo_analysis, "analyze", side_effect=analyze))
        self.enterContext(idle_engine())

    def between(self, act):
        """``act()`` right after the first look at whether the Track's analysis is that of its file."""
        real, done = media_import.current, []

        def current(*args):
            answer = real(*args)
            if not done:
                done.append(True)
                act()
            return answer
        return patch.object(media_import, "current", side_effect=current)

    def retag(self, track, title="Another"):
        audio = FLAC(track.filepath)
        audio["title"] = title
        audio.save()


# ------------------------------------------------------------------ B5

class WithoutTheLockTests(_Watched):
    def raced(self, act):
        track = self.imported("song.flac")
        self.hold.touch()
        self.analyses.clear()
        with self.between(lambda: act(track)):
            said = self.command()
        self.assertEqual(self.analyses, [], "analyzed without the analyzer's lock")
        return track, said

    def test_the_file_is_replaced_between_two_looks(self):
        track, _said = self.raced(lambda track: self.put(freq=880, seconds=5))
        self.assertIn("other_audio", [f["code"] for f in media_review.describe(track.pk)["findings"]])
        self.hold.unlink()
        self.run_worker()
        self.assertEqual(self.analyses, [True])                      # deferred, and done by the analyzer
        self.assertEqual(self.verdict(Track.objects.get(pk=track.pk)).status, waveform_cache.TRUSTED)

    def test_the_analysis_disappears_between_two_looks(self):
        track, _said = self.raced(lambda track: self.cache(track).unlink())
        self.hold.unlink()
        self.run_worker()
        self.assertEqual(self.analyses, [True])
        self.assertEqual(self.verdict(Track.objects.get(pk=track.pk)).status, waveform_cache.TRUSTED)

    def test_the_file_is_no_audio_any_more_between_two_looks(self):
        track, said = self.raced(lambda track: open(track.filepath, "wb").write(b"no audio at all" * 900))
        self.assertIn("not decodable audio", said)

    def test_only_the_tags_changed_while_an_update_holds_the_analyzer(self):
        track = self.approve(self.imported("song.flac"), intro_until_seconds=1.0)
        Track.objects.filter(pk=track.pk).update(ready2air=True)
        before = self.row(track)
        self.retag(track)
        self.hold.touch()
        self.analyses.clear()
        self.command()
        self.assertEqual(self.analyses, [])
        self.assertTrue(self.job(track).refresh_only)                # not a complete analysis: no cue point is in doubt
        self.hold.unlink()
        self.run_worker()
        self.assertEqual(self.analyses, [True])
        after = Track.objects.get(pk=track.pk)
        self.assertEqual(self.verdict(after).status, waveform_cache.TRUSTED)
        self.assertEqual({k: v for k, v in self.row(after).items() if k != "title"}, {k: v for k, v in before.items() if k != "title"})

    def test_a_dry_run_has_no_lock_and_analyzes_nothing(self):
        self.put()
        self.assertIn("inserted: 1", self.command("--dry-run"))
        self.assertEqual(self.analyses, [])

    def test_the_analysis_itself_asks_for_the_lock(self):
        with self.assertRaises(RuntimeError):
            media_import.read(self.put())
        self.assertEqual(self.analyses, [])

    def test_current_evidence_is_reused(self):
        self.imported("song.flac")
        self.hold.touch()
        self.analyses.clear()
        with patch.object(audio_identity, "compute_fd", side_effect=AssertionError("decoded")):
            self.assertIn("updated: 1", self.command())
        self.assertEqual(self.analyses, [])


# ------------------------------------------------------------------ B6

class ApprovalTests(_Watched):
    def setUp(self):
        super().setUp()
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()

    def ready(self):
        track = self.imported("song.flac")
        Track.objects.filter(pk=track.pk).update(ready2air=True)
        return self.approve(track, intro_until_seconds=1.0)

    def replaced(self, **audio):
        """A Track whose file was replaced by other audio while the analyzer was not available."""
        track = self.ready()
        self.put(**(audio or {"freq": 880, "seconds": 5}))
        self.hold.touch()
        self.command()
        self.hold.unlink()
        self.assertFalse(self.on_air(track))
        return track

    def on_air(self, track):
        return Track.objects.values_list("ready2air", flat=True).get(pk=track.pk)

    def look(self, track):
        return media_review.describe(track.pk)

    def decide(self, track, action="accept", ready=True, **more):
        media_review.decide(track.pk, action, user=self.user, token=self.look(track)["token"], ready=ready, **more)

    def assertRefused(self, track, *words):
        for ready in (True, None):
            with self.assertRaises(media_review.Refused) as caught:
                self.decide(track, ready=ready)
            for word in words:
                self.assertIn(word, str(caught.exception))
        seen = self.look(track)
        self.assertFalse(seen["can_accept"])
        self.assertTrue(seen.get("analysis_owed"))
        self.assertFalse(self.on_air(track))
        self.assertFalse(MediaReview.objects.filter(track=track, decision="accepted").exists())
        self.assertTrue(media_review.approval_refusal(track.pk))

    # --- acceptance and analysis

    def test_not_before_the_analysis(self):
        track = self.replaced()
        self.assertRefused(track, "analy")
        analysis_jobs.intake()
        self.assertEqual(self.job(track).state, "pending")
        self.assertRefused(track, "analy")
        TrackAnalysisJob.objects.filter(track=track).update(state="running")
        self.assertRefused(track, "analy")
        TrackAnalysisJob.objects.filter(track=track).update(state="retry", next_attempt_at=timezone.now())
        self.assertRefused(track, "analy")

    def test_after_the_analysis_an_operator_still_has_to_accept(self):
        track = self.replaced()
        self.run_worker()
        self.assertFalse(self.on_air(track))
        self.assertTrue(media_review.approval_refusal(track.pk))
        self.assertIn(track.pk, media_review.matching().values_list("pk", flat=True))
        self.assertFalse(self.look(track).get("analysis_owed"))
        self.decide(track)
        self.assertTrue(self.on_air(track))
        self.assertEqual(self.look(track)["state"], "accepted")
        Track.objects.filter(pk=track.pk).update(ready2air=False)
        self.assertIsNone(media_review.approval_refusal(track.pk))   # accepted: an ordinary Track again

    def test_a_failed_analysis(self):
        track = self.replaced()
        with patch.object(stereo_analysis, "analyze", side_effect=stereo_analysis.AnalysisFailed("simulated", "waveform_failed")):
            for _ in range(8):
                TrackAnalysisJob.objects.filter(track=track, state="retry").update(next_attempt_at=timezone.now())
                self.run_worker()
        self.assertEqual(self.job(track).state, "failed")
        self.assertRefused(track, "analy")
        self.client.force_login(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(f"/api/tracks/{track.pk}/reanalyze/").status_code, 202)
        self.assertRefused(track, "analy")
        self.run_worker()
        self.decide(track)
        self.assertTrue(self.on_air(track))

    def test_an_analysis_of_an_earlier_file(self):
        track = self.replaced()
        self.run_worker()
        self.put(freq=660, seconds=6)                                # nobody has imported it yet
        self.assertRefused(track, "analy")
        analysis_jobs.request_by_operator(track, self.user)
        self.run_worker()
        self.decide(track)
        self.assertTrue(self.on_air(track))

    def test_a_refresh_is_no_analysis_of_new_audio(self):
        track = self.replaced(freq=880)
        Track.objects.filter(pk=track.pk).update(analysis_requested_at=None)
        analysis_jobs.request_refresh(track, self.user)
        self.run_worker()
        self.assertRefused(track, "analy")

    def test_a_page_opened_before_the_analysis_finished(self):
        track = self.replaced()
        token = self.look(track)["token"]
        self.run_worker()
        with self.assertRaises(media_review.Refused):
            media_review.decide(track.pk, "accept", user=self.user, token=token, ready=True)
        self.assertFalse(self.on_air(track))

    def test_another_length_and_no_record_is_analyzed_and_reviewed(self):
        track = self.ready()
        data = json.loads(self.cache(track).read_text())
        data.pop("audio_identity")
        self.cache(track).write_text(json.dumps(data))
        self.put(seconds=9)
        self.hold.touch()
        self.command()
        self.hold.unlink()
        self.assertRefused(track, "analy")
        self.run_worker()
        after = Track.objects.get(pk=track.pk)
        self.assertAlmostEqual(after.duration_seconds, 9, delta=0.1)
        self.assertEqual(self.verdict(after).status, waveform_cache.TRUSTED)
        self.decide(track)
        self.assertTrue(self.on_air(track))

    def test_no_record_and_the_length_fits(self):
        track = self.ready()
        data = json.loads(self.cache(track).read_text())
        data.pop("audio_identity")
        self.cache(track).write_text(json.dumps(data))
        self.hold.touch()
        self.command()
        self.assertTrue(self.on_air(track))
        self.assertEqual(self.look(track)["state"], "needs_review")
        self.assertFalse(self.look(track).get("analysis_owed"))

    # --- replaced again, or by the same audio

    def test_identical_audio_keeps_its_approval(self):
        track = self.ready()
        self.retag(track)
        for held in (True, False):
            self.hold.touch() if held else self.hold.unlink()
            self.command()
            self.assertTrue(self.on_air(track))
            self.assertEqual(self.look(track)["state"], "none")
            self.assertFalse(self.look(track).get("analysis_owed"))

    def test_accepted_audio_with_other_tags(self):
        track = self.replaced()
        self.run_worker()
        self.decide(track)
        self.retag(track)
        self.command()
        self.assertTrue(self.on_air(track))
        self.assertEqual(self.look(track)["state"], "accepted")

    def test_replaced_again_after_it_was_accepted(self):
        track = self.replaced()
        self.run_worker()
        self.decide(track)
        self.put(freq=660, seconds=6)
        self.hold.touch()
        self.command()
        self.hold.unlink()
        self.assertRefusedAgain(track)
        self.run_worker()
        self.assertFalse(self.on_air(track))
        self.decide(track)
        self.assertTrue(self.on_air(track))

    def assertRefusedAgain(self, track):
        with self.assertRaises(media_review.Refused):
            self.decide(track)
        self.assertFalse(self.on_air(track))
        self.assertTrue(media_review.approval_refusal(track.pk))

    def test_replaced_again_before_the_first_was_analyzed(self):
        track = self.replaced()
        self.put(freq=660, seconds=6)
        self.assertRefused(track, "analy")
        self.run_worker()                                            # it analyzes the file that is there
        self.assertEqual(self.verdict(Track.objects.get(pk=track.pk)).status, waveform_cache.TRUSTED)
        self.assertFalse(self.on_air(track))
        self.decide(track)
        self.assertTrue(self.on_air(track))

    def test_replaced_while_it_is_analyzed(self):
        track = self.replaced()
        real = stereo_analysis.analyze

        def analyze(*args, **kwargs):
            answer = real(*args, **kwargs)
            self.put(freq=660, seconds=6)
            return answer
        with patch.object(stereo_analysis, "analyze", side_effect=analyze):
            self.run_worker()
        self.assertRefused(track, "analy")

    def test_replaced_between_the_decision_and_its_record(self):
        track = self.replaced()
        self.run_worker()
        token, real = self.look(track)["token"], media_review._record

        def record(*args, **kwargs):
            self.put(freq=660, seconds=6)
            return real(*args, **kwargs)
        with patch.object(media_review, "_record", side_effect=record), self.assertRaises(media_review.Refused):
            media_review.decide(track.pk, "accept", user=self.user, token=token, ready=True)
        self.assertFalse(self.on_air(track))

    # --- every way to Ready to Air

    def paths(self, track):
        """Tries each; returns those that switched it on."""
        self.client.force_login(self.user)
        site, request = admin.TrackAdmin(Track, AdminSite()), RequestFactory().post("/")
        request.user, request.session = self.user, {}
        request._messages = FallbackStorage(request)

        def form():
            row = Track.objects.get(pk=track.pk)
            row.ready2air = True
            site.save_model(request, row, None, True)

        def bulk():
            url = reverse("library:api-track-bulk-edit-preview")
            body = {"selection": {"mode": "ids", "ids": [track.pk]}, "changes": {"ready2air": {"op": "set", "value": True}}}
            answer = self.client.post(url, json.dumps(body), content_type="application/json")
            self.assertEqual(answer.status_code, 200, answer.content)
            token = answer.json().get("token")
            self.client.post(url.replace("preview/", "apply/"), json.dumps({**body, "token": token}), content_type="application/json")
        ways = {
            "detail": lambda: self.client.patch(f"/api/tracks/{track.pk}/", json.dumps({"ready2air": True}), content_type="application/json"),
            "admin action": lambda: admin.mark_ready2air(site, request, Track.objects.filter(pk=track.pk)),
            "admin form": form, "bulk": bulk}
        on = []
        for name, way in ways.items():
            way()
            if self.on_air(track):
                on.append(name)
            Track.objects.filter(pk=track.pk).update(ready2air=False)
        return on

    def test_no_other_way_to_ready_to_air(self):
        track = self.replaced()
        self.assertFalse(MediaAdmissionConfig.requires_review())     # the station's own setting asks for nothing
        self.assertEqual(self.paths(track), [])
        self.run_worker()
        self.assertEqual(self.paths(track), [])                      # analyzed, and nobody has listened yet
        self.decide(track, ready=None)
        self.assertGreaterEqual(set(self.paths(track)), {"detail", "admin action", "admin form", "bulk"})

    def test_a_release_does_not_approve_it(self):
        track = self.replaced()
        self.decide(track, "hold", None, need="replace")
        for _ in range(2):
            with self.assertRaises(media_review.Refused):
                self.decide(track, "release")
            self.assertFalse(self.on_air(track))
            self.run_worker()
        self.decide(track, "release", None)
        self.assertFalse(self.on_air(track))
        self.assertEqual(self.look(track)["state"], "needs_review")

    def test_what_belongs_to_the_track_stays(self):
        track = self.ready()
        now = timezone.now()
        log = PlaylistLog.objects.create(date=now.date(), hour=1, status="approved")
        played = LogItem.objects.create(playlist_log=log, position=1, track=track, scheduled_time=now, played_at=now)
        planned = LogItem.objects.create(playlist_log=log, position=2, track=track, scheduled_time=now)
        Track.objects.filter(pk=track.pk).update(play_count=7)
        self.put(freq=880, seconds=5)
        self.command()
        self.decide(track)
        after = Track.objects.get(filepath=track.filepath)
        self.assertEqual((after.pk, after.play_count, after.category_id, after.title), (track.pk, 7, track.category_id, track.title))
        self.assertEqual(set(LogItem.objects.filter(track=track).values_list("pk", flat=True)), {played.pk, planned.pk})
