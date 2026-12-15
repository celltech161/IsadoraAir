"""r0163: acknowledging a settled recording issue, and keeping completed deletions out of the current ones.
Disposable fixtures; the recorder's status reply is a stand-in built from the same rows."""
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from aircheck.manual import acknowledge as acks
from aircheck.manual import storage
from aircheck.manual.configuration import apply_admin_action
from aircheck.models import ManualRecording, ManualRecordingLeg
from aircheck.models import ManualRecordingIssueAcknowledgement as Acknowledgement
from aircheck.tests.recorder_scope import RealRecorderScope, real_scope
from aircheck.tests.test_release_d_files import FileFixture

FAILURE = "Library registration: build_payload() got an unexpected keyword argument 'envelope_method'"


class AcknowledgmentFixture(RealRecorderScope, FileFixture):
    def setUp(self):
        super().setUp()
        self.admin = get_user_model().objects.create_superuser("ack_admin", password="x")
        self.extra = {}

    def failed(self, name="old.flac", **changes):
        """One settled published leg whose Library registration gave up."""
        leg = self.leg(self.recording(), name, library_state="failed")
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(problem=FAILURE, attempts=4, **changes)
        return self.fresh(leg)

    def fresh(self, leg):
        return ManualRecordingLeg.objects.select_related("recording").get(pk=leg.pk)

    def reply(self, *_args, **_kwargs):
        """What the recorder reports: its eight newest legs, newest first, from the same database."""
        jobs = list(ManualRecordingLeg.objects.order_by("-started_at")[:8])
        published = next((job for job in jobs if job.state == "published"), None)
        return {"namespace": "manual-aircheck", "state": "ready", "ready": True, **self.extra, "durable": {
            "recent_legs": [{"id": str(j.pk), "recording_id": str(j.recording_id), "problem": j.problem,
                             "library_state": j.library_state, "publication": j.publication, "state": j.state}
                            for j in jobs],
            "last_published": published and {
                "id": str(published.pk), "recording_id": str(published.recording_id), "ordinal": published.ordinal,
                "state": published.state, "publication": published.publication, "recovered": published.recovered,
                "library_state": published.library_state}}}

    def status(self, user=None):
        self.client.force_login(user or self.admin)
        with patch("aircheck.manual.views.protocol.request", self.reply):
            response = self.client.get(reverse("monitoring:manual-aircheck-status"))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def acknowledge(self, issue, user=None, client=None, **fields):
        client = client or self.client
        client.force_login(user or self.operator)
        # No token is offered for an issue that cannot be acknowledged; the server must refuse one all the same.
        body = {"leg": issue["leg"], "revision": issue["revision"] or "0" * 64, **fields}
        return client.post(reverse("aircheck:manual-acknowledge"), json.dumps(body), content_type="application/json")

    def issue(self, leg):
        return next((i for i in self.status()["issues"] if i["leg"] == str(leg.pk)), None)

    def row(self, leg):
        return ManualRecordingLeg.objects.filter(pk=leg.pk).values().get()


class AcknowledgmentTests(AcknowledgmentFixture):
    def test_an_old_failure_stays_current_until_acknowledged_and_history_is_preserved(self):
        old = self.failed()
        good = self.leg(self.recording(), "new.flac", ordinal=1)
        self.register(good)
        before = self.status()
        self.assertEqual(before["latest_issue"], FAILURE)                 # a later success does not clear it
        self.assertEqual(before["last_published"]["library_state"], "registered")
        self.assertTrue(before["can_acknowledge"])
        issue, = before["issues"]
        self.assertTrue(issue["acknowledgeable"])
        stored = self.row(old)

        response = self.acknowledge(issue)
        self.assertEqual((response.status_code, response.json()["by"]), (200, "rf_operator"))
        self.assertEqual(self.row(old), stored)                           # error, state and outcome untouched
        after = self.status()
        self.assertIsNone(after["latest_issue"])
        self.assertEqual(after["issues"][0]["acknowledged"]["by"], "rf_operator")
        record = Acknowledgement.objects.get()
        self.assertEqual((record.problem, record.library_state, record.attempts, record.acknowledged_by_id),
                         (FAILURE, "failed", 4, self.operator.pk))
        # A fresh session (a page reload, or a restarted web process) reads the same answer from the database.
        self.client.logout()
        self.assertIsNone(self.status()["latest_issue"])

    def test_history_identifies_the_acknowledged_disposition(self):
        occurrence = self.occurrence()
        leg = self.leg(self.recording(occurrence), "program.flac", library_state="failed")
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(problem=FAILURE)

        def views(name):
            self.client.force_login(self.operator)
            data = self.client.get(reverse("aircheck:recording-overview") + f"?history={name}").json()
            return [f for item in data["history"] for f in item["files"]]

        self.assertEqual(len(views("attention")), 1)
        self.assertIsNone(views("all")[0]["acknowledged"])
        actions = views("all")[0]["actions"]
        self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 200)
        shown, = views("all")
        self.assertEqual((shown["acknowledged"]["by"], shown["problem"], shown["library"]),
                         ("rf_operator", FAILURE, "failed"))
        self.assertEqual(shown["actions"], actions)
        self.assertEqual(views("attention"), [])
        self.assertEqual(len(views("available")), 1)

    def test_only_aircheck_control_may_acknowledge_and_only_by_csrf_post(self):
        self.failed()
        issue, = self.status()["issues"]
        for user in (self.nobody, self.library_only):
            self.assertEqual(self.acknowledge(issue, user=user).status_code, 403, user.username)
        self.client.logout()
        url = reverse("aircheck:manual-acknowledge")
        self.assertIn(self.client.post(url, "{}", content_type="application/json").status_code, (302, 401))
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.acknowledge(issue, client=Client(enforce_csrf_checks=True)).status_code, 403)
        self.assertEqual(Acknowledgement.objects.count(), 0)

    def test_the_identity_must_be_exact(self):
        leg = self.failed()
        issue, = self.status()["issues"]
        for fields in ({"revision": "0" * 64}, {"leg": str(uuid4())}):
            self.assertIn(self.acknowledge(issue, **fields).status_code, (404, 409))
        for fields in ({"revision": 5}, {"revision": "x"}, {"revision": "1"}, {"revision": "A" * 64},
                       {"leg": "nope"}, {"extra": 1}):
            self.assertEqual(self.acknowledge(issue, **fields).status_code, 400, fields)
        self.assertEqual(Acknowledgement.objects.count(), 0)
        self.assertEqual(self.acknowledge(issue).status_code, 200)
        self.assertEqual(self.acknowledge(issue).status_code, 200)        # a repeated click
        self.assertEqual(Acknowledgement.objects.count(), 1)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(problem="something else")
        self.assertEqual(self.acknowledge(issue).status_code, 409)        # the page is stale now

    def test_a_retry_that_fails_identically_is_a_new_issue(self):
        leg = self.failed()
        self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 200)
        self.assertEqual(apply_admin_action([leg.pk], "retry_library"), 1)
        self.assertIsNone(self.status()["latest_issue"])                  # queued: no problem text yet
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(library_state="failed", attempts=4, problem=FAILURE,
                                                            due=None)
        current = self.status()
        self.assertEqual(current["latest_issue"], FAILURE)
        self.assertIsNone(current["issues"][0]["acknowledged"])
        self.assertTrue(current["issues"][0]["acknowledgeable"])

    def test_a_new_failure_after_acknowledgment_is_current(self):
        old = self.failed()
        self.assertEqual(self.acknowledge(self.issue(old)).status_code, 200)
        newer = self.leg(self.recording(), "newer.flac", ordinal=2, library_state="failed")
        ManualRecordingLeg.objects.filter(pk=newer.pk).update(problem="Library registration: disk full")
        current = self.status()
        self.assertEqual(current["latest_issue"], "Library registration: disk full")
        self.assertEqual([bool(i["acknowledged"]) for i in current["issues"]], [False, True])

    def test_unsettled_work_cannot_be_acknowledged(self):
        leg = self.failed()
        cases = [({"claim": uuid4()}, "work queued"), ({"due": timezone.now()}, "work queued"),
                 ({"library_state": "pending"}, "work queued"), ({"state": "publishing"}, "not finished"),
                 ({"state": "writing"}, "not finished"), ({"library_state": "review"}, "waiting for your review")]
        clean = {"claim": None, "due": None, "library_state": "failed", "state": "published"}
        for changes, reason in cases:
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(**{**clean, **changes})
            issue = self.issue(leg)
            self.assertFalse(issue["acknowledgeable"], changes)
            self.assertIn(reason, issue["why_not"], changes)
            self.assertEqual(self.acknowledge(issue).status_code, 409, changes)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(**clean)
        ManualRecording.objects.filter(pk=leg.recording_id).update(open=True)    # active, or continuing
        issue = self.issue(leg)
        self.assertIn("still open", issue["why_not"])
        self.assertEqual(self.acknowledge(issue).status_code, 409)
        self.assertEqual(Acknowledgement.objects.count(), 0)

    def test_recorder_health_is_not_touched(self):
        leg = self.failed()
        self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 200)
        self.extra = {"state": "interrupted", "authority_uncertain": True, "storage_issue": "disk gone",
                      "encoder_issue": "encoder", "scheduler": {"fault": "boom"}}
        data = self.status()
        self.assertEqual((data["state"], data["authority_uncertain"], data["storage_issue"], data["encoder_issue"],
                          data["scheduler"]), ("interrupted", True, "disk gone", "encoder", {"fault": "boom"}))


class DeletionAndAvailabilityTests(AcknowledgmentFixture):
    def deleted(self, leg, file, **extra):
        publication = dict(leg.publication, deletion={"file": file, "by": "rf_operator", **extra})
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication=publication)

    def test_a_completed_deletion_is_history_not_a_current_issue(self):
        leg = self.failed()
        self.deleted(leg, "removed")
        (self.folder / "old.flac").unlink()
        data = self.status()
        self.assertEqual((data["latest_issue"], data["issues"]), (None, []))
        self.assertEqual((data["last_published"]["availability"], data["last_published"]["issue_cleared"]),
                         ("deleted", True))
        self.assertEqual(self.row(leg)["problem"], FAILURE)

    def test_an_unfinished_or_refused_deletion_stays_visible(self):
        leg = self.failed()
        self.deleted(leg, "pending")
        issue = self.issue(leg)
        self.assertEqual((issue["acknowledgeable"], issue["why_not"]), (False, "Deleting this file has not finished."))
        self.deleted(leg, "retained", cleanup="retained_shared")          # the file was kept
        self.assertEqual(self.status()["latest_issue"], FAILURE)

    def test_a_file_missing_without_a_deletion_marker_is_not_called_deleted(self):
        leg = self.failed()
        (self.folder / "old.flac").unlink()
        data = self.status()
        self.assertEqual((data["latest_issue"], data["last_published"]["availability"],
                          data["last_published"]["issue_cleared"]), (FAILURE, "missing", False))
        self.assertEqual(self.acknowledge(data["issues"][0]).status_code, 200)
        after = self.status()
        self.assertEqual((after["latest_issue"], after["last_published"]["availability"],
                          after["last_published"]["issue_cleared"]), (None, "missing", True))
        self.assertNotIn("deletion", self.row(leg)["publication"])        # no evidence was invented

    def test_unavailable_or_replaced_storage_hides_nothing(self):
        leg = self.failed()
        self.deleted(leg, "removed")
        parked = self.folder.with_name("parked")
        self.folder.rename(parked)                                        # the mount is gone
        issue = self.issue(leg)
        self.assertIsNotNone(issue, "a deletion marker alone must not hide the issue")
        self.assertIn("recording folder is not available", issue["why_not"])
        self.assertEqual(self.acknowledge(issue).status_code, 409)
        self.assertEqual(self.status()["last_published"]["availability"], "unconfirmed")   # claimed, not shown
        self.folder.mkdir()                                               # another folder took its place
        recording = ManualRecording.objects.get(pk=leg.recording_id)
        applied = dict(recording.applied, destination={"path": str(self.folder), "root_inode": 1})   # and no mount
        ManualRecording.objects.filter(pk=recording.pk).update(applied=applied)
        self.assertIn("recording folder is not available", self.issue(leg)["why_not"])

    def test_classification_failure_shows_the_recorders_report(self):
        self.failed()
        from django.db import DatabaseError
        with patch("aircheck.manual.acknowledge.issues", side_effect=DatabaseError("busy")):
            data = self.status()
        self.assertEqual((data["latest_issue"], data["issues"]), (FAILURE, None))

    def test_monitoring_reading_alone_offers_no_acknowledgment(self):
        self.failed()
        viewer = self.member("ack_viewer", prefixes="/monitoring/\n")
        data = self.status(viewer)
        self.assertFalse(data["can_acknowledge"])
        self.assertEqual(self.acknowledge(data["issues"][0], user=viewer).status_code, 403)

    def test_the_admin_list_and_monitoring_card_offer_it(self):
        leg = self.failed()
        self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 200)
        from django.contrib import admin
        column = admin.site._registry[ManualRecordingLeg].issue_acknowledged
        self.assertEqual(column(self.fresh(leg)), "by rf_operator")
        self.client.force_login(self.admin)
        dashboard = self.client.get(reverse("monitoring:dashboard")).content.decode()
        self.assertIn(f'data-acknowledge-url="{reverse("aircheck:manual-acknowledge")}"', dashboard)
        self.assertIn("csrfmiddlewaretoken", dashboard)


class RecorderScopeTests(AcknowledgmentFixture):
    """R3: the storage identity is the recorder's own publication binding, and nothing else confirms it."""

    def scope(self, leg):
        return self.fresh(leg).recording.applied["destination"]

    def set_scope(self, leg, **changes):
        recording = self.fresh(leg).recording
        destination = dict(recording.applied["destination"], **changes)
        ManualRecording.objects.filter(pk=recording.pk).update(applied=dict(recording.applied, destination=destination))

    def test_a_normal_recorder_publication_is_acknowledged_through_the_endpoint(self):
        leg = self.failed()
        scope = self.scope(leg)
        private = self.folder / acks.PRIVATE_DIRECTORY
        self.assertEqual(scope["root_inode"], private.stat().st_ino)        # the private child, as the recorder binds
        self.assertNotEqual(scope["root_inode"], self.folder.stat().st_ino)
        self.assertTrue(scope["mount"])
        issue = self.issue(leg)
        self.assertTrue(issue["acknowledgeable"], issue["why_not"])
        self.assertEqual(self.acknowledge(issue).status_code, 200)
        self.assertEqual(self.status()["issues"][0]["acknowledged"]["by"], "rf_operator")

    def test_every_scope_that_cannot_be_confirmed_fails_closed(self):
        leg = self.failed()
        scope = self.scope(leg)
        parent = self.folder.stat().st_ino
        for changes in ({"root_inode": None}, {"root_inode": parent},            # the parent's inode is not the scope
                        {"root_inode": scope["root_inode"] + 1}, {"root_inode": True},
                        {"root_inode": str(scope["root_inode"])}, {"mount": None}, {"mount": ""},
                        {"mount": "/dev/not-this-source"}, {"path": "relative/folder"}, {"path": None}):
            self.set_scope(leg, **changes)
            issue = self.issue(leg)
            self.assertIn("recording folder is not available", issue["why_not"], changes)
            self.assertEqual(self.acknowledge(issue).status_code, 409, changes)
        ManualRecording.objects.filter(pk=leg.recording_id).update(applied={"destination": None})
        self.assertIn("recording folder is not available", self.issue(leg)["why_not"])
        self.assertEqual(Acknowledgement.objects.count(), 0)

    def test_a_replaced_or_unprotected_private_directory_is_not_the_recorded_scope(self):
        leg = self.failed()
        private = self.folder / acks.PRIVATE_DIRECTORY
        private.chmod(0o755)                                                     # no longer private
        self.assertIn("not available", self.issue(leg)["why_not"])
        private.chmod(0o700)
        self.assertEqual(self.issue(leg)["why_not"], "")
        private.rmdir()
        private.mkdir(mode=0o700)                                                # same name, another directory
        self.assertIn("not available", self.issue(leg)["why_not"])
        private.rmdir()                                                          # gone altogether
        self.assertIn("not available", self.issue(leg)["why_not"])


class CurrentEvidenceTests(AcknowledgmentFixture):
    """R4: nothing is cleared on stored evidence that is no longer true."""

    def deleted(self, leg, file="removed", **extra):
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(
            publication=dict(leg.publication, deletion={"file": file, "by": "rf_operator", **extra}))

    def test_an_acknowledged_issue_returns_when_the_storage_disappears_without_a_leg_write(self):
        leg = self.failed()
        stored = self.row(leg)
        self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 200)
        self.assertIsNone(self.status()["latest_issue"])
        parked = self.folder.with_name("parked")
        self.folder.rename(parked)
        data = self.status()
        self.assertEqual(data["latest_issue"], FAILURE)                          # current again
        self.assertIsNone(data["issues"][0]["acknowledged"])
        self.assertFalse(data["issues"][0]["acknowledgeable"])
        self.assertFalse(data["last_published"]["issue_cleared"])
        self.assertEqual(self.row(leg), stored)                                  # the recorder's row was never touched
        parked.rename(self.folder)                                               # storage is back: as acknowledged
        self.assertIsNone(self.status()["latest_issue"])

    def test_a_completed_marker_does_not_clear_an_issue_while_the_file_is_present(self):
        leg = self.failed()
        self.deleted(leg)
        self.assertTrue((self.folder / "old.flac").exists())
        data = self.status()
        self.assertEqual(data["latest_issue"], FAILURE)
        self.assertEqual((data["last_published"]["availability"], data["last_published"]["deletion_completed"],
                          data["last_published"]["issue_cleared"]), ("unconfirmed", False, False))
        self.assertIn("cannot be confirmed", data["issues"][0]["why_not"])
        (self.folder / "old.flac").unlink()                                      # now it is shown to be gone
        data = self.status()
        self.assertEqual((data["latest_issue"], data["last_published"]["availability"],
                          data["last_published"]["issue_cleared"]), (None, "deleted", True))

    def test_an_uncertain_unlink_and_an_incomplete_deletion_stay_visible(self):
        leg = self.failed()
        (self.folder / "old.flac").unlink()
        self.deleted(leg, original_unlink_uncertain=True)
        data = self.status()
        self.assertEqual((data["latest_issue"], data["last_published"]["availability"]), (FAILURE, "unconfirmed"))
        self.deleted(leg, file="pending")
        self.assertEqual(self.status()["latest_issue"], FAILURE)

    def test_a_deletion_is_not_confirmed_on_storage_that_is_not_the_recorded_one(self):
        leg = self.failed()
        self.deleted(leg)
        (self.folder / "old.flac").unlink()
        self.assertIsNone(self.status()["latest_issue"])                         # confirmed gone on the right storage
        private = self.folder / acks.PRIVATE_DIRECTORY
        private.rmdir()                                                          # folder no longer the bound scope
        self.assertEqual(self.status()["latest_issue"], FAILURE)

    def test_a_file_on_unconfirmed_storage_is_neither_available_nor_missing(self):
        leg = self.failed()
        (self.folder / acks.PRIVATE_DIRECTORY).rmdir()
        self.assertEqual(self.status()["last_published"]["availability"], "unconfirmed_storage")   # though readable
        (self.folder / "old.flac").unlink()
        self.assertEqual(self.status()["last_published"]["availability"], "unconfirmed_storage")


class StorageObservationTests(AcknowledgmentFixture):
    """R4: the answer about the file comes from the storage that was checked, whatever happens to the names."""

    def marked(self, name="old.flac", **changes):
        leg = self.failed(name)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(
            publication=dict(leg.publication, deletion={"file": "removed", "by": "rf_operator"}), **changes)
        return leg

    def after_the_check(self, act):
        """Run ``act`` once, the moment the folder has been checked and before the file is looked up."""
        real, done = storage.mount_agrees, []

        def agrees(*args):
            answer = real(*args)
            if answer and not done:
                done.append(act())
            return answer

        self.addCleanup(lambda: self.assertTrue(done, "the replacement never happened"))
        return patch.object(storage, "mount_agrees", side_effect=agrees)

    def replace_parent(self):
        self.folder.rename(self.folder.with_name("parked"))
        self.folder.mkdir()

    def test_a_replaced_folder_cannot_confirm_a_deletion(self):
        leg = self.marked()
        with self.after_the_check(self.replace_parent):
            data = self.status()
        self.assertEqual(data["latest_issue"], FAILURE)
        self.assertTrue((self.folder.with_name("parked") / "old.flac").is_file())
        self.assertFalse(data["last_published"]["issue_cleared"])
        self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 409)

    def test_a_replaced_folder_confirms_nothing_even_when_the_file_is_gone_from_both(self):
        self.marked()
        (self.folder / "old.flac").unlink()
        with self.after_the_check(self.replace_parent):
            issue, = acks.issues([leg.pk for leg in ManualRecordingLeg.objects.all()])
        self.assertIn("recording folder is not available", issue["why_not"])

    def test_a_replaced_private_directory_confirms_nothing(self):
        self.marked()
        (self.folder / "old.flac").unlink()
        private = self.folder / acks.PRIVATE_DIRECTORY

        def replace_child():
            private.rename(self.folder / "parked-private")
            private.mkdir(mode=0o700)

        with self.after_the_check(replace_child):
            issue, = acks.issues([leg.pk for leg in ManualRecordingLeg.objects.all()])
        self.assertIn("recording folder is not available", issue["why_not"])

    def test_symbolic_links_to_the_right_directories_confirm_nothing(self):
        leg = self.marked()
        (self.folder / "old.flac").unlink()
        self.assertEqual(acks.issues([leg.pk]), [])                              # a genuine deletion
        private, parked = self.folder / acks.PRIVATE_DIRECTORY, self.folder / "parked-private"
        private.rename(parked)
        private.symlink_to(parked, target_is_directory=True)
        self.assertEqual(len(acks.issues([leg.pk])), 1)
        private.unlink()
        parked.rename(private)
        self.assertEqual(acks.issues([leg.pk]), [])
        self.folder.rename(self.folder.with_name("parked"))
        self.folder.symlink_to(self.folder.with_name("parked"), target_is_directory=True)
        self.assertEqual(len(acks.issues([leg.pk])), 1)

    def test_an_unsettled_recording_is_never_a_finished_deletion(self):
        leg = self.marked()
        (self.folder / "old.flac").unlink()
        clean = {"claim": None, "due": None, "library_state": "failed", "state": "published"}
        self.assertEqual(self.status()["issues"], [])
        for changes in ({"claim": uuid4()}, {"due": timezone.now()}, {"library_state": "pending"},
                        {"claim": uuid4(), "library_state": "pending"}):
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(**{**clean, **changes})
            data = self.status()
            self.assertEqual((data["latest_issue"], data["last_published"]["availability"],
                              data["last_published"]["issue_cleared"]), (FAILURE, "unconfirmed", False), changes)
            self.assertIn("work queued", data["issues"][0]["why_not"])
            self.assertEqual(data["issues"][0]["revision"], "")
            self.assertEqual(self.acknowledge(data["issues"][0]).status_code, 409)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(**clean)
        ManualRecording.objects.filter(pk=leg.recording_id).update(open=True)
        self.assertEqual(self.status()["latest_issue"], FAILURE)

    def test_an_acknowledgment_does_not_cover_a_storage_condition_that_arises_later(self):
        leg = self.failed()
        self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 200)
        path = self.folder / "old.flac"
        kept = path.with_name("kept")
        path.rename(kept)                                                        # the file vanishes afterwards
        data = self.status()
        self.assertEqual((data["latest_issue"], data["last_published"]["availability"]), (FAILURE, "missing"))
        path.write_bytes(b"another file")
        self.assertEqual(self.status()["last_published"]["availability"], "replaced")
        self.assertEqual(self.status()["latest_issue"], FAILURE)

    def test_a_page_from_before_the_file_vanished_is_stale(self):
        leg = self.failed()
        issue = self.issue(leg)
        (self.folder / "old.flac").unlink()
        self.assertEqual(self.acknowledge(issue).status_code, 409)

    def test_no_directory_handle_is_left_open(self):
        leg = self.marked()
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(5):
            acks.issues([leg.pk])
        (self.folder / acks.PRIVATE_DIRECTORY).rmdir()
        acks.issues([leg.pk])
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)


class Clock:
    """The transaction clock, row version and running database the classification reads, set by the test."""

    def __init__(self, *, row_xid, next_xid, oldest_xid=None, database="16384:1"):
        self.row_xid, self.next_xid, self.oldest_xid, self.database = row_xid, next_xid, oldest_xid, database

    def __enter__(self):
        real = acks.observed

        def observed(queryset):
            return _Rows(real(queryset), self)

        self.patch = patch.object(acks, "observed", observed)
        self.patch.start()
        return self

    def __exit__(self, *_exc):
        self.patch.stop()


class _Rows:
    def __init__(self, queryset, clock):
        self.queryset, self.clock = queryset, clock

    def _set(self, leg):
        clock = self.clock
        leg.row_xid, leg.next_xid, leg.database = clock.row_xid, clock.next_xid, clock.database
        leg.oldest_xid = clock.next_xid if clock.oldest_xid is None else clock.oldest_xid
        return leg

    def get(self):
        return self._set(self.queryset.get())

    def __iter__(self):
        return (self._set(leg) for leg in self.queryset)


class RevisionAuthorityTests(AcknowledgmentFixture):
    """R5: an acknowledgment names one version of one recording in one run of one database."""
    WRAP = 2 ** 32

    def retry_cycle(self, leg):
        """A new attempt that fails again in exactly the same words: different row, identical evidence."""
        before = self.row(leg)
        self.assertEqual(apply_admin_action([leg.pk], "retry_library"), 1)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(library_state="failed", attempts=4, problem=FAILURE,
                                                            due=None)
        self.assertEqual(self.row(leg), before)

    def test_repeated_identical_failures_each_need_their_own_acknowledgment(self):
        leg = self.failed()
        for made in range(1, 4):
            issue = self.issue(leg)
            self.assertIsNone(issue["acknowledged"])
            self.assertEqual(self.acknowledge(issue).status_code, 200)
            self.assertIsNone(self.status()["latest_issue"])
            self.assertEqual(Acknowledgement.objects.count(), made)
            self.retry_cycle(leg)
            self.assertEqual(self.status()["latest_issue"], FAILURE)
            self.assertEqual(self.acknowledge(issue).status_code, 409)           # nor does the old page

    def test_a_frozen_row_acknowledged_just_before_its_number_comes_round_again(self):
        """The reviewed counterexample: an ancient row keeps xmin 100; a later failure is given 100 again."""
        leg = self.failed()
        with Clock(row_xid=100, next_xid=self.WRAP + 80) as clock:
            page = self.issue(leg)
            self.assertTrue(page["acknowledgeable"], page["why_not"])
            self.assertEqual(self.acknowledge(page).status_code, 200)
            self.assertIsNone(self.status()["latest_issue"])
            clock.next_xid = self.WRAP + 100                                     # 2**32+100 is not yet finished
            self.assertIsNone(self.status()["latest_issue"])
            self.retry_cycle(leg)
            clock.next_xid = self.WRAP + 101                                     # the first clock that can show it
            issue = self.issue(leg)
            self.assertIsNone(issue["acknowledged"])
            self.assertEqual(self.status()["latest_issue"], FAILURE)
            self.assertEqual(self.acknowledge(page).status_code, 409)            # the page from before is stale too
            self.assertEqual(self.acknowledge(issue).status_code, 200)           # and it can be acknowledged afresh
            clock.next_xid = 2 * self.WRAP + 100
            self.assertIsNotNone(self.issue(leg)["acknowledged"])
            clock.next_xid += 1
            self.assertIsNone(self.issue(leg)["acknowledged"])

    def test_a_number_already_given_out_but_not_finished_blocks_acknowledgment(self):
        """Transaction 2**32+100 is running, so it could still rewrite the ancient row that shows xmin 100."""
        leg = self.failed()
        with Clock(row_xid=100, next_xid=self.WRAP + 150) as clock:
            settled = self.issue(leg)
            for oldest in (100, self.WRAP + 60, self.WRAP + 100):
                clock.oldest_xid = oldest
                issue = self.issue(leg)
                self.assertEqual((issue["acknowledgeable"], issue["revision"]), (False, ""), oldest)
                self.assertIn("finishing earlier work", issue["why_not"])
                self.assertEqual(self.acknowledge(settled).status_code, 409, oldest)
            clock.oldest_xid = self.WRAP + 101
            self.assertTrue(self.issue(leg)["acknowledgeable"])
        self.assertEqual(Acknowledgement.objects.count(), 0)

    def test_impossible_versions_are_refused(self):
        leg = self.failed()
        for row_xid, next_xid in ((2, 500), (1, 500), (0, 500), (600, 500), (500, 500)):
            with Clock(row_xid=row_xid, next_xid=next_xid):
                self.assertFalse(self.issue(leg)["acknowledgeable"], row_xid)
        with Clock(row_xid=499, next_xid=500):
            self.assertTrue(self.issue(leg)["acknowledgeable"])

    def test_two_versions_that_could_share_a_number_never_share_a_position(self):
        """Every version visible at a clock is at or below it; scan the points where the number is given out."""
        class Leg:
            pass

        leg = Leg()
        for row_xid in (3, 100, 2 ** 31, self.WRAP - 1):
            leg.row_xid = row_xid
            for epoch in range(3):
                given = epoch * self.WRAP + row_xid
                leg.next_xid = given + 1
                self.assertEqual(acks.version_of(leg), given)
                leg.next_xid = given + self.WRAP
                self.assertEqual(acks.version_of(leg), given)                    # until the next one can be seen
                leg.next_xid += 1
                self.assertEqual(acks.version_of(leg), given + self.WRAP)

    def test_a_running_subtransaction_is_not_mistaken_for_a_finished_one(self):
        """With real transactions: the writer's row version is a savepoint's number, below the clock."""
        from django.db import transaction

        leg = self.failed()
        holding, release = threading.Event(), threading.Event()

        def writer():
            try:
                with transaction.atomic():
                    ManualRecording.objects.filter(pk=leg.recording_id).update(name="held")      # the top number
                    with transaction.atomic():
                        ManualRecordingLeg.objects.filter(pk=leg.pk).update(problem="uncommitted")
                        with connection.cursor() as cursor:
                            cursor.execute("SELECT xmin::text::bigint FROM aircheck_manualrecordingleg")
                            numbers.append(cursor.fetchone()[0])
                    holding.set()
                    release.wait(20)
            finally:
                connections.close_all()

        numbers = []
        thread = threading.Thread(target=writer)
        thread.start()
        try:
            self.assertTrue(holding.wait(20))
            get_user_model().objects.create_user("later")                        # moves the clock past the writer
            seen = acks.observed(ManualRecordingLeg.objects.filter(pk=leg.pk)).get()
            self.assertLess(numbers[0], seen.next_xid)
            self.assertLess(seen.oldest_xid, numbers[0])
            seen.row_xid = numbers[0]                                            # an ancient row with that number
            self.assertFalse(acks._version_settled(seen))
        finally:
            release.set()
            thread.join(20)

    def test_changed_evidence_invalidates(self):
        leg = self.failed()
        version = acks.observed(ManualRecordingLeg.objects.filter(pk=leg.pk)).get()
        with Clock(row_xid=version.row_xid, next_xid=version.next_xid + 10 ** 6):      # the version does not move
            self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 200)
            for changes in ({"result": {"error": "other"}}, {"publication": dict(leg.publication, sha256="0" * 64)},
                            {"library_state": "disabled"}, {"recovered": True}, {"attempts": 3}):
                ManualRecordingLeg.objects.filter(pk=leg.pk).update(**changes)
                self.assertIsNone(self.issue(leg)["acknowledged"], changes)
                ManualRecordingLeg.objects.filter(pk=leg.pk).update(
                    result=leg.result, publication=leg.publication, library_state="failed", recovered=False,
                    attempts=4)
                self.assertIsNotNone(self.issue(leg)["acknowledged"], changes)

    def test_another_run_of_the_database_accepts_neither_the_page_nor_the_acknowledgment(self):
        leg = self.failed()
        page = self.issue(leg)
        self.assertEqual(self.acknowledge(page).status_code, 200)
        seen = acks.observed(ManualRecordingLeg.objects.filter(pk=leg.pk)).get()
        oid, started = seen.database.split(":")
        self.assertGreater(int(started), 10 ** 15)                               # microseconds, and not null
        clock = {"row_xid": seen.row_xid, "next_xid": seen.next_xid + 1000}
        with Clock(**clock, database=seen.database):
            self.assertIsNotNone(self.issue(leg)["acknowledged"])
        for database in (f"{oid}:{int(started) + 1}", f"{int(oid) + 1}:{started}"):
            with Clock(**clock, database=database):
                issue = self.issue(leg)
                self.assertIsNone(issue["acknowledged"])
                self.assertEqual(self.acknowledge(page).status_code, 409)
                self.assertEqual(self.acknowledge(issue).status_code, 200)       # the obsolete row is no obstacle
                self.assertIsNotNone(self.issue(leg)["acknowledged"])
        self.assertEqual(Acknowledgement.objects.count(), 3)

    def test_the_version_is_reread_after_waiting_for_the_row(self):
        """A retry that commits while the request waits for the recorder's lock: the page is stale."""
        from aircheck.manual.authority import write_authority

        leg = self.failed()
        page = self.issue(leg)
        user_id, codes = self.operator.pk, []

        def post():
            try:
                client = Client()
                client.force_login(get_user_model().objects.get(pk=user_id))
                started.set()
                codes.append(self.acknowledge(page, user=get_user_model().objects.get(pk=user_id),
                                              client=client).status_code)
            finally:
                connections.close_all()

        started = threading.Event()
        thread = threading.Thread(target=post)
        with write_authority():
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(attempts=5)
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(attempts=4)
            thread.start()
            started.wait(10)
            time.sleep(.3)
        thread.join(20)
        self.assertEqual(codes, [409])
        self.assertEqual(Acknowledgement.objects.count(), 0)

    def test_ambiguous_json_is_refused(self):
        leg = self.failed()
        issue = self.issue(leg)
        self.client.force_login(self.operator)
        url = reverse("aircheck:manual-acknowledge")
        for body in ('{"leg":"nope","leg":"%s","revision":"%s"}' % (issue["leg"], issue["revision"]),
                     '{"leg":"%s","revision":"%s","revision":"%s"}' % (issue["leg"], "0" * 64, issue["revision"]),
                     '{"leg":"%s","leg":"%s","revision":"%s"}' % (issue["leg"], issue["leg"], issue["revision"]),
                     '{"leg":"%s","revision":NaN}' % issue["leg"], '{"leg":Infinity,"revision":"%s"}' % issue["revision"],
                     '[-Infinity]'):
            self.assertEqual(self.client.post(url, body, content_type="application/json").status_code, 400, body)
        self.assertEqual(Acknowledgement.objects.count(), 0)

    def test_two_simultaneous_valid_requests_make_one_acknowledgment(self):
        leg = self.failed()
        issue = self.issue(leg)
        user_id = self.operator.pk

        def post(_):
            try:
                client = Client()
                client.force_login(get_user_model().objects.get(pk=user_id))
                return self.acknowledge(issue, client=client).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(post, range(2)))
        self.assertEqual(sorted(codes), [200, 200])
        self.assertEqual(Acknowledgement.objects.count(), 1)
