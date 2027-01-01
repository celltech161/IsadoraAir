"""r0199: what the event "Hour log selection needs attention" says about its hour, and that it goes on saying it."""
import json
import random
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from library.models import (Category, Holiday, LogItem, MediaReview, Playlist, PlaylistItem, Rotation, RotationSlot, ScheduleProfile)
from library.services import log_builder, selection_warnings
from library.tests.test_rotation_policy import Station
from monitoring.models import SystemEvent

EVERYWHERE = lambda path: True  # noqa: E731


class Warnings(Station):
    def setUp(self):
        self.hour = timezone.localtime().replace(hour=14, minute=0, second=0, microsecond=0) + timedelta(days=3)
        self.enterContext(patch.object(log_builder, "print", create=True))
        for _ in range(40):
            self.track(self.rock)
        self.policy()

    def rotation(self, *slots):
        rotation = Rotation.objects.create(name=f"Rotation {Rotation.objects.count()}")
        for position, slot in enumerate(slots):
            RotationSlot.objects.create(rotation=rotation, position=position,
                                        **({"category": slot} if isinstance(slot, Category) else {"track": slot, "category": slot.category}))
        return rotation

    def spoken(self, name, count=0, **values):
        category = Category.objects.create(code=name.upper()[:8], name=name, kind=self.talk)
        return category, [self.track(category, **{"duration_seconds": 30, **values}) for _ in range(count)]

    def hold(self, track):
        MediaReview.objects.create(track=track, current=True, decision=MediaReview.Decision.HELD, created_at=timezone.now(),
                                   ready_before=True, ready_after=True)

    def build(self, *sources, target=3600, profile=None):
        """Sources: a Rotation, or (minute, Rotation or Playlist). The log, and the event's detail."""
        plans = []
        for source in sources:
            minute, source = source if isinstance(source, tuple) else (0, source)
            plans.append(log_builder.SegmentPlan(kind="playlist" if isinstance(source, Playlist) else "rotation", source=source, start_minute=minute))
        log, error = log_builder._build_hour_from_plans(self.hour.date(), 14, plans, target, profile)
        self.assertIsNone(error)
        event = SystemEvent.objects.filter(title=log_builder.ATTENTION_TITLE).order_by("-pk").first()
        return log, event and event.detail

    def said(self, detail):
        return selection_warnings.describe(log_builder.ATTENTION_TITLE, detail, EVERYWHERE)

    def test_every_way_a_slot_stays_empty(self):
        empty, _ = self.spoken("Empty")
        unready, _ = self.spoken("Unready", 2, ready=False)
        held, tracks = self.spoken("Held", 2)
        for track in tracks:
            self.hold(track)
        blocked, _ = self.spoken("Blocked", 3, blocked_slots=list(range(168)))
        rotation = self.rotation(empty, self.rock, unready, held, blocked, *[self.rock] * 18)
        profile = ScheduleProfile.objects.create(name="Weekend")
        _, detail = self.build(rotation, profile=profile)
        slots = detail["unfilled_slots"]
        self.assertEqual([(s["slot"], s["category"], s["counts"]) for s in slots], [
            (1, "Empty", {"tracks": 0}), (3, "Unready", {"tracks": 2, "ready_to_air": 0}),
            (4, "Held", {"tracks": 2, "ready_to_air": 2, "not_on_hold": 0}),
            (5, "Blocked", {"tracks": 3, "ready_to_air": 3, "not_on_hold": 3, "usable_at_this_hour": 0})])
        first = slots[1]
        self.assertEqual({key: first[key] for key in ("slots", "at", "after_items", "remaining_seconds", "source", "source_name", "source_id",
                                                      "segment_start", "segment_end", "category_id", "holidays")},
                         {"slots": 23, "at": "14:03:20", "after_items": 1, "remaining_seconds": 3400.0, "source": "rotation",
                          "source_name": rotation.name, "source_id": rotation.pk, "segment_start": "14:00", "segment_end": "15:00",
                          "category_id": unready.pk, "holidays": []})
        said = self.said(detail)
        self.assertEqual(said["headline"], f"{self.hour:%a %b} {self.hour.day}, 14:00: 4 slots left empty")
        self.assertEqual(said["lines"][1], f"Rotation '{rotation.name}', slot 3 of 23, due at 14:03:20: Unready left empty. "
                                           "None of the category's 2 Track(s) is Ready to Air.")
        self.assertIn("Schedule profile: Weekend.", said["lines"])
        self.assertNotIn("optional", json.dumps(said).lower())
        self.assertEqual([link["label"] for link in said["links"]], ["Hour log", f"Rotation {rotation.name}", "Category Health"])

    def test_nothing_that_fits(self):
        long, _ = self.spoken("Long", 1, duration_seconds=900)
        _, detail = self.build(self.rotation(*[self.rock] * 17, long, long))
        self.assertIn("usable Track(s) fits the", detail["unfilled_slots"][0]["reason"])
        self.assertEqual(detail["unfilled_slots"][0]["counts"]["usable_at_this_hour"], 1)

    def test_a_holiday_slot_says_what_it_looked_for(self):
        Holiday.objects.create(code="SWDAY", name="SW Day", month=self.hour.month, day=self.hour.day, ramp_in_days=0, ramp_out_days=0,
                               max_share=1, max_weight_boost=0)
        none = Category.objects.create(code="SWNONE", name="None", kind=self.music)
        _, detail = self.build(self.rotation(none, *[self.rock] * 20))
        self.assertEqual(detail["unfilled_slots"][0]["holidays"], ["SWDAY"])
        self.assertIn("A holiday Track (SWDAY) was looked for first.", self.said(detail)["lines"][0])

    def test_loosened_separation_is_named_and_alone_no_warning(self):
        ident, _ = self.spoken("Ident", 1, duration_seconds=10)
        slots = [ident, self.rock] * 18 + [self.rock]
        _, detail = self.build(self.rotation(*slots))
        self.assertIsNone(detail)
        empty, _ = self.spoken("Empty")
        _, detail = self.build(self.rotation(empty, *slots))
        self.assertGreaterEqual(detail["relaxed_picks"], 15)
        self.assertEqual(len(detail["relaxed_slots"]), 12)
        self.assertEqual({key: detail["relaxed_slots"][0][key] for key in ("slot", "category", "how")}, {"slot": 4, "category": "Ident", "how": "repeat"})
        self.assertIn("a repeat within the hour", " ".join(self.said(detail)["lines"]))

    def test_a_missed_landing_has_its_sign_and_what_followed(self):
        few = Category.objects.create(code="SWFEW", name="Few", kind=self.music)
        for _ in range(5):
            self.track(few, duration_seconds=200)
        rotation = self.rotation(*[few] * 4)
        log, detail = self.build(rotation, target=1110)
        self.assertEqual(detail["landing_errors"], [310.0])
        landing = detail["landings"][0]
        self.assertEqual((landing["error_seconds"], landing["target_seconds"], landing["selected_seconds"], landing["slot"], landing["kind"]),
                         (-310.0, 1110.0, 800.0, 4, "music run"))
        self.assertEqual(landing["tolerance_seconds"], log_builder.DURATION_FIT_MARGIN)
        self.assertEqual(landing["segment_end"], "15:00")                    # the target was short because the hour began late
        self.assertIn(f"Hour 14:00, rotation '{rotation.name}': the music up to slot 4 was to end at 15:00 and ended 310.0 s early", detail["reasons"][0])
        self.assertIn("landing missed by 310 s", self.said(detail)["headline"])
        late = dict(landing, error_seconds=42.0, error_with_filler_seconds=42.0)
        self.assertTrue(log_builder.landing_text(late).endswith("ended 42.0 s late (tolerance 30 s)"), log_builder.landing_text(late))

    def test_two_segments_and_a_partial_hour(self):
        empty, _ = self.spoken("Empty")
        first, second = self.rotation(*[self.rock] * 20), self.rotation(self.rock, empty, *[self.rock] * 20)
        _, detail = self.build((0, first), (30, second))
        slot = detail["unfilled_slots"][0]
        self.assertEqual((slot["source_name"], slot["segment_start"], slot["segment_end"], slot["slot"]), (second.name, "14:30", "15:00", 2))
        self.assertTrue("14:3" in slot["at"][:4], slot)
        _, detail = self.build((45, second))
        slot = detail["unfilled_slots"][0]
        self.assertEqual((slot["segment_start"], slot["at"]), ("14:45", "14:48:20"))

    def test_a_held_fixed_slot_is_named_without_a_warning_of_its_own(self):
        fixed = self.track(self.news, title="Fixed Item", duration_seconds=30)
        self.hold(fixed)
        self.assertIsNone(self.build(self.rotation(fixed, *[self.rock] * 20))[1])
        empty, _ = self.spoken("Empty")
        _, detail = self.build(self.rotation(fixed, empty, *[self.rock] * 20))
        self.assertEqual([(s["slot"], s["title"]) for s in detail["held_slots"]], [(1, "Fixed Item")])
        self.assertIn("Slot 1 at 14:00:00: 'Fixed Item' is on hold and was left out.", self.said(detail)["lines"])

    def test_it_says_the_same_after_everything_has_changed(self):
        empty, _ = self.spoken("Empty")
        rotation = self.rotation(empty, *[self.rock] * 20)
        _, detail = self.build(rotation)
        before = self.said(detail)
        Category.objects.filter(pk=empty.pk).update(name="Renamed")
        rotation.name = "Other"
        rotation.save()
        rotation.slots.all().delete()
        self.assertEqual(self.said(SystemEvent.objects.get(title=log_builder.ATTENTION_TITLE).detail), before)

    def test_the_event_stays_small(self):
        empty, _ = self.spoken("Empty " + "x" * 80)
        _, detail = self.build(self.rotation(*[empty] * 60, *[self.rock] * 20))
        self.assertEqual((len(detail["unfilled_slots"]), detail["pool_exhausted_picks"]), (12, 60))
        self.assertLess(len(json.dumps(detail)), 20000)
        self.assertIn("And 48 more.", self.said(detail)["lines"])

    def test_the_picks_are_what_they_were(self):
        """Diagnostics draw nothing: the same seed gives the same hour with and without them."""
        empty, _ = self.spoken("Empty")
        rotation = self.rotation(empty, *[self.rock] * 20)
        logs = []
        for silent in (False, True):
            random.seed(5)
            with patch.object(log_builder, "_weighted_order", lambda qs, **_: qs.order_by("pk")):
                if silent:
                    with patch.object(log_builder, "_note_landing"), patch.object(log_builder, "_why_unfilled", return_value=("x", {})):
                        log, _ = self.build(rotation)
                else:
                    log, _ = self.build(rotation)
            logs.append(list(LogItem.objects.filter(playlist_log=log).order_by("position").values_list("track_id", flat=True)))
        self.assertEqual(*logs)

    def test_monitoring_shows_it_with_the_links_the_reader_may_open(self):
        empty, _ = self.spoken("Empty")
        self.build(self.rotation(empty, *[self.rock] * 20))
        SystemEvent.objects.create(category="library", title=log_builder.ATTENTION_TITLE, level="warning",
                                   detail={"date": "2026-12-01", "hour": 5, "reasons": ["worst landing error 329.9s exceeds the 15s fit tolerance"],
                                           "landing_errors": [329.9], "pool_exhausted_picks": 0})       # r0198 and before
        SystemEvent.objects.create(category="library", title=log_builder.ATTENTION_TITLE, level="warning", detail={"old": 1})
        SystemEvent.objects.create(category="engine", title="Other", level="info", detail={"a": 1})
        client = Client()
        client.force_login(get_user_model().objects.create_superuser("sw-admin"))
        events = client.get(reverse("monitoring:api-recent-events"), secure=True).json()["events"]
        other, odd, old, new = events[:4]
        self.assertEqual((other["summary"], odd["summary"]), (None, None))
        self.assertEqual(old["summary"]["headline"], "Tue Dec 1, 05:00: landing missed by 330 s")
        self.assertEqual(old["summary"]["lines"], ["Worst landing error 329.9s exceeds the 15s fit tolerance."])
        self.assertEqual(new["summary"]["links"][0]["url"], f"/logs/?date={self.hour.date()}&hour=14")
        self.assertEqual(selection_warnings.describe(log_builder.ATTENTION_TITLE, new["detail"], lambda path: path == "/logs/")["links"],
                         new["summary"]["links"][:1])

    def test_a_curated_segment_before_a_rotation(self):
        playlist = Playlist.objects.create(name="Curated")
        for position in range(3):
            PlaylistItem.objects.create(playlist=playlist, track=self.track(), position=position)
        empty, _ = self.spoken("Empty")
        _, detail = self.build((0, playlist), (10, self.rotation(empty, *[self.rock] * 20)))
        self.assertEqual((detail["unfilled_slots"][0]["at"], len(detail["segments"])), ("14:10:00", 2))
