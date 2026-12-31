"""Track Detail's Integrity status, its combined verification, and tag edits that keep a verified waveform
(docs/MEDIA_INTEGRITY.md, docs/CUE_MARKERS.md). Generated audio in per-test temporary directories only."""
import json
import os
import subprocess
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.db import connection
from django.test import Client, SimpleTestCase, TransactionTestCase
from django.utils import timezone

from library.models import (MediaPlaybackIncident, MediaReview, Track, TrackAnalysisJob, TrackIntegrityCheck,
                            TrackPlaybackCheck)
from library.services import (audio_identity, cue_markers, integrity_checks, media_health, media_integrity as mi,
                              media_review, native_flac, tag_edits, waveform_cache)
from library.tests import media_integrity_fixtures as fixtures
from library.tests.test_media_review import _Review

PLAYS = {"status": "ok", "probe": {"status": "eos"}}
REFUSES = {"status": "ok", "probe": {"status": "error", "error": "bad", "error_kind": "stream.decode"}}


class _Status(_Review):
    def analyzed(self, *names, **audio):
        track = self.track(*names, **audio)
        self.post(track)
        self.run_worker()
        self.assertEqual(self.job(track).state, "completed", self.job(track).reason)
        return Track.objects.get(pk=track.pk)

    def mp3(self, name="song.mp3", lyrics=False):
        track = self.track("source.flac")
        path = self.media / name
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", track.filepath, "-c:a", "libmp3lame", str(path)],
                       check=True, stdin=subprocess.DEVNULL)
        if lyrics:
            path.write_bytes(path.read_bytes() + fixtures.lyrics3v2() + fixtures.id3v1())
        Track.objects.filter(pk=track.pk).update(filepath=str(path), filename=name, format="mp3")
        self.post(track)
        self.run_worker()
        self.assertEqual(self.job(track).state, "completed", self.job(track).reason)
        return Track.objects.get(pk=track.pk)

    def write_tags(self, track, status=200, client=None, **fields):
        with self.captureOnCommitCallbacks(execute=True):
            answer = (client or self.client).post(f"/api/tracks/{track.pk}/write-metadata/", data=json.dumps(fields),
                                                  content_type="application/json")
        self.assertEqual(answer.status_code, status, answer.content)
        return answer.json()

    def condition(self, track):
        return self.status(track)["condition"]

    def verify(self, track, client=None):
        with self.captureOnCommitCallbacks(execute=True):
            return (client or self.client).post(f"/api/tracks/{track.pk}/verify/")

    def checked(self, track, **report):
        report = {"status": mi.INSPECTED, "completeness": mi.COMPLETE, "method": mi.STRICT_FILE, "strict": True, "findings": [],
                  "only_last_frame": False, "repairable": False, "inspector": mi.INSPECTOR,
                  "decoder": audio_identity.decoder_version(), **report}
        TrackIntegrityCheck.objects.update_or_create(track=track, defaults=dict(
            state="done", requested_at=timezone.now(), finished_at=timezone.now(),
            source=audio_identity.stat_source(track.filepath), report=report))

    def played(self, track, outcome="played"):
        TrackPlaybackCheck.objects.update_or_create(track=track, defaults=dict(
            state="done", outcome=outcome, requested_at=timezone.now(), finished_at=timezone.now(),
            source=audio_identity.stat_source(track.filepath)))


class TagEditTests(_Status):
    """Writing tags leaves the audio alone, and the waveform and everything that names its audio stay verified."""

    def kept(self, track):
        payload = json.loads(self.cache(track).read_text())
        row = self.full_row(track)
        return ({k: v for k, v in payload.items() if k not in ("source", "verification")},
                {k: row[k] for k in row if k.endswith("_seconds") or k.startswith("cue_marker") or k in (
                    "ready2air", "waveform_path", "analysis_requested_at")})

    def test_flac_mp3_and_audio_verified_inside_its_file(self):
        for track, trusted in ((self.analyzed("a.flac"), True), (self.mp3("b.mp3"), True), (self.mp3("c.mp3", lyrics=True), False)):
            with self.subTest(track=track.filename):
                self.assertEqual((self.verdict(track).trusted, self.verdict(track).range_verified), (trusted, not trusted))
                result = cue_markers.operator_edit(
                    track.pk, expected_revision=track.cue_marker_revision, user=self.user, values={"intro_until_seconds": 1.0},
                    audio_revision=waveform_cache.measured_audio_revision(track))
                self.assertTrue(result.ok)
                before, revision = self.kept(track), waveform_cache.measured_audio_revision(Track.objects.get(pk=track.pk))
                jobs = TrackAnalysisJob.objects.values().get(track_id=track.pk)
                with self.analyses() as analyze:
                    answer = self.write_tags(track, title="A new title", comments="A rather long comment. " * 40)
                self.assertEqual((answer["waveform"], analyze.call_count), ("verified", 0))
                now = Track.objects.get(pk=track.pk)
                self.assertEqual((self.verdict(track).trusted, self.verdict(track).range_verified), (trusted, not trusted),
                                 self.verdict(track).reason)
                self.assertEqual(waveform_cache.measured_audio_revision(now), revision)
                after = self.kept(track)
                before[0].update(marker_revision=after[0]["marker_revision"], markers=after[0]["markers"])       # newer snapshot
                self.assertEqual(after, before)
                self.assertEqual(TrackAnalysisJob.objects.values().get(track_id=track.pk), jobs)

    def test_equal_tags_and_other_saves_ask_for_nothing(self):
        track = self.analyzed()
        self.write_tags(track, title="Named")
        source = audio_identity.stat_source(track.filepath)
        with patch.object(audio_identity, "compute_fd", side_effect=AssertionError("decoded")):
            self.assertEqual(self.write_tags(track, title="Named")["waveform"], "unchanged")
            self.client.patch(f"/api/tracks/{track.pk}/", data=json.dumps({"rotation_weight": 2}), content_type="application/json")
        self.assertEqual(audio_identity.stat_source(track.filepath), source)
        self.assertEqual(self.job(track).state, "completed")

    def test_other_audio_is_never_taken_for_the_same(self):
        """Something else replaces the audio while the tags are written."""
        track, other = self.analyzed("a.flac"), self.track("b.flac", freq=990)
        before = self.cache(track).read_bytes()
        from library import views
        real = views._write_file_tags

        def swapped(path, values):
            Path(path).write_bytes(Path(other.filepath).read_bytes())
            return real(path, values)
        with patch.object(views, "_write_file_tags", side_effect=swapped):
            answer = self.write_tags(track, title="New")
        self.assertEqual((answer["waveform"], self.job(track).state), ("reanalyzing", "pending"))
        self.assertEqual((self.cache(track).read_bytes(), self.verdict(track).measurable), (before, False))
        self.run_worker()
        self.assertTrue(self.verdict(track).trusted)

    def test_a_change_during_or_after_the_comparison_is_noticed(self):
        for when in ("decode", "promote"):
            with self.subTest(when=when):
                track = self.analyzed(f"{when}.flac")
                name, module = ("compute_fd", audio_identity) if when == "decode" else ("promote", waveform_cache)
                real = getattr(module, name)

                def raced(*args, **kwargs):
                    os.utime(track.filepath)
                    return real(*args, **kwargs)
                with patch.object(module, name, side_effect=raced):
                    self.assertEqual(self.write_tags(track, title="New")["waveform"], "reanalyzing")
                self.assertFalse(self.verdict(track).measurable)

    def test_what_cannot_be_compared_at_once_goes_to_the_analyzer_once(self):
        track = self.analyzed()
        with patch.object(audio_identity, "compute_fd", side_effect=audio_identity.IdentityUnavailable("slow", "time_limit")):
            self.assertEqual(self.write_tags(track, title="One")["waveform"], "reanalyzing")
            job = self.job(track)
            self.assertEqual((job.state, job.priority, job.requested_by), ("pending", 0, self.user))
            self.assertEqual(self.write_tags(track, title="Two")["waveform"], "unverified")    # the one that waits is enough
        self.assertEqual(self.job(track).request_serial, job.request_serial)
        self.assertEqual(self.condition(track)["status"], "analyzing")
        self.run_worker()
        self.assertTrue(self.verdict(track).trusted)
        with patch.object(tag_edits, "MAX_AUDIO_SECONDS", 1), \
                patch.object(audio_identity, "compute_fd", side_effect=AssertionError("decoded in the request")):
            self.assertEqual(self.write_tags(track, title="Three")["waveform"], "reanalyzing")

    def test_a_newer_analysis_is_not_replaced(self):
        track = self.analyzed()
        real = audio_identity.compute_fd

        def meanwhile(*args, **kwargs):
            identity = real(*args, **kwargs)
            patcher.stop()
            self.reanalyze(track)
            return identity
        patcher = patch.object(audio_identity, "compute_fd", side_effect=meanwhile)
        patcher.start()
        self.write_tags(track, title="New")
        payload = json.loads(self.cache(track).read_text())
        self.assertTrue(self.verdict(track).trusted)
        self.assertNotEqual(payload["generation"]["started_ns"], 0)

    def test_a_partly_failed_write_is_compared_too(self):
        track = self.analyzed()
        from library import views
        real = views._write_file_tags

        def broken(path, values):
            real(path, values)
            raise OSError("the disk went away")
        with patch.object(views, "_write_file_tags", side_effect=broken):
            self.assertEqual(self.write_tags(track, status=400, title="New")["waveform"], "verified")
        self.assertTrue(self.verdict(track).trusted)

    def test_a_waveform_that_was_not_verified_stays_so(self):
        track = self.analyzed()
        os.utime(track.filepath)
        self.assertEqual(self.write_tags(track, title="New")["waveform"], "unverified")
        self.assertEqual((self.job(track).state, self.verdict(track).measurable), ("completed", False))

    def test_an_acceptance_and_a_hold_go_on(self):
        track = self.analyzed("song.flac")
        stat = audio_identity.stat_source(track.filepath)
        MediaPlaybackIncident.objects.create(
            track=track, filepath_snapshot=track.filepath, slot="A", deck_generation=1, trigger="watchdog_stall",
            classification=media_review.INCIDENTS[0], file_size_snapshot=stat["size"], file_mtime_ns_snapshot=stat["mtime_ns"])
        self.assertEqual(self.act(track, "accept").json()["state"], "accepted")
        self.write_tags(track, title="New")
        data = self.look(track)
        self.assertEqual((data["state"], data["stale"]), ("accepted", False))
        self.act(track, "hold", need="repair")
        self.write_tags(track, title="Newer")
        data = self.look(track)
        self.assertEqual((data["state"], data["stale"], data["ready2air"]), ("held", False, False))

    def test_the_flac_findings_stay_with_what_the_flac_states(self):
        track = self.analyzed()
        self.assertEqual(native_flac.current(track)["checksum"], "verified")
        self.write_tags(track, title="New")
        self.assertEqual(native_flac.current(track)["checksum"], "verified")
        with patch("library.services.media_structure.streaminfo", return_value={"md5": "0" * 32, "total_samples": 1}):
            self.write_tags(track, title="Newer")
        self.assertTrue(self.verdict(track).trusted)
        self.assertIsNone(native_flac.current(track))


class ConditionTests(_Status):
    def shown(self, track):
        found = self.condition(track)
        return found["status"], found["summary"], found["action"]

    def test_excellent_and_unknown(self):
        track = self.analyzed()
        self.assertEqual(self.shown(track), ("excellent", "", ""))
        with patch.object(media_review, "_flac_answers", return_value=native_flac.describe(None)):
            self.assertEqual(self.shown(track)[0], "excellent")                          # no FLAC checksum available
        TrackIntegrityCheck.objects.create(track=track, state="done", requested_at=timezone.now(), finished_at=timezone.now(),
                                           report={"status": mi.OPERATIONAL_FAILURE, "reason": "no decoder"})
        self.assertEqual(self.shown(track)[0], "excellent")                              # the analysis did establish it
        os.utime(track.filepath)
        self.assertEqual(self.shown(track), ("unknown", "", ""))                         # and it was another file
        self.checked(track)
        self.assertEqual(self.shown(track)[0], "excellent")
        self.checked(track, status=mi.TIME_LIMIT)
        self.assertEqual(self.shown(track)[0], "unknown")

    def test_a_host_problem_is_unknown_and_a_missing_or_empty_file_damaged(self):
        track = self.track(analyzed=False)
        TrackAnalysisJob.objects.create(track=track, state="failed", origin="operator", requested_at=timezone.now(),
                                        finished_at=timezone.now(), error_code="operational", error_class="operational")
        self.assertEqual(self.shown(track)[0], "unknown")
        Path(track.filepath).write_bytes(b"")
        self.assertEqual(self.shown(track)[:2], ("damaged", "The audio file is empty."))
        os.unlink(track.filepath)
        self.assertEqual(self.shown(track)[:2], ("damaged", "The audio file is missing."))
        TrackAnalysisJob.objects.update(state="pending")
        self.assertEqual(self.shown(track)[0], "damaged")                                # nothing can come of the analysis

    def test_what_the_checks_found(self):
        track = self.analyzed()
        self.checked(track, completeness=mi.INCOMPLETE, only_last_frame=True)
        self.assertEqual(self.shown(track), ("needs_review", "The final MP3 frame is incomplete.",
                                             "Audition the ending and accept or hold the Track."))
        self.checked(track, completeness=mi.INCOMPLETE)
        self.assertEqual(self.shown(track), ("damaged", "Audio is missing or damaged within the recording.",
                                             "Audition and hold for repair or replacement if necessary."))
        self.checked(track, completeness=mi.UNPROVEN)
        self.assertEqual(self.shown(track)[0], "needs_review")
        TrackIntegrityCheck.objects.all().delete()
        self.played(track, "refused")
        self.assertEqual(self.shown(track)[0], "damaged")
        self.played(track, "inconclusive")
        self.assertEqual(self.shown(track)[0], "excellent")

    def rewritten(self, track, data):
        """Other content in place, with the size and the modification time of before. Only the change time tells."""
        path, before = Path(track.filepath), audio_identity.stat_source(track.filepath)
        self.assertEqual(len(data), before["size"])
        with path.open("r+b") as file:
            file.write(data)
        os.utime(path, ns=(before["mtime_ns"], before["mtime_ns"]))
        after = audio_identity.stat_source(path)
        self.assertTrue(audio_identity.same_content_witness(before, after))
        self.assertFalse(audio_identity.same_witness(before, after))

    def test_nothing_good_is_said_of_a_file_rewritten_with_the_same_size_and_time(self):
        track = self.analyzed()
        good = Path(track.filepath).read_bytes()
        for method in (mi.STRICT_FILE, mi.STRICT_RANGE):
            Path(track.filepath).write_bytes(good)
            self.checked(track, method=method, strict=method == mi.STRICT_FILE)
            self.assertTrue(self.status(track)["integrity"]["file_unchanged"])
            self.rewritten(track, good[:len(good) // 2] + bytes(len(good) - len(good) // 2))
            self.assertEqual(self.shown(track), ("unknown", "", ""))
            self.assertFalse(self.status(track)["integrity"]["file_unchanged"])
        self.verify(track)
        with patch.object(media_health, "_gstreamer_decode", return_value=PLAYS):
            self.run_worker()
        self.assertIn(self.shown(track)[0], ("needs_review", "damaged"))
        self.rewritten(track, good)                                                      # an adverse finding is not dropped
        self.assertIn(self.shown(track)[0], ("needs_review", "damaged"))
        self.verify(track)
        with patch.object(media_health, "_gstreamer_decode", return_value=PLAYS):
            self.run_worker()
        self.assertEqual(self.shown(track), ("excellent", "", ""))

    def test_a_file_repaired_after_its_analysis_failed_recovers_by_a_click(self):
        for in_place in (True, False):
            with self.subTest(in_place=in_place):
                track = self.track(f"{in_place}.flac")
                good = Path(track.filepath).read_bytes()
                bad = good[:len(good) // 2] + bytes(len(good) - len(good) // 2)
                Path(track.filepath).write_bytes(bad)
                self.post(track)
                self.run_worker()
                self.assertEqual(self.job(track).state, "failed")
                self.assertIn(self.shown(track)[0], ("needs_review", "damaged"))
                if in_place:
                    self.rewritten(track, good)
                else:
                    Path(track.filepath).write_bytes(good)
                self.assertIn(self.shown(track)[0], ("needs_review", "damaged"))
                self.verify(track)
                with patch.object(media_health, "_gstreamer_decode", return_value=PLAYS):
                    self.run_worker()
                self.assertEqual((self.shown(track)[0], self.job(track).state), ("excellent", "failed"))
                self.checked(track)
                TrackAnalysisJob.objects.filter(track=track).update(source=audio_identity.stat_source(track.filepath))
                self.assertEqual(self.shown(track)[0], "needs_review")                   # a refusal of exactly this file stands

    def test_a_flac_that_disagrees_with_itself(self):
        track = self.analyzed()
        wrong = [{"label": "Checksum", "text": "Mismatch", "tone": "warn"}]
        for samples, expected in ((native_flac.MATCHES, "needs_review"), (native_flac.LONGER, "needs_review"),
                                  (native_flac.SHORTER, "damaged")):
            with patch.object(media_review, "_flac_answers", return_value=wrong), \
                    patch.object(native_flac, "current", return_value={
                        "samples": samples, "checksum": native_flac.MISMATCH, "audio_sha256": "0" * 64}), \
                    patch.object(native_flac, "describe", return_value=wrong):
                self.assertEqual(self.shown(track)[0], expected)

    def test_a_strict_refusal_and_real_damage(self):
        track = self.track()
        self.damage(track)
        self.post(track)
        self.run_worker()
        TrackIntegrityCheck.objects.all().delete()                                       # as after an older release's analysis
        self.assertEqual(self.shown(track)[0], "needs_review")                           # refused; how much is not known
        self.verify(track)
        self.assertEqual(self.shown(track), ("analyzing", "", ""))
        with patch.object(media_health, "_gstreamer_decode", return_value=PLAYS):
            self.run_worker()
        self.assertEqual(self.shown(track)[0], "damaged")                                # it plays, and is still damaged

    def test_foreign_metadata_needs_review_and_can_be_accepted(self):
        track = self.mp3(lyrics=True)
        status, summary, action = self.shown(track)
        self.assertEqual((status, summary), ("needs_review", "Foreign metadata detected. The audio range was verified."))
        self.assertTrue(action)
        self.played(track)
        self.assertEqual(self.shown(track), (
            "needs_review", "Foreign metadata detected. The audio range was verified and plays normally.", ""))
        data = self.look(track)
        self.assertEqual((data["state"], data["can_accept"], self.listed()), ("none", True, set()))      # not in the work list
        self.assertEqual(self.act(track, "accept").json()["state"], "accepted")
        self.assertEqual(self.shown(track)[0], "needs_review")                           # the finding stands
        self.assertEqual(self.client.get("/api/tracks/media-review/", {"finding": "range"}).status_code, 400)

    def test_a_failure_on_air_until_the_same_file_has_played(self):
        track = self.analyzed()
        stat = audio_identity.stat_source(track.filepath)
        incident = MediaPlaybackIncident.objects.create(
            track=track, filepath_snapshot=track.filepath, slot="A", deck_generation=1, trigger="watchdog_stall",
            classification=media_review.INCIDENTS[0], file_size_snapshot=stat["size"], file_mtime_ns_snapshot=stat["mtime_ns"])
        self.assertEqual(self.shown(track)[0], "damaged")
        self.played(track)
        self.assertEqual(self.shown(track)[0], "excellent")
        MediaPlaybackIncident.objects.filter(pk=incident.pk).update(detected_at=timezone.now() + timedelta(seconds=5))
        self.assertEqual(self.shown(track)[0], "damaged")                                # and failed again after that

    def test_a_problem_of_the_file_before_this_one_asks_for_another_look(self):
        track = self.analyzed()
        self.checked(track, completeness=mi.INCOMPLETE)
        os.utime(track.filepath)
        status, summary, _ = self.shown(track)
        self.assertEqual((status, "changed or moved" in summary), ("needs_review", True))

    def test_the_status_is_no_decision_and_a_decision_no_status(self):
        track = self.suspect()
        self.assertEqual(self.shown(track)[0], "damaged")
        for action, body, state in (("accept", {}, "accepted"), ("hold", {"need": "replace"}, "held")):
            self.assertEqual(self.act(track, action, **body).json()["state"], state)
            self.assertEqual((self.shown(track)[0], self.look(track)["condition"]["status"]), ("damaged", "damaged"))

    def test_no_audio_is_read_and_nothing_at_all_while_waiting(self):
        track = self.suspect()
        for patcher in (patch.object(mi, "inspect", side_effect=AssertionError), patch.object(
                audio_identity.subprocess, "Popen", side_effect=AssertionError)):
            self.enterContext(patcher)
        self.condition(track)
        self.post(track)
        with patch.object(waveform_cache, "read", side_effect=AssertionError("the waveform was read")):
            self.assertEqual(self.condition(track)["status"], "analyzing")


class VerifyTests(_Status):
    def test_one_click_asks_for_both_and_more_clicks_for_no_more(self):
        track = self.analyzed()
        row = self.full_row(track)
        for _ in range(3):
            self.assertEqual(self.verify(track).status_code, 202)
        self.assertTrue(self.wake.exists())
        self.assertEqual((self.condition(track)["status"], self.status(track)["integrity"]["state"],
                          self.look(track)["playback"]["state"]), ("analyzing", "pending", "pending"))
        with self.inspections() as inspect, self.analyses() as analyze, \
                patch.object(media_health, "_gstreamer_decode", return_value=PLAYS) as plays:
            self.run_worker()
            self.assertEqual((inspect.call_count, plays.call_count, analyze.call_count), (1, 1, 0))
            self.verify(track)                                                           # a double click that came late
            self.run_worker()
            self.assertEqual((inspect.call_count, plays.call_count), (1, 1))
            long_ago = timezone.now() - timedelta(minutes=5)
            TrackIntegrityCheck.objects.update(finished_at=long_ago)
            TrackPlaybackCheck.objects.update(finished_at=long_ago)
            self.verify(track)                                                           # wanted again
            self.run_worker()
            self.assertEqual((inspect.call_count, plays.call_count), (2, 2))
        check, played = TrackIntegrityCheck.objects.get(), TrackPlaybackCheck.objects.get()
        self.assertTrue(audio_identity.same_witness(check.source, played.source))
        self.assertEqual((self.condition(track)["status"], self.full_row(track)), ("excellent", row))

    def test_only_what_is_not_known_yet_is_done(self):
        track = self.suspect()                                                           # the failure was already looked into
        with self.inspections() as inspect, patch.object(media_health, "_gstreamer_decode", return_value=PLAYS) as plays:
            self.verify(track)
            self.assertEqual(self.status(track)["integrity"]["state"], "done")
            self.run_worker()
            self.assertEqual((inspect.call_count, plays.call_count), (0, 1))
            self.played(track, "inconclusive")
            self.verify(track)
            self.run_worker()
            self.assertEqual((inspect.call_count, plays.call_count), (0, 2))
            os.utime(track.filepath)                                                     # another revision: both
            self.verify(track)
            self.run_worker()
            self.assertEqual((inspect.call_count, plays.call_count), (1, 3))

    def test_partial_and_inconclusive_answers(self):
        track = self.analyzed()
        self.verify(track)
        TrackPlaybackCheck.objects.update(state="done", outcome="inconclusive", finished_at=timezone.now())
        self.assertEqual(self.condition(track)["status"], "analyzing")                   # until both have an answer
        self.checked(track, status=mi.OPERATIONAL_FAILURE)
        self.assertEqual(self.condition(track)["status"], "excellent")                   # what the analysis established
        os.utime(track.filepath)
        self.assertEqual(self.condition(track)["status"], "unknown")

    def test_an_automatic_check_that_waits_becomes_the_operators(self):
        track = self.analyzed()
        integrity_checks._ask(track.pk, priority=integrity_checks.AUTOMATIC, automatic=True)
        self.verify(track)
        check = TrackIntegrityCheck.objects.get()
        self.assertEqual((check.automatic, check.priority, check.requested_by), (False, integrity_checks.OPERATOR, self.user))

    def test_no_decision_marker_or_approval_changes(self):
        track = self.suspect()
        self.act(track, "hold", need="replace")
        row, review = self.full_row(track), MediaReview.objects.values().get(current=True)
        self.verify(track)
        with patch.object(media_health, "_gstreamer_decode", return_value=REFUSES):
            self.run_worker()
        self.assertEqual((self.full_row(track), MediaReview.objects.values().get(current=True)), (row, review))
        self.assertEqual(self.condition(track)["status"], "damaged")

    def test_refusals(self):
        track = self.analyzed()
        os.unlink(track.filepath)
        self.assertEqual((self.verify(track).status_code, TrackPlaybackCheck.objects.count()), (409, 0))
        self.assertEqual(self.client.post("/api/tracks/999999/verify/").status_code, 404)
        self.assertEqual(self.client.get(f"/api/tracks/{track.pk}/verify/").status_code, 405)
        contributor = User.objects.create_user("uploader", password="x")
        contributor.groups.add(Group.objects.get_or_create(name="Contributor")[0])
        client = Client()
        client.force_login(contributor)
        self.assertEqual(self.verify(track, client).status_code, 403)


class VerifyRaceTests(TransactionTestCase):
    def test_clicks_at_the_same_time_ask_once(self):
        from library.models import Artist
        from library.tests.schedule_profile_helpers import ensure_schedule_profile_state
        ensure_schedule_profile_state()
        import tempfile
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder) / "a.wav"
        path.write_bytes(b"RIFF")
        user = User.objects.create_superuser("race", "race@example.invalid", "pw")
        track = Track.objects.create(title="Race", artist=Artist.objects.create(name="Race"), filepath=str(path), filename="a.wav",
                                     next_start_seconds=1.0)
        real, asked = integrity_checks._ask, []
        with patch.object(integrity_checks, "_ask", side_effect=lambda *a, **k: asked.append(1) or real(*a, **k)):
            barrier, failed = threading.Barrier(4), []

            def click():
                try:
                    barrier.wait(10)
                    media_review.verify(track.pk, user)
                except Exception as exc:
                    failed.append(exc)
                finally:
                    connection.close()
            threads = [threading.Thread(target=click) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        self.assertEqual((failed, len(asked)), ([], 1))
        self.assertEqual((TrackIntegrityCheck.objects.get().state, TrackPlaybackCheck.objects.get().state), ("pending", "pending"))


class SaidTests(SimpleTestCase):
    def test_every_adverse_finding_has_a_sentence(self):
        self.assertLessEqual(set(media_review.ADVERSE), set(media_review._SAID))
        self.assertEqual({status for status, _, _ in media_review._SAID.values()}, {"damaged", "needs_review"})
        self.assertFalse(media_review.verifying(SimpleNamespace(
            analysis_job=SimpleNamespace(state="completed"), integrity_check=None, playback_check=None,
            analysis_requested_at=None, next_start_seconds=None)))
