"""Isolated operator integration and persisted recorder settings."""

from datetime import timedelta
import io
import re
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connections, transaction
from django.forms.models import model_to_dict
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from aircheck.manual import capture, mounts, protocol, runtime, storage
from aircheck.manual.authority import Authority, logical_timeline
from aircheck.manual.config import Config, Preset
from aircheck.manual.configuration import LiveConfiguration, apply_admin_action, requested_configuration
from aircheck.manual.recorder import Recorder, boot_identity
from aircheck.models import (AircheckConfig, ManualAircheckConfig, ManualCommandReceipt, ManualRecording,
                            ManualRecordingLeg)
from aircheck.tests.test_manual_aircheck import tone, wait_for
from aircheck.tests.test_manual_aircheck_m2 import ScratchBinding
from authz.models import Capability, GroupRole, Role
from hardware.models import AudioPipeline
from library.models import Category, CategoryKind, GroupAccess

User = get_user_model()


def root_with_leg(*, root_state="active", open=True, state="writing", recovered=False,
                  library="disabled", claim=None, publication=None):
    key, owner = uuid4(), uuid4()
    root = ManualRecording.objects.create(id=key, current_leg_id=key, owner=owner, authority="user:1",
                                          name="fixture", requested_at=timezone.now(), applied={}, state=root_state,
                                          open=open)
    leg = ManualRecordingLeg.objects.create(id=key, recording=root, ordinal=0, owner=owner,
                                            started_at=timezone.now(), manifest={}, state=state, recovered=recovered,
                                            library_state=library, claim=claim, publication=publication or {})
    return root, leg


@override_settings(SECURE_SSL_REDIRECT=False)
class SettingsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("manual_admin", "admin@example.invalid", "fixture")
        self.client.force_login(self.admin)

    def test_admin_preset_options_defaults_and_legacy_independence(self):
        page = self.client.get(reverse("admin:aircheck_manualaircheckconfig_add"))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["title"], "Add Aircheck configuration")
        selector = re.search(r'<select name="preset"[^>]*>(.*?)</select>', page.content.decode(), re.S).group(1)
        self.assertEqual(re.findall(r'<option value="([^"]+)"[^>]*>([^<]+)', selector), list(ManualAircheckConfig.PRESETS))
        self.assertIn('value="he-aacv2-64" selected', selector)
        self.assertContains(page, 'name="pre_roll" value="5"')
        self.assertContains(page, 'name="post_roll" value="5"')
        self.assertNotContains(page, 'name="bitrate"')
        legacy = AircheckConfig.objects.create(pk=1)
        legacy_before = model_to_dict(legacy)
        offered = mounts.Table((mounts.Filesystem("UUID=material-fixture", frozenset({"UUID=material-fixture"}),
                                                  "/srv/isadoraair", "ext4", 20 * storage.GiB),),
                               ("/", "/srv/isadoraair"))
        self.enterContext(patch.object(mounts, "discover", return_value=offered))
        response = self.client.post(reverse("admin:aircheck_manualaircheckconfig_add"), {
            "preset": "flac", "pre_roll": 0, "post_roll": 15, "max_duration_minutes": 240,
            "staging_directory": "/srv/isadoraair/manual-stage", "destination": "/srv/isadoraair/manual",
            "staging_mount": "UUID=material-fixture", "_save": "Save",
        })
        self.assertRedirects(response, reverse("admin:aircheck_manualaircheckconfig_changelist"), fetch_redirect_response=False)
        config = requested_configuration()
        self.assertEqual((config.enabled, config.register_library, config.preset, config.pre_roll, config.post_roll),
                         (False, False, "flac", 0, 15))
        self.assertEqual(model_to_dict(AircheckConfig.objects.get(pk=1)), legacy_before)

    def test_admin_labels_distinguish_aircheck_and_legacy(self):
        index = self.client.get(reverse("admin:app_list", args=["aircheck"]))
        labels = {model["object_name"]: model["name"] for model in index.context["app_list"][0]["models"]}
        self.assertEqual(labels, {"AircheckConfig": "Legacy Aircheck configuration (retired)",
                                  "AircheckSession": "Legacy Aircheck sessions (retired)",
                                  "ManualAircheckConfig": "Aircheck configuration",
                                  "ManualRecordingLeg": "Aircheck recordings"})
        legacy = self.client.get(reverse("admin:aircheck_aircheckconfig_changelist"), follow=True)
        self.assertEqual(legacy.context["title"], "Select Legacy Aircheck configuration (retired) to view")
        inventory = self.client.get(reverse("admin:aircheck_manualrecordingleg_changelist"))
        self.assertEqual(inventory.context["title"], "Select Aircheck recording to change")

    def test_path_handle_category_and_mount_validation(self):
        invalid = ManualAircheckConfig(enabled=True, preset="wav", pre_roll=16, post_roll=-1,
                                       staging_directory="/run/manual-fixture", destination="../output")
        with self.assertRaises(ValidationError) as err:
            invalid.full_clean()
        self.assertLessEqual({"preset", "pre_roll", "post_roll", "staging_directory", "destination",
                              "staging_mount"}, err.exception.message_dict.keys())
        category = Category.objects.create(code="manual", name="Manual", kind=CategoryKind.objects.create(
            code="archive_m3", name="Archive"))
        with override_settings(LIBRARY_ROOT="/srv/isolated-library"):
            config = ManualAircheckConfig(register_library=True, library_category=category,
                                          destination="/srv/isolated-library/elsewhere")
            with self.assertRaises(ValidationError):
                config.full_clean()
            config.destination = "/srv/isolated-library/manual/airchecks"
            config.full_clean()

    def test_disabled_service_path_has_no_capture_or_mount_access(self):
        self.assertFalse(requested_configuration().enabled)
        out = io.StringIO()
        with patch("aircheck.management.commands.run_manual_aircheck.source.resolve") as resolve:
            call_command("run_manual_aircheck", stdout=out)
        self.assertIn("disabled", out.getvalue())
        resolve.assert_not_called()
        self.assertFalse(ManualAircheckConfig.objects.exists())

    def test_durable_disable_and_quick_enable_do_not_restore_root(self):
        config = ManualAircheckConfig.objects.create(enabled=True, staging_mount="UUID=fixture")
        root, _ = root_with_leg(root_state="waiting")
        config.enabled = False
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                config.save(actor="user:42")
                raise RuntimeError("outer save rolled back")
        root.refresh_from_db()
        self.assertTrue(root.open)
        self.assertTrue(requested_configuration().enabled)
        config.save(actor="user:42")
        config.enabled = True
        config.save(actor="user:42")
        root.refresh_from_db()
        self.assertFalse(root.open)
        self.assertEqual((root.cancelled["reason"], root.cancelled["authority"]), ("disabled", "user:42"))

    def test_configuration_guard_compares_snapshots_without_rewriting_waiting_preset(self):
        AudioPipeline.objects.create(sample_rate=44100)
        config = ManualAircheckConfig.objects.create(enabled=True, staging_mount="UUID=fixture")
        live = LiveConfiguration(config, 44100)
        future = requested_configuration()
        future.pre_roll, future.preset = 0, "flac"
        future.save()
        self.assertEqual(live.guard(continuing=False), "manual_configuration_reconciling")
        self.assertIsNone(live.guard(continuing=True))
        future.destination = "/srv/new-manual"
        future.save()
        self.assertIn("reconciliation", live.guard(continuing=True))

    def test_inventory_actions_require_change_and_respect_claims_and_recovered_review(self):
        _, pending = root_with_leg(open=False, state="quarantined", recovered=True)
        _, claimed = root_with_leg(open=False, state="quarantined", recovered=True, claim=uuid4())
        _, reviewed = root_with_leg(open=False, state="published", recovered=True, library="review", publication={
            "name": "safe-recovered.flac", "duration_seconds": 2.13,
        })
        _, library = root_with_leg(open=False, state="published", library="failed")
        route = reverse("admin:aircheck_manualrecordingleg_changelist")
        viewer = User.objects.create_user("archive_viewer", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_manualrecordingleg"))
        self.client.force_login(viewer)
        page = self.client.get(route, {"q": "safe-recovered"})
        self.assertContains(page, "Recovered / incomplete")
        self.assertContains(page, "safe-recovered.flac")
        self.assertNotContains(page, "Approve reviewed recovered")
        self.client.post(route, {"action": "review_recovered", "_selected_action": [reviewed.pk], "index": 0})
        reviewed.refresh_from_db()
        self.assertEqual(reviewed.library_state, "review")
        self.client.force_login(self.admin)
        self.client.post(route, {"action": "review_recovered", "_selected_action": [reviewed.pk], "index": 0})
        reviewed.refresh_from_db()
        self.assertEqual(reviewed.library_state, "pending")
        self.assertEqual(apply_admin_action([pending.pk, claimed.pk], "retry_finalization"), 1)
        pending.refresh_from_db()
        claimed.refresh_from_db()
        self.assertEqual((pending.state, claimed.state), ("recovery", "quarantined"))
        self.assertEqual(apply_admin_action([library.pk], "retry_library"), 1)
        library.refresh_from_db()
        self.assertEqual(library.state, "published")
        self.assertEqual(library.library_state, "pending")

    def test_newer_intent_and_previous_publication_use_separate_identities(self):
        old, _ = root_with_leg(open=False, state="published", publication={"name": "earlier.flac"})
        new, _ = root_with_leg()
        authority = Authority("fixture", staging=None, station_zone="America/Chicago", destination={})
        result = authority.status()
        self.assertEqual(result["intent"]["id"], str(new.pk))
        self.assertEqual(result["recent_legs"][0]["state"], "writing")
        self.assertEqual(result["last_published"]["recording_id"], str(old.pk))
        self.assertEqual(result["last_published"]["state"], "published")

    def test_elapsed_timeline_includes_gap_and_freezes_at_durable_stop(self):
        root, _ = root_with_leg(root_state="waiting")
        root.requested_at -= timedelta(seconds=45)
        root.interruption = {"reason": "source_lost"}
        self.assertTrue(logical_timeline(root)["running"])
        self.assertTrue(logical_timeline(root)["has_gap"])
        root.open = False
        instant = root.requested_at + timedelta(seconds=72)
        root.cancelled = {"requested": {"utc_ns": int(instant.timestamp() * 10**9)}}
        timeline = logical_timeline(root)
        self.assertFalse(timeline["running"])
        self.assertAlmostEqual(timeline["elapsed_seconds"], 72, places=4)


def operator(name, allowed=True):
    user = User.objects.create_user(name)
    group = Group.objects.create(name=f"{name} group")
    GroupAccess.objects.create(group=group, allowed_prefixes="/api/aircheck/\n/monitoring/", allowed_exact="/")
    role = Role.objects.create(name=f"{name} role")
    if allowed:
        role.capabilities.add(Capability.objects.get_or_create(slug="aircheck.control", defaults={"label": "Aircheck"})[0])
    GroupRole.objects.create(group=group, role=role)
    user.groups.add(group)
    return user


@override_settings(SECURE_SSL_REDIRECT=False)
class ApiTests(TestCase):
    def test_authorization_csrf_and_server_actor(self):
        who = operator("console_operator")
        denied = operator("console_viewer", allowed=False)
        post = reverse("aircheck:manual-command")
        state = reverse("aircheck:manual-status")
        command_id = str(uuid4())
        body = {"action": "start", "command_id": command_id}
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(who)
        page = csrf.get("/", secure=True)
        token = csrf.cookies["csrftoken"].value
        self.assertContains(page, 'id="manualAircheckBtn"')
        self.assertLess(page.content.find(b'id="manualAircheckBtn"'), page.content.find(b'id="lineInBtn"'))
        self.assertEqual(csrf.post(post, body, content_type="application/json", secure=True).status_code, 403)
        self.client.force_login(denied)
        self.assertEqual(self.client.post(post, body, content_type="application/json").status_code, 403)
        self.assertEqual(self.client.get(state).status_code, 403)
        self.assertNotContains(self.client.get("/"), 'id="manualAircheckBtn"')
        with patch("aircheck.manual.protocol.request", return_value={"command_id": command_id, "accepted": True}) as send:
            response = csrf.post(post, body, content_type="application/json", secure=True,
                                 HTTP_X_CSRFTOKEN=token, HTTP_REFERER="https://testserver/")
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(protocol.authenticate(send.call_args.args[0])["actor"], f"user:{who.pk}")
            forged = csrf.post(post, dict(body, actor="user:5"), content_type="application/json", secure=True,
                               HTTP_X_CSRFTOKEN=token, HTTP_REFERER="https://testserver/")
            self.assertEqual(forged.status_code, 400)
            self.assertEqual(send.call_count, 1)

    def test_timeout_and_actor_bound_receipt_available_without_socket(self):
        who = operator("receipt_owner")
        other = operator("other_operator")
        self.client.force_login(who)
        key, recording = str(uuid4()), str(uuid4())
        with patch("aircheck.manual.protocol.request", side_effect=TimeoutError):
            reply = self.client.post(reverse("aircheck:manual-command"), {"action": "stop", "command_id": key,
                                     "recording_id": recording}, content_type="application/json")
        self.assertEqual(reply.status_code, 202)
        self.assertTrue(reply.json()["uncertain"])
        self.assertFalse(reply.json()["accepted"])
        confirmed = {"command_id": key, "recording_id": recording, "accepted": True}
        ManualCommandReceipt.objects.create(id=key, authority=f"user:{who.pk}", action="stop", target=recording,
                                            requested={}, response=confirmed)
        path = reverse("aircheck:manual-status")
        self.assertEqual(self.client.get(path, {"receipt": key}).json()["receipt"], confirmed)
        self.client.force_login(other)
        self.assertIsNone(self.client.get(path, {"receipt": key}).json()["receipt"])

    def test_monitoring_disabled_and_runtime_diagnostics_are_separate(self):
        self.client.force_login(operator("monitor", allowed=False))
        path = reverse("monitoring:manual-aircheck-status")
        with patch("aircheck.manual.protocol.request") as send:
            self.assertEqual(self.client.get(path).json()["state"], "disabled")
            send.assert_not_called()
        config = ManualAircheckConfig.objects.create(enabled=True, staging_mount="UUID=fixture")
        payload = {"namespace": "manual-aircheck", "state": "ready", "ready": True, "capture_ready": True,
                   "capture_state": "ready", "geometry": {"rate": 48000, "channels": 2, "format": "S16_LE"},
                   "preset": "flac", "reserve_ok": False, "storage_issue": "reserve low", "encoder_issue": "child failed",
                   "durable": {"pending_finalization": True, "recent_legs": [{"state": "published", "problem": "analysis"}],
                               "last_published": {"id": str(uuid4()), "library_state": "failed"}}}
        with patch("aircheck.manual.protocol.request", return_value=payload):
            data = self.client.get(path).json()
        self.assertTrue(data["capture_ready"])
        self.assertEqual(data["storage_issue"], "reserve low")
        self.assertEqual(data["last_published"]["library_state"], "failed")
        self.assertEqual(data["latest"]["state"], "published")
        self.assertTrue(config.enabled)


@override_settings(SECURE_SSL_REDIRECT=False)
class SocketIntegrationTests(TransactionTestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="m3-private-")))
        self.staging = object.__new__(storage.Staging)
        self.staging.binding = ScratchBinding(self.tmp, ".manual-aircheck-v1")
        self.staging.latched, self.staging.destination = False, None
        self.addCleanup(self.staging.close)
        self.binding = {"path": str(self.tmp), "mount": "private-fixture", "root_inode": 5}
        self.config = ManualAircheckConfig.objects.create(enabled=True, staging_mount="UUID=fixture", preset="flac",
                                                         pre_roll=1, post_roll=0)
        AudioPipeline.objects.create(sample_rate=44100)
        self.live = LiveConfiguration(self.config, 44100)
        self.authority = Authority(boot_identity(), staging=self.staging, station_zone="America/Chicago",
                                   destination=self.binding, configuration_guard=self.live.guard)
        self.recorder = Recorder(Config(44100, Preset.FLAC, pre_roll=1, post_roll=0),
                                 {"pcm": "isolated"}, self.staging, self.authority)
        self.seed_source()
        path = self.tmp / "manual.sock"
        self.enterContext(override_settings(MANUAL_AIRCHECK_SOCKET=str(path)))
        self.control = self.enterContext(runtime.Control(path, self.recorder, reconcile=self.live.reconcile))
        self.quit = threading.Event()
        thread = threading.Thread(target=self.serve, daemon=True)
        thread.start()
        self.addCleanup(self.stop_service, thread)
        self.user = operator("wire_console_operator")
        self.client.force_login(self.user)

    def serve(self):
        try:
            while not self.quit.is_set():
                self.control.handle_request()
        finally:
            connections.close_all()

    def stop_service(self, thread):
        self.quit.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        session = self.recorder.active
        if session:
            with self.recorder.lock:
                session.end("test_cleanup")
            session.thread.join(3)

    def seed_source(self):
        self.generation = str(uuid4())
        self.position = 0
        self.recorder.capture_event("generation_start", generation=self.generation,
                                    granted={"rate": 44100, "format": "S16_LE", "channels": 2})
        self.program()

    def program(self):
        frames = 22050
        self.recorder.put_nowait(capture.Chunk(self.generation, self.position, frames, tone(44100, frames, 440), {}))
        self.position += frames

    def interrupt(self):
        self.recorder.end_capture(capture.GenerationEnd(self.generation, self.position, capture.SOURCE_LOST, {}))
        wait_for(lambda: self.recorder.last if self.recorder.active is None else None)

    def command(self, action, key=None, target=None):
        fields = {"action": action, "command_id": key or str(uuid4())}
        if target:
            fields["recording_id"] = target
        return self.client.post(reverse("aircheck:manual-command"), fields, content_type="application/json").json()

    def test_authenticated_socket_receipts_waiting_stop_and_root_target_after_resume(self):
        raw = {"action": "start", "command_id": str(uuid4())}
        self.assertFalse(protocol.request(raw, 1)["accepted"])
        self.assertFalse(protocol.request({"command": "not-signed"}, 1)["accepted"])
        self.assertFalse(ManualRecording.objects.exists())
        key = str(uuid4())
        first = self.command("start", key)
        self.assertTrue(first["accepted"], first)
        self.assertEqual(self.command("start", key), first)
        self.assertFalse(self.command("stop", key, first["recording_id"])["accepted"])
        self.program()
        self.interrupt()
        data = self.client.get(reverse("aircheck:manual-status")).json()
        self.assertEqual(data["state"], "awaiting_continuation")
        self.assertEqual(data["intent"]["id"], first["recording_id"])
        self.assertTrue(data["timeline"]["has_gap"])
        stopped = self.command("stop", target=first["recording_id"])
        self.assertTrue(stopped["accepted"], stopped)
        self.assertEqual(ManualCommandReceipt.objects.get(pk=stopped["command_id"]).authority, f"user:{self.user.pk}")
        self.seed_source()
        following = self.command("start")
        self.assertTrue(following["accepted"], following)
        self.program()
        self.interrupt()
        self.seed_source()
        self.recorder.try_continuation()
        self.program()
        active = self.recorder.active.recording_id
        self.assertNotEqual(active, following["recording_id"])
        stopped = self.command("stop", target=following["recording_id"])
        self.assertTrue(stopped["accepted"], stopped)
        self.assertEqual(stopped["leg_id"], active)
        wait_for(lambda: self.recorder.last if self.recorder.active is None else None)
        self.assertFalse(self.client.get(reverse("aircheck:manual-status")).json()["timeline"]["running"])
        self.assertEqual(ManualRecordingLeg.objects.get(pk=active).ordinal, 1)

    def test_hot_settings_and_disable_preserve_current_applied_snapshot(self):
        first = self.command("start")
        self.assertTrue(first["accepted"], first)
        category = Category.objects.create(code="aircheck", name="Manual airchecks", kind=CategoryKind.objects.create(
            code="archive_hot", name="Archive"))
        self.config.preset, self.config.pre_roll, self.config.post_roll = "mp3-320", 2, 3
        self.config.register_library, self.config.library_category = True, category
        self.enterContext(override_settings(LIBRARY_ROOT="/srv/isadoraair"))
        self.config.save()
        self.live.reconcile(self.recorder)
        self.assertEqual(self.recorder.config.preset, Preset.MP3_320)
        self.assertEqual((self.recorder.active.config.preset, self.recorder.active.config.post_roll), (Preset.FLAC, 0))
        data = self.client.get(reverse("aircheck:manual-status")).json()
        self.assertEqual((data["preset"], data["requested"]["preset"]), ("flac", "mp3-320"))
        self.config.enabled = False
        self.config.save(actor=f"user:{self.user.pk}")
        self.config.enabled = True
        self.config.save()
        self.live.reconcile(self.recorder)
        ended = wait_for(lambda: self.recorder.last if self.recorder.active is None else None)
        self.assertEqual(ended["reason"], "disabled")
        self.assertFalse(ManualRecording.objects.get(pk=first["recording_id"]).open)
        second = self.command("start")
        self.assertTrue(second["accepted"], second)
        self.assertEqual(self.recorder.active.config.preset, Preset.MP3_320)
        self.assertEqual(self.recorder.active.config.post_roll, 3)
        original = ManualRecording.objects.get(pk=first["recording_id"])
        newest = ManualRecording.objects.get(pk=second["recording_id"])
        self.assertFalse(original.applied["register_library"])
        self.assertEqual(newest.applied["library_category_id"], category.pk)
