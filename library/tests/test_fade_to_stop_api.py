"""Fade to Stop uses the existing scoped, CSRF-protected transport route."""
import datetime as dt
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, TestCase, override_settings

from authz.models import RoleCapability, ScheduleAccessConfig, TalentAssignment
from library.models import PlayoutTransportConfig
from library.services import fade_to_stop_identity as identity, remote_dj_gate_identity as gate


URL = "/api/engine/start-next/"
ATTEMPT = "a" * 32


@override_settings(SECURE_SSL_REDIRECT=False)
class FadeToStopEndpointTests(TestCase):
    def setUp(self):
        user = get_user_model()
        self.remote = user.objects.create_user("scheduled_host")
        self.remote.groups.add(Group.objects.get(name="remote_dj"))
        self.studio = user.objects.create_user("studio", is_staff=True)
        self.observer = user.objects.create_user("observer")
        self.observer.groups.add(Group.objects.get(name="remote_dj"))
        config = ScheduleAccessConfig.load()
        config.scheduled_enforcement_enabled = False
        config.save()
        self.state = {
            "state_revision": {"instance": "engine-1"},
            "fade_to_stop": {"available": True, "active": None, "recent": []},
            "remote_dj_connected": True,
            "remote_dj_owner": {"attempt_id": ATTEMPT, "user_id": self.remote.pk},
        }
        self.enqueue = self.enterContext(patch("library.views.enqueue_engine_command"))
        self.enterContext(patch("library.views._read_fresh_engine_state", return_value=self.state))

    def body(self, *, remote=False, **overrides):
        data = {
            "action": identity.STOP, "client_request_id": "operator-press-0001", "engine_instance": "engine-1",
            "expected": {"live_decks": [{"slot": "A", "log_item_id": 19, "generation": 2}]},
        }
        if remote:
            data.update(attempt_id=ATTEMPT, control_key=gate.control_key_for(self.remote.pk, ATTEMPT))
        return {**data, **overrides}

    def post(self, user, data, client=None, **headers):
        client = client or self.client
        client.force_login(user)
        return client.post(URL, data, content_type="application/json", **headers)

    def test_server_snapshot_and_duplicate_press_are_bound_without_browser_proof_leak(self):
        saved = PlayoutTransportConfig.load()
        saved.start_next_fade_ms = 3000
        saved.save()
        body = self.body(remote=True)
        one = self.post(self.remote, body)
        two = self.post(self.remote, body)
        self.assertEqual((one.status_code, two.status_code), (202, 202))
        self.assertEqual(one.json()["request_id"], two.json()["request_id"])
        self.assertFalse(one.json()["executed"])
        self.assertEqual(one.json()["outcome"], "queued")
        first = self.enqueue.call_args_list[0].args[0]
        second = self.enqueue.call_args_list[1].args[0]
        self.assertEqual(first["request_id"], second["request_id"])
        self.assertEqual(first["fade_ms"], 3000)
        self.assertEqual((first["user_id"], first["attempt_id"]), (self.remote.pk, ATTEMPT))
        self.assertNotIn("control_key", first)
        self.assertNotIn("attempt_id", one.json())
        self.assertNotIn("proof", one.json())
        self.assertTrue(identity.valid_command(first, min_fade_ms=250, max_fade_ms=10000))
        self.assertEqual(self.post(self.studio, self.body(fade_ms=100)).status_code, 400)
        self.assertEqual(self.enqueue.call_count, 2)

    def test_remote_owner_requires_control_key_and_active_attempt_even_for_same_user(self):
        self.assertEqual(self.post(self.remote, self.body()).status_code, 403)
        self.assertEqual(self.post(self.observer, self.body(remote=True)).status_code, 403)
        self.state["remote_dj_owner"]["attempt_id"] = "b" * 32
        self.assertEqual(self.post(self.remote, self.body(remote=True)).json()["reason"], "not_current_session")
        self.assertEqual(self.post(self.studio, self.body(engine_instance="old")).json()["reason"], "engine_restarted")
        self.enqueue.assert_not_called()

    def test_start_next_capability_without_manual_does_not_grant_fade_to_stop(self):
        RoleCapability.objects.filter(role__name="Remote Host", capability__slug="playout.manual_mode").delete()
        self.assertEqual(self.post(self.remote, self.body(remote=True)).status_code, 403)
        self.enqueue.assert_not_called()

    def test_remote_assignment_must_be_current(self):
        config = ScheduleAccessConfig.load()
        config.scheduled_enforcement_enabled = True
        config.pre_schedule_allowance_minutes = config.post_schedule_allowance_minutes = 0
        config.save()
        for day in range(7):
            TalentAssignment.objects.create(user=self.remote, day_of_week=day,
                                            start_time=dt.time(0, 0), end_time=dt.time(23, 59, 59))
        self.assertEqual(self.post(self.remote, self.body(remote=True)).status_code, 202)
        self.enqueue.reset_mock()
        TalentAssignment.objects.filter(user=self.remote).delete()
        self.assertEqual(self.post(self.remote, self.body(remote=True)).status_code, 403)
        self.enqueue.assert_not_called()

    def test_actions_including_mode_release_share_csrf_protection(self):
        client = Client(enforce_csrf_checks=True)
        data = self.body(action=identity.AUTO, interruption_id="f" * 32)
        self.assertEqual(self.post(self.studio, data, client=client).status_code, 403)
        self.enqueue.assert_not_called()
        secret = "X" * 32
        client.cookies["csrftoken"] = secret
        response = self.post(self.studio, data, client=client, HTTP_X_CSRFTOKEN=secret)
        self.assertEqual(response.status_code, 202, response.content)
        sent = self.enqueue.call_args.args[0]
        self.assertEqual((sent["command"], sent["interruption_id"]), (identity.AUTO, "f" * 32))

    def test_status_masks_old_or_missing_engine_support(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp) / "engine_state.json"
            with patch("library.views.ENGINE_STATE_PATH", state):
                self.client.force_login(self.studio)
                path = "/api/engine/status/"
                self.assertFalse(self.client.get(path).json()["fade_to_stop"]["available"])
                state.write_text(json.dumps({"timestamp": 1, "fade_to_stop": {"active": {"outcome": "completed"}}}))
                public = self.client.get(path).json()["fade_to_stop"]
                self.assertEqual((public["available"], public["active"]), (False, None))

    def test_recovery_policy_is_snapshotted_and_signed_and_invalid_saved_value_refuses(self):
        saved = PlayoutTransportConfig.load()
        saved.fade_stop_silence_timeout_s = 45
        saved.fade_stop_silence_threshold_dbfs = -63
        saved.fade_stop_silence_enabled = False
        saved.save()
        self.assertEqual(self.post(self.studio, self.body()).status_code, 202)
        first = self.enqueue.call_args.args[0]
        self.assertEqual(first["silence_recovery"], {"enabled": False, "timeout_s": 45, "threshold_dbfs": -63})
        saved.fade_stop_silence_timeout_s = 120
        saved.save()
        self.assertEqual(self.post(self.studio, self.body(client_request_id="operator-press-0002")).status_code, 202)
        second = self.enqueue.call_args.args[0]
        self.assertEqual(second["silence_recovery"]["timeout_s"], 120)
        self.assertEqual(first["silence_recovery"]["timeout_s"], 45)
        first["silence_recovery"]["timeout_s"] = 50
        self.assertFalse(identity.valid_command(first, min_fade_ms=250, max_fade_ms=10000))
        saved.fade_stop_silence_timeout_s = 7
        saved.save()
        refused = self.post(self.studio, self.body(client_request_id="operator-press-0003"))
        self.assertEqual((refused.status_code, refused.json()["reason"]), (409, "invalid_recovery_policy"))
        self.assertEqual(self.enqueue.call_count, 2)

    def test_status_only_grants_the_current_account_its_scope(self):
        with TemporaryDirectory() as tmp:
            import time
            state = Path(tmp) / "engine_state.json"
            state.write_text(json.dumps({**self.state, "timestamp": time.time()}))
            with patch("library.views.ENGINE_STATE_PATH", state):
                self.client.force_login(self.remote)
                path = "/api/engine/status/"
                flags = self.client.get(path).json()["fade_to_stop_authority"]
                self.assertEqual(flags, {"studio": False, "remote_dj": True})
                RoleCapability.objects.filter(role__name="Remote Host", capability__slug="playout.manual_mode").delete()
                flags = self.client.get(path).json()["fade_to_stop_authority"]
                self.assertEqual(flags, {"studio": False, "remote_dj": False})
