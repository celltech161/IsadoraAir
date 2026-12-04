"""2.1-B Release B: shared fixtures for the scheduled-recording tests.

Not a test module. Rotations, a schedule profile, schedule rows and built logs
with or without program provenance, plus the engine's play evidence.
"""
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from aircheck.models import RecordingRule
from library.models import (LogItem, PlayEvent, PlayEventSegment, Playlist, PlaylistLog, Rotation, ScheduleBlock,
                            ScheduleProfile, ScheduleProfileState)

ZONE = ZoneInfo("America/Chicago")
UTC = dt_timezone.utc
MONDAY = date(2027, 1, 11)


def local(day, hour, minute=0, second=0, fold=0):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=ZONE, fold=fold).astimezone(UTC)


class ProgramFixture:
    """Rotations, a profile, schedule rows and built logs with or without provenance."""

    def setUp(self):
        super().setUp()
        self.profile, _ = ScheduleProfile.objects.get_or_create(name="Release B test schedule")
        ScheduleProfileState.objects.update_or_create(pk=1, defaults={"active_profile": self.profile,
                                                                      "default_profile": self.profile})
        self.morning = Rotation.objects.create(name="Morning Show")
        self.music = Rotation.objects.create(name="Music")
        self.talk = Rotation.objects.create(name="Talk Hour")
        self.special = Playlist.objects.create(name="Holiday Special")

    def block(self, day_or_weekday, hour, content, minute=0):
        fields = {"profile": self.profile, "start_time": time(hour, minute), "end_time": time(hour, minute)}
        fields["day_of_week" if isinstance(day_or_weekday, int) else "specific_date"] = day_or_weekday
        fields["playlist" if isinstance(content, Playlist) else "rotation"] = content
        return ScheduleBlock.objects.create(**fields)

    def week(self, hours):
        """{hour: content} every day of the week."""
        for weekday in range(7):
            for hour, content in hours.items():
                self.block(weekday, hour, content)

    def log(self, day, hour, segments, *, items=4, provenance=True):
        """A built log: segments = [(minute, content)], each producing ``items`` rows."""
        plan = [{"minute": minute, "kind": "playlist" if isinstance(c, Playlist) else "rotation", "id": c.pk,
                 "name": c.name, "block_id": None, "origin": "weekly", "elapsed": False} for minute, c in segments]
        log = PlaylistLog.objects.create(date=day, hour=hour, status="approved", schedule_profile=self.profile,
                                         segment_plan=plan if provenance else None)
        position, start = 0, local(day, hour)
        rows = []
        for minute, _ in segments:
            for index in range(items):
                rows.append(LogItem.objects.create(
                    playlist_log=log, position=position, scheduled_time=start + timedelta(minutes=minute + index),
                    track_title=f"{hour}:{minute}#{index}", segment_minute=minute if provenance else None,
                    origin=LogItem.ORIGIN_GENERATED_SCHEDULE))
                position += 1
        return log, rows

    def air(self, item, at, length=None, *, interrupted_at=None):
        """The engine's evidence for one aired element."""
        LogItem.objects.filter(pk=item.pk).update(played_at=at)
        event = PlayEvent.objects.create(log_item_id_snapshot=item.pk, started_at=at, track_title=item.track_title,
                                         duration_evidence_state="active")
        if length is not None:
            PlayEvent.objects.filter(pk=event.pk).update(ended_at=at + length, duration_evidence_state="complete")
        if interrupted_at is not None:
            PlayEvent.objects.filter(pk=event.pk).update(duration_evidence_state="interrupted")
            PlayEventSegment.objects.create(play_event=event, log_item_id_snapshot=item.pk, started_at=at,
                                            last_confirmed_at=interrupted_at, evidence_state="interrupted")
        return event

    def rule(self, kind, **fields):
        rule = RecordingRule(uuid=uuid4(), kind=kind, **fields)
        rule.full_clean()
        rule.save()
        return rule
