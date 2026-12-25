"""An operator's hold keeps a Track off the air (docs/MEDIA_REVIEW.md): choosing, approving, inserting.

The engine's side, with real decks, is in ``test_media_holds_engine``. Generated files in temporary directories only."""
import json
import re
import tempfile
import time
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection, models
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import library.views as views
from library.models import (Artist, Category, CategoryKind, FXCart, LogItem, MediaReview, Playlist, PlaylistItem, PlaylistLog,
                            Rotation, RotationSlot, Track)
from library.services import (hour_refill_causality, hour_refill_projection, hour_refill_proposal, log_builder, media_holds,
                              queue_replace)
from library.tests import test_hour_refill_projection_2_27 as window, test_live_fill_deficit as live_fill
from library.tests.schedule_profile_helpers import ensure_schedule_profile_state
from webrequests import services as requests

DAY = date(2027, 6, 1)


def hold(track):
    """What a decision writes, in its order (``media_review._record``)."""
    return _decide(track, MediaReview.Decision.HELD, False)


def release(track, ready=True):
    return _decide(track, MediaReview.Decision.RESOLVED, ready)


def _decide(track, decision, ready):
    MediaReview.objects.filter(track_id=track.pk, current=True).update(current=False)
    row = MediaReview.objects.create(track_id=track.pk, decision=decision, created_at=timezone.now(), ready_before=True,
                                     ready_after=ready)
    Track.objects.filter(pk=track.pk).update(ready2air=ready)
    return row


class Songs:
    def setUp(self):
        ensure_schedule_profile_state()
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(SECURE_SSL_REDIRECT=False))
        self.kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        self.category = Category.objects.create(code="HOLDS", name="Holds", kind=self.kind)
        self.artists = 0
        self.user = User.objects.create_superuser("operator", "o@example.invalid", "pw")
        self.client = Client()
        self.client.force_login(self.user)

    def song(self, title, category=None, seconds=200.0):
        self.artists += 1
        path = self.folder / f"{title}.wav"
        path.write_bytes(b"")
        return Track.objects.create(title=title, artist=Artist.objects.create(name=f"Artist {self.artists}"), filepath=str(path),
                                    filename=path.name, category=category or self.category, ready2air=True,
                                    duration_seconds=seconds, next_start_seconds=seconds - 5)

    def ready(self, track):
        return Track.objects.values_list("ready2air", flat=True).get(pk=track.pk)

    def post(self, url, method="post", **body):
        answer = getattr(self.client, method)(url, data=json.dumps(body), content_type="application/json")
        return answer.status_code, answer.json()


class ApprovalTests(Songs, TestCase):
    def test_no_write_approves_a_held_track(self):
        track, other = self.song("held"), self.song("other")
        hold(track)
        Track.objects.filter(pk=other.pk).update(ready2air=False)
        rows = Track.objects.filter(pk__in=[track.pk, other.pk])

        def instance():
            for row in rows:
                row.ready2air, row.title = True, row.title + "!"
                row.save()

        def changed_field():
            for row in rows:
                row.ready2air = True
                row.save(update_fields=["ready2air"])

        def in_bulk():
            loaded = list(rows)
            for row in loaded:
                row.ready2air = True
            Track.objects.bulk_update(loaded, ["ready2air"])

        def delivery():
            for row in rows:
                Track.objects.update_or_create(filepath=row.filepath, defaults={"ready2air": True, "duration_seconds": 99.0})
        for write in (instance, changed_field, in_bulk, delivery, lambda: rows.update(ready2air=True, duration_seconds=98.0)):
            write()
            self.assertEqual((self.ready(track), self.ready(other)), (False, True), write.__name__)
            Track.objects.filter(pk=other.pk).update(ready2air=False)
        self.assertEqual(Track.objects.get(pk=track.pk).duration_seconds, 98.0)         # everything else is written
        self.assertTrue(media_holds.is_held(track.pk))

    def test_the_writer_sees_what_is_stored(self):
        track = self.song("held")
        hold(track)
        track.ready2air = True
        track.save()
        self.assertFalse(track.ready2air)

    def test_a_release_decides_about_the_approval(self):
        track = self.song("held")
        for ready in (True, False):
            hold(track)
            self.assertFalse(self.ready(track))
            release(track, ready)
            self.assertEqual(self.ready(track), ready)

    def test_a_write_that_does_not_approve_asks_nothing(self):
        track = self.song("other")
        with CaptureQueriesContext(connection, ) as queries:
            Track.objects.filter(pk=track.pk).update(ready2air=False)
            Track.objects.filter(pk=track.pk).update(title="New")
            row = Track.objects.get(pk=track.pk)
            row.save()
        self.assertFalse([q for q in queries.captured_queries if "library_mediareview" in q["sql"]])

    def test_a_write_reaches_only_its_own_tracks(self):
        """During the change from r0184 an older process can leave a held Track ready. The next write to other Tracks is no
        occasion to decide about it (the claim refuses it anyway); the next approval of it is."""
        left, other = self.song("left"), self.song("other")
        hold(left)
        models.QuerySet(Track).filter(pk=left.pk).update(ready2air=True)                  # r0184 wrote this
        mine = Track.objects.filter(pk=other.pk)

        def in_bulk():
            row = mine.get()
            row.ready2air = True
            Track.objects.bulk_update([row], ["ready2air"])
        for write in (lambda: mine.update(ready2air=True), in_bulk,
                      lambda: Track.objects.update_or_create(filepath=other.filepath, defaults={"ready2air": True})):
            with CaptureQueriesContext(connection) as queries:
                write()
            self.assertEqual((self.ready(left), self.ready(other)), (True, True))
            written = [q["sql"] for q in queries.captured_queries if q["sql"].startswith(("UPDATE", "SELECT"))
                       and '"library_track"' in q["sql"] and re.search(rf"(IN \(|= |, ){left.pk}\b", q["sql"])]
            self.assertEqual(written, [])
        self.assertEqual(media_holds.held_among([left.pk]), {left.pk})
        self.assertEqual(Track.objects.filter(pk__in=[left.pk, other.pk]).update(ready2air=True), 2)
        self.assertEqual((self.ready(left), self.ready(other)), (False, True))

    def test_the_result_and_the_other_fields_of_a_mixed_write(self):
        tracks = [self.song(f"t{n}") for n in range(4)]
        for track in tracks[:2]:
            hold(track)
        rows = Track.objects.filter(pk__in=[t.pk for t in tracks])
        rows.filter(pk=tracks[3].pk).update(ready2air=False)
        self.assertEqual(rows.filter(ready2air=False).update(ready2air=True, title="New"), 3)
        self.assertEqual(sorted(rows.values_list("title", "ready2air")),
                         [("New", False), ("New", False), ("New", True), ("t2", True)])
        self.assertEqual(rows.none().update(ready2air=True), 0)

    def test_an_accepted_or_only_suspect_track_is_not_touched(self):
        track = self.song("accepted")
        _decide(track, MediaReview.Decision.ACCEPTED, True)
        Track.objects.filter(pk=track.pk).update(ready2air=True)
        self.assertEqual((self.ready(track), media_holds.is_held(track.pk)), (True, False))
        self.assertIn(track, media_holds.without_held(Track.objects.all()))


class ScheduleTests(Songs, TestCase):
    """The hold alone decides here: Ready to Air is on, as an older program could leave it."""

    def setUp(self):
        super().setUp()
        self.held, self.free = self.song("held"), self.song("free")
        hold(self.held)
        self.force_ready()

    def force_ready(self):
        Track._base_manager.filter(pk=self.held.pk).update(ready2air=True)

    def plan(self, source, observer=None, seconds=3600.0):
        plan = log_builder._plan_for_rotation(source) if isinstance(source, Rotation) else log_builder._plan_for_playlist(source)
        ctx, _records, error = log_builder._plan_hour(DAY, 14, [plan], seconds, observer)
        return [pick["track"].pk for pick in ctx.picks] if ctx else None, error

    def rotation(self, *tracks, filled=True):
        rotation = Rotation.objects.create(name=f"R{Rotation.objects.count()}")
        slots = [dict(track=track) for track in tracks] + ([dict(category=self.category)] if filled else [])
        for position, slot in enumerate(slots):
            RotationSlot.objects.create(rotation=rotation, position=position, **slot)
        return rotation

    def playlist(self, *tracks):
        playlist = Playlist.objects.create(name=f"P{Playlist.objects.count()}")
        for position, track in enumerate(tracks):
            PlaylistItem.objects.create(playlist=playlist, track=track, position=position)
        return playlist

    def test_rotations_and_fill_never_choose_it(self):
        when = timezone.now()
        self.assertEqual(list(log_builder._tracks_for_category(self.category, when).values_list("pk", flat=True)), [self.free.pk])
        picks, _error = self.plan(self.rotation())
        self.assertIn(self.free.pk, picks)
        self.assertNotIn(self.held.pk, picks)

    def test_a_category_with_nothing_else_is_simply_empty(self):
        hold(self.free)
        picks, error = self.plan(self.rotation())
        self.assertEqual((picks, error), ([], None))

    def test_a_fixed_slot_is_left_out_and_works_again_after_the_release(self):
        third = self.song("third", Category.objects.create(code="ELSE", name="Else", kind=self.kind))
        rotation = self.rotation(self.held, third, filled=False)
        picks, _error = self.plan(rotation, seconds=300.0)
        self.assertEqual((picks[0], self.held.pk in picks), (third.pk, False))
        release(self.held)
        self.assertEqual(self.plan(rotation, seconds=300.0)[0][:2], [self.held.pk, third.pk])

    def test_a_playlist_plays_without_it(self):
        third = self.song("third")
        picks, _error = self.plan(self.playlist(self.held, third, self.held, self.free), seconds=400.0)
        self.assertEqual(picks[:2], [third.pk, self.free.pk])

    def test_a_source_of_held_tracks_only_is_an_error_not_an_empty_hour(self):
        for source, noun in ((self.playlist(self.held, self.held), "Playlist"), (self.rotation(self.held, filled=False), "Rotation")):
            picks, error = self.plan(source)
            self.assertIsNone(picks)
            self.assertTrue(error.startswith(noun) and "on hold" in error, error)
        with patch.object(views, "_enqueue_engine_command_response", return_value=None):
            status, answer = self.post(f"/api/playlists/{Playlist.objects.get().pk}/play-now/")
        self.assertGreaterEqual(status, 400)
        self.assertIn("on hold", answer["error"])
        self.assertFalse(PlaylistLog.objects.exists())

    def test_the_preview_names_what_is_left_out(self):
        observer = log_builder._PreviewObserver(timezone.now())
        self.plan(self.playlist(self.held, self.free), observer)
        self.assertTrue([i for i in observer.issues if "is on hold and is left out" in i["message"]], observer.issues)

    def test_song_requests(self):
        self.assertFalse(requests.track_is_available(Track.objects.get(pk=self.held.pk)))
        self.assertTrue(requests.track_is_available(Track.objects.get(pk=self.free.pk)))
        release(self.held)
        self.assertTrue(requests.track_is_available(Track.objects.get(pk=self.held.pk)))

    def test_a_library_with_thousands_of_holds_costs_one_condition(self):
        with CaptureQueriesContext(connection) as queries:
            self.plan(self.rotation(self.free))
        few = len(queries)
        tracks = Track.objects.bulk_create(Track(title=f"T{n}", artist=self.held.artist, filepath=f"/nonexistent/{n}.mp3",
                                                 filename=f"{n}.mp3", category=self.category) for n in range(1500))
        MediaReview.objects.bulk_create(MediaReview(track=t, decision="held", created_at=timezone.now(), ready_before=True,
                                                    ready_after=False) for t in tracks)
        with CaptureQueriesContext(connection) as queries:
            self.plan(self.rotation(self.free))
        self.assertLessEqual(len(queries), few + 2)


class HourRefillTests(Songs, TestCase):
    def test_a_passed_over_hold_is_a_shortage_like_a_missing_file(self):
        self.assertEqual(hour_refill_causality.skip_reason_code(media_holds.REASON), "media_hold")
        self.assertLessEqual(len("media_hold"), 32)

    def test_held_rows_are_not_counted_as_program(self):
        log = PlaylistLog.objects.create(date=DAY, hour=14, status="approved")
        for n in range(2):
            LogItem.objects.create(playlist_log=log, position=n, scheduled_time=timezone.now(), track=self.song(f"s{n}"),
                                   category=self.category)
        rows = list(log.items.select_related("track", "category", "category__kind", "playlist_log").order_by("position"))
        rows[0].media_hold = True
        timings = [hour_refill_projection._item_timing(row, [], "queue") for row in rows]
        self.assertEqual([t.held for t in timings], [True, False])

    def test_the_projection_and_the_runway_pass_over_them(self):
        queue = [window.item(n, 200.0) for n in range(1, 5)]
        queue[2] = replace(queue[2], held=True)
        live = window.deck(queue[0], 10.0)
        elements, skipped, problems = hour_refill_projection.committed_sequence(window.snapshot(queue, 1, [live]), live)
        self.assertEqual(([e.log_item_id for e in elements], skipped, problems), ([1, 2, 4], [(3, "media_hold")], []))
        rows = [SimpleNamespace(track=self.song(f"r{n}"), media_hold=n == 1, played_at=None) for n in range(3)]
        engine = live_fill.make_stand_in()
        engine.current_log, engine.log_items, engine._queue_cursor = SimpleNamespace(id=1), rows, 0
        self.assertAlmostEqual(engine._committed_future_runway_seconds(), 2 * 195.0, delta=1)

    def test_the_closing_block_is_not_anchored_on_one(self):
        nothing = hour_refill_proposal.RequestContext(frozenset(), frozenset(), frozenset())
        block = [window.item(5, 60.0, kind="spot"), window.item(6, 10.0, kind="legal_id")]
        on_deck = window.item(3, played=True)
        for held in (None, 0, 1):
            rows = [replace(row, held=n == held) for n, row in enumerate(block)]
            snap = window.snapshot([window.item(1, played=True), window.item(2, played=True), on_deck, window.item(4, 290.0),
                                    *rows], 3, [window.deck(on_deck, 10)])
            placement = hour_refill_proposal.assess_placement(snap, nothing)
            self.assertEqual((placement.mode, placement.anchor_log_item_id, placement.reason),
                             ("insert_before", 5, "protected_closing_block") if held is None
                             else (None, 5, "closer_unplayable"))


class OperatorTests(Songs, TestCase):
    """Every refusal is a 409 with the reason; nothing was changed or sent to the engine."""

    def setUp(self):
        super().setUp()
        self.held, self.free, self.third = self.song("held"), self.song("free"), self.song("third")
        now = timezone.localtime()
        self.log = PlaylistLog.objects.create(date=now.date(), hour=now.hour, status="approved")
        self.items = [LogItem.objects.create(playlist_log=self.log, position=n, scheduled_time=now + timedelta(minutes=4 * n),
                                             track=track, track_title=track.title, category=self.category,
                                             origin=LogItem.ORIGIN_GENERATED_SCHEDULE)
                      for n, track in enumerate((self.free, self.third, self.held))]
        self.sent = []
        self.enterContext(patch.object(views, "_enqueue_engine_command_response", side_effect=self.sent.append))
        hold(self.held)

    def refused(self, answer):
        status, body = answer
        self.assertEqual((status, body.get("reason"), body.get("error")), (409, "track_held", media_holds.REFUSAL))
        self.assertEqual(self.sent, [])

    def queue(self):
        return [(row.pk, row.track_id) for row in self.log.items.order_by("position")]

    def test_draft_swap(self):
        before = self.queue()
        PlaylistLog.objects.filter(pk=self.log.pk).update(status="draft")
        self.refused(self.post(f"/api/log/item/{self.items[1].pk}/swap/", "patch", track_id=self.held.pk))
        self.assertEqual(self.queue(), before)

    def test_insert_and_set_next(self):
        before = self.queue()
        with patch.object(views, "_read_engine_queue_state", side_effect=lambda *a, **k: (list(self.items), 1)):
            for position in ("next", "end"):
                self.refused(self.post("/api/engine/queue/insert/", track_id=self.held.pk, position=position))
            self.refused(self.post("/api/engine/queue/set-next/", item_id=self.items[2].pk))
        self.assertEqual(self.queue(), before)

    def test_song_swap(self):
        state = {"timestamp": time.time(), "state_revision": {"instance": "i", "seq": 1}, "engine_session_id": "i",
                 "log_id": self.log.pk, "decks": {"A": {"log_item_id": self.items[0].pk}, "B": None},
                 "queue": [{"item_id": i.pk, "track_id": i.track_id} for i in self.items[1:]]}

        def swap():
            return queue_replace.replace_upcoming_item(item_id=self.items[1].pk, expected_track_id=self.third.pk,
                                                       track_id=self.held.pk, engine_instance="i", state=state)
        outcome = swap()
        self.assertEqual((outcome.ok, outcome.reason, outcome.message), (False, "track_held", media_holds.REFUSAL))
        release(self.held)
        self.assertTrue(swap().ok)

    def test_effects(self):
        for mode in ("restart", "ignore"):
            cart = FXCart.objects.create(name=mode, filepath=self.held.filepath, retrigger_mode=mode)
            self.refused(self.post("/api/fx/fire/", cart_id=cart.pk))
        stop = FXCart.objects.create(name="stop", filepath=self.held.filepath, retrigger_mode="stop")
        self.assertEqual(self.post("/api/fx/fire/", cart_id=stop.pk)[0], 200)          # it may end what is playing
        self.assertEqual(self.sent, [{"command": "fx_fire", "cart_id": stop.pk}])

    def test_a_held_track_can_still_be_heard_and_examined(self):
        self.assertEqual(self.client.get(f"/api/tracks/{self.held.pk}/review/").status_code, 200)
        self.assertNotEqual(self.client.post(f"/api/tracks/{self.held.pk}/reanalyze/").status_code, 409)
