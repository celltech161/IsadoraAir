"""2.1-B Release D (D4): Program Name defaults and Library artist/title.

Resolution and naming are database-backed (disposable PostgreSQL through the
guarded runner). The end-to-end registration case drives the real recorder,
encoder, publication worker and sync_track_file.
"""
from datetime import date, time, timedelta
from uuid import uuid4

from django.test import TestCase, override_settings

from aircheck.models import (ManualRecording, ManualRecordingLeg, RecordingCoverage, RecordingOccurrence,
                             RecordingRule)
from aircheck.scheduling import resolve as resolver
from aircheck.scheduling.coordinator import Coordinator, ns
from aircheck.scheduling.publication import library_metadata
from aircheck.tests.scheduled_recording_support import MONDAY, UTC, ZONE, ProgramFixture, local
from aircheck.tests.test_scheduled_recording_coordinator import Harness


class GeneratedNameTests(ProgramFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.week({5: self.music, 6: self.morning, 7: self.morning, 8: self.music, 9: self.talk, 10: self.music,
                   23: self.talk})

    def resolved(self, start=None, end=None, **kwargs):
        return resolver.resolve(start or local(MONDAY, 0), end or local(MONDAY, 22), zone=ZONE, **kwargs)

    def test_default_is_the_program_name_and_its_station_local_date(self):
        self.rule("weekly", weekday=0, start_minute=6 * 60)
        [found] = self.resolved()
        self.assertEqual(found.label, "Morning Show - 2027-01-11")
        self.assertEqual((found.program, found.generated), ("Morning Show", True))
        self.assertEqual(found.identity, {"program": "Morning Show", "generated": True})

    def test_weekly_rule_names_each_airing_by_its_own_date(self):
        self.rule("weekly", weekday=0, start_minute=6 * 60)
        found = self.resolved(local(MONDAY, 0), local(MONDAY + timedelta(days=15), 0))
        self.assertEqual([c.label for c in found],
                         ["Morning Show - 2027-01-11", "Morning Show - 2027-01-18", "Morning Show - 2027-01-25"])

    def test_content_wide_rule_names_every_airing(self):
        self.rule("rotation", rotation=self.music)
        found = self.resolved(local(MONDAY, 0), local(MONDAY + timedelta(days=1), 12))
        self.assertEqual([c.label for c in found],
                         ["Music - 2027-01-11"] * 3 + ["Music - 2027-01-12"] * 3)
        self.block(MONDAY, 12, self.special)
        self.rule("playlist", playlist=self.special)
        special = [c for c in self.resolved() if c.content_kind == "playlist"]
        self.assertEqual([c.label for c in special], ["Holiday Special - 2027-01-11"])

    def test_one_time_rule(self):
        self.rule("occurrence", date=MONDAY + timedelta(days=7), start_minute=9 * 60)
        found = self.resolved(local(MONDAY, 0), local(MONDAY + timedelta(days=8), 0))
        self.assertEqual([c.label for c in found], ["Talk Hour - 2027-01-18"])

    def test_custom_name_is_kept_verbatim_and_marked_custom(self):
        self.rule("weekly", weekday=0, start_minute=6 * 60, label="Ask A Kansan Special")
        [found] = self.resolved()
        self.assertEqual((found.label, found.generated), ("Ask A Kansan Special", False))
        self.assertEqual(resolver.recording_name(found, ZONE), "Ask-A-Kansan-Special-20270111-0600")
        # A custom name that merely looks like a generated one stays custom.
        RecordingRule.objects.update(label="Morning Show - 2027-01-11")
        [found] = self.resolved()
        self.assertFalse(found.generated)

    def test_file_name_carries_the_date_exactly_once(self):
        self.rule("weekly", weekday=0, start_minute=6 * 60)
        [found] = self.resolved()
        name = resolver.recording_name(found, ZONE)
        self.assertEqual(name, "Morning-Show-20270111-0600")
        self.assertNotIn("2027-01-11", name)

    def test_station_local_date_not_utc_date(self):
        self.rule("rotation", rotation=self.talk)
        [found] = [c for c in self.resolved(local(MONDAY, 22), local(MONDAY, 23, 59))
                   if c.nominal_start == local(MONDAY, 23)]
        self.assertEqual(found.nominal_start.astimezone(UTC).date(), date(2027, 1, 12))     # already Tuesday in UTC
        self.assertEqual(found.label, "Talk Hour - 2027-01-11")
        self.assertEqual(resolver.recording_name(found, ZONE), "Talk-Hour-20270111-2300")

    def test_program_crossing_midnight_keeps_its_start_date(self):
        tuesday = MONDAY + timedelta(days=1)
        self.week({0: self.talk})                               # Monday 23:00 runs into Tuesday 01:00
        self.rule("occurrence", date=MONDAY, start_minute=23 * 60)
        [found] = self.resolved(local(MONDAY, 22), local(tuesday, 2))
        self.assertEqual((found.nominal_start, found.nominal_end), (local(MONDAY, 23), local(tuesday, 1)))
        self.assertEqual(found.label, "Talk Hour - 2027-01-11")

    def test_dst_days(self):
        spring, fall = date(2027, 3, 14), date(2027, 11, 7)
        RecordingRule.objects.all().delete()
        self.week({1: self.talk, 3: self.morning})
        self.rule("rotation", rotation=self.talk)
        self.rule("rotation", rotation=self.morning)
        found = self.resolved(local(fall, 0), local(fall, 5))
        self.assertEqual([(c.label, c.nominal_end - c.nominal_start) for c in found if c.content_id == self.talk.pk],
                         [("Talk Hour - 2027-11-07", timedelta(hours=2))])   # the repeated 1 AM hour airs twice
        found = self.resolved(local(spring, 0), local(spring, 5))
        self.assertEqual([c.label for c in found if c.content_id == self.morning.pk], ["Morning Show - 2027-03-14"])
        self.assertEqual([resolver.recording_name(c, ZONE) for c in found if c.content_id == self.morning.pk],
                         ["Morning-Show-20270314-0300"])

    def test_standalone_clock_window_default(self):
        self.rule("clock", mode="clock", clock_start=time(23, 30), clock_end=time(0, 30), weekdays=[0])
        [found] = [c for c in self.resolved(local(MONDAY, 0), local(MONDAY, 23, 59)) if c.content_kind == ""]
        self.assertEqual((found.label, found.program, found.generated),
                         ("Clock recording - 2027-01-11", "Clock recording", True))
        self.assertEqual(resolver.recording_name(found, ZONE), "Clock-recording-20270111-2330")


class StoredIdentityTests(ProgramFixture, TestCase):
    """Occurrence rows carry the naming identity; rows from before Release D keep their names."""

    def setUp(self):
        super().setUp()
        self.week({6: self.morning, 7: self.talk})
        self.coordinator = Coordinator(transport=None, zone=ZONE, now=lambda: local(MONDAY, 5, 45))

    def monday(self):
        return RecordingOccurrence.objects.get(nominal_start=local(MONDAY, 6))

    def test_refresh_stores_identity_and_file_name_has_no_duplicate_date(self):
        self.rule("rotation", rotation=self.morning)
        self.coordinator.refresh(local(MONDAY, 5, 45), {"pre_roll": 5, "post_roll": 5})
        row = self.monday()
        self.assertEqual(row.label, "Morning Show - 2027-01-11")
        self.assertEqual(row.evidence["name"], {"program": "Morning Show", "generated": True})
        self.assertEqual((row.pre_roll, row.post_roll), (5, 5))           # D1: program rows carry the handles
        self.assertEqual(resolver.recording_name(row, ZONE), "Morning-Show-20270111-0600")

    def test_pre_release_d_rows_keep_their_names(self):
        rule = self.rule("rotation", rotation=self.morning)
        candidate = resolver.resolve(local(MONDAY, 5), local(MONDAY, 9), zone=ZONE)[0]
        legacy = RecordingOccurrence.objects.create(
            id=candidate.id, key=candidate.key, mode="program", content_kind="rotation", content_id=self.morning.pk,
            label="Morning Show", nominal_start=candidate.nominal_start, nominal_end=candidate.nominal_end,
            rule=rule, rule_ids=[rule.pk], state="active", evidence={"next": None})
        self.assertEqual(resolver.recording_name(legacy, ZONE), "Morning-Show-20270111-0600")
        self.coordinator.refresh(local(MONDAY, 6, 5), {"pre_roll": 5, "post_roll": 5})
        legacy.refresh_from_db()
        self.assertEqual(legacy.label, "Morning Show")                   # an active row is never renamed
        self.assertEqual((legacy.pre_roll, legacy.post_roll), (0, 0))     # nor re-timed

    def test_scheduled_rows_adopt_the_rules_current_name(self):
        rule = self.rule("rotation", rotation=self.morning)
        self.coordinator.refresh(local(MONDAY, 5, 45), {"pre_roll": 0, "post_roll": 0})
        self.assertEqual(self.monday().label, "Morning Show - 2027-01-11")
        RecordingRule.objects.filter(pk=rule.pk).update(label="Breakfast Club")
        self.coordinator.refresh(local(MONDAY, 5, 46), {"pre_roll": 0, "post_roll": 0})
        row = self.monday()
        self.assertEqual((row.label, row.evidence["name"]["generated"]), ("Breakfast Club", False))
        self.assertEqual(resolver.recording_name(row, ZONE), "Breakfast-Club-20270111-0600")


class LibraryMetadataTests(ProgramFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.week({6: self.morning, 7: self.talk})

    def occurrence(self, content, start, label, *, generated=True, mode="program", identity=True):
        key = f"run|{'rotation' if content else 'clock'}:{content.pk if content else 0}|{start.isoformat()}"
        evidence = {"name": {"program": content.name if content else "Clock recording", "generated": generated}}
        return RecordingOccurrence.objects.create(
            id=uuid4(), key=key, mode=mode, content_kind="rotation" if content else "",
            content_id=content.pk if content else None, label=label, nominal_start=start,
            nominal_end=start + timedelta(hours=1), state="completed", evidence=evidence if identity else {},
            # Corrections D4.1: a file is attributed to a program by its actual air, so the fixture has one.
            actual_start=start, actual_end=start + timedelta(hours=1))

    def recording(self, opener=None, *, joined=(), ordinal=0, recovered=False, at=None):
        root_id = uuid4()
        authority = f"scheduler:{opener.pk}" if opener else "user:7"
        root = ManualRecording.objects.create(id=root_id, open=False, state="closed",
                                              requested_at=at or local(MONDAY, 5, 58, 30),
                                              applied={"station_zone": "America/Chicago"}, authority=authority,
                                              name="x", current_leg_id=root_id, owner=uuid4())
        if opener:
            RecordingCoverage.objects.create(occurrence=opener, recording=root, role="opened",
                                             begun_at=opener.nominal_start)
        for index, occurrence in enumerate(joined):
            RecordingCoverage.objects.create(occurrence=occurrence, recording=root, role="associated",
                                             begun_at=occurrence.nominal_start + timedelta(seconds=index))
        # Corrections D4.1: the leg's recorded span (as the recorder reports it) holds every program here.
        carried = ([opener] if opener else []) + list(joined)
        result = {"first_sample_utc_ns": ns(min(o.actual_start for o in carried) - timedelta(seconds=90)),
                  "end_sample_utc_ns": ns(max(o.actual_end for o in carried) + timedelta(seconds=30))} if carried else {}
        return ManualRecordingLeg.objects.create(id=uuid4() if ordinal else root_id, recording=root, ordinal=ordinal,
                                                 started_at=root.requested_at, owner=root.owner, manifest={},
                                                 state="published", recovered=recovered, result=result)

    def test_scheduled_program(self):
        opener = self.occurrence(self.morning, local(MONDAY, 6), "Morning Show - 2027-01-11")
        self.assertEqual(library_metadata(self.recording(opener)), ("Morning Show", "Morning Show - 2027-01-11"))

    def test_custom_program_name(self):
        opener = self.occurrence(self.morning, local(MONDAY, 6), "Ask A Kansan", generated=False)
        self.assertEqual(library_metadata(self.recording(opener)), ("Morning Show", "Ask A Kansan"))

    def test_combined_recording_names_every_program_it_carried(self):
        opener = self.occurrence(self.morning, local(MONDAY, 6), "Morning Show - 2027-01-11")
        joined = self.occurrence(self.talk, local(MONDAY, 7), "Talk Hour - 2027-01-11")
        self.assertEqual(library_metadata(self.recording(opener, joined=[joined])),
                         ("Morning Show", "Morning Show - 2027-01-11 + Talk Hour - 2027-01-11"))

    def test_continuation_and_recovered_legs(self):
        opener = self.occurrence(self.morning, local(MONDAY, 6), "Morning Show - 2027-01-11")
        leg = self.recording(opener, ordinal=1, recovered=True)
        self.assertEqual(library_metadata(leg), ("Morning Show", "Morning Show - 2027-01-11 (part 2) (recovered)"))

    def test_manual_recording(self):
        leg = self.recording(None, at=local(MONDAY, 14, 5, 30))
        self.assertEqual(library_metadata(leg), ("Aircheck", "Manual Aircheck - 2027-01-11 14:05"))

    def test_clock_window_and_pre_release_d_occurrence(self):
        window = self.occurrence(None, local(MONDAY, 9), "Clock recording - 2027-01-11", mode="clock")
        self.assertEqual(library_metadata(self.recording(window)), ("Aircheck", "Clock recording - 2027-01-11"))
        legacy = self.occurrence(self.talk, local(MONDAY, 7), "Talk Hour", identity=False)
        self.assertEqual(library_metadata(self.recording(legacy)), ("Talk Hour", "Talk Hour"))

    def test_long_titles_are_bounded(self):
        opener = self.occurrence(self.morning, local(MONDAY, 6), "M" * 160)
        joined = self.occurrence(self.talk, local(MONDAY, 7), "T" * 160)
        artist, title = library_metadata(self.recording(opener, joined=[joined], recovered=True))
        self.assertLessEqual(len(title), 255)
        self.assertTrue(title.endswith("… (recovered)"))


class RegisteredTrackTests(Harness):
    def test_registered_track_uses_the_recording_identity_not_the_file_name(self):
        from library.models import Category, CategoryKind, Track

        kind = CategoryKind.objects.create(code="ARCHIVE", name="Archive")
        Category.objects.create(code=self.destination_path.name, name="Aircheck", kind=kind)
        a, b = self.log(6, self.morning), self.log(7, self.talk)
        self.rule("rotation", rotation=self.morning, library="on")
        self.start_recorder(register=True)
        self.airs(a[0], self.at(30), 30)
        self.airs(b[0], self.at(60), 20)
        self.until(self.concluded(self.morning))
        self.settle()
        with override_settings(LIBRARY_ROOT=self.destination_path.parent):
            for _ in range(6):
                self.worker.tick()
        leg = ManualRecordingLeg.objects.get()
        self.assertEqual(leg.library_state, "registered", leg.problem)
        track = Track.objects.get(pk=leg.library_track_id)
        self.assertEqual((track.artist.name, track.title), ("Morning Show", "Morning Show - 2027-01-11"))
        self.assertFalse(track.ready2air)
        self.assertTrue(leg.publication["name"].startswith("Morning-Show-20270111-0600-"))
