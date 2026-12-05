"""2.1-B Release B: actual-air boundaries from the engine's play evidence.

Database-backed (disposable PostgreSQL through the guarded runner); no audio.
"""
from datetime import timedelta

from django.test import TestCase

from aircheck.scheduling import evidence, resolve as resolver
from aircheck.tests.scheduled_recording_support import MONDAY, ZONE, ProgramFixture, local
from library.models import LogItem, PlayEvent, PlayEventSegment


class EvidenceTests(ProgramFixture, TestCase):
    def setUp(self):
        super().setUp()
        _, self.a = self.log(MONDAY, 6, [(0, self.morning)], items=3)
        _, self.b = self.log(MONDAY, 7, [(0, self.talk)], items=3)
        self.rule("rotation", rotation=self.morning)
        self.occurrence = resolver.resolve(local(MONDAY, 6), local(MONDAY, 7))[0]
        self.next_run = ("rotation", self.talk.pk, local(MONDAY, 7), local(MONDAY, 8))
        self.minute = timedelta(minutes=1)

    def bounds(self, now):
        return evidence.program_boundaries(self.occurrence, self.next_run, now, zone=ZONE)

    def test_start_is_the_first_aired_member_including_an_early_start(self):
        self.assertIsNone(self.bounds(local(MONDAY, 6, 5)).start)
        early = local(MONDAY, 5, 59, 20)
        self.air(self.a[0], early, timedelta(seconds=40))
        found = self.bounds(local(MONDAY, 6, 1))
        self.assertEqual((found.start, found.airing, found.end), (early, False, None))

    def test_end_keeps_the_fade_and_overlap_into_the_next_program(self):
        self.air(self.a[0], local(MONDAY, 6), 20 * self.minute)
        self.air(self.a[1], local(MONDAY, 6, 20), 20 * self.minute)
        last = self.air(self.a[2], local(MONDAY, 6, 40), None)          # runs long past 7:00
        self.assertIsNone(self.bounds(local(MONDAY, 7, 1)).end)        # still airing: never cut at nominal end
        PlayEventSegment.objects.create(play_event=last, started_at=last.started_at,
                                        last_confirmed_at=local(MONDAY, 7, 2, 10))
        self.air(self.b[0], local(MONDAY, 7, 2, 10), 4 * self.minute)   # next program starts during the fade
        found = self.bounds(local(MONDAY, 7, 2, 12))
        self.assertTrue(found.airing)
        self.assertIsNone(found.end)
        PlayEvent.objects.filter(pk=last.pk).update(ended_at=local(MONDAY, 7, 2, 16), duration_evidence_state="complete")
        found = self.bounds(local(MONDAY, 7, 2, 17))
        self.assertEqual((found.end, found.reason, found.next_start),
                         (local(MONDAY, 7, 2, 16), "next_program_started", local(MONDAY, 7, 2, 10)))

    def test_inserts_and_live_fill_without_segments_stay_with_their_program(self):
        log = self.a[0].playlist_log
        fill = LogItem.objects.create(playlist_log=log, position=10, scheduled_time=local(MONDAY, 6, 59),
                                      origin=LogItem.ORIGIN_LIVE_FILL)
        self.air(self.a[0], local(MONDAY, 6), 58 * self.minute)
        self.air(fill, local(MONDAY, 6, 58), 3 * self.minute)
        members = evidence.member_items("rotation", self.morning.pk, local(MONDAY, 6), local(MONDAY, 7))
        self.assertEqual([m[1] for m in members], [self.a[0].pk, fill.pk])
        self.air(self.b[0], local(MONDAY, 7, 1), self.minute)
        self.assertEqual(self.bounds(local(MONDAY, 7, 2)).end, local(MONDAY, 7, 1))

    def test_interrupted_element_ends_at_its_last_confirmation(self):
        self.air(self.a[0], local(MONDAY, 6), None, interrupted_at=local(MONDAY, 6, 59, 30))
        self.air(self.b[0], local(MONDAY, 7), self.minute)
        self.assertEqual(self.bounds(local(MONDAY, 7, 0, 5)).end, local(MONDAY, 6, 59, 30))

    def test_unobserved_next_program_and_not_aired(self):
        self.air(self.a[0], local(MONDAY, 6), 61 * self.minute)
        self.assertIsNone(self.bounds(local(MONDAY, 7, 1, 10)).end)          # idle for under 20 s
        found = self.bounds(local(MONDAY, 7, 1, 30))
        self.assertEqual((found.end, found.reason), (local(MONDAY, 7, 1), "next_program_not_observed"))
        PlayEvent.objects.all().update(ended_at=None, duration_evidence_state="active")
        found = self.bounds(local(MONDAY, 7, 31))
        self.assertEqual(found.reason, "end_not_observed")
        PlayEvent.objects.all().delete()
        LogItem.objects.update(played_at=None)
        self.air(self.b[0], local(MONDAY, 7), self.minute)
        self.assertTrue(self.bounds(local(MONDAY, 7, 1)).not_aired)

    def test_unprovenanced_logs_contribute_no_members(self):
        _, rows = self.log(MONDAY, 8, [(0, self.morning)], provenance=False)
        self.air(rows[0], local(MONDAY, 8), self.minute)
        self.assertEqual(evidence.member_items("rotation", self.morning.pk, local(MONDAY, 8), local(MONDAY, 9)), [])
