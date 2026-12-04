"""2.1-B Release B: program runs, occurrence identity and rule resolution.

Database-backed (disposable PostgreSQL through the guarded runner); no audio.
"""
from datetime import date, time, timedelta

from django.test import TestCase

from aircheck.models import RecordingRule
from aircheck.scheduling import resolve as resolver, timeline
from aircheck.tests.scheduled_recording_support import MONDAY, ZONE, ProgramFixture, local


class TimelineTests(ProgramFixture, TestCase):
    def test_multi_hour_program_is_one_run_without_hourly_splits(self):
        self.week({5: self.music, 6: self.morning, 7: self.morning, 8: self.morning, 9: self.music})
        runs = timeline.program_runs(local(MONDAY, 6), local(MONDAY, 9))
        morning = [r for r in runs if r.content == ("rotation", self.morning.pk)]
        self.assertEqual(len(morning), 1)
        self.assertEqual((morning[0].start, morning[0].end), (local(MONDAY, 6), local(MONDAY, 9)))
        self.assertEqual(morning[0].provenance, "schedule")

    def test_partial_hour_transitions_and_continuation_window(self):
        self.week({6: self.music, 7: self.music})
        self.block(0, 7, self.talk, minute=30)               # Monday 7:30 Talk; the 8:00 hour continues it
        self.block(0, 8, self.music, minute=15)
        runs = timeline.program_runs(local(MONDAY, 6), local(MONDAY, 9))
        talk = next(r for r in runs if r.content == ("rotation", self.talk.pk))
        self.assertEqual((talk.start, talk.end), (local(MONDAY, 7, 30), local(MONDAY, 8, 15)))

    def test_a_gap_hour_ends_the_run(self):
        self.block(0, 6, self.morning)
        self.block(0, 8, self.morning)
        runs = [r for r in timeline.program_runs(local(MONDAY, 5), local(MONDAY, 10)) if r.content]
        self.assertEqual([(r.start, r.end) for r in runs],
                         [(local(MONDAY, 6), local(MONDAY, 7)), (local(MONDAY, 8), local(MONDAY, 9))])

    def test_built_logs_are_authoritative_and_unprovenanced_logs_are_unverified(self):
        self.week({6: self.morning, 7: self.morning})
        self.log(MONDAY, 6, [(0, self.talk)])                 # built from Talk although the schedule now says Morning
        self.log(MONDAY, 7, [(0, self.morning)], provenance=False)
        runs = timeline.program_runs(local(MONDAY, 6), local(MONDAY, 8))
        self.assertEqual([(r.content, r.start_provenance) for r in runs],
                         [(("rotation", self.talk.pk), "log"), (("rotation", self.morning.pk), "unverified")])

    def test_dst_hours_are_walked_in_utc(self):
        spring, fall = date(2027, 3, 14), date(2027, 11, 7)
        self.assertEqual(len(timeline.local_hours(local(spring, 0), local(spring, 5), ZONE)), 4)
        self.assertEqual([h for _, _, h in timeline.local_hours(local(fall, 0), local(fall, 3), ZONE)], [0, 1, 1, 2])
        self.assertEqual(timeline.to_utc(spring, 150, ZONE), local(spring, 3))     # 2:30 does not exist
        self.assertEqual(timeline.to_utc(fall, 90, ZONE), local(fall, 1, 30, fold=0))
        self.week({1: self.talk})
        runs = [r for r in timeline.program_runs(local(fall, 0), local(fall, 4)) if r.content]
        self.assertEqual([(r.start, r.end) for r in runs], [(local(fall, 1), local(fall, 2))])
        self.assertEqual(runs[0].end - runs[0].start, timedelta(hours=2))  # the repeated hour airs twice


class ResolveTests(ProgramFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.week({5: self.music, 6: self.morning, 7: self.morning, 8: self.music, 9: self.talk, 10: self.music})

    def resolved(self, start=None, end=None, **kwargs):
        return resolver.resolve(start or local(MONDAY, 0), end or local(MONDAY, 23, 59), **kwargs)

    def test_four_scopes_name_the_same_stable_occurrence(self):
        rules = [self.rule("occurrence", date=MONDAY, start_minute=7 * 60 + 30),
                 self.rule("weekly", weekday=0, start_minute=6 * 60),
                 self.rule("rotation", rotation=self.morning)]
        found = [c for c in self.resolved() if c.content_id == self.morning.pk]
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].nominal_start, found[0].nominal_end), (local(MONDAY, 6), local(MONDAY, 8)))
        self.assertEqual(found[0].rule, rules[0])                      # the specific occurrence wins
        self.assertEqual(found[0].rule_ids, sorted(r.pk for r in rules))
        self.assertTrue(found[0].key.startswith(f"run|rotation:{self.morning.pk}|"))
        self.assertEqual(found[0].id, resolver.occurrence_id(found[0].key))
        self.block(MONDAY, 12, self.special)
        playlist = self.rule("playlist", playlist=self.special)
        special = [c for c in self.resolved() if c.content_kind == "playlist"]
        self.assertEqual([(c.rule, c.nominal_start) for c in special], [(playlist, local(MONDAY, 12))])

    def test_every_airing_rule_finds_each_run_separately(self):
        self.rule("rotation", rotation=self.music)
        starts = [c.nominal_start for c in self.resolved()]
        self.assertEqual(starts, [local(MONDAY, 5), local(MONDAY, 8), local(MONDAY, 10)])

    def test_exceptions_suppress_only_their_parent_and_skips_respect_precedence(self):
        every = self.rule("rotation", rotation=self.morning)
        self.rule("date", action="skip", date=MONDAY, parent=every)
        self.assertEqual(self.resolved(), [])
        excluded = self.resolved(include_excluded=True)
        self.assertEqual([(c.rule, bool(c.excluded_by)) for c in excluded], [(None, True)])
        self.assertEqual(len(self.resolved(local(MONDAY + timedelta(days=1), 0), local(MONDAY + timedelta(days=1), 23))), 1)
        weekly = self.rule("weekly", weekday=0, start_minute=6 * 60)
        self.assertEqual([c.rule for c in self.resolved()], [weekly])     # another rule still records it
        self.rule("weekly", action="skip", weekday=0, start_minute=6 * 60 + 30)
        self.assertEqual(self.resolved(), [])                               # a position skip beats both
        once = self.rule("occurrence", date=MONDAY, start_minute=7 * 60, mode="clock", library="off", label="Override")
        found = self.resolved()
        self.assertEqual([(c.rule, c.mode, c.library, c.label) for c in found], [(once, "clock", "off", "Override")])

    def test_standalone_clock_windows_cross_midnight_and_dst(self):
        self.rule("clock", mode="clock", clock_start=time(23, 30), clock_end=time(0, 30), weekdays=[0])
        found = self.resolved(local(MONDAY, 0), local(MONDAY, 23, 59))
        self.assertEqual([(c.nominal_start, c.nominal_end, c.mode) for c in found],
                         [(local(MONDAY, 23, 30), local(MONDAY + timedelta(days=1), 0, 30), "clock")])
        spring, fall = date(2027, 3, 14), date(2027, 11, 7)
        RecordingRule.objects.all().delete()
        self.rule("clock", mode="clock", clock_start=time(1, 30), clock_end=time(3, 30), weekdays=[6])
        window = self.resolved(local(spring, 0), local(spring, 23))[0]
        self.assertEqual(window.nominal_end - window.nominal_start, timedelta(hours=1))
        window = self.resolved(local(fall, 0), local(fall, 23))[0]
        self.assertEqual(window.nominal_start, local(fall, 1, 30, fold=0))
        self.assertEqual(window.nominal_end - window.nominal_start, timedelta(hours=3))
        RecordingRule.objects.all().delete()
        self.rule("clock", mode="clock", clock_start=time(1, 0), clock_end=time(1, 30), weekdays=[6])
        window = self.resolved(local(fall, 0), local(fall, 23))[0]
        self.assertEqual(window.nominal_end - window.nominal_start, timedelta(minutes=30))

    def test_unverified_provenance_records_the_nominal_window_by_clock(self):
        self.log(MONDAY, 6, [(0, self.morning)], provenance=False)
        self.rule("rotation", rotation=self.morning)
        found = self.resolved()
        self.assertEqual([(c.mode, c.provenance, c.notes) for c in found],
                         [("clock", "unverified", ["provenance_unavailable"])])

    def test_safe_names(self):
        self.rule("weekly", weekday=0, start_minute=6 * 60, label="Morning / Show: Live!")
        name = resolver.recording_name(self.resolved()[0], ZONE)
        self.assertEqual(name, "Morning-Show-Live-20270111-0600")
