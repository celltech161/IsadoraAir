"""Render the Release D pages and API replies for a network-stubbed browser replay.

Not auto-discovered (no ``test_`` prefix). Run it explicitly through the guarded
runner; it prints each page or reply between ``=====BEGIN-<name>=====`` markers.
All data is invented demonstration data, and every recorded file is a
disposable temporary file.
"""
import json
import subprocess
import tempfile
from datetime import time, timedelta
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
from aircheck.scheduling.resolve import occurrence_id
from aircheck.scheduling.timeline import station_zone, to_utc
from aircheck.tests.scheduled_recording_support import ProgramFixture
from authz.models import ScheduleAccessConfig
from library.models import Artist, Category, CategoryKind, FXCart, Track


def emit(name, content):
    print(f"\n=====BEGIN-{name}=====\n{content}\n=====END-{name}=====")


@override_settings(SECURE_SSL_REDIRECT=False)
class RenderReleaseDPages(ProgramFixture, TestCase):
    def setUp(self):
        super().setUp()
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="release-d-render-")))
        self.music_root, self.carts = base / "music", base / "carts"
        self.folder = self.music_root / "AIR"
        for directory in (self.folder, self.carts / "Stingers"):
            directory.mkdir(parents=True)
        self.enterContext(override_settings(LIBRARY_ROOT=str(self.music_root), FX_CART_BROWSE_ROOTS=[
            ("carts", "FX Carts", str(self.carts)), ("library", "Music Library", str(self.music_root))]))
        kind = CategoryKind.objects.create(code="ARCHIVE", name="Archive")
        self.category = Category.objects.create(code="AIR", name="Aircheck", kind=kind)

    def occurrence(self, label, start, minutes, state, content, mode="program", **fields):
        key = f"run|rotation:{content.pk}|{start.isoformat()}|{uuid4().hex[:4]}"
        return RecordingOccurrence.objects.create(
            id=occurrence_id(key), key=key, mode=mode, content_kind="rotation", content_id=content.pk, label=label,
            nominal_start=start, nominal_end=start + timedelta(minutes=minutes), state=state, **fields)

    def root(self, *occurrences, open_=False):
        root = ManualRecording.objects.create(
            id=uuid4(), open=open_, requested_at=occurrences[0].nominal_start,
            applied={"destination": {"path": str(self.folder)}, "library_category_id": self.category.pk},
            authority=protocol.scheduler_actor(occurrences[0].pk), name="rec", current_leg_id=uuid4(), owner=uuid4())
        for index, occurrence in enumerate(occurrences):
            RecordingCoverage.objects.create(occurrence=occurrence, recording=root,
                                             role="opened" if index == 0 else "joined",
                                             begun_at=occurrence.nominal_start, ended_at=occurrence.nominal_end)
        return root

    def leg(self, root, name, seconds, *, ordinal=0, recovered=False, library_state="disabled", track=None,
            write=True, deletion=None):
        path = self.folder / name
        info = None
        if write:
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=1", "-ac", "1", "-ar", "8000", str(path)], check=True)
            info = path.stat()
        publication = {"name": name, "duration_seconds": seconds, "cleanup_complete": True}
        if info:
            publication.update(inode=info.st_ino, bytes=info.st_size)
        if deletion:
            publication["deletion"] = deletion
        return ManualRecordingLeg.objects.create(
            id=uuid4(), recording=root, ordinal=ordinal, started_at=root.requested_at + timedelta(minutes=ordinal),
            owner=root.owner, manifest={}, state="published", recovered=recovered, library_state=library_state,
            library_track=track, publication=publication)

    def test_render(self):
        zone = station_zone()
        now = timezone.now()
        today = now.astimezone(zone).date()
        self.profile.name = "Weekday Schedule"
        self.profile.save(update_fields=["name"])
        config = ScheduleAccessConfig.load()
        config.scheduled_enforcement_enabled = False
        config.save()
        user = get_user_model().objects.create_superuser("release_d_fixture", "fixture@example.invalid", "fixture")
        remote = get_user_model().objects.create_user("release_d_remote", password="fixture")
        remote.groups.add(Group.objects.get(name="remote_dj"))
        self.client.force_login(user)
        ManualAircheckConfig.objects.bulk_create([ManualAircheckConfig(pk=1, enabled=True, register_library=False,
                                                                       pre_roll=5, post_roll=10)])

        self.week({h: self.music for h in range(24)})
        from library.models import ScheduleBlock

        for weekday in range(5):
            ScheduleBlock.objects.filter(profile=self.profile, day_of_week=weekday, start_time__in=[
                time(6), time(7), time(8)]).update(rotation=self.morning)
        ScheduleBlock.objects.filter(profile=self.profile, start_time=time(12)).update(rotation=self.talk)
        ScheduleBlock.objects.filter(profile=self.profile, day_of_week=5, start_time=time(10)).update(
            rotation=None, playlist=self.special)

        morning = self.rule("rotation", rotation=self.morning, library="on", label="")       # generated name
        friday = today + timedelta(days=(4 - today.weekday()) % 7 or 7)
        self.rule("date", action="skip", date=friday, parent=morning)
        self.rule("weekly", action="skip", weekday=1, start_minute=360, parent=morning)
        self.rule("weekly", weekday=3, start_minute=720, label="")                           # scheduled position
        talk = self.rule("rotation", rotation=self.talk, label="")                             # inherited there too
        self.rule("weekly", action="skip", weekday=3, start_minute=720, parent=talk)          # ...and excepted
        self.rule("weekly", weekday=5, start_minute=600, mode="clock", label="Holiday Special")  # custom name
        wednesday = today + timedelta(days=(2 - today.weekday()) % 7 or 7)

        def local_start(days_ago, hour):
            return to_utc(today - timedelta(days=days_ago), hour * 60, zone)

        def dated(name, days_ago):
            return f"{name} - {(today - timedelta(days=days_ago)).isoformat()}"

        # A complete Morning Show, registered in the Library.
        done = self.occurrence(dated("Morning Show", 1), local_start(1, 6), 180, "completed", self.morning,
                               library="on", actual_start=local_start(1, 6) + timedelta(seconds=2),
                               actual_end=local_start(1, 9) + timedelta(seconds=41),
                               outcome={"captured": {"covered_seconds": 10839, "wanted_seconds": 10839, "gaps": []},
                                        "handles": {"requested_pre_seconds": 5, "captured_pre_seconds": 5,
                                                    "requested_post_seconds": 10, "captured_post_seconds": 10}})
        name = f"Morning-Show-{(today - timedelta(days=1)):%Y%m%d}-0600-a1b2.m4a"
        track = Track.objects.create(filepath=str(self.folder / name), filename=name, title=done.label,
                                     artist=Artist.objects.create(name="Morning Show"), category=self.category)
        self.leg(self.root(done), name, 10854, library_state="registered", track=track)
        # Talk Hour combined with the next program into one file, not registered.
        talk = self.occurrence(dated("Talk Hour", 1), local_start(1, 12), 60, "completed", self.talk,
                               actual_start=local_start(1, 12), actual_end=local_start(1, 13),
                               outcome={"combined": True, "captured": {"covered_seconds": 3600, "wanted_seconds": 3600,
                                                                       "gaps": []}})
        music = self.occurrence(dated("Music", 1), local_start(1, 13), 60, "completed", self.music,
                                actual_start=local_start(1, 13), actual_end=local_start(1, 14),
                                outcome={"combined": True, "captured": {"covered_seconds": 3600, "wanted_seconds": 3600,
                                                                        "gaps": []}})
        self.leg(self.root(talk, music), f"Talk-Hour-{(today - timedelta(days=1)):%Y%m%d}-1200-c3d4.m4a", 7215)
        # An interrupted Morning Show: the first part, then a recovered continuation awaiting review.
        partial = self.occurrence(dated("Morning Show", 2), local_start(2, 6), 180, "partial", self.morning,
                                  library="on", actual_start=local_start(2, 6), actual_end=local_start(2, 9),
                                  outcome={"recovered": True, "captured": {
                                      "covered_seconds": 10560, "wanted_seconds": 10800,
                                      "gaps": [{"start": "07:12:03", "seconds": 240}]}})
        root = self.root(partial)
        self.leg(root, f"Morning-Show-{(today - timedelta(days=2)):%Y%m%d}-0600-e5f6.m4a", 4323)
        self.leg(root, f"Morning-Show-{(today - timedelta(days=2)):%Y%m%d}-0600-e5f6-2.m4a", 6237, ordinal=1,
                 recovered=True, library_state="review")
        # An earlier recording whose file an operator deleted: the airing stays recorded.
        gone = self.occurrence(dated("Morning Show", 3), local_start(3, 6), 180, "completed", self.morning,
                               actual_start=local_start(3, 6), actual_end=local_start(3, 9),
                               outcome={"captured": {"covered_seconds": 10800, "wanted_seconds": 10800, "gaps": []}})
        self.leg(self.root(gone), f"Morning-Show-{(today - timedelta(days=3)):%Y%m%d}-0600-a7b8.m4a", 10800,
                 write=False, deletion={"at": now.isoformat(), "by": "release_d_fixture", "file": "removed",
                                        "library_track_id": None})

        (self.carts / "Stingers" / "Laser.wav").write_bytes(b"RIFF demo")
        (self.carts / "Applause.mp3").write_bytes(b"ID3 demo")
        (self.carts / "Rimshot.flac").write_bytes(b"fLaC demo")
        (self.carts / "readme.txt").write_text("demo")
        cart = FXCart.objects.create(name="Applause", filepath=str(self.carts / "Applause.mp3"))

        def status(state, **extra):
            return {"namespace": "manual-aircheck", "state": state, "ready": True, "preset": "he-aacv2-64",
                    "capture_ready": True, "reserve_ok": True,
                    "geometry": {"rate": 48000, "channels": 2, "format": "S16_LE"},
                    "scheduler": {"tick_age_seconds": 0.4, "fault": None, "ticks": 5120,
                                  "recorder_unreachable_since": None}, **extra}

        with patch("aircheck.manual.protocol.request", return_value=status("idle")):
            replies = {
                "recording": reverse("aircheck:recording"),
                "overview": reverse("aircheck:recording-overview"),
                "marks": reverse("aircheck:recording-schedule-marks"),
                "schedule": reverse("library:schedule"),
                "profiles": "/api/schedule/profiles/",
                "weekly": f"/api/schedule/?profile={self.profile.uuid}",
                "dated": f"/api/schedule/?profile={self.profile.uuid}&date={wednesday.isoformat()}",
                "manual_status_idle": reverse("aircheck:manual-status"),
                "console": "/",
                "fxcart_add": reverse("admin:library_fxcart_add"),
                "fxcart_change": reverse("admin:library_fxcart_change", args=[cart.pk]),
                "fx_browse_start": reverse("admin:library_fxcart_browse") + f"?current={self.carts / 'Applause.mp3'}",
                "fx_browse_new": reverse("admin:library_fxcart_browse"),
                "fx_browse_stingers": reverse("admin:library_fxcart_browse") + "?root=carts&path=Stingers",
                "fx_browse_filter": reverse("admin:library_fxcart_browse") + "?root=carts&path=&q=rim",
            }
            for name, url in replies.items():
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200, (name, response.content[:300]))
                emit(name, response.content.decode())
            self.client.force_login(remote)
            response = self.client.get("/remote-dj/")
            self.assertEqual(response.status_code, 200)
            emit("remote_dj", response.content.decode())
        emit("context", json.dumps({"profile": str(self.profile.uuid), "wednesday": wednesday.isoformat(),
                                    "today": today.isoformat(), "now": now.isoformat(),
                                    "carts": str(self.carts), "cart_id": cart.pk}))
