"""2.1-B Release B: the Recordings workspace, rule API, cancellation, Console
confirmation, Schedule marks, Monitoring summary and file playback.

Authority is the existing vocabulary: ``aircheck.control`` reads the workspace
and cancels; rule changes need ``schedule.edit`` as well. Remote DJ gains nothing.
"""
import hashlib
import os
import tempfile
from datetime import time, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import DatabaseError
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from aircheck.manual import protocol
from aircheck.models import (ManualAircheckConfig, ManualRecording, ManualRecordingLeg, RecordingCoverage,
                             RecordingOccurrence, RecordingRule)
from aircheck.scheduling import publication
from aircheck.scheduling.resolve import occurrence_id
from aircheck.scheduling.timeline import station_zone
from aircheck.scheduling.views import CANCEL_CONFIRMATION
from aircheck.tests.scheduled_recording_support import ProgramFixture
from authz.models import Capability, GroupRole, Role, RoleCapability
from library.models import GroupAccess

User = get_user_model()
PREFIXES = "/recording/\n/api/recording/\n/api/aircheck/\n/monitoring/\n/schedule/\n/api/schedule/"


def quiet_close(response):
    """Close a streamed file without request_finished closing the test's DB connection."""
    with patch("django.http.response.signals.request_finished.send"):
        response.close()


def member(name, *capabilities, prefixes=PREFIXES):
    user = User.objects.create_user(name)
    group = Group.objects.create(name=f"{name} group")
    GroupAccess.objects.create(group=group, allowed_prefixes=prefixes, allowed_exact="/")
    role = Role.objects.create(name=f"{name} role")
    for slug in capabilities:
        RoleCapability.objects.create(role=role, capability=Capability.objects.get(slug=slug))
    GroupRole.objects.create(group=group, role=role)
    user.groups.add(group)
    return user


class Fixture(ProgramFixture):
    def setUp(self):
        super().setUp()
        secure = override_settings(SECURE_SSL_REDIRECT=False)
        secure.enable()
        self.addCleanup(secure.disable)
        self.viewer = member("rec_viewer", "aircheck.control")
        self.editor = member("rec_editor", "aircheck.control", "schedule.edit")
        self.scheduler_only = member("rec_scheduler", "schedule.edit")
        # Corrections D7: the explicit station override (Station Administrator's aircheck.stop_any).
        self.station_admin = member("rec_station_admin", "aircheck.control", "aircheck.stop_any")
        self.nobody = member("rec_nobody")
        remote = Group.objects.filter(name="remote_dj").first()
        self.remote = User.objects.create_user("rec_remote")
        if remote:
            self.remote.groups.add(remote)
        ManualAircheckConfig.objects.bulk_create([ManualAircheckConfig(pk=1, enabled=True)])

    def post(self, url, body):
        return self.client.post(url, body, content_type="application/json")

    def occurrence(self, state="active", label="Morning Show", start=None, minutes=60, **fields):
        start = start or timezone.now() - timedelta(minutes=10)
        key = f"run|rotation:{self.morning.pk}|{start.isoformat()}|{uuid4().hex[:6]}"
        return RecordingOccurrence.objects.create(
            id=occurrence_id(key), key=key, mode="program", content_kind="rotation", content_id=self.morning.pk,
            label=label, nominal_start=start, nominal_end=start + timedelta(minutes=minutes), state=state, **fields)

    def recording(self, authority, *, open_=True, directory=None):
        root_id, leg_id = uuid4(), uuid4()
        applied = {"destination": {"path": directory}} if directory else {}
        root = ManualRecording.objects.create(id=root_id, open=open_, requested_at=timezone.now(), applied=applied,
                                              authority=authority, name="rec", current_leg_id=leg_id, owner=uuid4())
        leg = ManualRecordingLeg.objects.create(id=leg_id, recording=root, ordinal=1, started_at=timezone.now(),
                                                owner=root.owner, manifest={})
        return root, leg

    def cover(self, occurrence, root, role="opened"):
        return RecordingCoverage.objects.create(occurrence=occurrence, recording=root, role=role,
                                                begun_at=timezone.now())


class WorkspaceAccessTests(Fixture, TestCase):
    def test_workspace_needs_aircheck_control_and_shows_editing_only_to_schedule_editors(self):
        url = reverse("aircheck:recording")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        for user in (self.nobody, self.scheduler_only, self.remote):
            self.client.force_login(user)
            with self.subTest(user=user.username):
                self.assertIn(self.client.get(url).status_code, (302, 403))
        self.client.force_login(self.viewer)
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'data-can-edit="false"')
        self.assertNotContains(page, 'id="ruleForm"')
        self.assertContains(page, CANCEL_CONFIRMATION)
        self.client.force_login(self.editor)
        page = self.client.get(url)
        self.assertContains(page, 'data-can-edit="true"')
        self.assertContains(page, 'id="ruleForm"')

    def test_api_reads_need_aircheck_control(self):
        for name in ("aircheck:recording-overview", "aircheck:recording-rules"):
            self.assertIn(self.client.get(reverse(name)).status_code, (302, 401))   # middleware or view
            for user in (self.nobody, self.scheduler_only):
                self.client.force_login(user)
                self.assertIn(self.client.get(reverse(name)).status_code, (302, 403))
            self.client.force_login(self.viewer)
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)
            self.client.logout()

    def test_staff_keep_full_access(self):
        self.client.force_login(User.objects.create_user("rec_staff", is_staff=True))
        self.assertEqual(self.client.get(reverse("aircheck:recording")).status_code, 200)
        created = self.post(reverse("aircheck:recording-rules"), {"kind": "rotation", "rotation": self.music.pk})
        self.assertEqual(created.status_code, 201)


class RuleApiTests(Fixture, TestCase):
    def test_rule_changes_need_both_capabilities(self):
        url = reverse("aircheck:recording-rules")
        body = {"kind": "weekly", "weekday": 0, "start_minute": 360, "mode": "program"}
        for user in (self.viewer, self.scheduler_only, self.nobody, self.remote):
            self.client.force_login(user)
            with self.subTest(user=user.username):
                self.assertIn(self.post(url, body).status_code, (302, 403))
        self.assertFalse(RecordingRule.objects.exists())
        self.client.force_login(self.editor)
        created = self.post(url, body)
        self.assertEqual(created.status_code, 201, created.content)
        rule = created.json()["rule"]
        self.assertEqual((rule["level"], rule["description"]), ("explicit", "Record the program at 6:00 AM every Monday"))
        self.assertEqual(RecordingRule.objects.get().created_by, self.editor)

    def test_every_scope_exceptions_validation_update_and_delete(self):
        self.client.force_login(self.editor)
        url = reverse("aircheck:recording-rules")
        made = {}
        for kind, body in {"occurrence": {"date": "2027-01-11", "start_minute": 360},
                           "weekly": {"weekday": 0, "start_minute": 360},
                           "rotation": {"rotation": self.morning.pk}, "playlist": {"playlist": self.special.pk},
                           "clock": {"mode": "clock", "clock_start": "23:00", "clock_end": "01:00", "weekdays": [4]}}.items():
            response = self.post(url, {"kind": kind, **body})
            self.assertEqual(response.status_code, 201, (kind, response.content))
            made[kind] = response.json()["rule"]
        self.assertEqual(made["rotation"]["level"], "recurring")
        skip = self.post(url, {"kind": "date", "action": "skip", "date": "2027-01-18", "parent": made["rotation"]["id"]})
        self.assertEqual(skip.status_code, 201, skip.content)
        position = self.post(url, {"kind": "weekly", "action": "skip", "weekday": 2, "start_minute": 360,
                                   "parent": made["rotation"]["id"]})
        self.assertEqual(position.status_code, 201, position.content)
        for bad in ({"kind": "weekly", "weekday": 0}, {"kind": "rotation", "rotation": 999999},
                    {"kind": "clock", "clock_start": "01:00", "clock_end": "02:00", "weekdays": [1]},
                    {"kind": "date", "date": "2027-01-11"}, {"kind": "weekly", "weekday": "0", "start_minute": 1},
                    {"kind": "nonsense"}):
            with self.subTest(bad=bad):
                response = self.post(url, bad)
                self.assertEqual(response.status_code, 400)
                self.assertIn("error", response.json())
        detail = reverse("aircheck:recording-rule", args=[made["weekly"]["id"]])
        updated = self.post(detail, {"enabled": False, "mode": "clock", "library": "off"})
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual((updated.json()["rule"]["enabled"], updated.json()["rule"]["library"]), (False, "off"))
        self.assertEqual(self.post(detail, {"library": "maybe"}).status_code, 400)
        rotation = reverse("aircheck:recording-rule", args=[made["rotation"]["id"]])
        self.assertEqual(self.client.delete(rotation).status_code, 200)
        self.assertFalse(RecordingRule.objects.filter(parent_id=made["rotation"]["id"]).exists())  # exceptions go too
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.delete(detail).status_code, 403)


class OverviewAndCancelTests(Fixture, TestCase):
    def setUp(self):
        super().setUp()
        self.week({6: self.morning, 7: self.music})
        self.rotation_rule = self.rule("rotation", rotation=self.morning)

    def test_upcoming_shows_seven_days_with_rule_level_and_exclusions(self):
        today = timezone.now().astimezone(station_zone()).date()
        skip = self.rule("date", action="skip", date=today + timedelta(days=2), parent=self.rotation_rule)
        self.client.force_login(self.viewer)
        data = self.client.get(reverse("aircheck:recording-overview")).json()
        self.assertIsNone(data["upcoming_problem"])
        # Release D (D4): generated names carry each airing's date.
        morning = [u for u in data["upcoming"] if u["label"].startswith("Morning Show - ")]
        self.assertGreaterEqual(len(morning), 6)
        excluded = [u for u in morning if u["state"] == "excluded"]
        self.assertEqual(len(excluded), 1)
        self.assertEqual(excluded[0]["excluded_by"], [skip.pk])
        scheduled = [u for u in morning if u["state"] == "scheduled"]
        self.assertTrue(all(u["rule"]["level"] == "recurring" and u["mode"] == "program" for u in scheduled))
        self.assertFalse(any(u["label"] == "Music" for u in data["upcoming"]))
        self.assertEqual([r["id"] for r in data["rules"]], sorted([self.rotation_rule.pk, skip.pk],
                                                                  key=lambda pk: pk != self.rotation_rule.pk))

    def test_cancelling_one_upcoming_occurrence_suppresses_only_that_one(self):
        # Corrections D7: an upcoming occurrence is cancelled by a rule editor (a viewer is refused: D7 tests).
        self.client.force_login(self.editor)
        upcoming = [u for u in self.client.get(reverse("aircheck:recording-overview")).json()["upcoming"]
                    if u["state"] == "scheduled"]
        target = upcoming[1]
        response = self.post(reverse("aircheck:recording-cancel"), {"key": target["key"]})
        self.assertEqual(response.status_code, 200, response.content)
        row = RecordingOccurrence.objects.get(key=target["key"])
        self.assertEqual((row.state, row.cancelled_by, row.outcome["reason"]),
                         ("cancelled", self.editor, "operator_cancelled"))
        after = {u["key"]: u["state"] for u in self.client.get(reverse("aircheck:recording-overview")).json()["upcoming"]}
        self.assertEqual(after[target["key"]], "cancelled")
        self.assertEqual(sum(1 for key, state in after.items() if state == "scheduled"), len(upcoming) - 1)
        self.assertTrue(RecordingRule.objects.filter(pk=self.rotation_rule.pk, enabled=True).exists())
        self.assertEqual(self.post(reverse("aircheck:recording-cancel"), {"key": target["key"]}).status_code, 409)
        self.assertEqual(self.post(reverse("aircheck:recording-cancel"), {"key": "run|nothing"}).status_code, 404)

    def test_cancel_requires_aircheck_control(self):
        for user in (self.nobody, self.scheduler_only, self.remote):
            self.client.force_login(user)
            self.assertIn(self.post(reverse("aircheck:recording-cancel"), {"key": "x"}).status_code, (302, 403))

    def test_cancelling_an_active_occurrence_stops_its_scheduled_recording_but_never_a_manual_one(self):
        occurrence = self.occurrence()
        root, _ = self.recording(protocol.scheduler_actor(occurrence.pk))
        self.cover(occurrence, root)
        # Corrections D7: an occurrence being recorded is cancelled only with the station override, against a
        # recorder speaking this release's command contract.
        self.client.force_login(self.station_admin)
        self.enterContext(patch("aircheck.manual.views.recorder_compatible", return_value=True))
        with patch("aircheck.manual.protocol.request", side_effect=lambda message, **_: {
                "command_id": protocol.authenticate(message)["command_id"], "accepted": True}) as send:
            response = self.post(reverse("aircheck:recording-cancel"), {"key": occurrence.key})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(protocol.authenticate(send.call_args.args[0])["action"], "stop")
        self.assertEqual(RecordingOccurrence.objects.get(pk=occurrence.pk).state, "cancelled")

        ManualRecording.objects.filter(pk=root.pk).update(open=False)
        other = self.occurrence(label="Talk Hour")
        manual, _ = self.recording(protocol.actor_for(self.editor))
        self.cover(other, manual, role="manual")
        with patch("aircheck.manual.protocol.request") as send:
            self.assertEqual(self.post(reverse("aircheck:recording-cancel"), {"key": other.key}).status_code, 200)
        send.assert_not_called()                                      # the operator's manual recording continues
        self.assertEqual(RecordingOccurrence.objects.get(pk=other.pk).state, "cancelled")

    def test_cancelling_one_of_two_occurrences_on_a_combined_recording_keeps_recording(self):
        first, second = self.occurrence(label="First"), self.occurrence(label="Second")
        root, _ = self.recording(protocol.scheduler_actor(first.pk))
        self.cover(first, root)
        self.cover(second, root, role="associated")
        self.client.force_login(self.station_admin)                   # D7: recorded occurrences need override
        self.enterContext(patch("aircheck.manual.views.recorder_compatible", return_value=True))
        with patch("aircheck.manual.protocol.request") as send:
            self.assertEqual(self.post(reverse("aircheck:recording-cancel"), {"key": first.key}).status_code, 200)
        send.assert_not_called()
        self.assertEqual(RecordingOccurrence.objects.get(pk=second.pk).state, "active")
        self.assertEqual(RecordingCoverage.objects.get(occurrence=first).end_reason, "operator_cancelled")


class ConsoleConfirmationTests(Fixture, TestCase):
    def test_stopping_a_scheduled_recording_needs_the_exact_confirmation(self):
        occurrence = self.occurrence()
        root, leg = self.recording(protocol.scheduler_actor(occurrence.pk))
        self.cover(occurrence, root)
        # Corrections D7: stopping a scheduler-owned recording needs the station override (and then, as before,
        # the exact confirmation); an ordinary operator is refused (D7 tests).
        self.client.force_login(self.station_admin)
        self.enterContext(patch("aircheck.manual.views.recorder_compatible", return_value=True))
        url = reverse("aircheck:manual-command")
        with patch("aircheck.manual.protocol.request") as send:
            refused = self.post(url, {"action": "stop", "command_id": str(uuid4()), "recording_id": str(leg.pk)})
        send.assert_not_called()
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()["confirm"], "A scheduled recording is in progress! Cancel anyway?")
        self.assertEqual(refused.json()["occurrences"], ["Morning Show"])
        self.assertEqual(RecordingOccurrence.objects.get(pk=occurrence.pk).state, "active")
        self.assertEqual(self.post(url, {"action": "stop", "command_id": str(uuid4()), "recording_id": str(root.pk),
                                         "cancel_scheduled": "yes"}).status_code, 400)
        command_id = str(uuid4())
        with patch("aircheck.manual.protocol.request", return_value={"command_id": command_id, "accepted": True}) as send:
            accepted = self.post(url, {"action": "stop", "command_id": command_id, "recording_id": str(root.pk),
                                       "cancel_scheduled": True})
        self.assertEqual(accepted.status_code, 200)
        send.assert_called_once()
        row = RecordingOccurrence.objects.get(pk=occurrence.pk)
        self.assertEqual((row.state, row.outcome["reason"]), ("cancelled", "operator_stopped_recording"))

    def test_a_manual_recording_stops_without_any_confirmation(self):
        root, _ = self.recording(protocol.actor_for(self.viewer))
        # Corrections D7: the program this manual recording carried has ended. While scheduled coverage is live
        # its owner's Stop is refused instead (D7 tests).
        self.cover(self.occurrence(), root, role="manual")
        RecordingCoverage.objects.filter(recording=root).update(ended_at=timezone.now(), end_reason="ended")
        self.client.force_login(self.viewer)
        command_id = str(uuid4())
        with patch("aircheck.manual.protocol.request", return_value={"command_id": command_id, "accepted": True}):
            response = self.post(reverse("aircheck:manual-command"),
                                 {"action": "stop", "command_id": command_id, "recording_id": str(root.pk)})
        self.assertEqual(response.status_code, 200)

    def test_manual_stop_still_reaches_recorder_when_lookup_fails(self):
        # Corrections D7: the viewer's own recording (another account's is refused before any lookup).
        root, _ = self.recording(protocol.actor_for(self.viewer))
        self.client.force_login(self.viewer)
        command_id = str(uuid4())
        with patch("aircheck.scheduling.views.scheduled_hold", side_effect=DatabaseError("isolated lookup failure")), \
                patch("aircheck.manual.protocol.request", return_value={"command_id": command_id, "accepted": True}) as send:
            response = self.post(reverse("aircheck:manual-command"),
                                 {"action": "stop", "command_id": command_id, "recording_id": str(root.pk)})
        self.assertEqual((response.status_code, send.call_count), (200, 1))

    def test_scheduler_lookup_failure_does_not_bypass_scheduled_stop_confirmation(self):
        occurrence = self.occurrence()
        root, _ = self.recording(protocol.scheduler_actor(occurrence.pk))
        self.client.force_login(self.viewer)
        with patch("aircheck.scheduling.views.scheduled_hold", side_effect=DatabaseError), \
                patch("aircheck.manual.protocol.request") as send:
            response = self.post(reverse("aircheck:manual-command"),
                                 {"action": "stop", "command_id": str(uuid4()), "recording_id": str(root.pk)})
        self.assertEqual(response.status_code, 503)
        send.assert_not_called()
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "active")

    def test_unlinked_scheduled_start_still_needs_stop_confirmation(self):
        occurrence = self.occurrence()
        root, _ = self.recording(protocol.scheduler_actor(occurrence.pk))
        self.client.force_login(self.station_admin)                   # D7: only an override may stop it
        with patch("aircheck.manual.protocol.request") as send:
            response = self.post(reverse("aircheck:manual-command"),
                                 {"action": "stop", "command_id": str(uuid4()), "recording_id": str(root.pk)})
        self.assertEqual(response.status_code, 409)
        send.assert_not_called()

    def test_status_names_the_scheduled_occurrences_being_recorded(self):
        occurrence = self.occurrence()
        root, _ = self.recording(protocol.scheduler_actor(occurrence.pk))
        self.cover(occurrence, root)
        self.client.force_login(self.viewer)
        with patch("aircheck.manual.protocol.request", return_value={"namespace": "manual-aircheck", "state": "recording",
                                                                    "scheduler": {"ticks": 4, "fault": None}}):
            data = self.client.get(reverse("aircheck:manual-status")).json()
        self.assertEqual(data["scheduled"], [{"label": "Morning Show", "role": "opened", "mode": "program",
                                              "recording_id": str(root.pk)}])
        self.assertEqual(data["scheduler"]["ticks"], 4)


class MonitoringAndMarksTests(Fixture, TestCase):
    def test_monitoring_summarises_recent_problems_once(self):
        self.occurrence(state="missed", label="Overnight", start=timezone.now() - timedelta(hours=3),
                        outcome={"reason": "not_recorded"})
        self.occurrence(state="partial", label="Morning Show", start=timezone.now() - timedelta(hours=2))
        self.occurrence(state="missed", label="Old", start=timezone.now() - timedelta(days=3))
        self.occurrence(state="completed", label="Fine", start=timezone.now() - timedelta(hours=1))
        self.client.force_login(self.viewer)
        with patch("aircheck.manual.protocol.request", side_effect=OSError):
            data = self.client.get(reverse("monitoring:manual-aircheck-status")).json()
        attention = data["scheduled_attention"]
        self.assertEqual((attention["missed"], attention["partial"], attention["failed"]), (1, 1, 0))
        self.assertEqual(attention["latest"]["label"], "Morning Show")
        with patch("aircheck.manual.protocol.request", side_effect=OSError):
            self.assertNotIn("scheduled_attention", self.client.get(reverse("aircheck:manual-status")).json())

    def test_schedule_marks_follow_aircheck_control(self):
        self.rule("weekly", weekday=0, start_minute=360)
        self.rule("clock", mode="clock", clock_start=time(1), clock_end=time(2), weekdays=[1])
        url = reverse("aircheck:recording-schedule-marks")
        self.assertIn(self.client.get(url).status_code, (302, 401))
        self.client.force_login(self.scheduler_only)
        self.assertIn(self.client.get(url).status_code, (200, 302, 403))
        if self.client.get(url).status_code == 200:
            self.assertEqual(self.client.get(url).json(), {"visible": False, "rules": [], "can_edit": False})
        self.client.force_login(self.viewer)
        data = self.client.get(url).json()
        self.assertEqual((data["visible"], data["can_edit"], [r["kind"] for r in data["rules"]]), (True, False, ["weekly"]))
        self.client.force_login(self.editor)
        self.assertTrue(self.client.get(url).json()["can_edit"])

    def test_schedule_page_loads_the_cassette(self):
        self.client.force_login(self.editor)
        page = self.client.get(reverse("library:schedule"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'id="recordingScheduleConfig"')
        self.assertContains(page, "aircheck/schedule_recording.js")


class PublicationTests(Fixture, TestCase):
    def test_published_file_plays_for_operators_only_and_refuses_links(self):
        with tempfile.TemporaryDirectory() as directory:
            root, leg = self.recording("operator:1", open_=False, directory=directory)
            with open(os.path.join(directory, "Morning-Show-2027-01-11.m4a"), "wb") as handle:
                handle.write(b"audio-bytes")
            # Corrections D5.4: a publication records the identity it was verified with (finalize.prepare).
            info = os.stat(os.path.join(directory, "Morning-Show-2027-01-11.m4a"))
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(state="published", publication={
                "name": "Morning-Show-2027-01-11.m4a", "inode": info.st_ino, "bytes": info.st_size,
                "sha256": hashlib.sha256(b"audio-bytes").hexdigest()})
            url = reverse("aircheck:recording-file", args=[leg.pk])
            self.client.force_login(self.nobody)
            self.assertIn(self.client.get(url).status_code, (302, 403))
            self.client.force_login(self.viewer)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"".join(response.streaming_content), b"audio-bytes")
            quiet_close(response)
            download = self.client.get(url, {"download": "1"})
            self.assertIn("attachment", download["Content-Disposition"])
            quiet_close(download)
            os.symlink("/etc/hostname", os.path.join(directory, "linked.m4a"))
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication={"name": "linked.m4a"})
            self.assertEqual(self.client.get(url).status_code, 404)
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication={"name": "../escape.m4a"})
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_manual_association_keeps_the_root_library_preference(self):
        occurrence = self.occurrence(state="completed")
        RecordingOccurrence.objects.filter(pk=occurrence.pk).update(library="off")
        root, _ = self.recording("user:7")
        self.cover(occurrence, root, role="manual")
        ManualRecording.objects.filter(pk=root.pk).update(applied={"register_library": True})
        root.refresh_from_db()
        self.assertTrue(publication.register_library(root))

    def test_rule_library_preference_overrides_the_station_setting(self):
        occurrence = self.occurrence(state="completed")
        root, _ = self.recording(protocol.scheduler_actor(occurrence.pk))
        ManualRecording.objects.filter(pk=root.pk).update(applied={"register_library": True})
        root.refresh_from_db()
        self.assertTrue(publication.register_library(root))          # inherit before coverage is linked
        self.cover(occurrence, root)
        for preference, expected in (("inherit", True), ("off", False), ("on", True)):
            RecordingOccurrence.objects.filter(pk=occurrence.pk).update(library=preference)
            self.assertIs(publication.register_library(root), expected)
        ManualRecording.objects.filter(pk=root.pk).update(applied={"register_library": False})
        root.refresh_from_db()
        self.assertTrue(publication.register_library(root))
