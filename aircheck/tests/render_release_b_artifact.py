"""Render the Release B pages and their API replies for a network-stubbed browser replay.

Not auto-discovered (no ``test_`` prefix). Run it explicitly through the guarded
runner; it prints each page or reply between ``=====BEGIN-<name>=====`` markers.
"""
import json
from datetime import time, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from aircheck.manual import protocol
from aircheck.models import (ManualAircheckConfig, ManualRecording, ManualRecordingLeg, RecordingCoverage,
                             RecordingOccurrence)
from aircheck.scheduling.resolve import occurrence_id
from aircheck.scheduling.timeline import station_zone
from aircheck.tests.scheduled_recording_support import ProgramFixture


def emit(name, content):
    print(f"\n=====BEGIN-{name}=====\n{content}\n=====END-{name}=====")


@override_settings(SECURE_SSL_REDIRECT=False)
class RenderReleaseBPages(ProgramFixture, TestCase):
    def occurrence(self, label, start, minutes, state, content, mode="program", **fields):
        key = f"run|{'playlist' if content == self.special else 'rotation'}:{content.pk}|{start.isoformat()}"
        return RecordingOccurrence.objects.create(
            id=occurrence_id(key), key=key, mode=mode, content_kind="rotation", content_id=content.pk, label=label,
            nominal_start=start, nominal_end=start + timedelta(minutes=minutes), state=state, **fields)

    def recording(self, occurrence, *, published=True, open_=False, library_state="registered", recovered=False,
                  seconds=3600, name=None):
        root_id, leg_id = uuid4(), uuid4()
        root = ManualRecording.objects.create(
            id=root_id, open=open_, requested_at=occurrence.nominal_start, applied={"destination": {"path": "/srv"}},
            authority=protocol.scheduler_actor(occurrence.pk), name="rec", current_leg_id=leg_id, owner=uuid4())
        ManualRecordingLeg.objects.create(
            id=leg_id, recording=root, ordinal=1, started_at=occurrence.nominal_start, owner=root.owner, manifest={},
            state="published" if published else "writing", recovered=recovered, library_state=library_state,
            publication={"name": name or f"{occurrence.label.replace(' ', '-')}-{occurrence.nominal_start:%Y-%m-%d-%H%M}.m4a",
                         "duration_seconds": seconds} if published else {})
        RecordingCoverage.objects.create(occurrence=occurrence, recording=root, role="opened",
                                         begun_at=occurrence.nominal_start, ended_at=None if open_ else occurrence.nominal_end)
        return root

    def test_render(self):
        zone = station_zone()
        now = timezone.now()
        today = now.astimezone(zone).date()
        user = get_user_model().objects.create_superuser("release_b_fixture", "fixture@example.invalid", "fixture")
        self.client.force_login(user)
        ManualAircheckConfig.objects.bulk_create([ManualAircheckConfig(pk=1, enabled=True, register_library=False)])

        self.week({h: self.music for h in range(24)})
        from library.models import ScheduleBlock

        for weekday in range(5):
            ScheduleBlock.objects.filter(profile=self.profile, day_of_week=weekday, start_time__in=[
                time(6), time(7), time(8)]).update(rotation=self.morning)
        ScheduleBlock.objects.filter(profile=self.profile, start_time=time(12)).update(rotation=self.talk)
        ScheduleBlock.objects.filter(profile=self.profile, day_of_week=5, start_time=time(10)).update(
            rotation=None, playlist=self.special)

        morning = self.rule("rotation", rotation=self.morning, library="on", label="Morning Show")
        friday = today + timedelta(days=(4 - today.weekday()) % 7 or 7)
        self.rule("date", action="skip", date=friday, parent=morning)
        self.rule("weekly", action="skip", weekday=1, start_minute=360, parent=morning)
        self.rule("weekly", weekday=5, start_minute=600, mode="clock", label="Holiday Special")
        wednesday = today + timedelta(days=(2 - today.weekday()) % 7 or 7)
        self.rule("occurrence", date=wednesday, start_minute=720, label="Talk Hour interview")
        self.rule("clock", mode="clock", clock_start=time(23), clock_end=time(1), weekdays=[4, 5], label="Overnight check")

        def local_start(days_ago, hour):
            day = today - timedelta(days=days_ago)
            from aircheck.scheduling.timeline import to_utc

            return to_utc(day, hour * 60, zone)

        done = self.occurrence("Morning Show", local_start(1, 6), 180, "completed", self.morning, library="on",
                               actual_start=local_start(1, 6) + timedelta(seconds=2),
                               actual_end=local_start(1, 9) + timedelta(seconds=41),
                               outcome={"captured": {"covered_seconds": 10839, "wanted_seconds": 10839, "gaps": []}})
        self.recording(done, seconds=10839)
        combined = self.occurrence("Talk Hour", local_start(1, 12), 60, "completed", self.talk,
                                   actual_start=local_start(1, 12), actual_end=local_start(1, 13),
                                   outcome={"combined": True, "captured": {"covered_seconds": 3600, "wanted_seconds": 3600,
                                                                           "gaps": []}, "notes": ["combined_with_next"]})
        self.recording(combined, seconds=7210, library_state="disabled", name="Talk-Hour-and-Music-combined.m4a")
        partial = self.occurrence("Morning Show", local_start(2, 6), 180, "partial", self.morning, library="on",
                                  actual_start=local_start(2, 6), actual_end=local_start(2, 9),
                                  outcome={"recovered": True, "interruptions": 1, "captured": {
                                      "covered_seconds": 10560, "wanted_seconds": 10800,
                                      "gaps": [{"start": "07:12:03", "seconds": 240}]}})
        self.recording(partial, seconds=10560, recovered=True, library_state="review")
        self.occurrence("Holiday Special", local_start(3, 10), 60, "missed", self.special, mode="clock",
                        outcome={"reason": "not_aired"})
        cancelled = self.occurrence("Morning Show", local_start(4, 6), 180, "cancelled", self.morning,
                                    outcome={"reason": "operator_stopped_recording"})
        RecordingOccurrence.objects.filter(pk=cancelled.pk).update(cancelled_by=user, cancelled_at=local_start(4, 7))
        active = self.occurrence("Music", now - timedelta(minutes=24), 60, "active", self.music,
                                 actual_start=now - timedelta(minutes=24))
        self.recording(active, published=False, open_=True)

        status_reply = {"namespace": "manual-aircheck", "state": "recording", "ready": True, "intent_active": True,
                        "recording_id": str(RecordingCoverage.objects.get(occurrence=active).recording_id),
                        "preset": "he-aacv2-64", "capture_ready": True, "reserve_ok": True,
                        "geometry": {"rate": 48000, "channels": 2, "format": "S16_LE"},
                        "scheduler": {"tick_age_seconds": 0.4, "fault": None, "ticks": 5120,
                                      "recorder_unreachable_since": None},
                        "durable": {"intent": {"id": "fixture", "current_leg_id": "fixture"}}}
        with patch("aircheck.manual.protocol.request", return_value=status_reply):
            replies = {
                "recording": reverse("aircheck:recording"),
                "overview": reverse("aircheck:recording-overview"),
                "marks": reverse("aircheck:recording-schedule-marks"),
                "schedule": reverse("library:schedule"),
                "profiles": "/api/schedule/profiles/",
                "weekly": f"/api/schedule/?profile={self.profile.uuid}",
                "dated": f"/api/schedule/?profile={self.profile.uuid}&date={wednesday.isoformat()}",
                "manual_status": reverse("aircheck:manual-status"),
                "monitoring_status": reverse("monitoring:manual-aircheck-status"),
                "console": "/",
                "monitoring": "/monitoring/",
            }
            for name, url in replies.items():
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200, (name, response.content[:300]))
                emit(name, response.content.decode())
        emit("context", json.dumps({"profile": str(self.profile.uuid), "wednesday": wednesday.isoformat(),
                                    "now": now.isoformat()}))
