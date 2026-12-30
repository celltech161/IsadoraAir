"""Cue Out as the logical end of a Track during playout (roadmap 2.29, phase C; docs/CUE_OUT.md).

``Playout*`` run the real engine paths (queue, ``_create_deck``, position poll, completion, seek) on a real GStreamer
pipeline and measure the recorded program audio. ``Rules``/``Stored`` cover which Cue Out may be used at all."""
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import patch

from django.db import connections
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

import library.services.engine as eng_module
from library.models import LogItem, PlayEvent, PlayEventSegment, PlaylistLog, Track
from library.services import cue_markers as cm
from library.services import media_publication, playout_end, waveform_cache
from library.services.engine import PlaybackEngine
from library.tests._transport_harness import start_next_command
from library.tests._vt_b0_lab import GLib, Lab, pump, wait_until
from library.tests._vt_integration_lab import HEAD, POLL_STUBS, TAIL, IntegrationLab, fake_voicetrack
from library.tests.test_cue_out import OUT, RATE, Station, np, silence, tone, write

SONG, IMAGE, IMAGE2, NEXT, LATE = 400, 1200, 1500, 700, 900
ON = override_settings(PLAYOUT_CUE_OUT_ENABLED=True)


class _Playout(SimpleTestCase):
    """``self.cue_outs[item id]`` stands for what ``playout_end.resolve`` answers for that Track."""

    def setUp(self):
        self.cue_outs = {}
        self.i = IntegrationLab(self)
        self.engine = self.i.engine
        self.closed = self.i.lab.h.duration_closes
        self.resolved = []

        def resolve(track):
            self.resolved.append(track.id)
            return self.cue_outs.get(track.id - 1000), "test"
        self.enterContext(patch.object(playout_end, "resolve", new=resolve))
        # No database here: the station follows its environment (ON).
        self.enterContext(patch.object(playout_end, "setting", new=lambda: (playout_end.environment_setting(), "env")))

    def song(self, item_id, tone=6.0, tail=8.0, freq=SONG, cue_out=0.05, next_start=0.0, **kwargs):
        """``tone`` seconds of sound and a silent ``tail``; markers relative to the end of the sound (None: unset)."""
        item = self.i.item(item_id, [(tone, freq)] + ([(tail, 0)] if tail else []),
                           next_start=None if next_start is None else tone + next_start, **kwargs)
        if next_start is None:
            item.track.next_start_seconds = None
        if cue_out is not None:
            self.cue_outs[item_id] = tone + cue_out
        return item

    def run_queue(self, *items, seconds=0, until=None, timeout=40):
        self.i.queue(*items)
        self.i.poll()
        self.i.play()
        self.i.start("A")
        if until is not None:
            self.assertTrue(wait_until(until, timeout), self.closed)
        pump(seconds)

    def reasons(self, item_id):
        return [reason for item, _generation, reason, _terminal in self.closed if item == item_id]

    def terminal(self, item_id):
        return [bool(terminal) for item, _g, _r, terminal in self.closed if item == item_id].count(True)

    def starts(self):
        return list(dict.fromkeys(self.i.claims))                   # a seek or resume claims its own item again

    def gone(self, item_id):
        return lambda: item_id in self.starts() and self.i.deck_of(item_id) is None


class PlayoutTransitionTests(_Playout):
    def imaging_run(self):
        """Song with a silent tail, a 7 s element (Next Start 0.5 s before its end), song."""
        self.run_queue(self.song(1, 6, 12), self.song(2, 7, 0, IMAGE, next_start=-0.5, cue_out=None),
                       self.song(3, 6, 0, NEXT, cue_out=None), until=lambda: 3 in self.starts(), seconds=1.5)
        trace = self.i.trace()
        self.assertEqual(self.starts(), [1, 2, 3])
        self.assertGreater(trace.end(SONG, 2.0) - trace.onset(SONG), 5.99)
        return trace.onset(NEXT) - trace.end(IMAGE, trace.onset(IMAGE) + 0.3)       # below 0: they overlap

    @ON
    def test_a_silent_tail_no_longer_keeps_the_next_item_from_its_overlap(self):
        self.assertLess(self.imaging_run(), 0.15)
        self.assertEqual((self.reasons(1), self.terminal(1)), (["cue_out"], 1))

    def test_switched_off_the_next_item_waits_for_the_imaging_to_end(self):
        self.assertGreater(self.imaging_run(), 0.25)
        self.assertEqual((self.reasons(1), self.resolved), ([], []))        # the first deck still holds its silent tail
        self.assertTrue(wait_until(self.gone(1), 10))
        self.assertEqual(self.reasons(1), ["eos"])

    @ON
    def test_several_short_elements_between_two_songs(self):
        self.run_queue(self.song(1), self.song(2, 1.5, 0, IMAGE, cue_out=None),
                       self.song(3, 1.0, 1.5, IMAGE2), self.song(4, 6, 0, NEXT, cue_out=None),
                       until=lambda: 4 in self.starts(), seconds=1.5)
        trace = self.i.trace()
        self.assertEqual(self.starts(), [1, 2, 3, 4])
        self.assertLess(trace.onset(IMAGE2) - trace.end(IMAGE, trace.onset(IMAGE) + 0.3), 0.6)
        # A short element's own tail ends at its Cue Out too.
        self.assertLess(trace.onset(NEXT) - trace.end(IMAGE2, trace.onset(IMAGE2) + 0.3), 0.7)
        self.assertEqual([self.reasons(n) for n in (1, 2, 3)], [["cue_out"], ["eos"], ["cue_out"]])

    @ON
    def test_everything_up_to_cue_out_is_heard_and_nothing_long_after_it(self):
        for item_id, fmt in ((1, "wav"), (2, "flac")):
            with self.subTest(fmt=fmt):
                item = self.i.item(item_id, [(2.0, SONG), (0.3, LATE), (6.0, IMAGE)], fmt=fmt)
                self.cue_outs[item_id] = 2.3
                self.i.queue(item)
                if item_id == 1:
                    self.i.play()
                started = self.i.now()
                self.i.start("A")
                self.assertTrue(wait_until(self.gone(item_id), 8))
                pump(0.3)
                trace = self.i.trace()
                onset = trace.onset(LATE, after=started)
                self.assertAlmostEqual(trace.end(LATE, onset + 0.1) - onset, 0.3, delta=0.012)
                after = trace.present(IMAGE, onset, onset + 5)
                self.assertLess(after, 0.35)
                self.assertEqual((self.reasons(item_id), self.terminal(item_id)), (["cue_out"], 1))

    @ON
    def test_next_start_crossfades_as_before_and_starts_nothing_twice(self):
        # Next Start 1.5 s before the sound ends: the overlap is heard in full, Cue Out only ends the outgoing deck.
        self.run_queue(self.song(1, 8, 4, next_start=-1.5), self.song(2, 8, 0, NEXT, cue_out=None),
                       self.song(3, 6, 0, LATE, cue_out=None), until=self.gone(1), seconds=1.0)
        trace = self.i.trace()
        self.assertEqual((self.starts(), self.reasons(1)), ([1, 2], ["cue_out"]))
        overlap = trace.end(SONG, 4.0) - trace.onset(NEXT)
        self.assertGreater(overlap, 0.9)
        self.assertLess(overlap, 1.6)

    @ON
    def test_without_next_start_the_next_item_follows_cue_out(self):
        self.run_queue(self.song(1, 7, 8, next_start=None), self.song(2, 6, 0, NEXT, cue_out=None),
                       until=lambda: 2 in self.starts(), seconds=1.5)
        trace = self.i.trace()
        self.assertLess(trace.onset(NEXT) - trace.end(SONG, 4.0), 0.7)
        self.assertEqual(self.starts(), [1, 2])

    @ON
    def test_the_end_of_the_file_comes_first(self):
        song = self.song(1, 3, 0.5, cue_out=9.0)                 # a Cue Out the file never reaches
        self.run_queue(song, self.song(2, 5, 0, NEXT, cue_out=None), until=lambda: 2 in self.starts(), seconds=0.5)
        self.assertEqual((self.reasons(1), self.terminal(1), self.starts()), (["eos"], 1, [1, 2]))

    @ON
    def test_cue_out_and_end_of_file_almost_together_complete_once(self):
        self.run_queue(self.song(1, 3, 0.02, cue_out=0.0), self.song(2, 3, 0.02, NEXT, cue_out=0.0),
                       self.song(3, 5, 0, LATE, cue_out=None), until=lambda: 3 in self.starts(), seconds=1.5)     # r0193 opens item 3 before item 2 ends
        self.assertEqual(self.starts(), [1, 2, 3])
        self.assertEqual([self.terminal(1), self.terminal(2)], [1, 1])

    @ON
    def test_both_decks_ending_close_together_start_one_item(self):
        # The second item (0.9 s) ends while the first reaches its Cue Out.
        self.run_queue(self.song(1, 6, 8, cue_out=1.3), self.song(2, 0.9, 0, IMAGE, cue_out=None),
                       self.song(3, 6, 0, NEXT, cue_out=None), self.song(4, 6, 0, LATE, cue_out=None),
                       until=lambda: 3 in self.starts(), seconds=1.5)
        self.assertEqual((self.starts(), self.terminal(1), self.terminal(2)), ([1, 2, 3], 1, 1))

    @ON
    def test_the_last_item_of_the_hour_hands_over_once(self):
        nexts = [self.song(5, 5, 0, NEXT, cue_out=None)]
        rolled = []

        def roll_over():
            rolled.append(self.i.now())
            self.engine.log_items, self.engine._queue_cursor = nexts, 0
            return True
        self.engine._roll_over_to_next_hour = roll_over
        self.run_queue(self.song(1, 3, 9), until=lambda: 5 in self.starts(), seconds=1.0)
        self.assertEqual((len(rolled), self.starts(), self.reasons(1)), (1, [1, 5], ["cue_out"]))
        self.assertLess(rolled[0], 5.0)

    @ON
    def test_the_time_left_ends_at_cue_out_without_a_next_start(self):
        self.run_queue(self.song(1, 8, 20, next_start=None), seconds=1.0)
        deck = self.i.deck_of(1)
        left = self.engine._leading_deck_eta_seconds()
        self.assertAlmostEqual(left, 8.05 - self.engine._get_deck_position(deck), delta=0.1)
        deck.track.next_start_seconds = 6.0                         # Next Start stays what decides
        self.assertAlmostEqual(self.engine._leading_deck_eta_seconds(), left - 2.05, delta=0.1)

    @ON
    def test_a_track_without_cue_out_plays_its_whole_file(self):
        self.run_queue(self.song(1, 2, 2, cue_out=None), until=self.gone(1))
        self.assertEqual(self.reasons(1), ["eos"])

    @ON
    def test_a_cue_out_that_cannot_be_read_never_stops_the_deck(self):
        with patch.object(playout_end, "resolve", side_effect=RuntimeError("database gone")):
            self.run_queue(self.song(1, 2, 1), until=self.gone(1))
        self.assertEqual(self.reasons(1), ["eos"])

    @ON
    def test_the_rest_of_the_file_plays_if_the_handler_is_lost(self):
        with patch.object(self.engine, "_on_deck_cue_out", new=lambda _deck: False):
            self.run_queue(self.song(1, 2, 1), until=self.gone(1))
        self.assertEqual(self.reasons(1), ["eos"])


@ON
class PlayoutOperatorTests(_Playout):
    def playing(self, *items, at=1.5):
        self.run_queue(*items)
        deck = self.i.deck_of(1)
        self.assertTrue(wait_until(lambda: self.engine._get_deck_position(deck) >= at, 10))

    def test_manual_mode_holds_after_cue_out(self):
        self.playing(self.song(1, 3, 6), self.song(2, 5, 0, NEXT, cue_out=None))
        self.engine.manual_mode = True
        self.assertTrue(wait_until(self.gone(1), 6))
        pump(1.0)
        self.assertEqual((self.starts(), self.engine._manual_hold_pending), ([1], True))
        self.engine._set_manual_mode(False)
        self.assertTrue(wait_until(lambda: self.starts() == [1, 2], 3))

    def test_start_next_owns_the_transition_when_cue_out_falls_into_its_fade(self):
        self.playing(self.song(1, 3, 6), self.song(2, 5, 0, NEXT, cue_out=None),
                     self.song(3, 5, 0, LATE, cue_out=None), at=2.5)
        self.engine._start_next_command(start_next_command(self.engine, fade_ms=1500))
        self.assertTrue(wait_until(lambda: 2 in self.starts() and self.i.deck_of(1) is None, 6))
        pump(1.0)
        self.assertEqual((self.starts(), self.terminal(1)), ([1, 2], 1))

    def test_eject_stays_an_eject(self):
        self.playing(self.song(1, 3, 6), self.song(2, 5, 0, NEXT, cue_out=None))
        self.engine._eject_deck("A")
        self.assertTrue(wait_until(lambda: self.starts() == [1, 2], 5))
        pump(2.5)
        self.assertEqual((self.reasons(1), self.starts()), (["eject"], [1, 2]))

    def seek(self, target):
        self.engine._seek_deck("A", target)
        self.assertTrue(wait_until(lambda: self.i.deck_of(1) is None or self.i.deck_of(1).gated_seek is None, 8))

    def test_seek_before_cue_out_ends_there(self):
        self.playing(self.song(1, 8, 8, fmt="flac"), self.song(2, 5, 0, NEXT, cue_out=None))
        self.seek(6.5)
        began = time.monotonic()
        self.assertTrue(wait_until(self.gone(1), 6))
        self.assertLess(time.monotonic() - began, 3.0)
        self.assertEqual((self.reasons(1)[-1], self.terminal(1)), ("cue_out", 1))
        trace = self.i.trace()
        self.assertGreater(trace.present(SONG, 0, 60), 2.9)             # 1.5 s before the seek, 1.5 s after it

    def test_seek_just_behind_cue_out_ends_at_once(self):
        self.playing(self.song(1, 6, 8), self.song(2, 5, 0, NEXT, cue_out=None))
        self.seek(6.3)
        self.assertTrue(wait_until(self.gone(1), 3))
        self.assertEqual((self.reasons(1)[-1], self.starts()[:2]), ("cue_out", [1, 2]))

    def test_seek_well_behind_cue_out_plays_to_the_end_of_the_file(self):
        self.playing(self.song(1, 4, 7), self.song(2, 5, 0, NEXT, cue_out=None))
        first = self.i.deck_of(1)
        self.assertEqual(first.cue_out_seconds, 4.05)
        self.engine.manual_mode = True                              # Next Start is behind it too: keep to this deck
        self.seek(8.0)
        deck, sought = self.i.deck_of(1), time.monotonic()
        self.assertGreater(deck.generation, first.generation)
        self.assertEqual((self.cue_outs[1], deck.cue_out_seconds), (4.05, None))    # the Track still has it, this deck not
        self.assertTrue(wait_until(self.gone(1), 6))
        self.assertGreater(time.monotonic() - sought, 2.5)          # 8 s to the end of the file at 11 s
        self.assertEqual((self.reasons(1)[-1], self.terminal(1)), ("eos", 1))
        self.assertNotIn("cue_out", self.reasons(1))

    def test_pause_and_resume_keep_the_cue_out(self):
        self.playing(self.song(1, 4, 8), self.song(2, 5, 0, NEXT, cue_out=None))
        self.engine._pause_deck("A")
        pump(4.0)                                                   # longer than what is left: nothing may end meanwhile
        self.assertEqual((self.i.deck_of(1).paused, self.starts()), (True, [1]))
        self.engine._resume_deck("A")
        self.assertTrue(wait_until(self.gone(1), 8))
        self.assertEqual((self.reasons(1)[-1], self.terminal(1)), ("cue_out", 1))

    def test_a_callback_after_the_pause_leaves_the_pause_alone(self):
        self.playing(self.song(1, 4, 8))
        deck = self.i.deck_of(1)
        self.engine._pause_deck("A")
        self.engine._on_deck_cue_out(deck)
        self.assertIs(self.i.deck_of(1), deck)
        self.assertFalse(deck.completion_claimed)

    def test_an_urgent_item_follows_cue_out_without_a_wait(self):
        self.playing(self.song(1, 3, 9), self.song(2, 5, 0, NEXT, cue_out=None))
        self.engine._forced_next_items.append(self.song(9, 2, 0, LATE, cue_out=None))
        self.assertTrue(wait_until(lambda: 9 in self.starts(), 5))
        self.assertEqual(self.starts(), [1, 9])

    def test_a_stale_callback_changes_nothing(self):
        self.playing(self.song(1, 2, 4), self.song(2, 5, 0, NEXT, cue_out=None))
        deck = self.i.deck_of(1)
        self.assertTrue(wait_until(self.gone(1), 5))
        pump(0.5)
        before = (self.starts(), list(self.closed))
        self.engine._on_deck_cue_out(deck)
        pump(0.3)
        self.assertEqual((self.starts(), self.closed), before)


@ON
class PlayoutVoiceTrackTests(_Playout):
    def test_an_outro_voice_track_reaching_past_cue_out_is_heard_in_full(self):
        song = self.song(1, 8, 8, outro_starts=7.0, next_start=-0.2)
        self.i.attach(song, "outro", fake_voicetrack(self.i.vt("outro", 3.0), 3.0))
        # The incoming deck is opened early and admitted at a planned time: its own Cue Out must count from there.
        self.run_queue(song, self.song(2, 3, 6, NEXT), until=self.gone(2), seconds=0.3)
        trace = self.i.trace()
        self.assertEqual((self.starts(), self.reasons(1), self.reasons(2)), ([1, 2], ["cue_out"], ["cue_out"]))
        self.assertAlmostEqual(trace.present(NEXT, 0, 60), 3.0, delta=0.06)     # 10 ms windows
        head, tail = trace.onset(HEAD), trace.onset(TAIL)
        self.assertAlmostEqual(tail - head, 2.85, delta=0.05)

    def test_without_next_start_the_transition_is_planned_for_cue_out(self):
        track = self.song(1, 8, 8, next_start=None).track
        self.assertEqual(eng_module._vtt_track_markers(track, 8.05).next_start, 8.05)
        self.assertIsNone(eng_module._vtt_track_markers(track).next_start)
        track.next_start_seconds = 7.0
        self.assertEqual(eng_module._vtt_track_markers(track, 8.05).next_start, 7.0)


class ConsumerTests(SimpleTestCase):
    def test_the_displayed_end(self):
        track = SimpleNamespace(duration_seconds=300.0, next_start_seconds=None)
        self.assertEqual(eng_module._deck_end_seconds(SimpleNamespace(track=track, cue_out_seconds=None)), 300.0)
        self.assertEqual(eng_module._deck_end_seconds(SimpleNamespace(track=track, cue_out_seconds=280.0)), 280.0)

    def test_recovery_into_the_tail_ends_the_item_instead_of_playing_silence(self):
        item = SimpleNamespace(track=SimpleNamespace(duration_seconds=900.0))
        clean = PlaybackEngine._sanitize_resume_position
        self.assertEqual(clean(item, 500.0, 320.0), (319.75, "clamped_before_cue_out"))
        self.assertEqual(clean(item, 100.0, 320.0), clean(item, 100.0))
        self.assertEqual(clean(item, 950.0)[1], "clamped_before_media_end")


class RulesTests(SimpleTestCase):
    def test_after_a_seek(self):
        for name, start, expected in (("a.flac", 10, 95.0), ("a.WAV", 95.4, 95.0), ("a.m4a", 95.6, None),
                                      ("a.mp3", 10, None), ("a.mp2", 10, None)):
            self.assertEqual(playout_end.after_seek(95.0, start, name)[0], expected, name)
        self.assertIsNone(playout_end.after_seek(None, 1, "a.flac")[0])

    def judge(self, current="v:1", entry=None, **values):
        values = {"cue_in_seconds": 0.5, "next_start_seconds": 90.0, "outro_starts_seconds": None,
                  "intro_until_seconds": None, "cue_out_seconds": 95.0, "duration_seconds": 100.0, **values}
        for name in cm.MARKERS:
            values.setdefault(name, None)
        entry = {"protection": "unlocked", "source": "analysis", "audio_revision": "v:1", **(entry or {})}
        track = SimpleNamespace(cue_marker_state={OUT: entry}, waveform_path="w", **values)
        return playout_end.verdict(track, current_revision=lambda: current)[0]

    def test_which_cue_out_counts(self):
        locked = {"protection": "locked", "source": "operator"}
        for expected, kwargs in [
            (95.0, {}),
            (None, {"cue_out_seconds": None}),
            (None, {"current": "v:2"}), (None, {"current": None}), (None, {"entry": {"audio_revision": None}}),
            (95.0, {"entry": locked}), (None, {"entry": locked, "current": None}),
            (95.0, {"entry": {**locked, "audio_revision": None}, "current": None}),
            (None, {"entry": locked, "current": "v:2"}),
            (None, {"entry": {"protection": "review"}}), (None, {"entry": {"protection": "historical"}}),
            (None, {"next_start_seconds": 96.0}), (95.0, {"next_start_seconds": 95.0}),
            (95.0, {"next_start_seconds": None}),
            (None, {"cue_in_seconds": 95.0, "next_start_seconds": None}),
            (None, {"outro_starts_seconds": 97.0}),
            (None, {"cue_out_seconds": 101.0}), (None, {"cue_out_seconds": float("nan")}),
            (None, {"cue_out_seconds": -1.0}), (None, {"cue_out_seconds": 0.0, "next_start_seconds": None}),
        ]:
            with self.subTest(kwargs):
                self.assertEqual(self.judge(**kwargs), expected)


@ON
class StoredTests(Station, TestCase):
    def end(self, track=None):
        return playout_end.resolve(track or self.row())[0]

    def test_off_reads_only_the_setting(self):
        self.analyze()
        item = SimpleNamespace(id=1, track=self.row())
        engine = SimpleNamespace(decks={})
        for name in ("_cue_out_of", "_cue_out_counts_for", "_read_cue_out_playout", "_cue_out_playout_known"):
            setattr(engine, name, getattr(eng_module.PlaybackEngine, name).__get__(engine))
        with override_settings(PLAYOUT_CUE_OUT_ENABLED=False), patch.object(playout_end, "resolve") as resolve:
            with self.assertNumQueries(1):
                self.assertIsNone(engine._cue_out_of(item))
            with self.assertNumQueries(0):
                self.assertIsNone(engine._cue_out_of(item))
        resolve.assert_not_called()

    def test_an_automatic_cue_out_counts_only_for_the_file_it_was_measured_on(self):
        self.analyze()
        self.assertAlmostEqual(self.end(), 8.05, delta=0.002)
        for seconds in (12, 16):                                    # other audio of the same or another length
            replacement = self.audio(self.root / f"{seconds}.flac", seconds - 0.2, seconds)
            os.replace(replacement, self.path)
            self.assertIsNone(self.end())
        self.analyze()                                              # nothing left to cut
        self.assertIsNone(self.end())

    def test_operator_decisions(self):
        self.analyze()
        self.edit(approve=[OUT], cue_out_seconds=9.5)
        self.assertEqual(self.end(), 9.5)
        self.edit(approve=[OUT], cue_out_seconds=None)              # Lock to end
        self.assertIsNone(self.end())
        self.analyze()
        self.assertIsNone(self.end())

    def test_an_approved_cue_out_stops_counting_when_the_audio_is_replaced(self):
        self.analyze()
        self.assertTrue(cm.operator_edit(
            self.track.pk, expected_revision=self.row().cue_marker_revision, user=self.user, values={OUT: 9.5},
            approve=[OUT], audio_revision=waveform_cache.current_audio_revision(self.row())).ok)
        self.assertEqual(self.end(), 9.5)
        os.replace(self.audio(self.root / "new.flac", 11.8), self.path)
        self.assertIsNone(self.end())                               # before the new audio is analyzed as well
        self.analyze()
        self.assertEqual(self.row().cue_out_seconds, 9.5)
        self.assertIsNone(self.end())

    def test_a_queued_copy_never_decides(self):
        stale = self.row()
        self.analyze()
        self.assertAlmostEqual(self.end(stale), 8.05, delta=0.002)   # set after the hour was loaded
        queued = self.row()
        queued.next_start_seconds = 11.0                            # the engine will still go by this one
        self.assertIsNone(self.end(queued))
        queued = self.row()
        self.edit(approve=[OUT], cue_out_seconds=None)
        self.assertIsNone(self.end(queued))
        queued.filepath += ".old"
        self.assertIsNone(self.end(queued))


@ON
class StoredPlayoutTests(Station, TransactionTestCase):
    """Database, analysis, publication and accounting are real as well."""

    def play(self, *tracks):
        i = self.lab = Lab(self)
        engine = i.engine
        engine._vtt_lookup_inline = True
        for name in POLL_STUBS:
            setattr(engine, name, lambda *_a, **_k: None)
        for name in ("_claim_playback_occurrence", "_schedule_occurrence_air_start_from_probe", "_persist_deck_duration"):
            engine.__dict__.pop(name, None)
        log = PlaylistLog.objects.create(date=timezone.localdate(), hour=1, status="approved")
        rows = [LogItem.objects.create(playlist_log=log, position=n, scheduled_time=timezone.now(), track=track,
                                       track_title=track.title, track_artist="A", category=self.category)
                for n, track in enumerate(tracks)]
        engine.current_log = log
        engine.log_items = list(LogItem.objects.select_related("track", "category").filter(playlist_log=log))
        poll = GLib.timeout_add(eng_module.POSITION_POLL_MS, engine._poll_position)
        self.addCleanup(lambda: GLib.MainContext.default().find_source_by_id(poll) and GLib.source_remove(poll))
        i.play()
        engine._start_next_track(slot="A")
        self.assertTrue(wait_until(lambda: engine._queue_cursor >= len(rows)
                                   and not any(engine.decks.values()), 40))
        pump(0.5)
        self.addCleanup(connections.close_all)
        return [(PlayEvent.objects.filter(log_item_id_snapshot=row.pk).count(), [
            (s.termination_reason, round(s.confirmed_duration_seconds or 0, 1)) for s in PlayEventSegment.objects.filter(
                play_event__log_item_id_snapshot=row.pk).order_by("pk")]) for row in rows]

    def track_of(self, end, seconds):
        self.track.duration_seconds = seconds
        self.track.save(update_fields=["duration_seconds"])
        os.replace(self.audio(self.root / "source.flac", end, seconds), self.path)
        self.assertTrue(self.analyze())
        return self.row()

    def test_one_play_event_with_the_time_that_was_played(self):
        row = self.track_of(3, 9)
        (events, segments), = self.play(row)
        self.assertEqual((events, [reason for reason, _t in segments]), (1, ["cue_out"]))
        self.assertAlmostEqual(segments[0][1], 3.1, delta=0.4)
        event = PlayEvent.objects.get()
        self.assertEqual(event.duration_evidence_state, "complete")

    def mp3(self, *options):
        """Uninterrupted playout of an MP3 with the Cue Out that analysis measured on it."""
        path = write(self.path.with_suffix(".mp3"), np.concatenate([tone(4, -20), silence(6)]), RATE, 2, *options)
        track = self.track
        track.filepath, track.filename, track.duration_seconds, track.format = str(path), path.name, 10, "mp3"
        track.save(update_fields=["filepath", "filename", "duration_seconds", "format"])
        self.assertTrue(self.analyze())
        row = self.row()
        self.assertAlmostEqual(row.cue_out_seconds, 4.05, delta=0.06)
        (events, segments), = self.play(row)
        self.assertEqual((events, [reason for reason, _t in segments]), (1, ["cue_out"]))
        self.assertAlmostEqual(segments[0][1], row.cue_out_seconds, delta=0.4)
        self.assertGreater(self.lab.trace().present(1000, 0, 60), 3.98)             # all of its sound was heard

    def test_mp3_of_constant_rate(self):
        self.mp3("-b:a", "192k")

    def test_mp3_of_variable_rate(self):
        self.mp3("-q:a", "4")

    def test_mp3_of_variable_rate_without_a_seek_table(self):
        self.mp3("-q:a", "4", "-write_xing", "0")

    def test_a_guarded_replacement_published_after_the_hour_was_loaded_is_never_cut(self):
        queued = self.track_of(3, 9)
        self.assertAlmostEqual(queued.cue_out_seconds, 3.05, delta=0.01)
        media_publication.publish([(self.audio(self.root / "longer.flac", 7, 7.2), self.path)])
        self.assertIsNone(self.row().cue_out_seconds)
        (events, segments), = self.play(queued)
        self.assertEqual((events, segments[0][0]), (1, "eos"))
        self.assertAlmostEqual(segments[0][1], 7.2, delta=0.4)

    def test_a_file_replaced_without_the_publisher_is_never_cut(self):
        queued = self.track_of(3, 9)
        os.replace(self.audio(self.root / "unguarded.flac", 6, 6.2), self.path)
        (_events, segments), = self.play(queued)
        self.assertEqual(segments[0][0], "eos")
