"""2.1-B Release D corrections (D5.1-D5.4): playout protection, publication identity, durable deletion, review.

Disposable fixtures only (FileFixture: a temporary Library root, ffmpeg FLAC fixtures, an idle engine state
file). TransactionTestCases: the deletion's locks and after-commit steps have to really run. Run only through
the guarded test runner.
"""
import os
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.db import DatabaseError, connection
from django.db.models.query import QuerySet
from django.urls import reverse
from django.utils import timezone

from aircheck.manual.configuration import apply_admin_action
from aircheck.models import ManualRecordingLeg
from aircheck.scheduling import files
from aircheck.tests.test_release_d_files import FileFixture, flac
from library.models import Artist, LogItem, PlaylistLog, Track


class WorkerFixture(FileFixture):
    """The recorder's real post-publication worker step against the fixture's destination folder."""

    def worker(self):
        from aircheck.manual.finalize import Finalizer
        from aircheck.manual.maintenance import Worker

        directory = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, directory)
        worker = Worker.__new__(Worker)
        worker.allowed = lambda: True
        worker.finalizer = SimpleNamespace(
            verify_destination=lambda job: None,
            binding=SimpleNamespace(output_fd=directory, root_fd=directory, output=str(self.folder)),
            verified=lambda plan, key, fd: Finalizer.verified(None, plan, key, fd))
        return worker

    def recording(self, *occurrences, **kwargs):
        root = super().recording(*occurrences, **kwargs)
        if occurrences:                                     # a real scheduler root names its first occurrence
            root.authority = f"scheduler:{occurrences[0].pk}"
            root.save(update_fields=["authority"])
        return root

    def claimed(self, leg, **fields):
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(claim=uuid4(), due=timezone.now(), **fields)
        return ManualRecordingLeg.objects.select_related("recording").get(pk=leg.pk)

    def run_worker(self, leg, **fields):
        self.worker().after_publication(self.claimed(leg, **fields))
        return ManualRecordingLeg.objects.get(pk=leg.pk)

    def path(self, leg):
        return self.folder / leg.publication["name"]

    def log_item(self, track, *, when=None, **fields):
        when = when or timezone.localtime()
        log = PlaylistLog.objects.create(date=when.date(), hour=when.hour, status="approved")
        return LogItem.objects.create(playlist_log=log, position=0, scheduled_time=when, track=track, **fields)

    def assert_kept(self, response, track, leg, status=409):
        self.assertEqual(response.status_code, status, response.content)
        self.assertTrue(Track.objects.filter(pk=track.pk).exists())
        self.assertTrue(self.path(leg).exists())
        self.assertNotIn("deletion", ManualRecordingLeg.objects.get(pk=leg.pk).publication)


# --------------------------------------------------------------------------- D5.1
class PlayoutProtectionTests(WorkerFixture):
    def registered(self):
        _, _, leg = self.single()
        return leg, self.register(leg)

    def test_claimed_current_approved_log_item_keeps_track_and_file(self):
        leg, track = self.registered()
        item = self.log_item(track, playback_claimed_at=timezone.now())
        response = self.delete(leg)
        self.assert_kept(response, track, leg)
        item.refresh_from_db()
        self.assertEqual(item.track_id, track.pk)
        self.assertIn("log hour", response.json()["error"])

    def test_loaded_deck_and_upcoming_queue_protect(self):
        leg, track = self.registered()
        self.engine_state(decks={"A": {"track_id": track.pk}, "B": None})
        self.assertIn("loaded on a playback deck", self.delete(leg).json()["error"])
        self.engine_state(queue=[{"track_id": track.pk}])
        response = self.delete(leg)
        self.assertIn("upcoming queue", response.json()["error"])
        self.assert_kept(response, track, leg)

    def test_current_and_future_approved_logs_protect(self):
        leg, track = self.registered()
        item = self.log_item(track)
        self.assert_kept(self.delete(leg), track, leg)
        item.delete()
        self.log_item(track, when=timezone.localtime() + timedelta(days=1))
        self.assert_kept(self.delete(leg), track, leg)

    def test_engine_active_log_of_an_earlier_hour_protects(self):
        leg, track = self.registered()
        item = self.log_item(track, when=timezone.localtime() - timedelta(hours=2))
        self.engine_state(log_id=item.playlist_log_id)
        self.assert_kept(self.delete(leg), track, leg)

    def test_stale_missing_or_malformed_engine_evidence_fails_closed(self):
        leg, track = self.registered()
        for label, write in (("stale", lambda: self.engine_state(timestamp=0)),
                             ("missing", lambda: self.engine_path.unlink()),
                             ("malformed", lambda: self.engine_path.write_text('{"timestamp": 1e30}')),
                             ("no decks", lambda: self.engine_state(decks={"A": None}))):
            with self.subTest(label):
                write()
                response = self.delete(leg)
                self.assertIn("engine", response.json()["error"])
                self.assert_kept(response, track, leg)
                self.engine_state()

    def test_recent_play_protects(self):
        leg, track = self.registered()
        self.log_item(track, when=timezone.localtime() - timedelta(hours=3), played_at=timezone.now())
        response = self.delete(leg)
        self.assertIn("started playing recently", response.json()["error"])
        self.assert_kept(response, track, leg)

    def test_protected_subsystem_reference(self):
        leg, track = self.registered()
        predicates = (lambda *args: None, lambda track_id: "projected spoken Track" if track_id == track.pk else None)
        with patch("library.services.library_reconciliation._protection_predicates", return_value=predicates):
            response = self.delete(leg)
        self.assertIn("projected spoken Track", response.json()["error"])
        self.assert_kept(response, track, leg)

    def test_shared_track_or_source_ownership(self):
        leg, track = self.registered()
        os.link(self.path(leg), self.folder / "another-name.flac")
        response = self.delete(leg)
        self.assertEqual(response.json()["cleanup"], "retained_shared")
        self.assert_kept(response, track, leg)
        (self.folder / "another-name.flac").unlink()
        # A second Track naming the file (a stale relink of a different entry) is never deleted or adopted.
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(library_track=None, library_state="disabled")
        leg.refresh_from_db()
        response = self.delete(leg)
        self.assertEqual(response.json()["cleanup"], "retained_live_owner")
        self.assert_kept(response, track, leg)

    def test_admission_racing_the_decision_waits_and_then_fails(self):
        from library.services import library_duplicate_resolution as resolution

        leg, track = self.registered()
        original, outcome = resolution.deletion_blockers, {}
        now = timezone.localtime()
        log = PlaylistLog.objects.create(date=now.date(), hour=now.hour, status="approved")

        def admit():
            try:
                LogItem.objects.create(playlist_log=log, position=0, scheduled_time=now, track_id=track.pk)
                outcome["result"] = "admitted"
            except Exception as exc:                       # noqa: BLE001 -- the outcome is the assertion
                outcome["result"] = type(exc).__name__
            finally:
                connection.close()

        def racing(locked, **kwargs):
            decision = original(locked, **kwargs)
            outcome["thread"] = threading.Thread(target=admit)
            outcome["thread"].start()
            outcome["thread"].join(1.0)
            outcome["waited"] = outcome["thread"].is_alive()     # the admission waits on the Track's lock
            return decision

        with patch.object(resolution, "deletion_blockers", racing):
            response = self.delete(leg)
        outcome["thread"].join(15)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(outcome["waited"])
        self.assertEqual(outcome["result"], "IntegrityError")      # the deleted key: never admitted
        self.assertFalse(LogItem.objects.filter(track_id=track.pk).exists())
        self.assertFalse(self.path(leg).exists())

    def test_historical_log_does_not_protect_an_unused_recording(self):
        leg, track = self.registered()
        item = self.log_item(track, when=timezone.localtime() - timedelta(days=2),
                             played_at=timezone.now() - timedelta(days=2))
        response = self.delete(leg)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(Track.objects.filter(pk=track.pk).exists())
        item.refresh_from_db()
        self.assertIsNone(item.track_id)                          # history kept, reference released
        self.assertFalse(self.path(leg).exists())

    def test_ordinary_eligible_registered_recording_is_deleted(self):
        leg, track = self.registered()
        response = self.delete(leg)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["library_track_deleted"], response.json()["file"]), (track.pk, "removed"))
        leg.refresh_from_db()
        marker = leg.publication["deletion"]
        self.assertEqual((marker["file"], marker["cleanup"], marker["track_deleted"], marker["library_track_id"]),
                         ("removed", "removed", True, track.pk))


# --------------------------------------------------------------------------- D5.2
class PublicationIdentityTests(WorkerFixture):
    def get(self, leg, query=""):
        self.client.force_login(self.operator)
        response = self.client.get(reverse("aircheck:recording-file", args=[leg.pk]) + query)
        body = b"".join(response.streaming_content) if response.status_code == 200 else response.content
        response.close()
        return response.status_code, body

    def rewrite_in_place(self, leg):
        path = self.path(leg)
        data = bytearray(path.read_bytes())
        data[-1] ^= 0xFF
        with open(path, "r+b") as handle:                     # same inode, same size, different content
            handle.write(bytes(data))
        return bytes(data)

    def test_original_verified_recording_is_served(self):
        _, _, leg = self.single()
        for query in ("", "?download=1"):
            self.assertEqual(self.get(leg, query), (200, self.path(leg).read_bytes()))

    def test_same_size_in_place_rewrite_is_refused_everywhere(self):
        _, _, leg = self.single()
        self.get(leg)                                            # verified and cached once
        data = self.rewrite_in_place(leg)
        for query in ("", "?download=1"):
            self.assertEqual(self.get(leg, query)[0], 404)
        response = self.delete(leg)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(self.path(leg).read_bytes(), data)
        from aircheck.manual.finalize import DisputedSource

        with self.assertRaises(DisputedSource):                  # the worker's verification refuses it too
            self.run_worker(leg, library_state="pending")
        self.assertFalse(Track.objects.exists())

    def test_same_path_replacement_is_refused_everywhere(self):
        _, _, leg = self.single()
        path = self.path(leg)
        path.rename(self.elsewhere / "original.flac")
        flac(path, 1, 880)
        replacement = path.read_bytes()
        self.assertEqual(self.get(leg)[0], 404)
        self.assertEqual(self.delete(leg).status_code, 409)
        self.assertEqual(path.read_bytes(), replacement)

    def test_replacement_between_verification_and_registration_registers_nothing(self):
        from library.management.commands import sync_track_file as module

        _, _, leg = self.single()
        original = module.sync_track_file

        def replaced_first(*args, **kwargs):
            path = self.path(leg)
            path.rename(self.elsewhere / "verified.flac")
            flac(path, 1, 880)
            return original(*args, **kwargs)

        with patch.object(module, "sync_track_file", replaced_first):
            leg = self.run_worker(leg, library_state="pending")
        self.assertFalse(Track.objects.exists())
        self.assertEqual(leg.library_state, "pending")
        self.assertIn("not the verified file", leg.problem)

    def test_rewrite_between_verification_and_registration_lock_registers_nothing(self):
        from library.services import audio_identity

        _, _, leg = self.single()
        calls = {"n": 0}
        original = audio_identity.stat_source

        def rewrite_before_lock(path):
            calls["n"] += 1
            if calls["n"] == 2:                                   # the check under the path lock
                self.rewrite_in_place(leg)
            return original(path)

        with patch.object(audio_identity, "stat_source", rewrite_before_lock):
            leg = self.run_worker(leg, library_state="pending")
        self.assertFalse(Track.objects.exists())
        self.assertIn("changed before registration", leg.problem)

    def test_unrelated_existing_track_is_never_adopted_but_own_retry_is(self):
        _, _, leg = self.single()
        other = Track.objects.create(filepath=str(self.path(leg)), filename="x.flac", title="Someone else's",
                                     artist=Artist.objects.create(name="Other"), category=self.category)
        leg = self.run_worker(leg, library_state="pending")
        self.assertEqual((leg.library_state, leg.library_track_id), ("pending", None))
        self.assertIn("not adopted", leg.problem)
        other.refresh_from_db()
        self.assertEqual(other.title, "Someone else's")
        # The recording's own Track from an interrupted attempt (bound to the leg) is adopted on retry.
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(library_track=other)
        leg = self.run_worker(leg)
        self.assertEqual((leg.library_state, leg.library_track_id), ("registered", other.pk), leg.problem)

    def test_registration_is_bound_to_the_leg_atomically(self):
        _, _, leg = self.single()
        leg = self.run_worker(leg, library_state="pending")
        self.assertEqual(leg.library_state, "registered", leg.problem)
        track = Track.objects.get()
        self.assertEqual((leg.library_track_id, track.filepath), (track.pk, str(self.path(leg))))

    def test_existing_registration_callers_are_unchanged(self):
        from library.management.commands.sync_track_file import sync_track_file

        path = self.folder / "Syndicated.flac"
        flac(path)
        track, created = sync_track_file(str(path))
        self.assertTrue(created and track.ready2air)
        flac(path, 2, 660)                                       # an ingest replaces its file: updated in place
        again, created = sync_track_file(str(path))
        self.assertEqual((again.pk, created), (track.pk, False))
        same, created = sync_track_file(str(path), ready2air=False, immutable_path=True)
        self.assertEqual((same.pk, created), (track.pk, False))

    def test_verification_is_bounded_and_cached(self):
        _, _, leg = self.single()
        with patch.object(files, "VERIFY_SECONDS", -1):
            self.assertEqual(self.get(leg)[0], 503)
            response = self.delete(leg)
            self.assertEqual(response.status_code, 503, response.content)
        self.assertTrue(self.path(leg).exists())
        self.assertNotIn("deletion", ManualRecordingLeg.objects.get(pk=leg.pk).publication)
        with patch.object(files, "_digest", wraps=files._digest) as digest:
            self.assertEqual(self.get(leg)[0], 200)
            self.assertEqual(self.get(leg)[0], 200)
        self.assertEqual(digest.call_count, 1)                    # an unchanged file is not hashed again

    def test_replacement_after_verification_before_the_deletion_lock(self):
        _, _, leg = self.single()
        original = files.open_verified

        def replace_after(found_leg, **kwargs):
            result = original(found_leg, **kwargs)
            path = self.path(leg)
            path.rename(self.elsewhere / "verified.flac")
            flac(path, 1, 880)
            return result

        with patch.object(files, "open_verified", replace_after):
            response = self.delete(leg)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertTrue(self.path(leg).exists())
        self.assertNotIn("deletion", ManualRecordingLeg.objects.get(pk=leg.pk).publication)

    def test_replacement_between_verification_and_unlink_is_kept(self):
        from library.services import track_deletion

        for registered in (False, True):
            with self.subTest(registered=registered):
                _, _, leg = self.single()
                track = self.register(leg) if registered else None
                original = track_deletion.locked_source_removal

                def replace_before_unlink(path, expected, **kwargs):
                    if kwargs.get("perform"):
                        Path(path).rename(self.elsewhere / f"verified-{registered}.flac")
                        flac(Path(path), 1, 880)
                    return original(path, expected, **kwargs)

                with patch.object(track_deletion, "locked_source_removal", replace_before_unlink):
                    response = self.delete(leg)
                replacement = self.path(leg)
                self.assertTrue(replacement.exists())
                self.assertEqual(response.json()["cleanup"], "retained_replaced")
                leg.refresh_from_db()
                if registered:
                    self.assertFalse(Track.objects.filter(pk=track.pk).exists())
                    self.assertEqual(leg.publication["deletion"]["file"], "retained")
                else:
                    self.assertNotIn("deletion", leg.publication)
                replacement.unlink()

    def test_stale_track_association_is_refused(self):
        _, _, leg = self.single()
        track = self.register(leg)
        elsewhere = self.folder / "other.flac"
        flac(elsewhere)
        Track.objects.filter(pk=track.pk).update(filepath=str(elsewhere))
        response = self.delete(leg)
        self.assertEqual(response.status_code, 409)
        self.assertTrue(elsewhere.exists() and self.path(leg).exists())
        self.assertTrue(Track.objects.filter(pk=track.pk).exists())


# --------------------------------------------------------------------------- D5.3
def fail_update_when(predicate, times=1):
    original = QuerySet.update
    left = {"n": times}

    def update(rows, **values):
        deletion = (values.get("publication") or {}).get("deletion") or {}
        if rows.model is ManualRecordingLeg and left["n"] and predicate(deletion):
            left["n"] -= 1
            raise DatabaseError("injected")
        return original(rows, **values)

    return patch.object(QuerySet, "update", update)


class DurableDeletionTests(WorkerFixture):
    def marker(self, leg):
        return ManualRecordingLeg.objects.get(pk=leg.pk).publication.get("deletion")

    def test_failure_before_commit_changes_nothing(self):
        _, _, leg = self.single()
        track = self.register(leg)
        with fail_update_when(lambda d: d.get("file") == "pending"):
            response = self.delete(leg)
        self.assertEqual(response.status_code, 503)
        self.assert_kept(response, track, leg, status=503)

    def test_interruption_after_commit_before_cleanup_resumes(self):
        _, _, leg = self.single()
        track = self.register(leg)
        with patch.object(files, "finish", side_effect=DatabaseError("injected")):
            response = self.delete(leg)
        self.assertEqual((response.status_code, response.json()["pending"]), (503, True))
        self.assertFalse(Track.objects.filter(pk=track.pk).exists())
        self.assertTrue(self.path(leg).exists())
        self.assertEqual(self.marker(leg)["file"], "pending")
        entry = self.files()[str(leg.pk)][0][1]
        self.assertEqual((entry["availability"], entry["deletion_retry"], entry["url"]), ("deleting", True, None))
        self.assertEqual(self.add(leg).status_code, 409)
        again = self.delete(leg, library_track=None)
        self.assertEqual(again.status_code, 200, again.content)
        self.assertTrue(again.json()["resumed"])
        self.assertFalse(self.path(leg).exists())
        self.assertEqual(self.marker(leg)["file"], "removed")

    def test_failure_during_cleanup_is_reported_and_retryable(self):
        _, _, leg = self.single()
        track = self.register(leg)
        with patch.object(Path, "unlink", side_effect=PermissionError("injected")):
            response = self.delete(leg)
        self.assertEqual((response.status_code, response.json()["cleanup"]), (200, "failed"))
        self.assertTrue(self.path(leg).exists())
        self.assertEqual(self.marker(leg)["file"], "failed")
        self.assertFalse(Track.objects.filter(pk=track.pk).exists())
        response = self.delete(leg, library_track=None)
        self.assertEqual((response.status_code, response.json()["file"]), (200, "removed"))
        self.assertFalse(self.path(leg).exists())

    def test_unlink_then_interrupted_final_update_converges_to_removed(self):
        _, _, leg = self.single()
        with fail_update_when(lambda d: d.get("file") == "removed"):
            response = self.delete(leg)
        self.assertEqual(response.status_code, 503)
        self.assertFalse(self.path(leg).exists())
        self.assertEqual(self.marker(leg)["file"], "unlinking")
        # The retry is interrupted at the same point again, then completes: never a second destructive effect.
        with fail_update_when(lambda d: d.get("file") == "removed"):
            self.assertEqual(self.delete(leg).status_code, 503)
        response = self.delete(leg)
        self.assertEqual(response.status_code, 200, response.content)
        marker = self.marker(leg)
        self.assertEqual((marker["file"], marker["cleanup"]), ("removed", "removed_unconfirmed"))

    def test_interrupted_authorization_write_keeps_the_file(self):
        _, _, leg = self.single()
        with fail_update_when(lambda d: d.get("file") == "unlinking"):
            response = self.delete(leg)
        self.assertEqual(response.status_code, 503)
        self.assertTrue(self.path(leg).exists())
        self.assertEqual(self.marker(leg)["file"], "pending")
        self.assertEqual(self.delete(leg).json()["file"], "removed")
        self.assertFalse(self.path(leg).exists())

    def test_retry_never_deletes_a_replacement(self):
        for registered in (False, True):
            with self.subTest(registered=registered):
                _, _, leg = self.single()
                if registered:
                    self.register(leg)
                with patch.object(files, "finish", side_effect=DatabaseError("injected")):
                    self.delete(leg)
                path = self.path(leg)
                path.rename(self.elsewhere / f"original-{registered}.flac")
                flac(path, 1, 880)
                replacement = path.read_bytes()
                response = self.delete(leg, library_track=None)
                self.assertEqual(response.json()["cleanup"], "retained_replaced")
                self.assertEqual(path.read_bytes(), replacement)
                marker = self.marker(leg)
                if registered:
                    self.assertEqual((marker["file"], marker["cleanup"]), ("retained", "retained_replaced"))
                    self.assertFalse(files.resumable(marker))              # a final refusal: never retried
                else:
                    self.assertIsNone(marker)                              # nothing was deleted at all
                path.unlink()

    def test_track_removed_but_source_retained_then_finished(self):
        _, _, leg = self.single()
        track = self.register(leg)
        with patch("library.services.track_deletion.SOURCE_FRESHNESS_GRACE_SECONDS", 3600):
            response = self.delete(leg)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["file"], response.json()["cleanup"], response.json()["retry"]),
                         ("retained", "retained_recent", True))
        self.assertFalse(Track.objects.filter(pk=track.pk).exists())
        self.assertTrue(self.path(leg).exists())
        entry = self.files()[str(leg.pk)][0][1]
        self.assertEqual((entry["availability"], entry["actions"]["add_to_library"]), ("deleting", False))
        self.assertEqual(self.run_worker(leg, library_state="pending").library_track_id, None)
        self.assertFalse(Track.objects.exists())
        response = self.delete(leg, library_track=None)
        self.assertEqual(response.json()["file"], "removed")
        self.assertFalse(self.path(leg).exists())

    def test_restored_original_is_never_registered_again(self):
        _, _, leg = self.single()
        original = self.path(leg).read_bytes()
        self.assertEqual(self.delete(leg).status_code, 200)
        self.path(leg).write_bytes(original)
        self.assertIn("already deleted", self.add(leg).json()["error"])
        self.assertEqual(self.add(leg, reviewed=True).status_code, 409)
        entry = self.files()[str(leg.pk)][0][1]
        self.assertEqual((entry["availability"], entry["actions"]["add_to_library"], entry["url"]),
                         ("deleted", False, None))
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get(reverse("aircheck:recording-file", args=[leg.pk])).status_code, 404)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(library_state="failed")
        self.assertEqual(apply_admin_action([leg.pk], "retry_library", user=self.operator), 0)
        leg = self.run_worker(leg, library_state="pending")
        self.assertEqual((leg.due, leg.claim), (None, None))
        self.assertFalse(Track.objects.exists())

    def test_admin_never_requeues_pending_or_deleted_recordings(self):
        for interrupted in (True, False):
            with self.subTest(interrupted=interrupted):
                _, _, leg = self.single(recovered=True, library_state="review")
                if interrupted:
                    with patch.object(files, "finish", side_effect=DatabaseError("injected")):
                        self.delete(leg)
                else:
                    self.delete(leg)
                self.assertTrue(self.marker(leg))
                for action in ("review_recovered", "retry_library"):
                    self.assertEqual(apply_admin_action([leg.pk], action, user=self.operator), 0)
                self.assertEqual(ManualRecordingLeg.objects.get(pk=leg.pk).library_state, "review")

    def test_add_and_delete_exclude_each_other(self):
        _, _, leg = self.single()
        self.assertEqual(self.add(leg).status_code, 200)
        self.assertEqual(self.delete(leg).status_code, 409)       # queued for the worker: never deleted under it
        self.assertTrue(self.path(leg).exists())
        self.assertNotIn("deletion", ManualRecordingLeg.objects.get(pk=leg.pk).publication)
        _, _, other = self.single()
        self.assertEqual(self.delete(other).status_code, 200)
        self.assertEqual(self.add(other).status_code, 409)
        # The worker's registration commits only for a leg it still owns and nobody deleted.
        _, _, third = self.single()
        job = self.claimed(third, library_state="pending")
        ManualRecordingLeg.objects.filter(pk=third.pk).update(
            publication=dict(third.publication, deletion={"op": "x", "file": "removed"}))
        self.worker().after_publication(job)                    # its in-memory row predates the deletion
        self.assertFalse(Track.objects.filter(filepath=str(self.path(third))).exists())

    def test_terminal_registration_failure_becomes_actionable(self):
        from aircheck.manual.maintenance import MAX_FAILURES

        _, _, leg = self.single()
        worker = self.worker()
        worker.retry(self.claimed(leg, library_state="pending"), "publication missing", terminal="missing")
        leg.refresh_from_db()
        self.assertEqual((leg.library_state, leg.due), ("failed", None))
        _, _, other = self.single()
        worker.retry(self.claimed(other, library_state="pending", attempts=MAX_FAILURES - 1), "storage")
        other.refresh_from_db()
        self.assertEqual((other.library_state, other.due), ("failed", None))
        self.assertTrue(self.files()[str(other.pk)][0][1]["actions"]["add_to_library"])


# --------------------------------------------------------------------------- D5.4
class RecoveredReviewTests(WorkerFixture):
    def test_disabled_recovered_recordings_need_review(self):
        for label, applied in (("station", {"register_library": False}),
                               ("rule", {"register_library": True, "rule_register_library": False})):
            with self.subTest(label):
                _, root, leg = self.single(recovered=True, library_state="disabled")
                root.applied.update(applied)
                root.save(update_fields=["applied"])
                response = self.add(leg)
                self.assertEqual((response.status_code, response.json().get("review_required")), (409, True))
                self.assertEqual(ManualRecordingLeg.objects.get(pk=leg.pk).library_state, "disabled")
                self.assertTrue(self.files()[str(leg.pk)][0][1]["actions"]["review_required"])
                self.assertEqual(self.add(leg, reviewed=True).status_code, 200)
                leg.refresh_from_db()
                self.assertEqual((leg.library_state, leg.publication["review"]["by"]), ("pending", "rf_operator"))
                self.assertEqual(leg.publication["review"]["sha256"], leg.publication["sha256"])

    def test_reviewed_publication_retries_without_another_review_but_a_changed_one_does_not(self):
        _, _, leg = self.single(recovered=True, library_state="review")
        self.assertEqual(self.add(leg, reviewed=True).status_code, 200)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(library_state="failed", due=None)
        self.assertEqual(self.add(leg).status_code, 200)        # the same publication: still reviewed
        leg.refresh_from_db()
        changed = dict(leg.publication, sha256="0" * 64)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(library_state="failed", due=None, publication=changed)
        self.assertTrue(self.add(leg).json()["review_required"])

    def test_worker_returns_an_unreviewed_recovered_recording_to_review(self):
        _, _, leg = self.single(recovered=True, library_state="disabled")
        leg = self.run_worker(leg, library_state="pending")     # queued by any path without a review
        self.assertEqual((leg.library_state, leg.due), ("review", None))
        self.assertFalse(Track.objects.exists())
        self.assertEqual(self.add(leg, reviewed=True).status_code, 200)
        leg = self.run_worker(leg)
        self.assertEqual(leg.library_state, "registered", leg.problem)

    def test_admin_paths(self):
        _, _, leg = self.single(recovered=True, library_state="failed")
        self.assertEqual(apply_admin_action([leg.pk], "retry_library", user=self.operator), 0)
        self.assertEqual(apply_admin_action([leg.pk], "review_recovered"), 0)          # no reviewer: nothing
        self.assertEqual(apply_admin_action([leg.pk], "review_recovered", user=self.operator), 1)
        leg.refresh_from_db()
        self.assertEqual((leg.library_state, leg.publication["review"]["by"]), ("pending", "rf_operator"))
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(library_state="failed", due=None)
        self.assertEqual(apply_admin_action([leg.pk], "retry_library", user=self.operator), 1)

    def test_ordinary_recording_needs_no_review(self):
        _, _, leg = self.single()
        self.assertEqual(self.add(leg).status_code, 200)
        self.assertNotIn("review", ManualRecordingLeg.objects.get(pk=leg.pk).publication)


# --------------------------------------------------------------------------- minor D5 interface
class InterfaceTests(WorkerFixture):
    def test_open_in_library_needs_a_reachable_library_and_a_valid_association(self):
        _, _, leg = self.single()
        track = self.register(leg)
        self.assertEqual(self.files()[str(leg.pk)][0][1]["track_url"], f"/track/{track.pk}/")
        recordings_only = self.member("recordings_only", "aircheck.control",
                                      prefixes="/recording/\n/api/recording/")
        self.assertIsNone(self.files(recordings_only)[str(leg.pk)][0][1]["track_url"])

    def test_deletion_reports_when_and_by_whom(self):
        _, _, leg = self.single()
        self.delete(leg)
        deleted = self.files()[str(leg.pk)][0][1]["deleted"]
        self.assertEqual((deleted["by"], deleted["file"]), ("rf_operator", "removed"))
        self.assertTrue(deleted["at"] and deleted["completed_at"])


del FileFixture
