"""Operator review of suspect media (docs/MEDIA_REVIEW.md).

Real audio is generated into per-test temporary directories; no station media, database or service is touched."""
import io
import json
import os
import shutil
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.db import connection
from django.db.models import QuerySet
from django.test import Client, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from authz.models import Capability
from library.models import (Artist, Category, CategoryKind, LogItem, MediaAdmissionConfig, MediaPlaybackIncident, MediaReview, Playlist, PlaylistItem, PlaylistLog,
                            Track, TrackAnalysisJob, TrackIntegrityCheck, TrackPlaybackCheck)
from library.services import (audio_identity, integrity_checks, media_health, media_integrity, media_relocation,
                              media_review, playback_checks)
from library.tests.engine_fixtures import fresh_engine
from library.tests.test_integrity_checks import _Checks
from library.tests.test_waveform_integrity_package_b import _Base
from monitoring.models import SystemEvent

D = MediaReview.Decision


def _no_audio_work():
    """Fails the test if anything decodes, inspects, probes or hashes audio."""
    boom = AssertionError("audio was read")
    return [patch.object(media_integrity, "inspect", side_effect=boom), patch.object(media_review, "_sha256", side_effect=boom),
            patch.object(media_health, "run_bounded_command", side_effect=boom),
            patch.object(audio_identity.subprocess, "run", side_effect=boom),
            patch.object(audio_identity.subprocess, "Popen", side_effect=boom)]


class _Review(_Checks):
    def setUp(self):
        super().setUp()
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()

    def get(self, track, client=None):
        return (client or self.client).get(f"/api/tracks/{track.pk}/review/")

    def look(self, track):
        answer = self.get(track)
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()

    def act(self, track, action, *, token=None, client=None, **body):
        token = token if token is not None else self.look(track)["token"]
        with self.captureOnCommitCallbacks(execute=True):
            return (client or self.client).post(f"/api/tracks/{track.pk}/review/", data=json.dumps(
                {"action": action, "token": token, **body}), content_type="application/json")

    def listing(self, **query):
        answer = self.client.get("/api/tracks/media-review/", query)
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()

    def listed(self, state="needs_review", **query):
        return {t["id"] for t in self.listing(state=state, **query)["tracks"]}

    def ready(self, track, value=None):
        if value is not None:
            Track.objects.filter(pk=track.pk).update(ready2air=value)
        return Track.objects.values_list("ready2air", flat=True).get(pk=track.pk)

    def suspect(self, *names, ready=True):
        """A ready Track whose file is really damaged, with real findings."""
        track = self.track(*names)
        self.ready(track, ready)
        self.damage(track)
        self.post(track)
        self.run_worker()
        return track


class FindingTests(_Review):
    def test_a_finding_changes_nothing_and_is_listed_until_someone_decides(self):
        track = self.track()
        self.ready(track, True)
        self.post(track)
        self.run_worker()
        self.assertEqual((self.look(track)["state"], self.listed()), ("none", set()))
        self.damage(track)
        self.post(track)
        self.run_worker()
        found = self.look(track)
        self.assertEqual(found["state"], "needs_review")
        self.assertEqual({f["code"] for f in found["findings"]}, {"refused", "damaged"})
        self.assertEqual(self.listed(), {track.pk})
        self.assertTrue(self.ready(track))
        self.assertFalse(MediaReview.objects.exists())

    def test_acceptance_keeps_the_findings_the_file_and_the_approval(self):
        track = self.suspect()
        before, stat = self.full_row(track), audio_identity.stat_source(track.filepath)
        findings = self.look(track)["findings"]
        checks = TrackIntegrityCheck.objects.values().get(track_id=track.pk), TrackAnalysisJob.objects.values().get(track_id=track.pk)
        answer = self.act(track, "accept", reason="Sounds fine to the end")
        self.assertEqual(answer.status_code, 200, answer.content)
        data = answer.json()
        self.assertEqual((data["state"], data["ready2air"], data["findings"]), ("accepted", True, findings))
        self.assertEqual((data["current"]["reviewer"], data["current"]["reason"]), (self.user.username, "Sounds fine to the end"))
        self.assertEqual({(f["label"], f["text"]) for f in data["findings"]},
                         {("Strict decoding", "Failed."), ("Audio completeness", "Incomplete or damaged.")})
        self.assertNotIn("omplete: an", json.dumps(data["integrity"]["answers"]))
        self.assertEqual(self.full_row(track), before)                    # not one column of the Track
        self.assertEqual(audio_identity.stat_source(track.filepath), stat)
        self.assertEqual(checks, (TrackIntegrityCheck.objects.values().get(track_id=track.pk),
                                  TrackAnalysisJob.objects.values().get(track_id=track.pk)))
        self.assertEqual((self.listed(), self.listed("accepted")), (set(), {track.pk}))
        row = MediaReview.objects.get()
        self.assertEqual((len(row.file_sha256), row.ready_before, row.ready_after), (64, True, True))
        self.assertTrue(SystemEvent.objects.filter(category="library", detail__action="media_review.accepted").exists())

    def test_nothing_to_accept_on_a_healthy_file(self):
        track = self.track()
        self.post(track)
        self.run_worker()
        self.assertEqual(self.act(track, "accept").status_code, 409)
        self.assertFalse(MediaReview.objects.exists())

    def test_a_failure_of_the_analysis_itself_is_not_a_finding_about_the_file(self):
        track = self.track()
        TrackAnalysisJob.objects.create(track=track, state="failed", origin="operator", requested_at=timezone.now(),
                                        finished_at=timezone.now(), error_code="unexpected", error_class="operational",
                                        source=audio_identity.stat_source(track.filepath))
        self.assertEqual((self.look(track)["state"], self.listed(), self.listed("unchecked")), ("none", set(), {track.pk}))

    def test_range_verified_or_no_loss_found_is_not_adverse(self):
        track = self.track()
        for completeness in (media_integrity.COMPLETE, media_integrity.NO_LOSS_FOUND):
            TrackIntegrityCheck.objects.update_or_create(track=track, defaults=dict(
                state="done", requested_at=timezone.now(), finished_at=timezone.now(),
                source=audio_identity.stat_source(track.filepath),
                report={"status": "inspected", "completeness": completeness, "method": "strict_audio_range", "strict": False,
                        "findings": [], "only_last_frame": False, "repairable": False}))
            self.assertEqual((self.look(track)["state"], self.listed()), ("none", set()))

    def test_findings_about_an_earlier_file_do_not_count(self):
        """A repaired file that was analyzed successfully leaves the list, although the old check is still there."""
        track = self.track()
        self.post(track)
        self.run_worker()
        whole = self.damage(track)
        self.post(track)
        self.run_worker()
        old = audio_identity.stat_source(track.filepath)
        TrackPlaybackCheck.objects.create(track=track, state="done", outcome="refused", requested_at=timezone.now(),
                                          finished_at=timezone.now(), source=old)
        incident = MediaPlaybackIncident.objects.create(
            track=track, filepath_snapshot=track.filepath, slot="A", deck_generation=1, trigger="watchdog_stall",
            classification=media_review.INCIDENTS[0], file_size_snapshot=old["size"], file_mtime_ns_snapshot=old["mtime_ns"])
        self.assertEqual(self.listed(finding="playback_failed"), {track.pk})
        Path(track.filepath).write_bytes(whole)
        self.post(track)
        self.run_worker()
        self.assertEqual(self.job(track).state, "completed")
        data = self.look(track)
        self.assertEqual((data["state"], self.listed()), ("none", set()))
        self.assertEqual({f["code"] for f in data["findings"] if f["outdated"]}, {"damaged", "decoder_refused", "playback_failed"})
        incident.delete()

    def test_a_flac_mismatch_is_shown_for_the_track(self):
        track = self.track()
        self.post(track)
        self.run_worker()
        with patch.object(media_review, "_flac_answers", return_value=[{"label": "Checksum", "text": "Mismatch", "tone": "warn"}]):
            self.assertEqual(self.look(track)["state"], "needs_review" if track.filepath.endswith(".flac") else "none")


class RevisionTests(_Review):
    def accepted(self):
        track = self.suspect()
        self.assertEqual(self.act(track, "accept").status_code, 200)
        return track

    def test_another_file_makes_the_acceptance_stale_and_nothing_else(self):
        track = self.accepted()
        path = Path(track.filepath)
        path.write_bytes(path.read_bytes()[:-500])
        data = self.look(track)
        self.assertEqual((data["state"], data["stale"], data["current"]["decision"]), ("needs_review", True, "accepted"))
        self.assertTrue(self.ready(track))
        self.assertEqual((self.listed(), self.listed("accepted")), ({track.pk}, set()))
        self.assertEqual(MediaReview.objects.filter(current=True, decision=D.ACCEPTED).count(), 1)

    def rewrite(self, path):
        """Change one byte in place and put the size and the modification time back, as a careless or hostile tool can."""
        before = os.stat(path)
        content = bytearray(Path(path).read_bytes())
        content[len(content) // 2] ^= 0xFF
        with open(path, "r+b") as target:
            target.write(content)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = os.stat(path)
        self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns), (after.st_ino, after.st_size, after.st_mtime_ns))

    def test_a_rewrite_with_the_old_size_and_time_ends_the_acceptance(self):
        track = self.accepted()
        self.rewrite(track.filepath)
        data = self.look(track)
        self.assertEqual((data["state"], data["stale"], self.listed("accepted")), ("needs_review", True, set()))
        self.assertEqual(self.act(track, "confirm_same_file").status_code, 409)
        self.assertEqual(self.look(track)["state"], "needs_review")

    def test_and_ends_a_playback_check(self):
        for outcome in ("played", "refused"):
            track = self.track(f"{outcome}.wav")
            TrackPlaybackCheck.objects.create(track=track, state="done", outcome=outcome, requested_at=timezone.now(),
                                              finished_at=timezone.now(), source=audio_identity.stat_source(track.filepath))
            self.assertTrue(self.look(track)["playback"]["file_unchanged"])
            self.rewrite(track.filepath)
            data = self.look(track)
            self.assertFalse(data["playback"]["file_unchanged"])
            self.assertIsNone(data["cannot_accept"])
            # A refusal of the earlier file stays on the list, marked, until something has looked at this one.
            self.assertEqual((data["state"], self.listed() == {track.pk}), (("none", False), ("needs_review", True))[
                outcome == "refused"])

    def test_and_a_played_check_of_the_earlier_file_does_not_make_this_one_acceptable(self):
        track = self.track()
        now, source = timezone.now(), audio_identity.stat_source(track.filepath)
        TrackAnalysisJob.objects.create(track=track, state="failed", origin="operator", requested_at=now, finished_at=now,
                                        error_code="no_audio", error_class="source", source=source)
        TrackPlaybackCheck.objects.create(track=track, state="done", outcome="played", requested_at=now, finished_at=now,
                                          source=source)
        self.assertTrue(self.look(track)["can_accept"])
        self.rewrite(track.filepath)
        self.assertFalse(self.look(track)["can_accept"])

    def move(self, track, folder, **values):
        """The station's own move (media_relocation), as Track Detail and Reconciliation make it."""
        target = self.media / folder / Path(track.filepath).name
        target.parent.mkdir(exist_ok=True)

        def write(row, path):
            row.filepath = path
            row.save(update_fields=["filepath"])
        with override_settings(LIBRARY_ROOT=str(self.media)):
            result = media_relocation.execute(track_id=track.pk, source=track.filepath, destination=str(target),
                                              origin="track_detail", user=self.user, strict=False,
                                              write=values.get("write", write))
        track.refresh_from_db()
        return result

    def in_a_category(self):
        track = self.accepted()
        folder = self.media / "ONE"
        folder.mkdir()
        os.rename(track.filepath, folder / Path(track.filepath).name)
        Track.objects.filter(pk=track.pk).update(filepath=str(folder / Path(track.filepath).name))
        track.refresh_from_db()
        self.assertEqual(self.look(track)["state"], "needs_review")              # moved by hand: nothing proves it is the same
        self.assertEqual(self.act(track, "confirm_same_file").json()["state"], "accepted")
        return track

    def test_a_move_by_the_station_keeps_it_because_every_byte_is_equal(self):
        track = self.in_a_category()
        reviews = MediaReview.objects.count()
        self.assertEqual(self.move(track, "TWO").outcome, "moved")
        self.assertIn("/TWO/", track.filepath)
        self.assertEqual((self.look(track)["state"], self.listed("accepted")), ("accepted", {track.pk}))
        self.assertEqual(MediaReview.objects.count(), reviews)                   # no new decision
        self.rewrite(track.filepath)
        self.assertEqual(self.look(track)["state"], "needs_review")

    def test_also_after_a_move_that_failed_and_was_undone(self):
        track = self.in_a_category()

        def fail(row, path):
            raise RuntimeError("injected")
        self.assertEqual(self.move(track, "TWO", write=fail).outcome, "failed_before_commit")
        self.assertEqual(self.look(track)["state"], "accepted")

    def test_a_move_does_not_cover_a_file_that_was_rewritten_before_it(self):
        track = self.in_a_category()
        self.rewrite(track.filepath)
        self.assertEqual(self.move(track, "TWO").outcome, "moved")
        self.assertEqual(self.look(track)["state"], "needs_review")

    def test_a_problem_with_the_review_never_affects_the_move(self):
        track = self.in_a_category()
        with patch.object(media_review, "_sha256", side_effect=RuntimeError("injected")), \
                self.assertLogs(media_review.log, "ERROR"):
            self.assertEqual(self.move(track, "TWO").outcome, "moved")

    def test_moving_a_track_without_an_acceptance_reads_nothing(self):
        track = self.in_a_category()
        self.act(track, "hold", need="replace")
        with patch.object(media_review, "_sha256", side_effect=AssertionError("read")):
            media_review.file_moved(track.pk)

    def test_equal_decoded_audio_needs_a_waveform_of_the_present_file(self):
        """A readable file with an adverse finding (it failed on air), through real analyses."""
        from mutagen.flac import FLAC
        track = self.track("tagged.flac")
        self.post(track)
        self.run_worker()
        stat = audio_identity.stat_source(track.filepath)
        MediaPlaybackIncident.objects.create(
            track=track, filepath_snapshot=track.filepath, slot="A", deck_generation=1, trigger="watchdog_stall",
            classification=media_review.INCIDENTS[0], file_size_snapshot=stat["size"], file_mtime_ns_snapshot=stat["mtime_ns"])
        self.assertEqual(self.act(track, "accept").json()["state"], "accepted")
        self.assertTrue(MediaReview.objects.get().audio_revision)
        tags = FLAC(track.filepath)
        tags["title"] = "Another title"
        tags.save()
        self.assertEqual(self.look(track)["state"], "needs_review")              # the waveform is of the earlier file
        self.post(track)
        self.run_worker()
        self.assertEqual((self.look(track)["state"], self.listed("accepted")), ("accepted", {track.pk}))
        self.rewrite(track.filepath)                                             # same size and time: not current evidence
        self.assertNotEqual(self.look(track)["state"], "accepted")

    def test_the_same_bytes_from_a_backup_count_again_after_a_comparison_on_request(self):
        track = self.accepted()
        path = Path(track.filepath)
        copy = path.with_suffix(".copy")
        shutil.copyfile(path, copy)
        os.replace(copy, path)
        data = self.look(track)
        self.assertEqual((data["state"], data["can_compare"]), ("needs_review", True))
        self.assertEqual(self.act(track, "confirm_same_file").json()["state"], "accepted")
        self.assertEqual(MediaReview.objects.filter(track_id=track.pk).count(), 2)
        content = bytearray(path.read_bytes())
        content[-1] ^= 1
        path.write_bytes(content)
        self.assertEqual(self.act(track, "confirm_same_file").status_code, 409)
        self.assertEqual(self.look(track)["state"], "needs_review")

    def test_equal_decoded_audio_keeps_it(self):
        track = self.suspect()
        with patch.object(media_review.waveform_cache, "measured_audio_revision", return_value="range:abc"):
            self.act(track, "accept")
            os.utime(track.filepath, ns=(1, 1))
            self.assertEqual(self.look(track)["state"], "accepted")
        self.assertEqual(self.look(track)["state"], "needs_review")

    def test_a_file_changed_between_listening_and_accepting_is_refused(self):
        track = self.suspect()
        page = self.look(track)
        url = f"/api/tracks/{track.pk}/audio/?revision={page['audio_revision']}"
        self.assertEqual(self.client.get(url, HTTP_RANGE="bytes=0-99").status_code, 206)
        path = Path(track.filepath)
        path.write_bytes(path.read_bytes()[:-200])
        self.assertEqual(self.client.get(url).status_code, 409)
        self.assertEqual(self.client.get(url, HTTP_RANGE="bytes=0-99").status_code, 409)
        self.assertEqual(self.client.get(f"/api/tracks/{track.pk}/audio/").status_code, 200)      # as before without it
        answer = self.act(track, "accept", token=page["token"])
        self.assertEqual(answer.status_code, 409)
        self.assertFalse(MediaReview.objects.exists())

    def test_a_file_changed_while_it_is_being_accepted_is_refused(self):
        track = self.suspect()
        token, real = self.look(track)["token"], media_review._sha256

        def change(path, witness):
            digest = real(path, witness)
            os.utime(path, ns=(5, 5))
            return digest
        with patch.object(media_review, "_sha256", side_effect=change):
            self.assertEqual(self.act(track, "accept", token=token).status_code, 409)
        self.assertFalse(MediaReview.objects.exists())

    def test_new_findings_since_the_page_was_shown_refuse_the_decision(self):
        track = self.suspect()
        token = self.look(track)["token"]
        TrackPlaybackCheck.objects.create(track=track, state="done", outcome="refused", requested_at=timezone.now(),
                                          source=audio_identity.stat_source(track.filepath))
        self.assertEqual(self.act(track, "accept", token=token).status_code, 409)

    def test_whatever_the_page_showed_must_still_be_so(self):
        """Every change between showing and deciding refuses the decision, also one that keeps the finding's code."""
        now = timezone.now()

        def again(track):
            TrackAnalysisJob.objects.filter(track=track).update(finished_at=now + timedelta(minutes=1))

        def reason(track):
            TrackAnalysisJob.objects.filter(track=track).update(reason="another reason")

        def checked(track):
            TrackIntegrityCheck.objects.filter(track=track).update(finished_at=now + timedelta(minutes=1))

        def played(track):
            TrackPlaybackCheck.objects.create(track=track, state="done", outcome="played", requested_at=now, finished_at=now,
                                              source=audio_identity.stat_source(track.filepath))
        track = self.suspect()
        changes = {
            "withdrawn": lambda t: self.ready(t, False), "approved": lambda t: self.ready(t, True), "analyzed again": again,
            "another reason": reason, "checked again": checked, "played": played,
            "held": lambda t: self.act(t, "hold", need="repair"), "released": lambda t: self.act(t, "release")}
        for name, change in changes.items():
            with self.subTest(name):
                token, count = self.look(track)["token"], MediaReview.objects.count()
                change(track)
                ready, now_there = self.ready(track), MediaReview.objects.count()
                self.assertEqual(self.act(track, "accept", token=token, ready2air=True).status_code, 409)
                self.assertEqual(self.act(track, "hold", token=token, need="replace").status_code, 409)
                self.assertEqual((self.ready(track), MediaReview.objects.count()), (ready, now_there))
                self.assertIn(now_there - count, (0, 1))
        token = self.look(track)["token"]
        self.assertEqual(token, self.look(track)["token"])                       # and nothing else changes it

    def test_an_owner_who_took_over_meanwhile_is_respected_under_the_lock(self):
        track, real = self.suspect(), media_review._sha256
        owners = []

        def take_over(path, witness):
            owners.append("Active Messages")
            return real(path, witness)
        with patch.object(media_review, "owner", side_effect=lambda t: owners[0] if owners else None), \
                patch.object(media_review, "_sha256", side_effect=take_over):
            answer = self.act(track, "accept")
        self.assertEqual((answer.status_code, MediaReview.objects.count()), (409, 0))
        self.assertIn("Active Messages", answer.json()["error"])
        self.act(track, "accept")
        os.utime(track.filepath, ns=(5, 5))
        owners.clear()
        token = self.look(track)["token"]
        with patch.object(media_review, "owner", side_effect=lambda t: owners[0] if owners else None), \
                patch.object(media_review, "_sha256", side_effect=take_over):
            self.assertEqual(self.act(track, "confirm_same_file", token=token).status_code, 409)
        self.assertEqual(MediaReview.objects.count(), 1)

    def test_a_large_file_is_bound_without_a_hash(self):
        track = self.suspect()
        with patch.object(media_review, "HASH_MAX_BYTES", 10):
            self.assertEqual(self.act(track, "accept").json()["state"], "accepted")
        self.assertEqual(MediaReview.objects.get().file_sha256, "")


class HoldTests(_Review):
    def test_hold_and_release_with_their_history(self):
        track = self.suspect()
        self.assertEqual(self.act(track, "hold").status_code, 400)                 # repair or replacement?
        data = self.act(track, "hold", need="replace", reason="Cuts off").json()
        self.assertEqual((data["state"], data["ready2air"], self.ready(track)), ("held", False, False))
        self.assertEqual((data["can_hold"], data["can_release"]), (False, True))
        self.assertEqual(self.act(track, "release").json()["ready2air"], False)     # never by itself
        self.assertEqual(self.look(track)["state"], "needs_review")                 # the findings are still there
        self.act(track, "hold", need="repair")
        self.ready(track, False)
        data = self.act(track, "accept", ready2air=True, reason="Good enough").json()
        self.assertEqual((data["state"], data["ready2air"], self.ready(track)), ("accepted", True, True))
        self.assertEqual([h["decision"] for h in data["history"]], ["accepted", "held", "resolved", "held"])
        self.assertEqual([(r.ready_before, r.ready_after) for r in MediaReview.objects.order_by("id")],
                         [(True, False), (False, False), (False, False), (False, True)])
        self.assertEqual(MediaReview.objects.filter(track_id=track.pk, current=True).count(), 1)
        self.assertEqual(SystemEvent.objects.filter(detail__action__startswith="media_review.").count(), 4)

    def test_any_track_can_be_held_and_a_new_file_does_not_end_it(self):
        track = self.track()
        self.post(track)
        self.run_worker()
        row = self.full_row(track)
        self.assertEqual(self.act(track, "hold", need="replace").json()["state"], "held")
        after = self.full_row(track)
        self.assertEqual({k for k in row if row[k] != after[k]} - {"updated_at", "ready2air"}, set())
        os.utime(track.filepath, ns=(9, 9))
        data = self.look(track)
        self.assertEqual((data["state"], data["stale"]), ("held", True))

    def test_where_the_track_is_planned_is_named_and_no_row_is_changed(self):
        track = self.suspect()
        now = timezone.now()
        log = PlaylistLog.objects.create(date=now.date(), hour=1, status="approved")
        row = LogItem.objects.create(playlist_log=log, position=1, track=track, scheduled_time=now + timedelta(hours=1))
        LogItem.objects.create(playlist_log=log, position=2, track=track, scheduled_time=now - timedelta(hours=1))
        playlist = Playlist.objects.create(name="Evening")
        PlaylistItem.objects.create(playlist=playlist, track=track, position=1)
        upcoming = self.look(track)["upcoming"]
        self.assertEqual((len(upcoming["times"]), upcoming["playlists"]), (1, ["Evening"]))
        self.act(track, "hold", need="replace")
        row.refresh_from_db()
        self.assertEqual((row.track_id, row.played_at, LogItem.objects.count()), (track.pk, None, 2))

    def test_no_delivery_switches_it_on_again(self):
        track = self.suspect()
        self.act(track, "hold", need="replace")
        self.assertFalse(self.ready(track, True))
        self.assertEqual(self.look(track)["held_but_ready"], False)

    def test_a_program_of_the_older_release_still_can_and_the_page_says_so(self):
        track = self.suspect()
        self.act(track, "hold", need="replace")
        Track._base_manager.filter(pk=track.pk).update(ready2air=True)
        data = self.look(track)
        self.assertEqual((data["state"], data["held_but_ready"]), ("held", True))
        self.assertEqual(self.act(track, "hold", need="replace").json()["ready2air"], False)

    def test_no_operator_edit_undoes_a_hold(self):
        track = self.suspect()
        self.act(track, "hold", need="replace")
        patch_track = lambda **body: self.client.patch(f"/api/tracks/{track.pk}/", data=json.dumps(body),
                                                       content_type="application/json")
        answer = patch_track(title="New", ready2air=True)                          # an open page posts all its fields
        self.assertEqual((answer.status_code, self.ready(track)), (409, False))
        self.assertEqual(patch_track(title="New", ready2air=False).status_code, 200)
        other = Category.objects.create(code="OTHER", name="Other", kind=self.category.kind)
        self.assertEqual(patch_track(ready2air=True, category_id=other.pk).status_code, 409)
        self.assertNotEqual(Track.objects.get(pk=track.pk).category_id, other.pk)
        body = {"selection": {"mode": "ids", "ids": [track.pk]}, "changes": {"ready2air": {"op": "set", "value": True}}}
        preview = self.client.post("/api/tracks/bulk/preview/", data=json.dumps(body), content_type="application/json")
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertIn("hold", preview.json()["refusals"][0]["reason"])
        self.client.post(reverse("admin:library_track_changelist"), {
            "action": "mark_ready2air", "_selected_action": [track.pk]})
        self.assertFalse(self.ready(track))
        self.assertEqual(MediaReview.objects.count(), 1)

    def test_an_edit_read_before_the_hold_does_not_write_the_old_approval_back(self):
        track = self.suspect()
        from library import views
        real = views.format_related_artists

        def hold_now(*args, **kwargs):
            media_review.decide(track.pk, "hold", user=self.user, token=self.look(track)["token"], need="replace")
            return real(*args, **kwargs)
        with patch.object(views, "format_related_artists", side_effect=hold_now):
            answer = self.client.patch(f"/api/tracks/{track.pk}/", data=json.dumps({"related_artists": "Someone"}),
                                       content_type="application/json")
        self.assertEqual((answer.status_code, self.ready(track)), (200, False), answer.content)

    def test_a_process_of_the_older_release_can_still_delete_the_track(self):
        """It does not know the new tables: no constraint may stop it, and the rows it leaves behind disturb nothing."""
        track, other = self.suspect(), self.track("other.wav")
        self.act(track, "hold", need="replace")
        TrackPlaybackCheck.objects.create(track=track, state="pending", requested_at=timezone.now())
        TrackAnalysisJob.objects.filter(track=track).delete()
        TrackIntegrityCheck.objects.filter(track=track).delete()
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM library_track WHERE id = %s", [track.pk])
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
        self.assertEqual((MediaReview.objects.count(), self.listing()["total"], self.listed("held")), (1, 0, set()))
        self.assertEqual(self.client.get(reverse("admin:library_mediareview_changelist")).status_code, 200)
        self.assertEqual(self.look(other)["state"], "none")
        self.run_worker()                                                          # drops the check without a Track
        self.assertFalse(TrackPlaybackCheck.objects.exists())

    def test_audio_of_other_owners_is_left_to_them(self):
        track = self.suspect()
        with patch.object(media_review, "owner", return_value="Weather/AMBER alerts"):
            self.assertFalse(self.look(track)["can_hold"])
            self.assertEqual(self.act(track, "hold", need="replace").status_code, 409)
        from library.services import wx_alert_playout
        with patch.object(wx_alert_playout, "audio_path", return_value=Path(track.filepath)):
            self.assertEqual(media_review.owner(track), "Weather/AMBER alerts")


class UnplayableTests(_Review):
    def test_missing_or_unplayable_media_cannot_be_accepted(self):
        track = self.suspect()
        TrackPlaybackCheck.objects.create(track=track, state="done", outcome="refused", requested_at=timezone.now(),
                                          source=audio_identity.stat_source(track.filepath))
        data = self.look(track)
        self.assertEqual((data["can_accept"], data["can_hold"]), (False, True))
        self.assertIn("on-air decoder", self.act(track, "accept").json()["error"])
        os.unlink(track.filepath)
        self.assertIn("missing", self.act(track, "accept").json()["error"])
        self.assertEqual(self.act(track, "hold", need="replace").json()["state"], "held")
        self.assertEqual(self.act(track, "release", ready2air=True).status_code, 409)
        self.assertEqual(self.act(track, "release").status_code, 200)

    def test_the_playback_check_runs_in_the_analyzer_and_changes_nothing(self):
        track = self.suspect()
        row = self.full_row(track)
        with self.captureOnCommitCallbacks(execute=True):
            answer = self.client.post(f"/api/tracks/{track.pk}/playback-check/")
        self.assertEqual((answer.status_code, answer.json()["playback"]["state"], self.wake.exists()), (202, "pending", True))
        with patch.object(media_health, "_gstreamer_decode", return_value={"status": "ok", "probe": {"status": "eos"}}) as probe:
            self.run_worker()
        probe.assert_called_once()
        data = self.look(track)
        self.assertEqual((data["playback"]["outcome"], data["state"]), ("played", "needs_review"))
        self.assertEqual({f["code"] for f in data["findings"]}, {"refused", "damaged"})         # it plays; still damaged
        self.assertEqual(self.full_row(track), row)

    def test_only_a_repeated_refusal_of_the_decoder_counts(self):
        path = self.track().filepath
        refused = {"status": "ok", "probe": {"status": "error", "error": "bad /srv/x.mp3", "error_kind": "stream.decode"}}
        for answers, outcome in (([refused, refused], "refused"), ([refused, {"status": "ok", "probe": {"status": "eos"}}], "played"),
                                 ([{"status": "timeout"}], "inconclusive"), ([{"status": "unavailable"}], "inconclusive"),
                                 ([refused, {"status": "timeout"}], "inconclusive")):
            with patch.object(media_health, "_gstreamer_decode", side_effect=answers):
                _source, got, detail = playback_checks.play(path)
            self.assertEqual(got, outcome)
            self.assertNotIn("/srv", detail)

    def test_only_errors_about_the_file_are_refusals(self):
        track = self.suspect()
        for kind, outcome in (
                ("stream.decode", "refused"), ("stream.demux", "refused"), ("stream.type-not-found", "refused"),
                ("stream.wrong-type", "refused"), ("no-audio", "refused"),
                ("stream.failed", "inconclusive"), ("stream.codec-not-found", "inconclusive"),
                ("core.missing-plugin", "inconclusive"), ("core.negotiation", "inconclusive"),
                ("resource.open-read", "inconclusive"), ("resource.no-space-left", "inconclusive"),
                ("library.init", "inconclusive"), ("", "inconclusive"), (None, "inconclusive")):
            probe = {"status": "error", "error": "x", **({} if kind is None else {"error_kind": kind})}
            for status, probe, expected in (("ok", probe, outcome), ("ok", {"status": "infrastructure_error"}, "inconclusive"),
                                            ("ok", {"status": "timeout"}, "inconclusive"), ("failed", probe, "inconclusive"),
                                            ("unavailable", {}, "inconclusive")):
                TrackPlaybackCheck.objects.update_or_create(track=track, defaults=dict(
                    state="pending", outcome="", requested_at=timezone.now(), attempts=0))
                with patch.object(media_health, "_gstreamer_decode", return_value={"status": status, "probe": probe}):
                    playback_checks.run_next()
                data = self.look(track)
                self.assertEqual((data["playback"]["outcome"], data["can_accept"]), (expected, expected != "refused"),
                                 (kind, status))
        self.assertEqual(self.act(track, "accept").status_code, 200)             # an inconclusive check is no obstacle

    def test_a_system_problem_with_the_real_decoder(self):
        track = self.track("locked.flac")
        if playback_checks.play(track.filepath)[1] == "inconclusive":
            self.skipTest("GStreamer is not available here")
        os.chmod(track.filepath, 0)
        self.addCleanup(os.chmod, track.filepath, 0o600)
        if os.access(track.filepath, os.R_OK):
            self.skipTest("this account can read everything")
        self.assertEqual(playback_checks.play(track.filepath)[1], "inconclusive")

    def test_with_the_real_decoder(self):
        """GStreamer plays a whole file, refuses one that is no audio, and plays a cut one: no proof of completeness."""
        whole, cut, garbage = self.track("whole.flac"), self.track("cut.wav"), self.track("garbage.mp3")
        if playback_checks.play(whole.filepath)[1] == "inconclusive":
            self.skipTest("GStreamer is not available here")
        Path(cut.filepath).write_bytes(Path(cut.filepath).read_bytes()[:-60000])
        Path(garbage.filepath).write_bytes(b"This is not audio. " * 3000)
        self.assertEqual([playback_checks.play(t.filepath)[1] for t in (whole, cut, garbage)], ["played", "played", "refused"])

    def test_an_interrupted_check_is_started_once_more(self):
        track = self.track()
        check = TrackPlaybackCheck.objects.create(track=track, state="running", attempts=1, requested_at=timezone.now())
        playback_checks.recover()
        check.refresh_from_db()
        self.assertEqual(check.state, "pending")
        TrackPlaybackCheck.objects.filter(pk=check.pk).update(state="running", attempts=2)
        playback_checks.recover()
        check.refresh_from_db()
        self.assertEqual((check.state, check.outcome), ("done", "inconclusive"))


class ApprovalTests(_Review):
    def test_warnings_never_refuse(self):
        track, new = self.suspect(ready=False), self.track("second.wav")
        self.ready(new, False)
        TrackAnalysisJob.objects.create(track=new, state="pending", origin="import", requested_at=timezone.now())
        body = {"selection": {"mode": "ids", "ids": [track.pk, new.pk]}, "changes": {"ready2air": {"op": "set", "value": True}}}
        preview = self.client.post("/api/tracks/bulk/preview/", data=json.dumps(body), content_type="application/json").json()
        text = " ".join(preview["warnings"])
        self.assertIn(f"Media review is needed: #{track.pk}.", text)
        self.assertIn(f"The analysis has not finished: #{new.pk}.", text)
        self.assertEqual((preview["tracks_changing"], preview["refusals"]), (2, []))
        answer = self.client.post("/api/tracks/bulk/apply/", data=json.dumps({**body, "token": preview["token"]}),
                                  content_type="application/json")
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertTrue(self.ready(track) and self.ready(new))
        self.ready(track, False)
        self.assertEqual(self.client.patch(f"/api/tracks/{track.pk}/", data=json.dumps({"ready2air": True}),
                                           content_type="application/json").status_code, 200)
        self.assertTrue(self.ready(track))

    def test_no_warning_for_an_accepted_file_until_it_changes(self):
        track = self.suspect(ready=False)
        self.act(track, "accept")
        self.assertEqual(media_review.approval_warnings([track.pk]), [])
        os.utime(track.filepath, ns=(7, 7))
        self.assertEqual(len(media_review.approval_warnings([track.pk])), 1)

    def test_admin_warns_and_shows_the_history(self):
        track = self.suspect(ready=False)
        page = self.client.post(reverse("admin:library_track_changelist"), {
            "action": "mark_ready2air", "_selected_action": [track.pk]}, follow=True)
        self.assertContains(page, "Media review is needed")
        self.assertTrue(self.ready(track))
        self.act(track, "hold", need="replace", reason="Skips at 1:20")
        self.assertContains(self.client.get(reverse("admin:library_mediareview_changelist")), "Skips at 1:20")
        self.assertEqual(self.client.get(reverse("admin:library_mediareview_add")).status_code, 403)
        fresh_engine(self)                                                          # nothing is deleted while its state is unknown
        page = self.client.post(reverse("admin:library_track_delete", args=[track.pk]), {"post": "yes"})
        self.assertEqual(page.status_code, 302)                                     # the history does not block it
        self.assertFalse(Track.objects.filter(pk=track.pk).exists() or MediaReview.objects.exists())


class RequireReviewTests(_Review):
    """The station's policy for new media (MediaAdmissionConfig). It is only ever asked when Ready to Air goes from off to on."""

    def policy(self, value="review"):
        MediaAdmissionConfig(approval=value).save()

    def switch_on(self, track):
        return self.client.patch(f"/api/tracks/{track.pk}/", data=json.dumps({"ready2air": True}), content_type="application/json")

    def bulk(self, *tracks):
        body = {"selection": {"mode": "ids", "ids": [t.pk for t in tracks]}, "changes": {"ready2air": {"op": "set", "value": True}}}
        preview = self.client.post("/api/tracks/bulk/preview/", data=json.dumps(body), content_type="application/json").json()
        return preview, self.client.post("/api/tracks/bulk/apply/", data=json.dumps({**body, "token": preview.get("token")}),
                                         content_type="application/json")

    def test_report_only_is_the_default(self):
        self.assertFalse(MediaAdmissionConfig.requires_review())
        track = self.suspect(ready=False)
        self.assertEqual(self.switch_on(track).status_code, 200)

    def test_a_suspect_file_is_reviewed_then_approved(self):
        self.policy()
        track, good = self.suspect(ready=False), self.track("good.wav")
        self.ready(good, False)
        self.post(good)
        self.run_worker()
        refused = self.switch_on(track)
        self.assertEqual(refused.status_code, 409, refused.content)
        self.assertIn("requires a media review", refused.json()["error"])
        self.assertFalse(self.ready(track))
        self.assertEqual(self.switch_on(good).status_code, 200)
        self.assertEqual(self.act(track, "accept").status_code, 200)
        self.assertEqual(self.switch_on(track).status_code, 200)
        self.assertTrue(self.ready(track))

    def test_an_existing_approval_is_never_touched(self):
        track = self.suspect(ready=True)
        self.policy()
        self.post(track)
        self.run_worker()
        self.assertTrue(self.ready(track))
        self.assertEqual(self.switch_on(track).status_code, 200)                       # already on: nothing is asked
        self.assertEqual(self.client.patch(f"/api/tracks/{track.pk}/", data=json.dumps({"title": "New"}),
                                           content_type="application/json").status_code, 200)
        self.assertTrue(self.ready(track))
        self.assertFalse(MediaReview.objects.exists())
        self.assertEqual(self.act(track, "hold", need="repair").status_code, 200)        # a hold and its release restore it
        self.assertEqual(self.act(track, "release", ready2air=True).status_code, 200)
        self.assertTrue(self.ready(track))

    def test_a_release_does_not_approve_a_suspect_file_that_was_not_ready(self):
        self.policy()
        track = self.suspect(ready=False)
        self.act(track, "hold", need="repair")
        self.assertEqual(self.act(track, "release", ready2air=True).status_code, 409)
        self.assertEqual(self.act(track, "release", ready2air=False).status_code, 200)

    def test_a_file_that_cannot_be_played_at_all_has_no_override(self):
        self.policy()
        gone, empty = self.track("gone.wav"), self.track("empty.wav")
        Path(gone.filepath).unlink()
        Path(empty.filepath).write_bytes(b"")
        for track in (gone, empty):
            self.ready(track, False)
            self.assertIn("cannot be approved", self.switch_on(track).json()["error"])
            self.assertEqual(self.act(track, "accept").status_code, 409)

    def test_no_answer_is_no_refusal(self):
        self.policy()
        waiting, failed = self.track("waiting.wav"), self.track("failed.wav")
        TrackAnalysisJob.objects.create(track=waiting, state="pending", origin="import", requested_at=timezone.now())
        TrackAnalysisJob.objects.create(track=failed, state="failed", origin="import", requested_at=timezone.now(), finished_at=timezone.now(),
                                        error_code="unexpected", error_class="operational", source=audio_identity.stat_source(failed.filepath))
        with patch.object(playback_checks, "play", return_value=(None, "inconclusive", "it took too long")):
            self.client.post(f"/api/tracks/{failed.pk}/check-integrity/")
        for track in (waiting, failed):
            self.ready(track, False)
        preview, answer = self.bulk(waiting, failed)
        self.assertIn(f"The analysis has not finished: #{waiting.pk}.", " ".join(preview["warnings"]))
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertTrue(self.ready(waiting) and self.ready(failed))

    def test_bulk_approval_names_the_tracks_it_leaves(self):
        track, good = self.suspect(ready=False), self.track("good.wav")
        self.ready(good, False)
        self.policy()
        _preview, answer = self.bulk(track, good)
        self.assertEqual((self.ready(track), answer.status_code), (False, answer.status_code), answer.content)
        self.assertIn(str(track.pk), answer.content.decode())
        self.ready(good, False)
        page = self.client.post(reverse("admin:library_track_changelist"), {
            "action": "mark_ready2air", "_selected_action": [track.pk, good.pk]}, follow=True)
        self.assertContains(page, f"#{track.pk}")
        self.assertEqual((self.ready(track), self.ready(good)), (False, True))

    # -- Django Admin's own form
    def admin_save(self, track=None, **changes):
        """Save the Track form as the page would, with some fields changed. Returns ``(page, Track)``."""
        url = reverse("admin:library_track_change", args=[track.pk]) if track else reverse("admin:library_track_add")
        form = self.client.get(url).context["adminform"].form
        data = {}
        for bound in form:
            value = bound.value()
            if value is not None and value is not False and value != "" and bound.name != "blocked_slots":
                data[bound.html_name] = value if not hasattr(value, "pk") else value.pk
        data.update(changes)
        data = {name: value for name, value in data.items() if value is not None}
        before = set(Track.objects.values_list("pk", flat=True))
        page = self.client.post(url, data, follow=True)
        self.assertFalse(page.context.get("errors"), page.context.get("errors"))
        return page, track and Track.objects.get(pk=track.pk) or Track.objects.exclude(pk__in=before).get()

    def new_file(self, name, data=b""):
        path = Path(self.track(f"source-{name}").filepath).with_name(name)
        path.write_bytes(data or Path(path.with_name(f"source-{name}")).read_bytes())
        return path

    def test_admin_creation_asks_about_the_file(self):
        model = self.track("model.wav")
        fields = {"title": "New", "artist": model.artist_id, "category": model.category_id, "ready2air": "on"}
        empty, good = self.new_file("empty.wav"), self.new_file("good.wav")
        empty.write_bytes(b"")
        for policy, path, ready, said in (("review", empty, False, "The audio file is empty"), ("review", "/nonexistent/x.wav", False, "missing"),
                                          ("review", good, True, "analysis has not finished"), ("report", empty, True, "")):
            with self.subTest(policy=policy, path=str(path)):
                self.policy(policy)
                page, track = self.admin_save(filepath=str(path), filename="x.wav", **fields)
                self.assertEqual((track.ready2air, track.filepath), (ready, str(path)))
                self.assertContains(page, said)
                track.delete()

    def test_admin_judges_the_new_file_and_not_the_earlier_one(self):
        self.policy()
        empty, good = self.new_file("empty.wav"), self.new_file("good.wav")
        empty.write_bytes(b"")
        track = self.track("was-good.wav")
        self.ready(track, False)
        page, track = self.admin_save(track, filepath=str(empty), ready2air="on")
        self.assertEqual((track.ready2air, track.filepath), (False, str(empty)))
        self.assertContains(page, "The audio file is empty")
        suspect = self.suspect(ready=False)                                   # what is known about its old file says nothing here
        page, suspect = self.admin_save(suspect, filepath=str(good), ready2air="on")
        self.assertEqual((suspect.ready2air, suspect.filepath), (True, str(good)))
        self.assertContains(page, "analysis has not finished")

    def test_admin_does_not_carry_an_approval_over_to_an_unplayable_file(self):
        empty = self.new_file("empty.wav")
        empty.write_bytes(b"")
        for policy, ready in (("review", False), ("report", True)):
            self.policy(policy)
            track = self.track(f"{policy}.wav")
            self.ready(track, True)
            _page, track = self.admin_save(track, filepath=str(empty))
            self.assertEqual(track.ready2air, ready)
            track.delete()
        self.policy()
        moved = self.suspect(ready=True)                                      # the same suspect file under another name
        moved.refresh_from_db()
        path = Path(moved.filepath).rename(Path(moved.filepath).with_name("moved-" + Path(moved.filepath).name))
        self.assertTrue(self.admin_save(moved, filepath=str(path))[1].ready2air)

    def test_admin_leaves_an_existing_approval_alone(self):
        self.policy()
        track, gone = self.suspect(ready=True), self.track("gone.wav")
        self.ready(gone, True)
        Path(gone.filepath).unlink()
        for each in (track, gone):
            _page, saved = self.admin_save(each, title="Other title")
            self.assertEqual((saved.ready2air, saved.title), (True, "Other title"))
        self.ready(track, False)                                              # suspect but playable: reviewed, then approved
        self.assertFalse(self.admin_save(track, ready2air="on")[1].ready2air)
        self.assertEqual(self.act(track, "accept").status_code, 200)
        self.assertTrue(self.admin_save(track, ready2air="on")[1].ready2air)

    def test_a_release_does_not_return_an_unplayable_file(self):
        """Even to a Track that was Ready to Air before its hold. The hold can always be ended without it."""
        self.policy()
        empty, refused, silent = (self.track(name) for name in ("empty.wav", "refused.wav", "silent.wav"))
        for track in (empty, refused, silent):
            self.ready(track, True)
            self.assertEqual(self.act(track, "hold", need="replace").status_code, 200)
        Path(empty.filepath).write_bytes(b"")
        now, source = timezone.now(), audio_identity.stat_source
        TrackPlaybackCheck.objects.create(track=refused, state="done", outcome="refused", requested_at=now, finished_at=now,
                                          source=source(refused.filepath))
        TrackAnalysisJob.objects.update_or_create(track=silent, defaults={
            "state": "failed", "origin": "operator", "requested_at": now, "finished_at": now, "error_code": "no_audio",
            "error_class": "content", "source": source(silent.filepath)})
        for track in (empty, refused, silent):
            with self.subTest(track.filename):
                answer = self.act(track, "release", ready2air=True)
                self.assertEqual(answer.status_code, 409, answer.content)
                self.assertIn("without switching Ready to Air on", answer.json()["error"])
                self.assertEqual(self.act(track, "release", ready2air=False).status_code, 200)
                self.assertFalse(self.ready(track))

    def test_a_release_judges_the_file_as_it_is_now(self):
        """A Track goes back as it was before its hold only with the file it had then."""
        self.policy()
        track = self.suspect(ready=True)
        self.act(track, "hold", need="replace")
        path = Path(track.filepath)
        path.write_bytes(path.read_bytes() + b"more")
        self.post(track)
        self.run_worker()
        answer = self.act(track, "release", ready2air=True)
        self.assertEqual(answer.status_code, 409, answer.content)
        self.assertEqual(self.act(track, "accept", ready2air=True).status_code, 200)
        self.assertTrue(self.ready(track))

    def test_the_setting_is_one_audited_row(self):
        add = reverse("admin:library_mediaadmissionconfig_add")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(add, {
                "approval": "review", "deliveries": "playable", "keep_days": 14, "keep_megabytes": 2000}).status_code, 302)
        self.assertTrue(MediaAdmissionConfig.requires_review())
        self.assertEqual(self.client.get(add).status_code, 403)
        self.assertTrue(SystemEvent.objects.filter(title="Media admission policy updated").exists())


class AccessTests(_Review):
    def test_a_contributor_sees_only_the_state_of_the_own_upload(self):
        contributor = User.objects.create_user("contributor", password="x")
        contributor.groups.add(Group.objects.get_or_create(name="Contributor")[0])
        client = Client()
        client.force_login(contributor)
        own, other = self.suspect(ready=False), self.track("other.wav")
        Track.objects.filter(pk=own.pk).update(uploaded_by=contributor)
        self.act(own, "hold", need="replace", reason="Private note")
        answer = self.get(own, client)
        self.assertEqual((answer.status_code, set(answer.json())), (200, {"track_id", "state", "stale", "ready2air"}))
        self.assertEqual(self.get(other, client).status_code, 403)
        for refused in (self.act(own, "release", client=client), self.act(own, "accept", client=client),
                        client.post(f"/api/tracks/{own.pk}/playback-check/"), client.get("/api/tracks/media-review/")):
            self.assertEqual(refused.status_code, 403)
        # A hold switches Ready to Air off, which must not make the reviewed upload deletable for them.
        self.assertEqual(client.delete(f"/api/tracks/{own.pk}/").status_code, 403)
        self.assertEqual(self.look(own)["state"], "held")

    def test_other_read_only_accounts_are_refused(self):
        host = User.objects.create_user("host", password="x")
        host.groups.add(Group.objects.get_or_create(name="remote_dj")[0])
        client = Client()
        client.force_login(host)
        track = self.suspect()
        self.assertEqual(self.get(track, client).status_code, 403)
        self.assertEqual(self.act(track, "accept", client=client).status_code, 403)
        self.assertEqual(client.get("/library/reconciliation/").status_code // 100 in (3, 4), True)

    def test_bad_requests(self):
        track = self.suspect()
        for body in ({"action": "delete"}, {"action": "accept", "reason": "x" * 501}, {"action": "accept", "reason": 5},
                     {"action": "accept", "ready2air": "yes"}, {"action": "hold", "need": "replace", "ready2air": True}):
            self.assertEqual(self.act(track, **body).status_code, 400, body)
        for query in ({"state": "x"}, {"finding": "x"}, {"sort": "x"}, {"page": "-1"}, {"category": "a"}, {"ready": "maybe"}):
            self.assertEqual(self.client.get("/api/tracks/media-review/", query).status_code, 400, query)
        self.assertEqual(self.client.get("/api/tracks/999999/review/").status_code, 404)


class ConcurrencyTests(TransactionTestCase):
    """Real transactions on several database connections."""
    track, ready = _Base.track, _Review.ready

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.media = self.waves = Path(temp.name)
        self.enterContext(override_settings(WAVEFORMS_DIR=temp.name, SECURE_SSL_REDIRECT=False))
        self.user = User.objects.create_superuser("reviewer", "reviewer@example.invalid", "pw")
        Capability.objects.get_or_create(slug="library.manage_tracks", defaults={"label": "Manage tracks"})
        self.artist = Artist.objects.create(name="Concurrency")
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = Category.objects.create(code="REVIEW", name="Review", kind=kind)
        self.subject = self.track(analyzed=False)
        TrackAnalysisJob.objects.create(track=self.subject, state="failed", origin="operator", requested_at=timezone.now(),
                                        finished_at=timezone.now(), error_code="undecodable", error_class="source",
                                        source=audio_identity.stat_source(self.subject.filepath))

    def client_for(self):
        client = Client()
        client.force_login(self.user)
        return client

    def token(self):
        return media_review.describe(self.subject.pk)["token"]

    def act(self, client, action, token, **body):
        return client.post(f"/api/tracks/{self.subject.pk}/review/", data=json.dumps({"action": action, "token": token, **body}),
                           content_type="application/json").status_code

    def race(self, *calls):
        barrier, results = threading.Barrier(len(calls)), [None] * len(calls)

        def run(index, call):
            try:
                barrier.wait(10)
                results[index] = call()
            finally:
                connection.close()
        threads = [threading.Thread(target=run, args=pair) for pair in enumerate(calls)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        return results

    def test_of_two_decisions_from_the_same_page_one_counts(self):
        one, two = self.client_for(), self.client_for()
        for _ in range(8):
            MediaReview.objects.all().delete()
            self.ready(self.subject, True)
            token = self.token()
            answers = self.race(lambda: self.act(one, "accept", token), lambda: self.act(two, "hold", token, need="replace"))
            self.assertEqual(sorted(answers), [200, 409])
            self.assertEqual(self.ready(self.subject), MediaReview.objects.get().decision == D.ACCEPTED)

    def test_a_hold_and_an_approval_at_the_same_time_never_leave_a_held_track_ready(self):
        one, two = self.client_for(), self.client_for()
        for _ in range(12):
            MediaReview.objects.all().delete()
            self.ready(self.subject, False)
            token = self.token()
            hold, approve = self.race(
                lambda: self.act(one, "hold", token, need="replace"),
                lambda: two.patch(f"/api/tracks/{self.subject.pk}/", data=json.dumps({"ready2air": True}),
                                  content_type="application/json").status_code)
            # Either the hold came first and the approval is refused, or the page of the one who holds is out of date.
            self.assertIn((hold, approve, self.ready(self.subject), MediaReview.objects.count()),
                          ((200, 409, False, 1), (409, 200, True, 0)))

    def test_a_withdrawal_at_the_same_time_is_never_undone(self):
        one, two = self.client_for(), self.client_for()
        for _ in range(12):
            MediaReview.objects.all().delete()
            self.ready(self.subject, True)
            token = self.token()
            accept, withdraw = self.race(
                lambda: self.act(one, "accept", token, ready2air=True),
                lambda: two.patch(f"/api/tracks/{self.subject.pk}/", data=json.dumps({"ready2air": False}),
                                  content_type="application/json").status_code)
            self.assertEqual((withdraw, accept in (200, 409), self.ready(self.subject)), (200, True, False))

    def test_a_replacement_during_the_decision_is_refused(self):
        client, token, real = self.client_for(), self.token(), media_review._sha256

        def replace(path, witness):
            digest = real(path, witness)
            Path(path + ".new").write_bytes(b"another file")
            os.replace(path + ".new", path)
            return digest
        with patch.object(media_review, "_sha256", side_effect=replace):
            self.assertEqual(self.act(client, "accept", token), 409)
        self.assertFalse(MediaReview.objects.exists())


class ListTests(_Review):
    def seed(self, count, name="Suspect"):
        """Suspect Tracks without files, as many as asked, with findings but no jobs to run."""
        now = timezone.now()
        tracks = Track.objects.bulk_create([Track(artist=self.artist, title=f"{name} {n:05d}", filepath=f"/nonexistent/{name}{n}.mp3", filename=f"{n}.mp3",
                                                  format="mp3", category=self.category, ready2air=True, duration_seconds=200,
                                                  play_count=n % 50) for n in range(count)])
        source = {"path": "x", "dev": 1, "ino": 1, "size": 1, "mtime_ns": 1, "ctime_ns": 1}
        TrackAnalysisJob.objects.bulk_create([TrackAnalysisJob(
            track=t, state="failed", origin="import", requested_at=now, finished_at=now, error_code="undecodable",
            error_class="source", reason="x", source=source) for t in tracks])
        return tracks

    def test_queries_do_not_grow_and_no_audio_is_read(self):
        self.seed(30)
        with CaptureQueriesContext(connection) as few:
            self.listing()
        more = self.seed(300, "More")
        jobs, checks = TrackAnalysisJob.objects.count(), TrackIntegrityCheck.objects.count()
        for guard in _no_audio_work():
            self.enterContext(guard)
        with CaptureQueriesContext(connection) as many:
            page = self.listing()
        self.assertEqual(len(few), len(many))
        self.assertEqual((page["total"], page["pages"], len(page["tracks"]), page["counts"]["needs_review"]), (330, 14, 25, 330))
        self.look(more[0])
        self.client.get("/library/reconciliation/")
        self.assertEqual((TrackAnalysisJob.objects.count(), TrackIntegrityCheck.objects.count(), self.wake.exists(),
                          MediaReview.objects.count(), Track.objects.filter(ready2air=True).count()), (jobs, checks, False, 0, 330))

    def test_accepted_moved_and_rewritten_files_are_listed_without_reading_them(self):
        accepted, moved, rewritten = (self.suspect(f"{n}.flac") for n in range(3))
        for track in (accepted, moved, rewritten):
            self.act(track, "accept")
        path = Path(moved.filepath)
        os.rename(path, path.with_name("elsewhere" + path.suffix))
        Track.objects.filter(pk=moved.pk).update(filepath=str(path.with_name("elsewhere" + path.suffix)))
        os.utime(rewritten.filepath, ns=(4, 4))
        rows = list(MediaReview.objects.order_by("pk").values())
        for guard in _no_audio_work():
            self.enterContext(guard)
        opened = []                                                              # the waveform file may be read, audio not

        def spy(real):
            def call(file, *args, **kwargs):
                opened.append(str(file))
                return real(file, *args, **kwargs)
            return call
        with patch("builtins.open", spy(open)), patch("io.open", spy(io.open)), patch("os.open", spy(os.open)):
            Path(accepted.filepath).read_bytes()
            self.assertEqual(opened, [accepted.filepath])                        # the spy sees a read
            opened.clear()
            self.assertEqual((self.listed("accepted"), self.listed()), ({accepted.pk}, {moved.pk, rewritten.pk}))
            for state in media_review.STATES:
                self.listing(state=state)
            for track in (accepted, moved, rewritten):
                self.look(track)
        self.assertFalse([name for name in opened if name.startswith(str(self.media))])
        self.assertEqual(list(MediaReview.objects.order_by("pk").values()), rows)

    def test_paging_shows_every_track_once_in_every_order(self):
        tracks = self.seed(60)
        for sort in media_review.SORTS:
            seen = [t["id"] for page in (1, 2, 3) for t in self.listing(sort=sort, page=page)["tracks"]]
            self.assertEqual((len(seen), set(seen)), (60, {t.pk for t in tracks}), sort)
        self.assertEqual(self.listing(page=99)["page"], 3)

    def test_filters_and_next_on_air_first(self):
        tracks = self.seed(5)
        now, other = timezone.now(), Category.objects.create(code="OTHER", name="Other", kind=self.category.kind)
        log = PlaylistLog.objects.create(date=now.date(), hour=2, status="approved")
        LogItem.objects.create(playlist_log=log, position=1, track=tracks[1], scheduled_time=now + timedelta(hours=2))
        LogItem.objects.create(playlist_log=log, position=2, track=tracks[3], scheduled_time=now + timedelta(hours=1))
        order = [t["id"] for t in self.listing()["tracks"]]
        self.assertEqual(order[:2], [tracks[3].pk, tracks[1].pk])
        Track.objects.filter(pk=tracks[0].pk).update(category=other, ready2air=False, format="flac")
        for query in ({"category": other.pk}, {"ready": "no"}, {"format": "flac"}, {"q": "Suspect 00000"}, {"q": str(tracks[0].pk)}):
            self.assertEqual(self.listed(**query) & {tracks[0].pk}, {tracks[0].pk}, query)
        self.assertEqual(self.listed(category=other.pk), {tracks[0].pk})
        self.assertEqual((len(self.listed(finding="refused")), len(self.listed(finding="damaged")),
                          len(self.listed(finding="not_inspected"))), (5, 0, 5))

    def test_a_library_of_wrje_size(self):
        """40,000 Tracks, 2,303 failed analyses, 8,000 upcoming log rows: the same few queries, and a page in seconds even
        on a busy test host (the measured time is in docs/MEDIA_REVIEW.md)."""
        now = timezone.now()
        suspects = self.seed(2303)
        # The plain queryset: the Track one claims every path until the end of the transaction, which is this whole test.
        QuerySet(Track).bulk_create([Track(artist=self.artist, title=f"Fine {n}", filepath=f"/nonexistent/fine{n}.mp3",
                                         filename=f"fine{n}.mp3", format="mp3", category=self.category, ready2air=True)
                                   for n in range(37697)], batch_size=2000)
        fine = list(Track.objects.filter(title__startswith="Fine").values_list("pk", flat=True))
        source = {"path": "x", "dev": 1, "ino": 1, "size": 1, "mtime_ns": 1, "ctime_ns": 1}
        TrackAnalysisJob.objects.bulk_create([TrackAnalysisJob(
            track_id=pk, state="completed", origin="import", requested_at=now, finished_at=now, source=source)
            for pk in fine], batch_size=2000)
        TrackIntegrityCheck.objects.bulk_create([TrackIntegrityCheck(
            track=t, state="done", requested_at=now, finished_at=now, source=source,
            report={"status": "inspected", "completeness": media_integrity.INCOMPLETE if n % 2 else media_integrity.UNPROVEN,
                    "method": media_integrity.NO_METHOD, "strict": False, "findings": [],
            "only_last_frame": False, "repairable": False}) for n, t in enumerate(suspects)], batch_size=1000)
        MediaReview.objects.bulk_create([MediaReview(track=t, current=True, decision=D.HELD, created_at=now, source=source,
                                                     ready_before=True, ready_after=False) for t in suspects[:300]])
        log = PlaylistLog.objects.create(date=now.date(), hour=3, status="approved")
        LogItem.objects.bulk_create([LogItem(playlist_log=log, position=n, track_id=fine[n * 4], scheduled_time=now +
                                             timedelta(minutes=n)) for n in range(1, 8001)], batch_size=2000)
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE")
        for query in ({}, {"finding": "damaged"}, {"sort": "plays"}, {"q": "Suspect 0007"}, {"page": "81"}, {"state": "held"}):
            started = time.monotonic()
            with CaptureQueriesContext(connection) as queries:
                page = self.listing(**query)
            seconds = time.monotonic() - started
            print(f"review list {query}: {page['total']} rows, {len(queries)} queries, {seconds * 1000:.0f} ms")
            self.assertLess(len(queries), 30)
            self.assertLess(seconds, 10)
        self.assertEqual(self.listing()["counts"], {"needs_review": 2003, "held": 300, "accepted": 0, "resolved": 0, "unchecked": 0})
