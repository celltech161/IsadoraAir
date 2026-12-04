"""2.1-B Release B: recording rules and program provenance in built logs.

Database-backed (disposable PostgreSQL through the guarded runner); no audio.
"""
from datetime import time
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import TestCase, TransactionTestCase

from aircheck.models import RecordingRule
from aircheck.tests.scheduled_recording_support import MONDAY, ProgramFixture, local
from library.models import LogItem
from library.services import log_builder
from library.tests.test_schedule_minute_resolution_3_1c import MONDAY as BUILD_DAY, BuilderFixtures


class RuleValidationTests(ProgramFixture, TestCase):
    def test_each_scope_requires_its_own_fields_only(self):
        self.rule("occurrence", date=MONDAY, start_minute=360)
        self.rule("weekly", weekday=0, start_minute=360)
        self.rule("rotation", rotation=self.morning)
        self.rule("playlist", playlist=self.special)
        self.rule("clock", mode="clock", clock_start=time(23, 0), clock_end=time(1, 0), weekdays=[4, 5])
        bad = [dict(kind="occurrence", date=MONDAY), dict(kind="weekly", weekday=0, start_minute=360, rotation=self.morning),
               dict(kind="rotation"), dict(kind="clock", mode="clock", clock_start=time(1), clock_end=time(1), weekdays=[1]),
               dict(kind="clock", mode="program", clock_start=time(1), clock_end=time(2), weekdays=[1]),
               dict(kind="clock", mode="clock", clock_start=time(1), clock_end=time(2)),
               dict(kind="clock", mode="clock", clock_start=time(1, 0, 30), clock_end=time(2), weekdays=[1]),
               dict(kind="weekly", weekday=7, start_minute=0), dict(kind="date", date=MONDAY),
               dict(kind="rotation", rotation=self.morning, weekdays=[1])]
        for fields in bad:
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                RecordingRule(uuid=uuid4(), **fields).full_clean()

    def test_exceptions_belong_to_a_record_rule_and_name_a_date_or_position(self):
        parent = self.rule("rotation", rotation=self.morning)
        self.rule("date", action="skip", date=MONDAY, parent=parent)
        self.rule("occurrence", action="skip", date=MONDAY, start_minute=360, parent=parent)
        with self.assertRaises(ValidationError):
            RecordingRule(uuid=uuid4(), kind="rotation", action="skip", rotation=self.music, parent=parent).full_clean()
        skip = self.rule("weekly", action="skip", weekday=0, start_minute=360)
        with self.assertRaises(ValidationError):
            RecordingRule(uuid=uuid4(), kind="date", action="skip", date=MONDAY, parent=skip).full_clean()
        with self.assertRaises(ValidationError):
            RecordingRule(uuid=uuid4(), kind="rotation", rotation=self.music, parent=parent).full_clean()

    def test_descriptions_are_plain_language(self):
        self.assertEqual(str(self.rule("weekly", weekday=0, start_minute=360)),
                         "Record the program at 6:00 AM every Monday")
        self.assertIn("Do not record anything on Mon Jan 11, 2027",
                      str(self.rule("date", action="skip", date=MONDAY, parent=self.rule("rotation", rotation=self.music))))


class ProvenanceBuildTests(BuilderFixtures, TransactionTestCase):
    """The real hour builder records which segment produced each item."""

    def setUp(self):
        super().setUp()
        self.build_builder_fixtures()
        self.rot_a = self.direct_rotation("Prov A", self.tracks("A", 6))
        self.rot_b = self.direct_rotation("Prov B", self.tracks("B", 6))

    def test_built_hour_records_segment_plan_and_item_minutes(self):
        self.schedule(10, (0, self.rot_a), (30, self.rot_b))
        log, error = log_builder.build_hour_log(BUILD_DAY, 10)
        self.assertIsNone(error)
        log.refresh_from_db()
        self.assertEqual([(e["minute"], e["kind"], e["id"], e["origin"]) for e in log.segment_plan],
                         [(0, "rotation", self.rot_a.pk, "weekly"), (30, "rotation", self.rot_b.pk, "weekly")])
        rows = list(log.items.order_by("position").values_list("track_title", "segment_minute"))
        self.assertTrue(rows)
        self.assertTrue(all(minute == (0 if title.startswith("A") else 30) for title, minute in rows), rows)
        filled = log_builder.append_fill_items(log, [{"scheduled_time": local(BUILD_DAY, 10, 59),
                                                       "track": self.tracks("F", 1)[0], "category": self.category}],
                                               start_position=len(rows))
        self.assertIsNone(LogItem.objects.get(pk=filled[0].pk).segment_minute)

    def test_direct_and_legacy_paths(self):
        playlist = self.playlist_of("Direct", self.tracks("P", 2))
        log, error = log_builder._build_from_playlist(BUILD_DAY, 11, playlist)
        self.assertIsNone(error)
        log.refresh_from_db()
        self.assertEqual([(e["kind"], e["id"], e["origin"]) for e in log.segment_plan],
                         [("playlist", playlist.pk, None)])
        log, error = log_builder._persist_log(BUILD_DAY, 12, [{"position": 0, "scheduled_time": local(BUILD_DAY, 12),
                                                                 "track": self.tracks("L", 1)[0],
                                                                 "category": self.category, "segment_minute": 0}])
        log.refresh_from_db()
        self.assertIsNone(log.segment_plan)
        self.assertIsNone(log.items.get().segment_minute)            # no plan, so no attribution
