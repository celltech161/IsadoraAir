"""Render the Release D corrections pages and API replies for a network-stubbed browser replay (D5.5, D7, D2.1).

Not auto-discovered (no ``test_`` prefix). Run it explicitly through the guarded runner; it prints each page or
reply between ``=====BEGIN-<name>=====`` markers. All data is invented demonstration data; every recorded file is a
disposable temporary file. Status replies are the application's own projection (aircheck.manual.views.status)
over a stubbed recorder status, so per-viewer eligibility comes from the real ownership decision.
"""
import hashlib
import json
import subprocess
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from aircheck.manual import protocol
from aircheck.models import (ManualAircheckConfig, ManualRecording, ManualRecordingLeg, RecordingCoverage,
                             RecordingOccurrence)
from aircheck.scheduling.coordinator import ns
from aircheck.scheduling.resolve import occurrence_id
from aircheck.tests.scheduled_recording_support import ProgramFixture
from authz.models import Capability, GroupRole, Role, RoleCapability, ScheduleAccessConfig
from library.models import Category, CategoryKind, GroupAccess


def emit(name, content):
    print(f"\n=====BEGIN-{name}=====\n{content}\n=====END-{name}=====")


@override_settings(SECURE_SSL_REDIRECT=False)
class RenderReleaseDCorrections(ProgramFixture, TestCase):
    def setUp(self):
        super().setUp()
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="release-d-corrections-render-")))
        self.music_root = base / "music"
        self.folder = self.music_root / "AIR"
        self.folder.mkdir(parents=True)
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.music_root)))
        kind = CategoryKind.objects.create(code="ARCHIVE", name="Archive")
        self.category = Category.objects.create(code="AIR", name="Aircheck", kind=kind)
        config = ScheduleAccessConfig.load()
        config.scheduled_enforcement_enabled = False
        config.save()
        ManualAircheckConfig.objects.bulk_create([ManualAircheckConfig(pk=1, enabled=True, pre_roll=5, post_roll=10)])

    def talent(self, name):
        """A Remote DJ given Aircheck through an ordinary single-member group (capability + routes)."""
        user = get_user_model().objects.create_user(name, password="fixture")
        user.groups.add(Group.objects.get(name="remote_dj"))
        group = Group.objects.create(name=f"{name} aircheck")
        GroupAccess.objects.create(group=group, allowed_prefixes="/api/aircheck/", allowed_exact="")
        role = Role.objects.create(name=f"{name} aircheck")
        RoleCapability.objects.create(role=role, capability=Capability.objects.get(slug="aircheck.control"))
        GroupRole.objects.create(group=group, role=role)
        user.groups.add(group)
        return user

    def status_as(self, user, recorder):
        self.client.force_login(user)
        with patch("aircheck.manual.protocol.request", return_value=recorder):
            response = self.client.get(reverse("aircheck:manual-status"))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_render(self):
        User = get_user_model()
        su = User.objects.create_superuser("corrections_fixture", "fixture@example.invalid", "fixture")
        talent = self.talent("corrections_talent")
        other = self.talent("corrections_other_talent")
        plain = User.objects.create_user("corrections_remote_plain", password="fixture")
        plain.groups.add(Group.objects.get(name="remote_dj"))

        idle = {"namespace": "manual-aircheck", "state": "idle", "ready": True, "preset": "flac",
                "command_contract": protocol.COMMAND_CONTRACT, "durable": {"intent": None}}
        pages = {}
        with patch("aircheck.manual.protocol.request", return_value=idle):
            for name, user, url in (("console", su, "/"), ("remote_dj_talent", talent, "/remote-dj/"),
                                    ("remote_dj_other", other, "/remote-dj/"), ("remote_dj_plain", plain, "/remote-dj/")):
                self.client.force_login(user)
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200, name)
                pages[name] = response.content.decode()
        for name, content in pages.items():
            emit(name, content)
        emit("status_ready", self.status_as(talent, idle))

        def recording(root):
            return dict(idle, state="recording", ready=False, recording_id=str(root.current_leg_id),
                        intent_active=True,
                        durable={"intent": {"id": str(root.pk), "current_leg_id": str(root.current_leg_id),
                                            "state": "recording"},
                                 "timeline": {"root_id": str(root.pk), "elapsed_seconds": 125, "running": True}})

        def root(authority):
            ManualRecording.objects.filter(open=True).update(open=False)
            return ManualRecording.objects.create(id=uuid4(), open=True, requested_at=timezone.now(), applied={},
                                                  authority=authority, name="rec", current_leg_id=uuid4(),
                                                  owner=uuid4())

        mine = root(protocol.actor_for(talent))
        emit("status_own", self.status_as(talent, recording(mine)))
        emit("status_other_account", self.status_as(other, recording(mine)))   # same root, a different account
        emit("status_admin_override", self.status_as(su, recording(mine)))
        occurrence = RecordingOccurrence.objects.create(
            id=uuid4(), key=f"k-{uuid4().hex}", mode="program", label="Morning Show - 2026-12-07",
            nominal_start=timezone.now(), nominal_end=timezone.now() + timedelta(hours=1), state="active")
        scheduled = root(protocol.scheduler_actor(occurrence.pk))
        RecordingCoverage.objects.create(occurrence=occurrence, recording=scheduled, role="opened",
                                         begun_at=timezone.now())
        emit("status_scheduled", self.status_as(talent, recording(scheduled)))
        carried = root(protocol.actor_for(talent))
        RecordingCoverage.objects.create(occurrence=occurrence, recording=carried, role="manual",
                                         begun_at=timezone.now())
        emit("status_carrying", self.status_as(talent, recording(carried)))
        ManualRecording.objects.filter(open=True).update(open=False)

        # Recording History with a playable published file and an unrelated second program (D5.5).
        def program(label, hours_ago):
            start = timezone.now() - timedelta(hours=hours_ago)
            key = f"run|rotation:{self.morning.pk}|{start.isoformat()}|{uuid4().hex[:4]}"
            return RecordingOccurrence.objects.create(
                id=occurrence_id(key), key=key, mode="program", content_kind="rotation", content_id=self.morning.pk,
                label=label, nominal_start=start, nominal_end=start + timedelta(hours=1), state="completed",
                actual_start=start, actual_end=start + timedelta(hours=1),
                outcome={"captured": {"covered_seconds": 3600, "wanted_seconds": 3600, "gaps": []}})

        context = {}
        for label, hours_ago, key in (("Morning Show - 2026-12-06", 26, "leg"), ("Talk Hour - 2026-12-06", 20, "other")):
            occ = program(label, hours_ago)
            rec = ManualRecording.objects.create(
                id=uuid4(), open=False, state="completed", requested_at=occ.actual_start,
                applied={"destination": {"path": str(self.folder)}, "library_category_id": self.category.pk},
                authority=protocol.scheduler_actor(occ.pk), name="rec", current_leg_id=uuid4(), owner=uuid4())
            RecordingCoverage.objects.create(occurrence=occ, recording=rec, role="opened", begun_at=occ.actual_start,
                                             ended_at=occ.actual_end)
            name = f"{label.split(' - ')[0].replace(' ', '-')}-{key}.flac"
            path = self.folder / name
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=1", "-ac", "1", "-ar", "8000", str(path)], check=True)
            info = path.stat()
            leg = ManualRecordingLeg.objects.create(
                id=uuid4(), recording=rec, ordinal=0, started_at=occ.actual_start, owner=rec.owner, manifest={},
                state="published", library_state="disabled",
                result={"first_sample_utc_ns": ns(occ.actual_start - timedelta(seconds=5)),
                        "end_sample_utc_ns": ns(occ.actual_end + timedelta(seconds=10))},
                publication={"name": name, "inode": info.st_ino, "bytes": info.st_size, "duration_seconds": 3615,
                             "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "cleanup_complete": True})
            context[key] = str(leg.pk)
        self.client.force_login(su)
        emit("recording", self.client.get(reverse("aircheck:recording")).content.decode())
        emit("overview", self.client.get(reverse("aircheck:recording-overview")).content.decode())
        emit("context", json.dumps(context))
