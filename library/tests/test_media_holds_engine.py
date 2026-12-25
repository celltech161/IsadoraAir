"""An operator's hold at the engine's file-loading boundary, and Cue Out of range-verified audio, on real decks.

``Decks`` runs the real queue, claim, ``_create_deck``, seek, completion and accounting on a real GStreamer pipeline with a
real database (docs/MEDIA_REVIEW.md, docs/RANGE_ANALYSIS.md). All audio is generated."""
import tempfile
import threading
import time
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import gi
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

gi.require_version("Gst", "1.0")
from gi.repository import Gst                                                    # noqa: E402

import library.services.engine as eng_module                                     # noqa: E402
from library.models import (Category, CategoryKind, FXCart, LogItem, MediaReview, PlayEvent,  # noqa: E402
                            PlayEventSegment, PlaylistLog, Track, TrackAnalysisJob)
from library.services import cue_markers, media_holds, playout_end, queue_replace, waveform_cache  # noqa: E402
from library.services.engine import PlaybackEngine                               # noqa: E402
from library.tests import media_integrity_fixtures as fixtures                   # noqa: E402
from library.tests._vt_b0_lab import GLib, Lab, pump, wait_until                 # noqa: E402
from library.tests._vt_integration_lab import POLL_STUBS                         # noqa: E402
from library.tests.test_cue_out import OUT, RATE, Station, np, silence, tone, write  # noqa: E402
from library.tests.test_engine_restart_resume import RestartResumeFixture        # noqa: E402
from library.tests.test_media_holds import hold, release                         # noqa: E402
from monitoring.models import SystemEvent                                        # noqa: E402

ON = override_settings(PLAYOUT_CUE_OUT_ENABLED=True)
SKIPPED = "Skipped log item"


class _Pipeline:
    def lab(self, tracks, *, marks=True):
        """Decks and a queue of these Tracks. Holds are as in the database when this returns."""
        self.sound = i = Lab(self)
        engine = self.engine = i.engine
        engine._vtt_lookup_inline = True
        for name in POLL_STUBS:
            setattr(engine, name, lambda *_a, **_k: None)
        for name in ("_claim_playback_occurrence", "_schedule_occurrence_air_start_from_probe", "_persist_deck_duration"):
            engine.__dict__.pop(name, None)
        self.evidence = []
        engine._offer_automatic_skip_evidence = lambda item, reason: self.evidence.append((item.id, reason))
        self.events = []
        self.enterContext(patch.object(eng_module, "emit_event", side_effect=lambda **event: self.events.append(event)))
        self.opened, create = [], engine._create_deck

        def created(slot, item, *args, **kwargs):
            deck = create(slot, item, *args, **kwargs)
            if deck is not None:
                self.opened.append(item.id)
            return deck
        engine._create_deck = created
        log = PlaylistLog.objects.create(date=timezone.localdate(), hour=1, status="approved")
        self.rows = [LogItem.objects.create(playlist_log=log, position=n, scheduled_time=timezone.now(), track=track,
                                            track_title=track.title, track_artist="A", category=self.category,
                                            origin=LogItem.ORIGIN_GENERATED_SCHEDULE) for n, track in enumerate(tracks)]
        engine.current_log = log
        engine.log_items = list(LogItem.objects.select_related("track", "category").filter(playlist_log=log).order_by("position"))
        if marks:
            engine._mark_holds(engine.log_items)
        poll = GLib.timeout_add(eng_module.POSITION_POLL_MS, engine._poll_position)
        self.addCleanup(connections.close_all)
        self.addCleanup(lambda: GLib.MainContext.default().find_source_by_id(poll) and GLib.source_remove(poll))
        i.play()
        return engine

    def start(self):
        self.engine._start_next_track(slot="A")

    def deck_of(self, row):
        return next((d for d in self.engine.decks.values() if d is not None and d.log_item.id == row.id), None)

    def finish(self, seconds=40):
        self.assertTrue(wait_until(lambda: self.engine._queue_cursor >= len(self.rows) and not any(self.engine.decks.values()),
                                   seconds), self.opened)
        pump(0.5)

    def ids(self, *numbers):
        return [self.rows[n].id for n in numbers]

    def played(self, row):
        """``(claimed, played, play events, reasons)``"""
        row = LogItem.objects.get(pk=row.pk)
        return (row.playback_claimed_at is not None, row.played_at is not None,
                PlayEvent.objects.filter(log_item_id_snapshot=row.pk).count(),
                list(PlayEventSegment.objects.filter(play_event__log_item_id_snapshot=row.pk).order_by("pk")
                     .values_list("termination_reason", flat=True)))

    NEVER = (False, False, 0, [])


class HoldOnDecks(_Pipeline, Station, TransactionTestCase):
    def songs(self, count, seconds=2.0):
        out = []
        for n in range(count):
            path = write(self.path.with_name(f"s{n}.wav"), tone(seconds, -20), RATE, 2)
            out.append(Track.objects.create(title=f"S{n}", artist=self.track.artist, category=self.category, filepath=str(path),
                                            filename=path.name, duration_seconds=seconds, ready2air=True))
        return out

    def skips(self):
        return [event["detail"]["reason"] for event in self.events if event["title"].startswith(SKIPPED)]

    def test_a_row_of_an_approved_hour_is_passed_over(self):
        songs = self.songs(3)
        hold(songs[1])
        self.lab(songs)
        self.start()
        self.finish()
        self.assertEqual(self.opened, self.ids(0, 2))
        self.assertEqual(self.played(self.rows[1]), self.NEVER)
        self.assertEqual([self.played(self.rows[n])[2] for n in (0, 2)], [1, 1])
        self.assertEqual(self.skips(), [media_holds.REASON])
        self.assertEqual(self.evidence, [(self.rows[1].id, media_holds.REASON)])

    def test_a_hold_newer_than_the_queue_is_found_at_the_claim(self):
        songs = self.songs(3)
        self.lab(songs)
        hold(songs[1])                                                   # the engine's copy of the queue does not know
        self.start()
        self.finish()
        self.assertEqual((self.opened, self.played(self.rows[1])), (self.ids(0, 2), self.NEVER))
        self.assertEqual((self.skips(), self.evidence), ([media_holds.REASON], [(self.rows[1].id, media_holds.REASON)]))

    def test_many_in_a_row_do_not_stall_and_do_not_nest(self):
        songs = self.songs(2)
        many = Track.objects.bulk_create(Track(title=f"H{n}", artist=self.track.artist, category=self.category, ready2air=False,
                                               filepath=songs[0].filepath + f".{n}", filename="h", duration_seconds=2.0)
                                         for n in range(120))
        for track in many:
            Path(track.filepath).write_bytes(b"")
            hold(track)
        for marks in (True, False):
            with self.subTest(marks=marks):
                PlaylistLog.objects.all().delete()
                engine = self.lab([songs[0], *many, songs[1]], marks=marks)
                starts, real = [], engine._start_next_track
                engine._start_next_track = lambda *a, **k: starts.append(1) or real(*a, **k)
                self.start()
                self.assertTrue(wait_until(lambda: len(self.opened) == 2, 15), self.opened)
                self.assertEqual(self.opened, self.ids(0, 121))
                self.assertLessEqual(len(starts), 4)                    # not one call per held row
                self.finish()
                self.sound.stop()

    def test_an_hour_with_nothing_else_ends_once_and_says_so(self):
        songs = self.songs(3)
        for track in songs:
            hold(track)
        engine, exhausted = self.lab(songs, marks=False), []
        engine._on_log_exhausted = exhausted.append
        self.start()
        self.assertEqual((self.opened, exhausted, engine._has_playable_at_cursor()), ([], ["A"], False))

    def test_a_loaded_or_playing_deck_goes_on_and_the_next_occurrence_does_not_load(self):
        first, second = self.songs(2, 3.0)
        self.lab([first, second, first])
        self.start()
        self.assertTrue(wait_until(lambda: self.engine._get_deck_position(self.engine.decks["A"]) > 0.8, 10))
        hold(first)
        self.finish()
        self.assertEqual(self.opened, self.ids(0, 1))
        claimed, played, events, reasons = self.played(self.rows[0])
        self.assertEqual((claimed, played, events, reasons), (True, True, 1, ["eos"]))
        self.assertEqual(self.played(self.rows[2]), self.NEVER)
        self.assertGreater(self.sound.trace().present(1000, 0, 60), 5.5)               # 3 s and 3 s, nothing cut

    def test_seek_pause_and_resume_of_the_playing_occurrence_go_on(self):
        track, = self.songs(1, 8.0)
        engine = self.lab([track])
        self.start()
        self.assertTrue(wait_until(lambda: engine._get_deck_position(engine.decks["A"]) > 0.8, 10))
        hold(track)
        before = engine.decks["A"].generation
        engine._seek_deck("A", 4.0)
        self.assertTrue(wait_until(lambda: engine.decks["A"] and engine.decks["A"].gated_seek is None
                                   and engine.decks["A"].generation > before, 8))
        engine._pause_deck("A")
        pump(0.5)
        engine._resume_deck("A")
        self.finish()
        self.assertEqual(self.played(self.rows[0])[2], 1)
        self.assertEqual(self.skips(), [])


class HoldAndQueueOnDecks(_Pipeline, Station, TransactionTestCase):
    songs, skips = HoldOnDecks.songs, HoldOnDecks.skips

    def test_a_release_counts_without_a_restart(self):
        songs = self.songs(3)
        hold(songs[1])
        self.lab(songs)
        self.start()
        release(songs[1])                                                # the queue still has the old mark
        self.finish()
        self.assertEqual(self.opened, self.ids(0, 1, 2))
        self.assertEqual(self.skips(), [])

    def test_a_row_swapped_away_from_a_held_track_plays(self):
        songs = self.songs(3)
        hold(songs[1])
        self.lab(songs)
        self.start()
        LogItem.objects.filter(pk=self.rows[1].pk).update(track=songs[2], track_title="S2")
        self.finish()
        self.assertEqual(self.opened, self.ids(0, 1, 2))
        self.assertEqual(self.played(self.rows[1])[2], 1)

    def test_a_row_swapped_to_a_track_that_is_held_since_does_not(self):
        songs = self.songs(3)
        self.lab(songs[:2] + songs[:1])
        LogItem.objects.filter(pk=self.rows[1].pk).update(track=songs[2], track_title="S2")
        hold(songs[2])
        self.start()
        self.finish()
        self.assertEqual(self.opened, self.ids(0, 2))

    def test_the_end_of_the_hour(self):
        """A held closing song: the legal ID behind it still airs, and the hour hands over as it does without held rows."""
        songs = self.songs(3)
        kind, _ = CategoryKind.objects.get_or_create(code="legal_id", defaults={"name": "Legal ID"})
        legal = Category.objects.create(code="LEGAL", name="Legal", kind=kind)
        Track.objects.filter(pk=songs[2].pk).update(category=legal)
        hold(songs[1])
        handed_over = []
        for queue, aired in (([0, 2], (0, 1)), ([0, 1, 2, 1], (0, 2))):
            PlaylistLog.objects.all().delete()
            engine, over = self.lab([songs[n] for n in queue]), []
            LogItem.objects.filter(track=songs[2]).update(category=legal)
            engine._on_log_exhausted = over.append
            self.start()
            self.finish()
            self.assertEqual(self.opened, self.ids(*aired))
            handed_over.append(len(over))
            self.sound.stop()
        self.assertEqual(handed_over[0], handed_over[1])
        self.assertEqual([self.played(self.rows[n]) for n in (1, 3)], [self.NEVER, self.NEVER])

    def test_urgent_insertion_takes_one_that_is_not_held(self):
        songs = self.songs(4)
        urgent = Category.objects.create(code="UrgentPA", name="Urgent", kind=self.category.kind)
        Track.objects.filter(pk__in=[t.pk for t in songs[2:]]).update(category=urgent)
        candidates = list(Track.objects.filter(category=urgent))
        engine, retries = self.lab(songs[:2]), []
        engine._urgent_retry_counts = {}
        self.start()
        with patch.object(engine, "_schedule_urgent_retry", side_effect=lambda code, exc: retries.append(str(exc))):
            hold(candidates[0])                                          # the one it would take first
            Track._base_manager.filter(pk=candidates[0].pk).update(ready2air=True)          # and an r0184 left it ready
            engine._insert_urgent_next("UrgentPA")
            self.assertEqual(retries, [])
            row, = LogItem.objects.filter(category=urgent)
            self.assertEqual(row.track_id, candidates[1].pk)
            hold(candidates[1])                                          # all: nothing is inserted, the bounded retry has it
            before = list(LogItem.objects.values_list("pk", flat=True))
            engine._insert_urgent_next("UrgentPA")
            self.assertEqual((list(LogItem.objects.values_list("pk", flat=True)), len(retries)), (before, 1))
        self.finish()
        self.assertEqual(self.opened, self.ids(0, 1))                    # the inserted one was held before it was loaded
        self.assertEqual(self.played(row), self.NEVER)

    def test_held_rows_are_offered_for_a_swap_and_nothing_else(self):
        songs = self.songs(5)
        for n in (1, 2, 4):
            hold(songs[n])
        engine = self.lab(songs)
        engine._start_next_track(slot="A")
        with CaptureQueriesContext(connection) as queries:
            queue = engine._compute_queue_eta_state(engine.decks)
            held = engine._held_preview(queue)
        self.assertEqual([q for q in queries.captured_queries if "library_mediareview" in q["sql"]], [])
        self.assertEqual([row["item_id"] for row in queue], self.ids(3))
        self.assertEqual([(row["item_id"], row["track_id"], row["before"]) for row in held],
                         [(self.rows[1].id, songs[1].pk, self.rows[3].id), (self.rows[2].id, songs[2].pk, self.rows[3].id),
                          (self.rows[4].id, songs[4].pk, None)])
        state = {"timestamp": time.time(), "engine_session_id": "e", "state_revision": {"instance": "e", "seq": 1},
                 "log_id": engine.current_log.id, "decks": {"A": {"log_item_id": self.rows[0].id}}, "queue": queue,
                 "held_queue": held}
        LogItem.objects.filter(pk=self.rows[1].pk).update(category=self.category)
        outcome = queue_replace.replace_upcoming_item(item_id=self.rows[1].id, expected_track_id=songs[1].pk,
                                                      track_id=songs[3].pk, engine_instance="e", state=state)
        self.assertTrue(outcome.ok, outcome)
        self.finish()
        self.assertEqual(self.opened, self.ids(0, 1, 3))                 # in its place, without waiting for a reload

    def test_operator_and_alert_items_are_checked_too(self):
        songs = self.songs(3)
        engine = self.lab(songs)
        self.start()
        hold(songs[1])
        engine._forced_next_items.append(engine.log_items[1])
        self.finish()
        self.assertEqual(self.opened, self.ids(0, 2))

    def test_a_database_that_does_not_answer_does_not_pass_rows_over(self):
        songs = self.songs(2)
        engine = self.lab(songs)
        with patch.object(media_holds, "held_among", side_effect=RuntimeError("no answer")):
            engine._mark_holds(engine.log_items)
        self.assertTrue(all(eng_module._log_item_playable(item)[0] for item in engine.log_items))

    def test_the_position_poll_never_asks(self):
        songs = self.songs(2, 4.0)
        self.lab(songs)
        self.start()
        with patch.object(media_holds, "held_among", wraps=media_holds.held_among) as asked:
            pump(1.5)
            self.assertEqual(asked.call_count, 0)

    def test_effects(self):
        track, = self.songs(1)
        engine = self.lab([track])
        carts = {mode: FXCart.objects.create(name=mode, filepath=track.filepath, retrigger_mode=mode)
                 for mode in ("restart", "stop", "ignore")}
        stopped, started = [], []
        engine._fx_lock = threading.RLock()
        engine._fx_fires = {"f1": {"cart_id": carts["restart"].pk}, "f2": {"cart_id": carts["stop"].pk}}
        engine._fx_stop = stopped.append
        with patch.object(eng_module.Gst.ElementFactory, "make", side_effect=lambda *a: started.append(a)):
            hold(track)
            engine._fx_fire(carts["restart"].pk)
            engine._fx_fire(carts["ignore"].pk)
            self.assertEqual((stopped, started), ([], []))              # neither cut off nor started
            engine._fx_fire(carts["stop"].pk)
            self.assertEqual((stopped, started), (["f2"], []))          # an operator can still end one
        self.assertEqual(len([e for e in self.events if e["title"].startswith("FX cart not played")]), 2)


class HoldAndRetryOnDecks(_Pipeline, Station, TransactionTestCase):
    songs, skips = HoldOnDecks.songs, HoldOnDecks.skips

    def test_the_first_audio_retry_of_an_opened_occurrence_goes_on(self):
        """The file was opened and gave no audio in time. A hold made meanwhile, and seen by the queue, does not take the
        one retry away; the next occurrence of the Track is passed over."""
        songs = self.songs(2)
        engine = self.lab([songs[0], songs[1], songs[0]])
        real, late = engine._schedule_occurrence_air_start_from_probe, []
        engine._schedule_occurrence_air_start_from_probe = lambda deck, *a: late.append(deck)       # no audio yet
        with engine._first_audio_unattended():
            self.start()
        first = engine.decks["A"]
        self.assertEqual(first.first_audio_attempt, 1)
        hold(songs[0])
        engine._mark_holds(engine.log_items)
        self.assertEqual([item.media_hold for item in engine.log_items], [False, False, True])
        engine._schedule_occurrence_air_start_from_probe = real
        engine._first_audio_deadline("A", first.generation, self.rows[0].id)
        self.finish()
        self.assertEqual(self.opened, self.ids(0, 0, 1))
        self.assertEqual((self.played(self.rows[0])[:3], self.played(self.rows[2])), ((True, True, 1), self.NEVER))
        self.assertNotIn("First-audio retry withdrawn", [event["title"] for event in self.events])


class HoldRaces(_Pipeline, Station, TransactionTestCase):
    songs = HoldOnDecks.songs

    def together(self, *calls):
        def run(call):
            try:
                barrier.wait(10)
                call()
            finally:
                connection.close()
        barrier = threading.Barrier(len(calls))
        threads = [threading.Thread(target=run, args=(call,)) for call in calls]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
            self.assertFalse(thread.is_alive())

    def deciding(self, track, how):
        def call():
            with transaction.atomic():                                  # as media_review.decide does
                Track.objects.select_for_update().get(pk=track.pk)
                how(track)
        return call

    def test_a_release_is_never_overwritten_by_an_approval(self):
        """Not of other Tracks, and not of the same one: whichever is first, the released Track stays ready."""
        track, other = self.songs(2)
        for n in range(24):
            hold(track)
            if n % 2:
                Track._base_manager.filter(pk=track.pk).update(ready2air=True)            # left so by an r0184 process
            rows = Track.objects.filter(pk__in=[other.pk] if n % 4 < 2 else [other.pk, track.pk])
            self.together(self.deciding(track, release), lambda: rows.update(ready2air=True))
            self.assertEqual(set(Track.objects.filter(pk__in=[track.pk, other.pk]).values_list("ready2air", flat=True)), {True})

    def test_an_approval_does_not_wait_for_a_decision_about_another_track(self):
        track, other = self.songs(2)
        hold(track)
        Track._base_manager.filter(pk=track.pk).update(ready2air=True)
        ready, go = threading.Event(), threading.Event()

        def undecided():
            try:
                with transaction.atomic():
                    Track.objects.select_for_update().get(pk=track.pk)
                    release(track)
                    ready.set()
                    go.wait(10)
            finally:
                connection.close()
        thread = threading.Thread(target=undecided)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(go.set)
        self.assertTrue(ready.wait(10))
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '500ms'")
            self.assertEqual(Track.objects.filter(pk=other.pk).update(ready2air=True), 1)
        go.set()
        thread.join(10)
        self.assertTrue(Track.objects.get(pk=track.pk).ready2air)

    def test_a_hold_during_an_approval_of_many_wins(self):
        tracks = self.songs(6)
        for _ in range(10):
            MediaReview.objects.all().delete()
            Track._base_manager.update(ready2air=False)
            self.together(self.deciding(tracks[3], hold),
                          lambda: Track.objects.filter(pk__in=[t.pk for t in tracks]).update(ready2air=True))
            self.assertEqual([Track.objects.get(pk=t.pk).ready2air for t in tracks], [n != 3 for n in range(6)])

    def claim(self, item):
        return self.engine._claim_playback_occurrence(item)

    def test_the_boundary_is_the_claim(self):
        """A hold committed before the claim looks keeps the file closed. One that commits later finds a claimed row."""
        songs = self.songs(2)
        self.lab(songs)
        items = self.engine.log_items
        hold(songs[0])
        self.assertIs(self.claim(items[0]), False)
        self.assertEqual(self.played(self.rows[0]), self.NEVER)
        self.assertIs(self.claim(items[1]), True)
        hold(songs[1])
        self.assertIsNotNone(LogItem.objects.get(pk=self.rows[1].pk).playback_claimed_at)

    def test_an_undecided_hold_neither_blocks_nor_counts(self):
        songs = self.songs(1)
        self.lab(songs)
        ready, go = threading.Event(), threading.Event()

        def deciding():
            try:
                with transaction.atomic():
                    Track.objects.select_for_update().get(pk=songs[0].pk)
                    hold(songs[0])
                    ready.set()
                    go.wait(10)
            finally:
                connection.close()
        thread = threading.Thread(target=deciding)
        thread.start()
        self.assertTrue(ready.wait(10))
        began = time.monotonic()
        self.assertIs(self.claim(self.engine.log_items[0]), True)
        self.assertLess(time.monotonic() - began, 0.2)
        go.set()
        thread.join(10)
        self.assertTrue(media_holds.is_held(songs[0].pk))

    def test_hold_and_delivery_at_the_same_time_never_leave_it_ready(self):
        track, = self.songs(1)
        for _ in range(12):
            MediaReview.objects.all().delete()
            Track._base_manager.filter(pk=track.pk).update(ready2air=False)
            barrier = threading.Barrier(2)

            def run(call):
                try:
                    barrier.wait(10)
                    call()
                finally:
                    connection.close()

            def deciding():
                with transaction.atomic():
                    Track.objects.select_for_update().get(pk=track.pk)
                    hold(track)
            threads = [threading.Thread(target=run, args=(call,)) for call in (
                deciding, lambda: Track.objects.update_or_create(filepath=track.filepath, defaults={"ready2air": True}))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            self.assertFalse(Track.objects.get(pk=track.pk).ready2air)


class HoldAtStartup(RestartResumeFixture):
    def yesterday(self, *held):
        """00:30 the next day, no log of its own; yesterday's last hour has one aired row and two to come."""
        PlaylistLog.objects.all().delete()
        self.log = PlaylistLog.objects.create(date=date(2026, 9, 30), hour=23, status="approved")
        now = timezone.make_aware(timezone.datetime(2026, 10, 1, 0, 30))
        self.make_item(0, self.track_n, played_at=now - timedelta(hours=1), scheduled_time=now - timedelta(hours=1))
        rows = [self.make_item(n, track, played_at=None, scheduled_time=now - timedelta(minutes=50 - n))
                for n, track in ((1, self.track_n), (2, self.track_next))]
        for track in held:
            hold(track)
        engine = self.engine()
        for name in ("_mark_holds", "_queue_row_playable", "_report_held_occurrence", "_pass_over_held",
                     "_prior_date_startup_continuation", "_load_log_for"):
            setattr(engine, name, getattr(PlaybackEngine, name).__get__(engine))
        with patch.object(eng_module.timezone, "localtime", return_value=now):
            engine._load_current_hour_log()
        return engine, rows

    def test_yesterdays_queue_goes_on_past_a_held_row(self):
        engine, rows = self.yesterday(self.track_n)
        self.assertEqual(engine.current_log, self.log)
        self.assertEqual([item for item, _ in self.start_tracks(engine, 1)], [rows[1].id])

    def test_yesterdays_queue_of_held_rows_only_is_not_taken_up(self):
        engine, _rows = self.yesterday(self.track_n, self.track_next)
        self.assertIsNone(engine.current_log)

    def test_an_interrupted_track_that_is_held_is_not_resumed(self):
        self.write_resume_state(queue_log=self.log, queue_resume_cursor=1, queue_resume_next_id=self.item_next.id)
        hold(self.track_n)
        engine = self.engine()
        for name in ("_mark_holds", "_queue_row_playable", "_report_held_occurrence", "_pass_over_held"):
            setattr(engine, name, getattr(PlaybackEngine, name).__get__(engine))
        self.recover(engine)
        self.assertIsNone(engine._resume_hint)
        self.assertNotIn(self.item_n.id, [getattr(engine._resume_item, "id", None)])
        self.assertEqual(SystemEvent.objects.filter(title__contains="not resumed").count(), 1)

    def test_the_same_without_a_hold_is(self):
        self.write_resume_state(queue_log=self.log, queue_resume_cursor=1, queue_resume_next_id=self.item_next.id)
        engine = self.engine()
        engine._mark_holds = PlaybackEngine._mark_holds.__get__(engine)
        engine._read_resume_hint()
        self.assertEqual(engine._resume_hint["log_item_id"], self.item_n.id)


@ON
class RangeCueOutOnDecks(_Pipeline, Station, TransactionTestCase):
    """The marker of audio that was only verified inside its file ends the deck, on two real decks."""

    def analyzed(self, track):
        cue_markers.request_analysis(Track.objects.filter(pk=track.pk))
        call_command("analyze_tracks", stdout=StringIO())
        row, job = Track.objects.get(pk=track.pk), TrackAnalysisJob.objects.get(track_id=track.pk)
        self.assertEqual(job.result.get("outcome"), "range_verified", job.reason)
        found = waveform_cache.validate(row)
        self.assertEqual((found.trusted, found.range_verified), (False, True), found.reason)
        return row

    def stored(self, path, seconds):
        return Track.objects.create(filepath=str(path), filename=path.name, title=path.name, artist=self.track.artist,
                                    duration_seconds=seconds, category=self.category, format=path.suffix[1:], ready2air=True)

    def mp3(self):
        """Six seconds of tone and four of silence, with a Lyrics3 tag."""
        path = write(self.path.with_name("tail.mp3"), np.concatenate([tone(6, -20), silence(4)]), RATE, 2, "-b:a", "128k")
        path.write_bytes(path.read_bytes() + fixtures.lyrics3v2() + fixtures.id3v1())
        return self.stored(path, 10.0)

    def flac(self):
        """Four seconds of tone and six of silence, then an ID3v1 tag, which has no place in a FLAC."""
        path = write(self.path.with_name("tail.flac"), np.concatenate([tone(4, -20), silence(6)]), RATE, 2, "-sample_fmt", "s16")
        path.write_bytes(path.read_bytes() + fixtures.id3v1())
        return self.stored(path, 10.0)

    def play(self, *tracks):
        self.lab([Track.objects.get(pk=track.pk) for track in tracks])
        self.start()
        self.finish()
        return [(self.played(row)[2:], [s for s in PlayEventSegment.objects.filter(
            play_event__log_item_id_snapshot=row.pk).values_list("confirmed_duration_seconds", flat=True)]) for row in self.rows]

    def test_mp3_then_flac(self):
        mp3, flac = self.analyzed(self.mp3()), self.analyzed(self.flac())
        self.assertAlmostEqual(flac.cue_out_seconds, 4.05, delta=0.02)
        first, second = self.play(mp3, flac)
        self.assertEqual((first[0], second[0]), ((1, ["cue_out"]), (1, ["cue_out"])))
        self.assertAlmostEqual(first[1][0], mp3.cue_out_seconds, delta=0.4)
        self.assertAlmostEqual(second[1][0], 4.1, delta=0.4)
        self.assertGreater(self.sound.trace().present(1000, 0, 60), 9.9)                # nothing audible was cut

    def test_an_operators_value_is_used(self):
        track = self.analyzed(self.flac())
        result = cue_markers.operator_edit(track.pk, expected_revision=track.cue_marker_revision, user=self.user, values={OUT: 6.0},
                                           audio_revision=waveform_cache.measured_audio_revision(track))
        self.assertTrue(result.ok)
        (events, reasons), seconds = self.play(track)[0]
        self.assertEqual((events, reasons), (1, ["cue_out"]))
        self.assertAlmostEqual(seconds[0], 6.0, delta=0.4)

    def test_another_file_plays_to_its_end(self):
        track = self.analyzed(self.flac())
        path = write(Path(track.filepath), tone(7, -20), RATE, 2, "-sample_fmt", "s16")
        path.write_bytes(path.read_bytes() + fixtures.id3v1())
        (events, reasons), seconds = self.play(track)[0]
        self.assertEqual((events, reasons), (1, ["eos"]))
        self.assertAlmostEqual(seconds[0], 7.0, delta=0.4)

    def test_no_cue_out_plays_to_the_end(self):
        self.setting("off")
        track = self.analyzed(self.flac())
        self.assertIsNone(track.cue_out_seconds)
        self.assertEqual(self.play(track)[0][0], (1, ["eos"]))

    def test_switched_off_plays_to_the_end(self):
        track = self.analyzed(self.flac())
        self.assertEqual(playout_end.resolve(track)[0], track.cue_out_seconds)
        with override_settings(PLAYOUT_CUE_OUT_ENABLED=False):
            self.assertEqual(self.play(track)[0][0], (1, ["eos"]))


class SeekPositions(SimpleTestCase):
    """``playout_end.after_seek`` trusts positions in a FLAC. That must hold for one with foreign bytes around its audio."""

    def first_buffer_after(self, path, seconds):
        pipeline = Gst.parse_launch("filesrc name=f ! decodebin ! audioconvert ! audio/x-raw,format=S32LE,channels=2 ! "
                                    "appsink name=s sync=false max-buffers=4")
        pipeline.get_by_name("f").set_property("location", str(path))
        sink = pipeline.get_by_name("s")
        try:
            pipeline.set_state(Gst.State.PAUSED)
            self.assertEqual(pipeline.get_state(20 * Gst.SECOND)[0], Gst.StateChangeReturn.SUCCESS)
            self.assertTrue(pipeline.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                                                 int(seconds * Gst.SECOND)))
            pipeline.set_state(Gst.State.PLAYING)
            sample = sink.emit("try-pull-sample", 20 * Gst.SECOND)
            buffer = sample.get_buffer()
            start = sample.get_segment().to_stream_time(Gst.Format.TIME, buffer.pts) / Gst.SECOND
            data = buffer.extract_dup(0, 512)
            return start, data
        finally:
            pipeline.set_state(Gst.State.NULL)

    def test_a_flac_with_foreign_bytes_is_exact(self):
        Gst.init(None)
        self.assertIn(".flac", playout_end.EXACT_AFTER_SEEK)
        with tempfile.TemporaryDirectory() as folder:
            rng = np.random.default_rng(1)
            noise = rng.normal(0, 0.05, (RATE * 20, 2))                # every position sounds different
            plain = write(Path(folder) / "plain.flac", noise, RATE, 2, "-sample_fmt", "s16")
            behind = Path(folder) / "behind.flac"
            behind.write_bytes(plain.read_bytes() + fixtures.id3v1())
            for seconds in (3.0, 7.7, 16.2):
                self.assertEqual(self.first_buffer_after(behind, seconds), self.first_buffer_after(plain, seconds))
