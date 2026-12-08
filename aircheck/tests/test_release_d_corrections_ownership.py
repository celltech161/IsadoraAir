"""2.1-B Release D corrections (D7): Aircheck recording ownership, the station override and the shared cassette.

Ownership is ManualRecording.authority (the initiating account), never ManualRecording.owner (the recorder runtime
instance). Django authorizes every Stop/Cancel before any occurrence change or recorder command; the recorder
decides again inside its serialized authority before any witness, cut or commit.

Web cases sign real commands and hand them to a fake recorder that authenticates them exactly as the control
socket does. Recorder cases drive the real recorder and its PostgreSQL authority (guarded runner only).
"""
import threading
import time
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Group
from django.db import OperationalError, connections
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from aircheck.manual import capture, protocol
from aircheck.manual import config as manual_config
from aircheck.manual.authority import CONTROL_REFUSALS, Authority, control_refusal, write_authority
from aircheck.manual.recorder import CommandConflict
from aircheck.manual.views import UPDATE_PENDING
from aircheck.models import ManualCommandReceipt, ManualRecording, RecordingCoverage, RecordingOccurrence
from aircheck.tests.test_scheduled_recording_coordinator import Harness
from aircheck.tests.test_scheduled_recording_views import Fixture, member
from authz.models import Capability, GroupRole, Role, RoleCapability
from library.models import GroupAccess
from monitoring.models import SystemEvent

OLD_RECORDER_REFUSAL = "Invalid authenticated recording request."   # what an earlier recorder answers


class FakeRecorder:
    """Authenticates each signed command exactly as the control socket does; records what reached it."""

    def __init__(self, contract=protocol.COMMAND_CONTRACT, state="recording"):
        self.contract, self.state, self.sent = contract, state, []
        self.intent = None

    def __call__(self, message, timeout=None, address=None):
        if message == {"action": "status"}:
            reply = {"namespace": "manual-aircheck", "state": self.state, "ready": self.intent is None,
                     "durable": {"intent": {"id": self.intent, "state": "recording"} if self.intent else None}}
            if self.contract:
                reply["command_contract"] = self.contract
            return reply
        if not self.contract:
            return {"accepted": False, "reason": OLD_RECORDER_REFUSAL}
        payload = protocol.authenticate(message)
        self.sent.append(payload)
        return {"command_id": payload["command_id"], "accepted": True,
                "recording_id": payload.get("recording_id") or str(uuid4())}


class WebFixture(Fixture):
    def setUp(self):
        super().setUp()
        self.recorder = FakeRecorder()
        self.enterContext(patch("aircheck.manual.protocol.request", self.recorder))
        self.other = member("rec_other", "aircheck.control")

    def stop(self, root, user=None, **fields):
        if user is not None:
            self.client.force_login(user)
        body = {"action": "stop", "command_id": str(uuid4()), "recording_id": str(root.pk), **fields}
        return self.post(reverse("aircheck:manual-command"), body)

    def start(self, user):
        self.client.force_login(user)
        return self.post(reverse("aircheck:manual-command"), {"action": "start", "command_id": str(uuid4())})

    def audits(self):
        return list(SystemEvent.objects.filter(category="authz", title__icontains="override").values_list("detail",
                                                                                                         flat=True))

    def assert_refused(self, response, reason, status=403):
        self.assertEqual(response.status_code, status, response.content)
        body = response.json()
        self.assertEqual(body["reason"], reason)
        self.assertEqual(body["message"], CONTROL_REFUSALS[reason])
        self.assertEqual(self.recorder.sent, [])


class RemoteDjCassetteTests(WebFixture, TestCase):
    """Remote DJ talent with aircheck.control through an ordinary (single-member) group."""

    def talent(self, name="rec_talent", *, capability=True, routes=True):
        user = member(name, *(("aircheck.control",) if capability else ()),
                      prefixes="/api/aircheck/" if routes else "/recording/")
        user.groups.add(Group.objects.get(name="remote_dj"))
        return user

    def page(self, user):
        self.client.force_login(user)
        return self.client.get("/remote-dj/").content.decode()

    def test_authorized_remote_dj_starts_and_stops_their_own_recording(self):
        talent = self.talent()
        self.assertIn('id="manualAircheckBtn"', self.page(talent))
        started = self.start(talent)
        self.assertEqual(started.status_code, 200, started.content)
        sent = self.recorder.sent.pop()
        self.assertEqual((sent["action"], sent["actor"], sent["scope"], sent["contract"]),
                         ("start", protocol.actor_for(talent), "own", protocol.COMMAND_CONTRACT))
        root, _ = self.recording(protocol.actor_for(talent))
        self.assertEqual(self.stop(root, talent).status_code, 200)
        self.assertEqual((self.recorder.sent[-1]["scope"], self.recorder.sent[-1]["recording_id"]), ("own", str(root.pk)))

    def test_missing_capability_or_routes_gives_no_control_and_no_command(self):
        User = type(self.viewer)
        remote_host = User.objects.create_user("rec_plain_remote")
        remote_host.groups.add(Group.objects.get(name="remote_dj"))        # every Remote DJ is NOT given Aircheck
        for user in (remote_host, self.talent("rec_nocap", capability=False), self.talent("rec_noroute", routes=False)):
            with self.subTest(user=user.username):
                self.assertNotIn('id="manualAircheckBtn"', self.page(user))
                self.assertIn(self.start(user).status_code, (302, 403))
        self.assertEqual(self.recorder.sent, [])

    def test_revoking_the_capability_or_the_route_takes_effect_at_once(self):
        talent = self.talent()
        root, _ = self.recording(protocol.actor_for(talent))
        GroupRole.objects.filter(group__name="rec_talent group").delete()
        self.assertEqual(self.stop(root, talent).status_code, 403)
        ManualRecording.objects.filter(pk=root.pk).update(open=False)          # one open intent at a time
        talent2 = self.talent("rec_talent2")
        root2, _ = self.recording(protocol.actor_for(talent2))
        GroupAccess.objects.filter(group__name="rec_talent2 group").update(allowed_prefixes="/recording/")
        self.assertIn(self.stop(root2, talent2).status_code, (302, 403))
        self.assertEqual(self.recorder.sent, [])

    def test_reconnect_logout_and_login_keep_ownership_with_the_account(self):
        talent = self.talent()
        root, _ = self.recording(protocol.actor_for(talent))
        self.client.logout()
        self.client.force_login(self.other)                              # a different account in the same browser
        self.assert_refused(self.stop(root), "another_users_recording")
        self.client.logout()
        self.assertEqual(self.stop(root, talent).status_code, 200)        # the same account again
        self.assertEqual(self.recorder.sent[-1]["actor"], protocol.actor_for(talent))


class OrdinaryControlTests(WebFixture, TestCase):
    def test_ordinary_users_cannot_stop_another_scheduler_or_unknown_recording(self):
        occurrence = self.occurrence()
        deleted = member("rec_departed", "aircheck.control")
        departed = protocol.actor_for(deleted)
        deleted.delete()
        cases = (("another_users_recording", protocol.actor_for(self.other)),
                 ("another_users_recording", departed),                      # deleted or unavailable owner
                 ("scheduled_recording", protocol.scheduler_actor(occurrence.pk)),
                 ("unknown_recording_owner", "local-service-account"),
                 ("unknown_recording_owner", ""))
        for reason, authority in cases:
            with self.subTest(authority=authority):
                root, _ = self.recording(authority)
                if reason == "scheduled_recording":
                    self.cover(occurrence, root)
                self.assert_refused(self.stop(root, self.viewer), reason)
                ManualRecording.objects.filter(pk=root.pk).update(open=False)
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "active")
        self.assertEqual(self.audits(), [])

    def test_owner_cannot_stop_while_carrying_scheduled_coverage(self):
        root, _ = self.recording(protocol.actor_for(self.viewer))
        occurrence = self.occurrence()
        self.cover(occurrence, root, role="manual")
        self.assert_refused(self.stop(root, self.viewer, cancel_scheduled=True), "scheduled_coverage_active")
        self.assertEqual(CONTROL_REFUSALS["scheduled_coverage_active"],
                         "Your recording is carrying scheduled program coverage. Stopping is currently unavailable.")
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "active")

    def test_staff_without_an_explicit_role_have_no_override(self):
        staff = type(self.viewer).objects.create_user("rec_staff", is_staff=True)
        root, _ = self.recording(protocol.actor_for(self.other))
        self.assert_refused(self.stop(root, staff), "another_users_recording")
        role = Role.objects.create(name="staff override")
        RoleCapability.objects.create(role=role, capability=Capability.objects.get(slug="aircheck.stop_any"))
        group = Group.objects.create(name="staff override group")
        GroupRole.objects.create(group=group, role=role)
        staff.groups.add(group)
        self.assertEqual(self.stop(root, staff).status_code, 409)         # now an explicit override (confirm)

    def test_schedule_editors_and_microphone_holders_get_no_override(self):
        root, _ = self.recording(protocol.actor_for(self.other))
        mic = member("rec_mic", "aircheck.control", "remote_dj.emergency_mute", "remote_dj.force_disconnect")
        for user in (self.editor, mic):
            with self.subTest(user=user.username):
                self.assert_refused(self.stop(root, user), "another_users_recording")

    def test_browser_cannot_supply_an_identity_or_scope(self):
        root, _ = self.recording(protocol.actor_for(self.other))
        for extra in ({"actor": protocol.actor_for(self.viewer)}, {"scope": "override"}, {"owner": "x"}):
            with self.subTest(extra=extra):
                self.assertEqual(self.stop(root, self.viewer, **extra).status_code, 400)
        self.assertEqual(self.recorder.sent, [])

    def test_stale_target_reaches_the_recorder_only_as_the_users_own_scope(self):
        root, _ = self.recording(protocol.actor_for(self.other), open_=False)      # an old, finished root
        self.assertEqual(self.stop(root, self.viewer).status_code, 200)
        self.assertEqual(self.recorder.sent[-1]["scope"], "own")         # the recorder answers "not active"

    def test_a_completed_stop_is_answered_from_its_receipt_and_never_reissued(self):
        root, _ = self.recording(protocol.actor_for(self.viewer), open_=False)   # that Stop closed it
        command_id = str(uuid4())
        stored = {"accepted": True, "recording_id": str(root.pk), "command_id": command_id}
        ManualCommandReceipt.objects.create(id=command_id, action="stop", target=root.pk,
                                            authority=protocol.actor_for(self.viewer), requested={}, response=stored)
        newer, _ = self.recording(protocol.actor_for(self.viewer))
        self.client.force_login(self.viewer)
        replay = self.post(reverse("aircheck:manual-command"),
                           {"action": "stop", "command_id": command_id, "recording_id": str(root.pk)})
        self.assertEqual(replay.json(), stored)
        self.assertEqual(self.recorder.sent, [])
        self.assertTrue(ManualRecording.objects.get(pk=newer.pk).open)
        # The same ID for another action is the recorder's conflict, never this receipt.
        start_id = str(uuid4())
        ManualCommandReceipt.objects.create(id=start_id, action="start", target=None,
                                            authority=protocol.actor_for(self.viewer), requested={}, response=stored)
        self.post(reverse("aircheck:manual-command"), {"action": "stop", "command_id": start_id,
                                                        "recording_id": str(newer.pk)})
        self.assertEqual(self.recorder.sent[-1]["command_id"], start_id)

    def test_database_uncertainty_refuses_before_any_command_or_mutation(self):
        root, _ = self.recording(protocol.scheduler_actor(self.occurrence().pk))
        with patch("aircheck.manual.authority.control_refusal", side_effect=OperationalError("isolated")):
            response = self.stop(root, self.station_admin)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.recorder.sent, [])


class OverrideTests(WebFixture, TestCase):
    def station_administrator(self):
        """An account bound to the seeded Station Administrator role (authz 0011 adds aircheck.stop_any)."""
        user = member("rec_station", "aircheck.control")
        group = Group.objects.create(name="rec_station administrators")
        GroupRole.objects.create(group=group, role=Role.objects.get(name="Station Administrator"))
        user.groups.add(group)
        return user

    def test_station_administrator_override_is_confirmed_audited_and_signed_as_override(self):
        admin_user = self.station_administrator()
        root, _ = self.recording(protocol.actor_for(self.other))
        unconfirmed = self.stop(root, admin_user)
        self.assertEqual(unconfirmed.status_code, 409)
        self.assertEqual((unconfirmed.json()["reason"], unconfirmed.json()["confirm"]),
                         ("override_confirm", "This recording was started by another user. Stop it with station "
                                              "override?"))
        self.assertEqual((self.recorder.sent, self.audits()), ([], []))
        confirmed = self.stop(root, admin_user, cancel_scheduled=True, reason="Talent left the studio")
        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        self.assertEqual((self.recorder.sent[-1]["scope"], self.recorder.sent[-1]["actor"]),
                         ("override", protocol.actor_for(admin_user)))
        [audit] = self.audits()
        self.assertEqual({k: audit[k] for k in ("user_id", "mode", "action", "root", "overrode", "reason")},
                         {"user_id": admin_user.pk, "mode": "override", "action": "stop", "root": str(root.pk),
                          "overrode": "another_users_recording", "reason": "Talent left the studio"})

    def test_superuser_override_of_a_scheduled_recording_cancels_it_after_confirmation(self):
        su = type(self.viewer).objects.create_superuser("rec_su", "su@example.invalid", "pw")
        occurrence = self.occurrence()
        root, _ = self.recording(protocol.scheduler_actor(occurrence.pk))
        self.cover(occurrence, root)
        self.assertEqual(self.stop(root, su).json()["confirm"], "A scheduled recording is in progress! Cancel anyway?")
        self.assertEqual(self.stop(root, su, cancel_scheduled=True).status_code, 200)
        self.assertEqual(self.recorder.sent[-1]["scope"], "override")
        occurrence.refresh_from_db()
        self.assertEqual((occurrence.state, occurrence.cancelled_by), ("cancelled", su))

    def test_override_of_a_carried_program_does_not_cancel_it(self):
        root, _ = self.recording(protocol.actor_for(self.other))
        occurrence = self.occurrence()
        self.cover(occurrence, root, role="manual")
        reply = self.stop(root, self.station_admin)
        self.assertEqual((reply.json()["reason"], reply.json()["occurrences"]), ("override_confirm", ["Morning Show"]))
        self.assertEqual(self.stop(root, self.station_admin, cancel_scheduled=True).status_code, 200)
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "active")

    def test_an_older_recorder_is_refused_before_any_occurrence_change(self):
        self.recorder.contract = 0
        occurrence = self.occurrence()
        root, _ = self.recording(protocol.scheduler_actor(occurrence.pk))
        self.cover(occurrence, root)
        response = self.stop(root, self.station_admin, cancel_scheduled=True)
        self.assertEqual((response.status_code, response.json()["message"]), (503, UPDATE_PENDING))
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "active")
        self.assertEqual(self.audits(), [])
        # An ordinary own Stop reaches the old recorder, which rejects the new contract fields: shown as pending.
        ManualRecording.objects.filter(pk=root.pk).update(open=False)
        own, _ = self.recording(protocol.actor_for(self.viewer))
        reply = self.stop(own, self.viewer).json()
        self.assertEqual((reply["accepted"], reply["message"]), (False, UPDATE_PENDING))


class OccurrenceCancelTests(WebFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.week({6: self.morning})
        self.rule("rotation", rotation=self.morning)

    def cancel(self, user, key):
        self.client.force_login(user)
        return self.post(reverse("aircheck:recording-cancel"), {"key": key})

    def test_ordinary_operator_cannot_cancel_an_upcoming_occurrence_and_creates_no_row(self):
        self.client.force_login(self.editor)
        upcoming = [u for u in self.client.get(reverse("aircheck:recording-overview")).json()["upcoming"]
                    if u["state"] == "scheduled"][0]
        before = RecordingOccurrence.objects.count()
        response = self.cancel(self.viewer, upcoming["key"])
        self.assertEqual((response.status_code, response.json()["reason"]), (403, "schedule_edit_required"))
        self.assertEqual(RecordingOccurrence.objects.count(), before)
        self.assertEqual(self.cancel(self.editor, upcoming["key"]).status_code, 200)

    def test_a_recorded_occurrence_needs_the_override_and_a_compatible_recorder(self):
        occurrence = self.occurrence()
        root, _ = self.recording(protocol.scheduler_actor(occurrence.pk))
        self.cover(occurrence, root)
        for user in (self.viewer, self.editor):
            with self.subTest(user=user.username):
                response = self.cancel(user, occurrence.key)
                self.assertEqual((response.status_code, response.json()["reason"]), (403, "scheduled_recording"))
        self.recorder.contract = 0
        self.assertEqual(self.cancel(self.station_admin, occurrence.key).status_code, 503)
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "active")
        self.assertEqual(self.recorder.sent, [])
        self.recorder.contract = protocol.COMMAND_CONTRACT
        self.assertEqual(self.cancel(self.station_admin, occurrence.key).status_code, 200)
        self.assertEqual(self.recorder.sent, [])
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "cancelled")
        [audit] = self.audits()
        self.assertEqual((audit["action"], audit["occurrence"], audit["root"]), ("cancel", str(occurrence.pk), str(root.pk)))

    def test_a_start_in_flight_counts_as_begun(self):
        occurrence = self.occurrence(state="active")
        RecordingCoverage.objects.create(occurrence=occurrence, recording=None, role="opened", begun_at=timezone.now())
        response = self.cancel(self.editor, occurrence.key)
        self.assertEqual(response.status_code, 403)
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "active")


class StatusProjectionTests(WebFixture, TestCase):
    def status(self, user):
        self.client.force_login(user)
        return self.client.get(reverse("aircheck:manual-status"))

    def test_per_viewer_eligibility_is_bound_to_the_open_root_without_owner_identity(self):
        root, _ = self.recording(protocol.actor_for(self.other))
        self.recorder.intent = str(root.pk)
        viewer = self.status(self.viewer)
        control = viewer.json()["control"]
        self.assertEqual((control["root"], control["can_stop"], control["override"], control["reason"]),
                         (str(root.pk), False, False, CONTROL_REFUSALS["another_users_recording"]))
        body = viewer.content.decode()
        self.assertNotIn(self.other.username, body)
        self.assertNotIn(protocol.actor_for(self.other), body)
        self.assertEqual(self.status(self.other).json()["control"]["can_stop"], True)
        admin_control = self.status(self.station_admin).json()["control"]
        self.assertEqual((admin_control["can_stop"], admin_control["override"]), (True, True))

    def test_ready_projection_offers_start(self):
        self.recorder.state = "ready"
        control = self.status(self.viewer).json()["control"]
        self.assertEqual((control["can_start"], control["can_stop"], control["root"]), (True, False, None))


class AdminDisableTests(WebFixture, TestCase):
    def test_disabling_aircheck_while_recording_needs_ownership_or_override(self):
        from aircheck.admin import disable_control

        self.assertEqual(disable_control(self.viewer), (None, None))          # nothing open
        root, _ = self.recording(protocol.actor_for(self.other))
        problem, override = disable_control(self.viewer)
        self.assertIn("needs the Aircheck station override", problem)
        self.assertIsNone(override)
        self.assertEqual(disable_control(self.other), (None, None))            # the owner's own recording
        problem, override = disable_control(self.station_admin)
        self.assertIsNone(problem)
        self.assertEqual((override[0].pk, override[1]), (root.pk, "another_users_recording"))


class ProtocolContractTests(TestCase):
    def test_user_commands_carry_the_contract_and_scope_scheduler_commands_do_not(self):
        user = protocol.authenticate(protocol.signed_command("stop", str(uuid4()), str(uuid4()), "user:4"))
        self.assertEqual((user["contract"], user["scope"]), (protocol.COMMAND_CONTRACT, "own"))
        occurrence = uuid4()
        scheduler = protocol.authenticate(protocol.signed_command("stop", str(uuid4()), str(uuid4()),
                                                                  protocol.scheduler_actor(occurrence)))
        self.assertNotIn("contract", scheduler)
        self.assertNotIn("scope", scheduler)

    def test_an_older_web_process_or_tampered_scope_is_incompatible(self):
        signer = protocol.signer()
        base = {"action": "stop", "command_id": str(uuid4()), "recording_id": str(uuid4()), "actor": "user:4"}
        for payload in (base, dict(base, contract=1, scope="own"), dict(base, contract=2, scope="admin"),
                        dict(base, action="start", recording_id=None, contract=2, scope="override"),
                        dict(base, contract=2, scope="own", extra=1)):
            with self.subTest(payload=payload):
                with self.assertRaisesMessage(ValueError, protocol.INCOMPATIBLE):
                    protocol.authenticate({"command": signer.sign_object(payload)})
        with self.assertRaises(ValueError):                      # not a numeric account: never a user command
            protocol.authenticate(protocol.signed_command("stop", str(uuid4()), str(uuid4()), "user:x"))


class RecorderOwnershipTests(Harness):
    """The recorder's own decision, through the exact socket authentication path."""

    A, B = "user:41", "user:42"

    def send(self, action, actor, target=None, *, scope="own", command=None):
        envelope = protocol.signed_command(action, command or str(uuid4()), target, actor, scope=scope)
        payload = protocol.authenticate(envelope)
        return self.r.command(payload["command_id"], payload["action"], payload["recording_id"],
                              actor=payload["actor"], placement=payload.get("placement"), scope=payload.get("scope"))

    def open_root(self, actor=A):
        started = self.send("start", actor)
        self.assertTrue(started["accepted"], started)
        self.advance(2, tick=False)
        return ManualRecording.objects.get(pk=started["recording_id"])

    def assert_untouched(self, root, reply, reason):
        self.assertEqual((reply["accepted"], reply["reason"]), (False, reason), reply)
        self.assertEqual(reply["message"], CONTROL_REFUSALS[reason])
        root.refresh_from_db()
        self.assertTrue(root.open)
        self.assertEqual(root.cancelled, {})                                  # no witness or cancellation
        self.assertTrue(self.r.active and self.r.active.intent_active)        # no PCM cut
        self.assertEqual(ManualCommandReceipt.objects.get(pk=reply["command_id"]).response["reason"], reason)

    def test_owner_other_user_and_override(self):
        self.start_recorder()
        root = self.open_root()
        self.assert_untouched(root, self.send("stop", self.B, str(root.pk)), "another_users_recording")
        self.assert_untouched(root, self.send("cancel", self.B, str(root.current_leg_id)), "another_users_recording")
        overridden = self.send("stop", self.B, str(root.pk), scope="override")
        self.assertTrue(overridden["accepted"], overridden)
        root.refresh_from_db()
        self.assertFalse(root.open)
        self.assertEqual(root.cancelled["control"], {"scope": "override", "overrode": "another_users_recording",
                                                     "root": str(root.pk)})
        self.until(lambda: self.r.active is None)
        mine = self.open_root()
        self.assertTrue(self.send("stop", self.A, str(mine.pk))["accepted"])
        mine.refresh_from_db()
        self.assertEqual(mine.cancelled["control"], {"scope": "own", "overrode": None, "root": str(mine.pk)})

    def test_scheduler_owned_unknown_owner_and_carried_coverage_refuse_an_ordinary_stop(self):
        self.start_recorder()
        root = self.open_root()
        occurrence = RecordingOccurrence.objects.create(
            id=uuid4(), key=f"k-{uuid4().hex}", mode="program", label="Talk", nominal_start=timezone.now(),
            nominal_end=timezone.now(), state="active")
        cov = RecordingCoverage.objects.create(occurrence=occurrence, recording=root, role="manual",
                                               begun_at=timezone.now())
        self.assert_untouched(root, self.send("stop", self.A, str(root.pk)), "scheduled_coverage_active")
        RecordingCoverage.objects.filter(pk=cov.pk).update(ended_at=timezone.now())
        for authority, reason in ((protocol.scheduler_actor(occurrence.pk), "scheduled_recording"),
                                  ("local-service-account", "unknown_recording_owner")):
            with self.subTest(authority=authority):
                ManualRecording.objects.filter(pk=root.pk).update(authority=authority)
                self.assert_untouched(root, self.send("stop", self.A, str(root.pk)), reason)

    def test_runtime_instance_is_not_ownership(self):
        self.start_recorder()
        root = self.open_root()
        decided = control_refusal(root, self.A)
        root.owner = uuid4()                                                  # runtime takeover changes .owner only
        self.assertEqual((decided, control_refusal(root, self.A), control_refusal(root, self.B)),
                         (None, None, "another_users_recording"))

    def test_continuation_keeps_the_initiating_account(self):
        self.start_recorder()
        root = self.open_root()
        self.r.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        self.new_generation()
        self.advance(4, tick=False)
        root.refresh_from_db()
        self.assertEqual(root.authority, self.A)
        self.assertTrue(root.open)
        self.assertEqual(self.send("stop", self.B, str(root.pk))["reason"], "another_users_recording")
        self.assertTrue(self.send("stop", self.A, str(root.pk))["accepted"])

    def test_stale_targets_replays_and_scope_conflicts(self):
        self.start_recorder()
        first = self.open_root()
        command = str(uuid4())
        done = self.send("stop", self.A, str(first.pk), command=command)
        self.assertTrue(done["accepted"])
        self.until(lambda: self.r.active is None)
        second = self.open_root()
        self.assertEqual(self.send("stop", self.A, str(first.pk), command=command), done)     # replay: same answer
        second.refresh_from_db()
        self.assertTrue(second.open)                                                       # never the newer root
        self.assertEqual(self.send("stop", self.A, str(first.pk))["reason"], "manual_recording_is_not_active")
        self.assertEqual(self.send("stop", self.A, str(first.current_leg_id))["reason"], "manual_recording_is_not_active")
        with self.assertRaises(CommandConflict):
            self.send("stop", self.A, str(first.pk), scope="override", command=command)
        self.assertTrue(self.send("stop", self.A, str(second.pk))["accepted"])

    def test_concurrent_starts_keep_existing_admission(self):
        self.start_recorder()
        root = self.open_root()
        second = self.send("start", self.B)
        self.assertFalse(second["accepted"])
        self.assertEqual(ManualRecording.objects.filter(open=True).get().pk, root.pk)

    def test_manual_duration_closure_then_scheduler_admission(self):
        self.enterContext(patch.object(manual_config, "SECONDS_PER_MINUTE", 1))       # a 30 "minute" limit = 30 s
        self.start_recorder(max_minutes=30)
        manual = self.open_root()
        self.until(lambda: not ManualRecording.objects.get(pk=manual.pk).open, limit=60)
        manual.refresh_from_db()
        self.assertEqual(manual.cancelled.get("reason"), "duration_limit")
        self.until(lambda: self.r.active is None)
        # The next intent is the scheduler's (admitted as a fresh root; its scheduler authority is set directly).
        scheduled = self.open_root(self.B)
        ManualRecording.objects.filter(pk=scheduled.pk).update(authority=protocol.scheduler_actor(uuid4()))
        self.assertEqual(self.send("stop", self.A, str(manual.pk))["reason"], "manual_recording_is_not_active")
        scheduled.refresh_from_db()
        self.assert_untouched(scheduled, self.send("stop", self.A, str(scheduled.pk)), "scheduled_recording")

    def test_database_uncertainty_before_the_decision_has_no_effect_and_no_fault(self):
        self.start_recorder()
        root = self.open_root(self.B)
        with patch("aircheck.manual.authority.control_refusal", side_effect=OperationalError("isolated")):
            reply = self.send("stop", self.A, str(root.pk))
        self.assertEqual((reply["accepted"], reply["uncertain"]), (False, True))
        root.refresh_from_db()
        self.assertTrue(root.open)
        self.assertEqual(root.cancelled, {})
        self.assertTrue(self.r.active.intent_active)
        self.assertFalse(self.r.admission_fenced)                       # no service-wide fault on a user's behalf
        with patch.object(Authority, "lookup", side_effect=OperationalError("isolated")):
            self.assertTrue(self.send("stop", self.A, str(root.pk))["uncertain"])
        self.assertFalse(self.r.admission_fenced)
        self.assertTrue(self.r.active.intent_active)

    def test_autonomous_authority_fault_is_preserved(self):
        self.start_recorder()
        root = self.open_root()
        with patch.object(Authority, "_cancel", side_effect=OperationalError("commit lost")):
            reply = self.send("stop", self.A, str(root.pk))                   # authorized, effects ran, commit failed
        self.assertTrue(reply["uncertain"])
        self.assertTrue(self.r.admission_fenced)
        self.until(lambda: self.r.active is None)

    def test_scheduler_and_trusted_in_process_commands_are_unchanged(self):
        self.start_recorder()
        root = self.open_root()
        with patch.object(Authority, "lookup", side_effect=OperationalError("isolated")):
            reply = self.r.command(str(uuid4()), "stop", str(root.pk), actor=self.B)   # no scope: not a socket user
        self.assertTrue(reply["uncertain"])
        self.assertTrue(self.r.admission_fenced)                         # the existing service-wide fault
        with self.assertRaisesMessage(ValueError, protocol.INCOMPATIBLE):
            self.r.command(str(uuid4()), "stop", str(root.pk), actor=protocol.scheduler_actor(uuid4()), scope="own")


class CoverageSerializationTests(Harness):
    """Scheduler coverage attaches under the same serialized authority as an ordinary owner's Stop."""

    def manual_root(self):
        self.start_recorder()
        started = self.r.command(str(uuid4()), "start", actor="user:41", scope="own")
        self.advance(2, tick=False)
        return ManualRecording.objects.get(pk=started["recording_id"])

    def waiting(self):
        return RecordingOccurrence.objects.create(
            id=uuid4(), key=f"k-{uuid4().hex}", mode="program", label="Talk", nominal_start=timezone.now(),
            nominal_end=timezone.now(), state="waiting")

    def test_coverage_never_attaches_to_a_root_a_stop_has_closed(self):
        root = self.manual_root()
        occurrence = self.waiting()
        self.assertTrue(self.r.command(str(uuid4()), "stop", str(root.pk), actor="user:41", scope="own")["accepted"])
        self.coordinator.cover_manually(occurrence, root, None, timezone.now())
        self.assertFalse(self.coordinator.combine(self.waiting(), root, [], timezone.now(), reason="test"))
        self.assertFalse(RecordingCoverage.objects.filter(recording=root).exists())
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.state, "waiting")

    def test_attachment_waits_for_a_stop_in_progress_then_the_owner_is_refused(self):
        root = self.manual_root()
        occurrence = self.waiting()
        held, release = threading.Event(), threading.Event()

        def stop_in_progress():
            try:
                with write_authority():
                    held.set()
                    release.wait(5)
            finally:
                connections.close_all()

        thread = threading.Thread(target=stop_in_progress)
        thread.start()
        held.wait(5)
        threading.Timer(0.4, release.set).start()
        began = time.monotonic()
        self.coordinator.cover_manually(occurrence, root, None, timezone.now())
        waited = time.monotonic() - began
        thread.join(5)
        self.assertGreaterEqual(waited, 0.3)                              # serialized behind the Stop
        self.assertTrue(RecordingCoverage.objects.filter(recording=root, role="manual").exists())
        reply = self.r.command(str(uuid4()), "stop", str(root.pk), actor="user:41", scope="own")
        self.assertEqual(reply["reason"], "scheduled_coverage_active")
        self.assertTrue(ManualRecording.objects.get(pk=root.pk).open)


class MixedVersionReceiptTests(TestCase):
    """A receipt the earlier recorder wrote (no control) is never re-run by a command under this contract."""

    def receipt(self, actor):
        command = str(uuid4())
        ManualCommandReceipt.objects.create(id=command, action="stop", target=uuid4(), authority=actor,
                                            requested={"mono_ns": 1, "utc_ns": 1}, response={"accepted": True})
        return command, str(ManualCommandReceipt.objects.get(pk=command).target)

    def test_old_receipt_replayed_under_the_new_contract_conflicts(self):
        from aircheck.manual.authority import CommandConflict as AuthorityConflict

        command, target = self.receipt("user:4")
        authority = Authority.__new__(Authority)
        with self.assertRaises(AuthorityConflict):
            authority.lookup(command, "stop", target, "user:4", None,
                             {"contract": protocol.COMMAND_CONTRACT, "scope": "own"})

    def test_scheduler_receipts_still_replay(self):
        actor = protocol.scheduler_actor(uuid4())
        command, target = self.receipt(actor)
        self.assertEqual(Authority.__new__(Authority).lookup(command, "stop", target, actor), {"accepted": True})
