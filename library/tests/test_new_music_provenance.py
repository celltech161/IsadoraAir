"""r0199, 2.8-A: a log row keeps how its Track was drawn as new music, and only for that Track, and Coming Up shows it."""
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase

from library.models import LogItem, NewMusicTrack, PlaylistLog, Rotation, RotationSlot, Track
from library.services import log_builder, queue_replace
from library.services.engine import PlaybackEngine
from library.tests.test_engine_queue_eta import QueueEtaFixtureMixin, make_stand_in
from library.tests.test_new_music_promotion import Promoted


class Kept(Promoted):
    def built(self, mode):
        self.fresh(duration_seconds=200)
        self.policy(promotion=mode, max_share=100, new_music_factor=100)
        rotation = Rotation.objects.create(name=f"P {mode}")
        for position in range(20):
            RotationSlot.objects.create(rotation=rotation, position=position, category=self.rock)
        log, error = log_builder._build_from_rotation(self.hour.date(), self.hour.hour, rotation)
        self.assertIsNone(error)
        return log

    def check(self, mode):
        log = self.built(mode)
        new = set(NewMusicTrack.objects.exclude(origin="known").values_list("track_id", flat=True))
        shown = {item.track_id: item.new_music_preference for item in log.items.all() if item.new_music_preference}
        self.assertEqual((set(shown), set(shown.values())), (new, {mode}))
        self.policy(promotion="disabled")                                    # nothing later changes what was recorded
        NewMusicTrack.objects.all().delete()
        Track.objects.update(rotation_weight=5)
        self.assertEqual({i.track_id: i.new_music_preference for i in log.items.all() if i.new_music_preference}, shown)
        return log

    def test_weighted(self):
        self.check("weighted")

    def test_targeted(self):
        self.check("targeted")

    def test_a_permanent_weight_is_no_new_music(self):
        Track.objects.update(rotation_weight=5)
        self.policy(promotion="weighted")
        rotation = Rotation.objects.create(name="W")
        for position in range(5):
            RotationSlot.objects.create(rotation=rotation, position=position, category=self.rock)
        log, _ = log_builder._build_from_rotation(self.hour.date(), self.hour.hour, rotation)
        self.assertFalse(log.items.exclude(new_music_selection=None).exists())

    def test_live_fill(self):
        log = PlaylistLog.objects.create(date=self.hour.date(), hour=self.hour.hour, status="approved")
        a, b = self.old[:2]
        items = log_builder.append_fill_items(log, [
            {"track": a, "category": self.rock, "scheduled_time": self.hour, "preference": "weighted"},
            {"track": b, "category": self.rock, "scheduled_time": self.hour + timedelta(minutes=4)}], 0)
        self.assertEqual([i.new_music_preference for i in items], ["weighted", ""])
        self.assertEqual([i.new_music_preference for i in log.items.all()], ["weighted", ""])

    def test_another_track_in_the_row_never_has_it(self):
        a, b = self.old[:2]
        log = PlaylistLog.objects.create(date=self.hour.date(), hour=self.hour.hour, status="draft")
        item = LogItem.objects.create(playlist_log=log, position=0, scheduled_time=self.hour, track=a, category=self.rock,
                                      new_music_selection="targeted", new_music_selection_track_id=a.pk)
        LogItem.objects.filter(pk=item.pk).update(track=b)                   # as r0198's code would: without the new fields
        item.refresh_from_db()
        self.assertEqual(item.new_music_preference, "")
        LogItem.objects.filter(pk=item.pk).update(track=None)
        item.refresh_from_db()
        self.assertEqual(item.new_music_preference, "")

    def test_an_operators_choice_ends_it_also_for_the_same_track_again(self):
        a, b = self.old[:2]
        log = PlaylistLog.objects.create(date=self.hour.date(), hour=self.hour.hour, status="draft")
        item = LogItem.objects.create(playlist_log=log, position=0, scheduled_time=self.hour, track=a, category=self.rock,
                                      new_music_selection="weighted", new_music_selection_track_id=a.pk)
        client = Client()
        client.force_login(get_user_model().objects.create_superuser("op"))
        for track in (b, a):
            answer = client.patch(f"/api/log/item/{item.pk}/swap/", json.dumps({"track_id": track.pk}), "application/json", secure=True)
            self.assertEqual(answer.status_code, 200, answer.content)
            item.refresh_from_db()
            self.assertEqual((item.track_id, item.new_music_selection, item.new_music_preference), (track.pk, None, ""))

    def test_the_live_swap_saves_it_too(self):
        a, b = self.old[:2]
        item = LogItem(track=a, new_music_selection="weighted", new_music_selection_track_id=a.pk)
        fields = queue_replace.assign_track_snapshot(item, b)
        self.assertLessEqual({"track", "new_music_selection", "new_music_selection_track_id"}, set(fields))
        self.assertIsNone(item.new_music_selection)


class Queue(QueueEtaFixtureMixin, TestCase):
    def rows(self, *items):
        stand_in = make_stand_in()
        stand_in.log_items = list(items)
        return PlaybackEngine._compute_queue_eta_state(stand_in, snapshot=stand_in.decks)

    def test_the_engine_reports_both_without_a_query(self):
        drawn, plain = self.make_queued_item(next_start_seconds=100), self.make_queued_item(next_start_seconds=100)
        Track.objects.filter(pk=drawn.track_id).update(rotation_weight=5)
        LogItem.objects.filter(pk=drawn.pk).update(new_music_selection="targeted", new_music_selection_track_id=drawn.track_id)
        items = list(LogItem.objects.select_related("track__artist", "track__category__kind", "category").order_by("position"))
        with self.assertNumQueries(0):
            rows = self.rows(*items)
        self.assertEqual([(r["rotation_weight"], r["new_music"]) for r in rows], [(5, "targeted"), (2, "")])

    def test_played_rows(self):
        item = self.make_queued_item()
        LogItem.objects.filter(pk=item.pk).update(new_music_selection="weighted", new_music_selection_track_id=item.track_id)
        client = Client()
        client.force_login(get_user_model().objects.create_superuser("op"))
        with patch("library.views._read_fresh_engine_state", return_value={"log_id": self.log.pk}):
            row = client.get(f"/api/engine/status/log/{self.log.pk}/", secure=True).json()["items"][0]
        self.assertEqual((row["rotation_weight"], row["new_music"]), (2, "weighted"))
