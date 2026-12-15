"""r0163: acknowledging a settled recording issue, and keeping completed deletions out of the current ones.
Disposable fixtures; the recorder's status reply is a stand-in built from the same rows."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from aircheck.manual import acknowledge as acks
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
        body = {"leg": issue["leg"], "revision": issue["revision"], **fields}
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

    def test_a_missing_file_without_a_marker_on_unconfirmed_storage_is_unknown_not_missing(self):
        leg = self.failed()
        (self.folder / acks.PRIVATE_DIRECTORY).rmdir()
        self.assertEqual(self.status()["last_published"]["availability"], "available")   # what is there is shown
        (self.folder / "old.flac").unlink()
        self.assertEqual(self.status()["last_published"]["availability"], "unknown")


class RevisionAuthorityTests(AcknowledgmentFixture):
    """R5: an acknowledgment names one exact state of one recording in one database."""

    def planted(self, leg, **changes):
        """An acknowledgment row as the recorder's row would be keyed after the given changes."""
        row = acks._with_revision(ManualRecordingLeg.objects.filter(pk=leg.pk)).get()
        for name, value in changes.items():
            setattr(row, name, value)
        database = acks.database_state()
        return Acknowledgement.objects.create(
            leg_id=leg.pk, revision=acks.revision_of(row, database), database_xid=database[1], state=row.state,
            library_state=row.library_state, attempts=row.attempts, problem=FAILURE, acknowledged_by_name="Planted")

    def test_a_new_attempt_with_identical_text_and_a_reused_row_version_does_not_inherit(self):
        leg = self.failed()
        self.planted(leg, attempts=3)               # same row version, same error, a different attempt
        issue = self.issue(leg)
        self.assertIsNone(issue["acknowledged"])
        self.assertIsNotNone(self.status()["latest_issue"])
        self.planted(leg, attempts=4)               # exactly this issue: honoured
        self.assertEqual(self.issue(leg)["acknowledged"]["by"], "Planted")

    def test_changed_result_or_publication_evidence_invalidates(self):
        leg = self.failed()
        self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 200)
        for changes in ({"result": {"error": "other"}}, {"publication": dict(leg.publication, sha256="0" * 64)},
                        {"library_state": "disabled"}, {"recovered": True}):
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(**changes)
            self.assertIsNone(self.issue(leg)["acknowledged"], changes)
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(
                result=leg.result, publication=leg.publication, library_state="failed", recovered=False)

    def test_an_acknowledgment_from_another_database_or_the_future_or_long_ago_is_not_honoured(self):
        leg = self.failed()
        self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 200)
        row = Acknowledgement.objects.get()
        now = acks.database_state()
        self.assertIsNotNone(self.issue(leg)["acknowledged"])
        for xid in (now[1] + 10 ** 6, now[1] - acks.XID_WINDOW - 1):             # a restored clock; a reusable one
            Acknowledgement.objects.filter(pk=row.pk).update(database_xid=xid)
            self.assertIsNone(self.issue(leg)["acknowledged"], xid)
        Acknowledgement.objects.filter(pk=row.pk).update(database_xid=now[1])
        self.assertIsNotNone(self.issue(leg)["acknowledged"])
        with patch.object(acks, "database_state", return_value=(now[0] + 1, now[1])):   # a recreated database
            self.assertIsNone(self.issue(leg)["acknowledged"])

    def test_rebinding_an_old_row_under_a_reused_key_replaces_it_and_never_inherits_it(self):
        leg = self.failed()
        issue = self.issue(leg)
        self.assertEqual(self.acknowledge(issue).status_code, 200)
        row = Acknowledgement.objects.get()
        stale = acks.database_state()[1] - acks.XID_WINDOW - 5
        Acknowledgement.objects.filter(pk=row.pk).update(database_xid=stale, acknowledged_by_name="Long ago")
        self.assertIsNone(self.issue(leg)["acknowledged"])
        self.assertEqual(self.acknowledge(self.issue(leg)).status_code, 200)      # no IntegrityError, no inheritance
        rebound = Acknowledgement.objects.get()
        self.assertEqual((Acknowledgement.objects.count(), rebound.acknowledged_by_name), (1, "rf_operator"))
        self.assertGreater(rebound.database_xid, stale)
        self.assertEqual(self.issue(leg)["acknowledged"]["by"], "rf_operator")

    def test_ambiguous_json_is_refused(self):
        leg = self.failed()
        issue = self.issue(leg)
        self.client.force_login(self.operator)
        url = reverse("aircheck:manual-acknowledge")
        for body in ('{"leg":"nope","leg":"%s","revision":"%s"}' % (issue["leg"], issue["revision"]),
                     '{"leg":"%s","revision":"%s","revision":"%s"}' % (issue["leg"], "0" * 64, issue["revision"]),
                     '{"leg":"%s","leg":"%s","revision":"%s"}' % (issue["leg"], issue["leg"], issue["revision"])):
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
