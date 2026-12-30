"""r0193: no avoidable silence around short items, or after items without a tail.

The real engine paths (queue, position poll, ``_create_deck``, completion) run on a real GStreamer pipeline, and the
recorded program samples are measured. A gap here is a stretch of digital silence in the program."""
import time

from django.test import SimpleTestCase, override_settings

import library.services.engine as eng_module
from library.services import playout_end
from library.tests._transport_harness import start_next_command
from library.tests._vt_b0_lab import pump, wait_until
from library.tests._vt_integration_lab import IntegrationLab as _Lab, POLL_STUBS, report
from unittest.mock import patch

SONG, TEMP, JINGLE, NEXT, FIFTH = 400, 1200, 1500, 700, 900
QUIET = 0.002                # full scale; the tones are at 0.4
CONTINUOUS_S = 0.010         # a hand-over with a free deck leaves no more silence than this


class IntegrationLab(_Lab):
    def poll_stubs(self):
        """The position poll may be called, but no timer calls it."""
        for name in POLL_STUBS:
            setattr(self.engine, name, lambda *_args, **_kwargs: None)


def silences(trace, start, end, shortest=0.005):
    """[(running time, seconds)] of digital silence inside [start, end), to the sample."""
    found, since = [], None
    i, stop = trace.index_of(start), trace.index_of(end)
    for k in range(i, stop):
        # A tone crosses zero for a few samples only; ``shortest`` removes those.
        if abs(trace.x[k]) < QUIET:
            since = k if since is None else since
        elif since is not None:
            if (k - since) / trace.rate >= shortest:
                found.append((trace.time_of(since), (k - since) / trace.rate))
            since = None
    if since is not None and (stop - since) / trace.rate >= shortest:
        found.append((trace.time_of(since), (stop - since) / trace.rate))
    return found


@override_settings(PLAYOUT_CUE_OUT_ENABLED=True)
class ShortItems(SimpleTestCase):
    def setUp(self):
        self.cue_outs = {}
        self.i = IntegrationLab(self)
        self.engine = self.i.engine
        self.closed = self.i.lab.h.duration_closes
        self.enterContext(patch.object(playout_end, "resolve", new=lambda t: (self.cue_outs.get(t.id - 1000), "test")))
        self.enterContext(patch.object(playout_end, "setting", new=lambda: (playout_end.environment_setting(), "env")))

    def tone(self, item_id, seconds, freq, *, next_start=0.0, tail=0.0, head=0.0, cue_out=None):
        """``next_start`` is relative to the end of the sound; None leaves the marker unset."""
        parts = ([(head, 0)] if head else []) + [(seconds, freq)] + ([(tail, 0)] if tail else [])
        end = head + seconds
        item = self.i.item(item_id, parts, cue_in=head, next_start=None if next_start is None else end + next_start)
        if next_start is None:
            item.track.next_start_seconds = None
        if cue_out is not None:
            self.cue_outs[item_id] = end + cue_out
        return item

    def starts(self):
        return list(dict.fromkeys(self.i.claims))

    def play(self, *items, last, seconds=1.0, timeout=40):
        self.i.queue(*items)
        self.i.poll()
        self.i.play()
        self.i.start("A")
        self.assertTrue(wait_until(lambda: last in self.starts(), timeout), self.closed)
        pump(seconds)
        return self.i.trace()

    def gaps(self, label, trace, first=SONG):
        begin = trace.onset(first)
        found = silences(trace, begin + 0.05, trace.times[-1] - 0.05)
        report(label, starts=self.starts(), gaps_ms=[round(1000 * s, 1) for _t, s in found])
        return [s for _t, s in found]


class FreeDeckTests(ShortItems):
    """The other deck is free: the hand-over is continuous however short the item is."""

    def check(self, label, *items, last, **kwargs):
        gaps = self.gaps(label, self.play(*items, last=last, **kwargs))
        self.assertEqual(self.starts(), [item.id for item in items][:len(self.starts())])
        self.assertLess(max(gaps, default=0.0), CONTINUOUS_S, gaps)

    def test_song_announcement_jingle_song(self):
        self.check("reported", self.tone(1, 6, SONG, next_start=-0.3), self.tone(2, 3.9, TEMP, next_start=-0.1),
                   self.tone(3, 4.4, JINGLE, next_start=-0.1), self.tone(4, 6, NEXT), last=4)

    def test_very_short_items_in_a_row(self):
        self.check("chain", self.tone(1, 5.5, SONG), self.tone(2, 1.7, TEMP), self.tone(3, 1.7, JINGLE),
                   self.tone(4, 2.2, FIFTH), self.tone(5, 5, NEXT), last=5)

    def test_around_five_seconds(self):
        self.check("boundary", self.tone(1, 4.9, SONG), self.tone(2, 5.05, TEMP), self.tone(3, 5.3, JINGLE),
                   self.tone(4, 5, NEXT), last=4)

    def test_an_item_that_sounds_to_its_last_sample(self):
        self.check("no_tail", self.tone(1, 9, SONG, next_start=None), self.tone(2, 9, TEMP), self.tone(3, 5, NEXT),
                   last=3)
        trace = self.i.trace()
        start, end = trace.onset(TEMP), trace.end(TEMP, trace.onset(TEMP) + 0.3)
        # Heard to the last sample (r0192 cut about 80 ms), and the next item neither early nor late.
        self.assertAlmostEqual(end - start, 9.0, delta=0.005)
        self.assertAlmostEqual(trace.onset(NEXT), end, delta=0.005)

    def test_a_short_marked_overlap_is_kept(self):
        # Next Start 0.4 s before the end: heard 0.3 s after it, as on r0192, so 0.1 s of overlap.
        trace = self.play(self.tone(1, 6, SONG, next_start=-0.4), self.tone(2, 5, TEMP), last=2)
        self.assertAlmostEqual(trace.end(SONG, trace.onset(SONG) + 1) - trace.onset(TEMP), 0.1, delta=0.01)

    def test_a_quiet_head_starts_under_a_short_item(self):
        self.check("cue_in", self.tone(1, 6, SONG), self.tone(2, 5.5, JINGLE, next_start=-0.1),
                   self.tone(3, 5, NEXT, head=0.45), last=3, seconds=1.5)


class OccupiedDeckTests(ShortItems):
    """Both decks are in use when the short item ends: its successor cannot come earlier, and comes at once."""

    def after_the_short_item(self, *items, seconds=1.0):
        self.play(*items, last=3, seconds=seconds)
        trace = self.i.trace()
        self.assertEqual(self.starts()[:3], [1, 2, 3])
        return trace, trace.onset(JINGLE) - trace.end(TEMP, trace.onset(TEMP) + 0.3)

    def test_an_older_tail_is_heard_in_full_and_the_next_item_does_not_wait_for_a_poll(self):
        # The audible tail of item 1 lasts 5.5 s past its Next Start; item 2 lasts 2.6 s.
        trace, wait = self.after_the_short_item(self.tone(1, 11.5, SONG, next_start=-5.5), self.tone(2, 2.6, TEMP),
                                                self.tone(3, 6, JINGLE), seconds=5.0)
        report("occupied", wait_ms=round(1000 * wait, 1))
        # (The lab clips up to 0.1 s of the very first item's start, on r0192 as well.)
        self.assertAlmostEqual(trace.end(SONG, trace.onset(SONG) + 3) - trace.onset(SONG), 11.5, delta=0.1)
        # What it takes to free a deck and open the next: the mixer's margin (0.1 s), the primer (0.3 s), the opening.
        self.assertLess(wait, 0.50)

    def test_a_tail_that_ends_during_the_short_item_frees_its_deck(self):
        trace, wait = self.after_the_short_item(self.tone(1, 8.0, SONG, next_start=-1.5), self.tone(2, 3.9, TEMP),
                                                self.tone(3, 6, JINGLE))
        report("freed", wait_ms=round(1000 * wait, 1))
        self.assertAlmostEqual(trace.end(SONG, trace.onset(SONG) + 3) - trace.onset(SONG), 8.0, delta=0.1)
        self.assertLess(wait, CONTINUOUS_S)

    def test_a_cue_out_frees_the_deck_for_a_short_item(self):
        trace, wait = self.after_the_short_item(self.tone(1, 6.0, SONG, tail=10, cue_out=0.05),
                                                self.tone(2, 3.9, TEMP, tail=1.0, cue_out=0.0), self.tone(3, 6, JINGLE))
        report("cue_out", wait_ms=round(1000 * wait, 1))
        self.assertLess(wait, CONTINUOUS_S)


class GuardTests(ShortItems):
    """What the five-second guard was for still holds, and one item starts one successor."""

    def test_an_implausible_next_start_does_not_cascade(self):
        for marker in (0.0, 0.2, 1.0):
            with self.subTest(marker=marker):
                self.assertEqual(self.trigger(duration=200.0, next_start=marker, position=4.9), 0)
                self.assertEqual(self.trigger(duration=200.0, next_start=marker, position=5.1), 1)
                self.assertEqual(self.trigger(duration=4.0, next_start=marker, position=1.9), 0)
        self.assertEqual(self.trigger(duration=200.0, next_start=150.0, position=0.0, age=160.0), 0)
        self.assertEqual(self.trigger(duration=3.0, next_start=2.9, position=0.0, age=2.9), 0)
        self.assertEqual(self.trigger(duration=0.0, next_start=1.0, position=4.0), 0)

    def trigger(self, *, duration, next_start, position, age=None):
        """Starts made by one check of a deck at ``position``."""
        first, second = self.tone(1, 0.2, SONG), self.tone(2, 0.2, NEXT)
        first.track.duration_seconds, first.track.next_start_seconds = duration, next_start
        deck = _deck(first, position if age is None else age)
        calls = []
        engine = self.engine
        engine.decks = {"A": deck, "B": None}
        engine._next_triggered = False
        self.i.queue(second)
        with patch.object(engine, "_get_deck_position", new=lambda _d: position), \
                patch.object(engine, "_start_next_track", new=lambda slot=None: calls.append(slot)), \
                patch.object(engine, "_warm_track_cache", new=lambda _i: None), \
                patch.object(eng_module.GLib, "timeout_add", new=lambda *_a: 0):
            engine._check_transition(deck)
            engine._check_transition(deck)          # the flag stays up: never a second start
            engine._transition_timer_deck = None
        engine.decks = {"A": None, "B": None}
        return len(calls)

    def test_the_point_of_an_ordinary_song_is_its_next_start_less_the_cue_in(self):
        def point(end, next_start, cue_in, cue_out=None):
            a, b = self.tone(1, 0.2, SONG), self.tone(2, 0.2, NEXT)
            a.track.duration_seconds, a.track.next_start_seconds, b.track.cue_in_seconds = end, next_start, cue_in
            position, advance = eng_module._transition_point(_deck(a, 0, cue_out), b)
            self.assertTrue(0 <= advance <= eng_module.HANDOVER_LEAD_SECONDS)
            return round(position, 3)
        lead = eng_module.HANDOVER_LEAD_SECONDS
        # With sound left after Next Start: r0192's rule, whatever the markers are.
        for end, next_start, cue_in in (
            (200, 195.0, 0.5), (200, 195.0, None), (200, 195.0, 180.0), (200, 195.0, 190.0), (200, 195.0, 195.0),
            (200, 195.0, 400.0), (200, 0.0, 0.0), (200, 0.2, 5.0), (200, 11.0, 0.5), (200, 11.0, 5.0),
            (3600, 3590.0, 3585.0), (7200, 7100.0, 30.0), (12, 11.0, 2.0), (10, 9.0, 1.0),
        ):
            with self.subTest(end=end, next_start=next_start, cue_in=cue_in):
                old = next_start - (cue_in or 0.0)
                self.assertEqual(point(end, next_start, cue_in), round(old if old >= 10.0 else next_start, 3))
        # Without: earlier by what would be silence.
        self.assertEqual(point(200, 200 - lead, 0.0), 200 - lead)
        self.assertEqual(point(200, None, 0.0), 200 - lead)
        self.assertEqual(point(200, 199.9, 0.0), round(200 - lead, 3))
        self.assertEqual(point(200, None, 0.0, cue_out=190.0), 190 - lead)
        # Short items: Cue In counts from the guard on, and a marker before the guard is not believed.
        self.assertEqual(point(5.5, 5.0, 0.4), 4.6)
        self.assertEqual(point(5.5, 5.0, 4.0), 5.0)
        self.assertEqual(point(4.0, 0.2, 0.0), 4.0 - lead)
        self.assertEqual(point(9.9, 9.0, 8.0), 9.0)

    def test_poll_timer_and_deck_end_together_start_one_item(self):
        self.i.queue(self.tone(1, 3.0, SONG), self.tone(2, 3.0, TEMP), self.tone(3, 5, NEXT))
        self.i.poll()
        for _ in range(3):                                                  # two more polls, out of step
            eng_module.GLib.timeout_add(70, lambda: bool(self.engine.running and (self.engine._poll_position() or 1)))
        self.i.play()
        self.i.start("A")
        self.assertTrue(wait_until(lambda: 3 in self.starts(), 15))
        pump(1.0)
        self.assertEqual(self.i.claims, [1, 2, 3])
        self.assertEqual([i for i, _g, _r, terminal in self.closed if terminal], [1, 2])

    def test_a_busy_main_loop_delays_but_never_doubles_a_start(self):
        self.i.queue(self.tone(1, 5.5, SONG), self.tone(2, 3.9, TEMP), self.tone(3, 4.4, JINGLE), self.tone(4, 5, NEXT))
        self.i.poll()
        eng_module.GLib.timeout_add(190, lambda: bool(self.engine.running and (time.sleep(0.08) or 1)))
        self.i.play()
        self.i.start("A")
        self.assertTrue(wait_until(lambda: 4 in self.starts(), 25))
        pump(1.0)
        gaps = self.gaps("stalls_80ms", self.i.trace())
        self.assertEqual(self.i.claims, [1, 2, 3, 4])
        self.assertLess(max(gaps, default=0), 0.20)


class OperatorTests(ShortItems):
    def test_manual_holds_after_a_short_item_and_auto_starts_it_once(self):
        self.i.queue(self.tone(1, 3.0, SONG), self.tone(2, 5, NEXT))
        self.i.poll()
        self.i.play()
        self.engine.manual_mode = True
        self.i.start("A")
        self.assertTrue(wait_until(lambda: self.closed, 8))
        pump(0.6)
        self.assertEqual((self.i.claims, self.engine._manual_hold_pending), ([1], True))
        self.engine._set_manual_mode(False)
        pump(0.8)
        self.assertEqual((self.i.claims, self.engine._manual_hold_pending), ([1, 2], False))

    def test_the_last_short_item_of_the_hour_hands_over_without_a_gap(self):
        nexts, rolled = [self.tone(5, 5, NEXT)], []
        self.engine._peek_next_hour = lambda: (None, nexts) if not rolled else None

        def exhausted(slot):
            rolled.append(slot)
            self.engine.log_items, self.engine._queue_cursor = nexts, 0
            self.engine._start_next_track(slot=slot)
        self.engine._on_log_exhausted = exhausted
        gaps = self.gaps("hour", self.play(self.tone(1, 5.5, SONG), self.tone(2, 3.9, TEMP), last=5))
        self.assertEqual((self.i.claims, len(rolled)), ([1, 2, 5], 1))
        self.assertLess(max(gaps, default=0), CONTINUOUS_S)

    def test_a_seek_close_to_the_end_still_hands_over_once(self):
        self.i.queue(self.tone(1, 20, SONG), self.tone(2, 3.9, TEMP), self.tone(3, 5, NEXT))
        self.i.poll()
        self.i.play()
        self.i.start("A")
        pump(1.0)
        self.engine._seek_deck("A", 17.0)
        self.assertTrue(wait_until(lambda: 3 in self.starts(), 25))
        pump(0.8)
        self.assertEqual([self.i.claims.count(n) for n in (2, 3)], [1, 1])


class TimerTests(ShortItems):
    """What can happen between arming the timer and its firing. The poll itself is off, so the timer is what acts."""

    def armed(self, *items, position=5.9):
        """Item 1 (6.3 s, Next Start 6.0) on deck A with the timer for its transition pending."""
        self.i.queue(*(items or (self.tone(1, 6.3, SONG, next_start=-0.3), self.tone(2, 6, NEXT), self.tone(3, 6, TEMP))))
        self.i.poll_stubs()
        self.i.play()
        self.i.start("A")
        deck = self.engine.decks["A"]
        point, _advance = eng_module._transition_point(deck, self.engine._peek_playable_at_cursor())
        self.assertTrue(wait_until(lambda: self.engine._get_deck_position(deck) >= point - 0.15, 12))
        self.engine._poll_position()
        self.assertIs(self.engine._transition_timer_deck, deck)
        self.assertEqual(self.i.claims, [1])
        return deck

    def test_the_timer_alone_starts_the_next_item(self):
        self.armed()
        pump(0.4)
        self.assertEqual(self.i.claims, [1, 2])

    def test_a_queued_manual_command_is_obeyed_first(self):
        self.armed()
        self.engine._check_commands = lambda: self.engine._set_manual_mode(True)     # queued since the last poll
        pump(0.5)
        self.assertEqual((self.i.claims, self.engine._manual_hold_pending), ([1], True))
        self.engine._check_commands = lambda: None
        self.engine._set_manual_mode(False)
        self.engine._set_manual_mode(False)
        pump(0.5)
        self.assertEqual(self.i.claims, [1, 2])

    def test_start_next_takes_over(self):
        self.armed()
        self.engine._dispatch_engine_command(start_next_command(self.engine))
        self.assertIsNotNone(self.engine._start_next_active)
        pump(1.5)
        self.assertEqual(self.i.claims, [1, 2])

    def test_fade_to_stop_starts_nothing(self):
        self.armed()
        with patch.object(self.engine, "_fade_to_stop_active", new=lambda: object()), \
                patch.object(self.engine, "_fade_to_stop_recovery_tick", new=lambda _stop: None):
            pump(0.4)
            self.assertEqual(self.i.claims, [1])

    def test_pause_keeps_the_next_item_back_and_resume_starts_it_once(self):
        self.armed()
        self.engine._pause_deck("A")
        pump(0.6)
        self.assertEqual(self.i.claims, [1])
        self.i.poll()
        self.engine._resume_deck("A")
        self.assertTrue(wait_until(lambda: 2 in self.i.claims, 8))
        pump(0.6)
        self.assertEqual(self.i.claims.count(2), 1)

    def test_a_seek_back_leaves_the_old_timer_without_effect(self):
        deck = self.armed()
        self.engine._seek_deck("A", 1.0)
        pump(0.8)
        self.assertEqual(self.starts(), [1])
        self.assertIsNot(self.engine.decks["A"], deck)
        self.i.poll()
        self.assertTrue(wait_until(lambda: 2 in self.i.claims, 10))
        self.assertEqual(self.i.claims.count(2), 1)

    def test_a_retired_deck_has_no_timer(self):
        deck = self.armed()
        polls = []
        self.engine._poll_position = lambda: polls.append(1)
        self.engine.decks["A"] = None
        pump(0.4)
        self.assertEqual((polls, self.i.claims), ([], [1]))
        self.engine.decks["A"] = deck

    def test_an_engine_that_stopped_does_not_look(self):
        self.armed()
        self.engine.running = False
        pump(0.4)
        self.assertEqual(self.i.claims, [1])

    def test_a_changed_queue_is_read_before_the_start(self):
        self.armed()
        inserted = self.tone(9, 5, FIFTH)

        def reload():
            if inserted not in self.engine.log_items:
                self.engine.log_items.insert(self.engine._queue_cursor, inserted)
        self.engine._reload_queue_if_changed = reload
        pump(0.4)
        self.assertEqual(self.i.claims, [1, 9])

    def test_a_voicetrack_transition_keeps_and_releases_the_start(self):
        self.armed()
        owns = [True]
        with patch.object(self.engine, "_vtt_owns_next_start", new=lambda: owns[0]):
            pump(0.3)
            self.assertEqual(self.i.claims, [1])
            owns[0] = False
            self.engine._poll_position()
            self.engine._poll_position()
            pump(0.2)
        self.assertEqual(self.i.claims, [1, 2])

    def test_the_hour_changes_between_timer_and_start(self):
        self.armed(self.tone(1, 6.3, SONG, next_start=-0.3), self.tone(2, 6, NEXT))
        successor = [self.tone(20, 6, FIFTH)]

        def reload():
            self.engine.log_items, self.engine._queue_cursor = successor, 0
            self.engine._reload_queue_if_changed = lambda: None
        self.engine._reload_queue_if_changed = reload
        pump(0.5)
        self.assertEqual(self.i.claims, [1, 20])


class ShortRemainderTests(ShortItems):
    """A long file with little left to play."""

    def after(self, position, seconds=20):
        self.i.queue(self.tone(1, seconds, SONG), self.tone(2, 5, NEXT))
        self.i.poll()
        self.i.play()
        self.i.start("A")
        pump(1.0)
        self.engine._seek_deck("A", position)
        self.assertTrue(wait_until(lambda: 2 in self.starts(), 25))
        pump(0.9)
        trace = self.i.trace()
        self.assertEqual(self.i.claims.count(2), 1)
        return trace.onset(NEXT) - trace.end(SONG, trace.onset(NEXT) - 1.2)

    def test_a_seek_two_seconds_before_the_end(self):
        gap = self.after(18.0)
        report("seek_2s", gap_ms=round(1000 * gap, 1))
        self.assertLess(gap, CONTINUOUS_S)

    def test_a_short_cue_out_range_in_a_long_file(self):
        first = self.tone(1, 5.5, SONG)
        second = self.tone(2, 3.0, TEMP, tail=20, next_start=None, cue_out=0.0)
        gaps = self.gaps("short_range", self.play(first, second, self.tone(3, 5, NEXT), last=3))
        self.assertEqual(self.starts(), [1, 2, 3])
        self.assertLess(max(gaps, default=0), CONTINUOUS_S)

    def test_a_late_cue_in_is_no_short_item(self):
        # A deck plays its file from the start; Cue In only places it under the item before.
        late = self.tone(2, 3.0, TEMP, head=6.0)
        self.play(self.tone(1, 5.5, SONG), late, self.tone(3, 5, NEXT), last=3, timeout=30)
        trace = self.i.trace()
        self.assertAlmostEqual(trace.end(TEMP, trace.onset(TEMP) + 0.3) - trace.onset(TEMP), 3.0, delta=0.02)


class DeferredEndTests(ShortItems):
    """The file has been read to its end, but the mixer still holds its last sound: what operators can do meanwhile."""

    def ending(self, seconds=3.0, *, past_end=False, poll=False, cue_out=None):
        """Item 1 with its end pending: just after the decoder's end of file, or just after its last sound."""
        self.i.queue(self.tone(1, seconds, SONG, cue_out=cue_out), self.tone(2, 4, NEXT), self.tone(3, 4, TEMP))
        self.i.poll() if poll else self.i.poll_stubs()
        self.i.play()
        self.i.start("A")
        deck = self.engine.decks["A"]
        self.assertTrue(wait_until(lambda: deck.latest_milestone_time(("H_EOS_IDLE_CALLBACK_ENTERED",)) is not None, 9))
        if past_end:
            self.assertTrue(wait_until(lambda: self.engine._get_deck_position(deck) > seconds + 0.02, 1))
        self.assertFalse(deck.completion_claimed or deck.finished)
        return deck

    def terminal(self, item_id):
        return [bool(terminal) for item, _g, _r, terminal in self.closed if item == item_id].count(True)

    def pause_and_resume(self, label, **kwargs):
        deck = self.ending(**kwargs)
        self.engine._pause_deck("A")
        pump(0.8)
        self.assertIs(self.engine.decks["A"], deck)
        self.assertTrue(deck.paused)
        self.assertFalse(deck.finished or deck.completion_claimed)
        self.assertEqual((self.i.claims, self.terminal(1)), ([1], 0))
        resumed = time.monotonic()
        self.engine._resume_deck("A")
        self.assertTrue(wait_until(lambda: 2 in self.i.claims, 9))
        waited = time.monotonic() - resumed
        pump(0.8)
        self.assertEqual((self.i.claims.count(2), self.i.claims.count(3), self.terminal(1)), (1, 0, 1))
        trace = self.i.trace()
        heard = trace.present(SONG, 0, 1e9)
        report(label, paused_at=deck.paused_position, heard=heard, next_after=waited)
        self.assertAlmostEqual(heard, kwargs.get("seconds", 3.0), delta=0.15)       # not played again from the start
        return waited

    def test_a_pause_before_the_last_sound_waits_for_resume(self):
        self.assertLess(self.pause_and_resume("pause_before_end"), 2.0)

    def test_a_pause_just_after_the_last_sound_waits_for_resume(self):
        self.assertLess(self.pause_and_resume("pause_after_end", past_end=True), 2.0)

    def paused_before_the_callback(self, position):
        """The decoder's end of file is seen on its own thread; the main loop is busy until ``position`` and handles the
        Pause before the end-of-file callback."""
        self.i.queue(self.tone(1, 3.0, SONG), self.tone(2, 4, NEXT), self.tone(3, 4, TEMP))
        self.i.poll_stubs()
        self.i.play()
        self.i.start("A")
        deck = self.engine.decks["A"]
        self.assertTrue(wait_until(lambda: self.engine._get_deck_position(deck) > 2.7, 9))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and (
            deck.latest_milestone_time(("E_DECK_GHOST_SRC_EOS",)) is None or self.engine._get_deck_position(deck) < position
        ):
            time.sleep(0.002)
        self.assertIsNone(deck.latest_milestone_time(("H_EOS_IDLE_CALLBACK_ENTERED",)))
        self.engine._pause_deck("A")
        return deck

    def ends_once_without_a_replay(self):
        self.assertTrue(wait_until(lambda: 2 in self.i.claims, 9))
        pump(0.8)
        self.assertEqual((self.i.claims.count(2), self.i.claims.count(3), self.terminal(1)), (1, 0, 1))
        self.assertAlmostEqual(self.i.trace().present(SONG, 0, 1e9), 3.0, delta=0.15)

    def test_a_pause_before_the_callback_keeps_the_end_known(self):
        for unconfirmed in (False, True):
            with self.subTest(unconfirmed=unconfirmed):
                if unconfirmed:
                    self.doCleanups()
                    self.setUp()
                deck = self.paused_before_the_callback(0)
                pump(0.5)
                self.assertIs(self.engine.decks["A"], deck)
                self.assertEqual((self.i.claims, self.terminal(1)), ([1], 0))
                if unconfirmed:
                    self.enterContext(patch.object(self.engine, "_dispatch_gated_seek_call",
                                      new=lambda d: d.gated_seek.update(result={"outcome": "accepted"})))
                self.engine._resume_deck("A")
                self.ends_once_without_a_replay()

    def test_a_pause_after_the_last_sound_but_before_the_callback(self):
        self.paused_before_the_callback(3.03)
        pump(0.5)
        self.engine._resume_deck("A")
        self.ends_once_without_a_replay()

    def test_pause_and_resume_both_before_the_callback(self):
        self.paused_before_the_callback(3.03)
        self.engine._resume_deck("A")
        self.ends_once_without_a_replay()

    def test_a_false_end_after_a_seek_is_not_taken_for_the_end(self):
        self.i.queue(self.tone(1, 20, SONG), self.tone(2, 4, NEXT))
        self.i.poll_stubs()
        self.i.play()
        self.i.start("A")
        pump(0.6)
        self.engine._seek_deck("A", 5.0)
        pump(1.0)
        deck = self.engine.decks["A"]
        deck.mark_milestone("E_DECK_GHOST_SRC_EOS")
        self.engine._pause_deck("A")
        self.assertFalse(self.engine._paused_with_end_pending(deck))
        deck.seeked_at = None                       # believed now, but only while no audio follows
        deck.mark_milestone("E_DECK_GHOST_SRC_EOS")
        self.assertTrue(self.engine._paused_with_end_pending(deck))
        deck.last_media_buffer_monotonic = time.monotonic() + 1
        self.assertFalse(self.engine._paused_with_end_pending(deck))
        deck.last_media_buffer_monotonic, deck.seeked_at = 0.0, time.time()
        self.engine._resume_deck("A")
        pump(1.0)
        self.assertEqual((self.starts(), self.terminal(1)), ([1], 0))
        self.assertGreater(self.engine._get_deck_position(self.engine.decks["A"]), 5.5)

    def seek_that_fails(self, outcome):
        self.ending()
        self.engine._pause_deck("A")
        pump(0.3)
        with patch.object(self.engine, "_dispatch_gated_seek_call",
                          new=lambda d: d.gated_seek.update(result={"outcome": outcome})):
            self.engine._resume_deck("A")
            self.ends_once_without_a_replay()

    def test_a_rejected_seek_at_the_end_does_not_replay(self):
        self.seek_that_fails("rejected")

    def test_a_seek_exception_at_the_end_does_not_replay(self):
        self.seek_that_fails("exception")

    def test_a_last_fragment_that_cannot_be_confirmed_ends_the_item(self):
        deck = self.ending()
        self.engine._pause_deck("A")
        pump(0.3)
        with patch.object(self.engine, "_dispatch_gated_seek_call",
                          new=lambda d: d.gated_seek.update(result={"outcome": "accepted"})):       # no buffer follows
            self.engine._resume_deck("A")
            self.assertTrue(wait_until(lambda: 2 in self.i.claims, 3))
        pump(0.8)
        self.assertIsNot(self.engine.decks["A"], deck)
        self.assertEqual((self.i.claims.count(2), self.i.claims.count(3), self.terminal(1)), (1, 0, 1))
        self.assertAlmostEqual(self.i.trace().present(SONG, 0, 1e9), 3.0, delta=0.15)

    def test_a_deck_paused_at_its_end_can_still_be_moved_back(self):
        self.ending(6.0)
        self.engine._pause_deck("A")
        pump(0.3)
        self.engine._seek_deck("A", 2.0)
        pump(1.0)
        self.assertEqual((self.starts(), self.terminal(1)), ([1], 0))
        self.assertTrue(self.engine.decks["A"].paused)
        self.engine._resume_deck("A")
        self.assertTrue(wait_until(lambda: 2 in self.i.claims, 9))
        pump(0.5)
        self.assertEqual((self.i.claims.count(2), self.terminal(1)), (1, 1))

    def test_resume_at_the_end_in_manual_holds_the_next_item(self):
        self.ending(past_end=True)
        self.engine._set_manual_mode(True)
        self.engine._pause_deck("A")
        pump(0.3)
        self.engine._resume_deck("A")
        pump(0.5)
        self.assertEqual((self.i.claims, self.engine._manual_hold_pending, self.terminal(1)), ([1], True, 1))
        self.engine._set_manual_mode(False)
        pump(0.5)
        self.assertEqual(self.i.claims, [1, 2])

    def test_a_seek_back_is_not_ended_by_the_old_callback(self):
        old = self.ending(8.0)
        self.engine._seek_deck("A", 1.0)
        pump(1.5)
        new = self.engine.decks["A"]
        self.assertIsNot(new, old)
        self.assertFalse(new.finished or new.completion_claimed)
        self.assertEqual((self.starts(), self.terminal(1)), ([1], 0))
        self.assertTrue(wait_until(lambda: 2 in self.i.claims, 9))
        pump(0.5)
        self.assertEqual((self.i.claims.count(2), self.i.claims.count(3), self.terminal(1)), (1, 0, 1))

    def test_an_eject_advances_once(self):
        self.ending()
        self.engine._eject_deck("A")
        pump(0.8)
        self.assertEqual((self.i.claims, self.terminal(1)), ([1, 2], 1))
        self.assertFalse(self.i.deck_of(2).finished)

    def test_a_start_next_advances_once(self):
        self.ending()
        self.engine._dispatch_engine_command(start_next_command(self.engine))
        pump(1.5)
        self.assertEqual((self.i.claims, self.terminal(1)), ([1, 2], 1))
        self.assertFalse(self.i.deck_of(2).finished)

    def test_end_of_file_and_cue_out_complete_one_occurrence(self):
        handled, original = [], self.engine._handle_deck_finished
        self.engine._handle_deck_finished = lambda deck: (handled.append(deck.log_item.id), original(deck))
        deck = self.ending(cue_out=0.0)
        self.engine._on_deck_cue_out(deck)
        self.engine._on_deck_eos_probed(deck.pipeline, deck)
        pump(0.8)
        self.assertEqual((handled, self.i.claims, self.terminal(1)), ([1], [1, 2], 1))

    def test_an_expired_callback_of_a_replaced_deck_does_nothing(self):
        old = self.ending(8.0)
        pipeline = old.pipeline
        self.engine._seek_deck("A", 1.0)
        pump(1.0)
        new = self.engine.decks["A"]
        self.engine._on_deck_eos_probed(pipeline, old)
        self.engine._on_deck_cue_out(old)
        self.assertIs(self.engine.decks["A"], new)
        self.assertEqual((self.starts(), self.terminal(1)), ([1], 0))

    def opened_early(self):
        """Item 1 still sounds; item 2 has been opened for the hand-over and is not heard yet."""
        self.i.queue(self.tone(1, 6, SONG), self.tone(2, 4, NEXT), self.tone(3, 4, TEMP))
        self.i.poll()
        self.i.play()
        self.i.start("A")
        self.assertTrue(wait_until(lambda: 2 in self.i.claims, 9))
        self.assertLess(self.engine._get_deck_position(self.engine.decks["A"]), 6.0)

    def held(self, hold, release):
        self.opened_early()
        hold()
        self.assertTrue(self.engine.manual_mode)
        self.assertTrue(wait_until(lambda: self.i.deck_of(2) is None, 9))      # the opened item airs in full
        pump(0.8)
        self.assertEqual((self.i.claims, self.engine._manual_hold_pending), ([1, 2], True))
        release()
        self.assertFalse(self.engine.manual_mode)
        pump(0.8)
        self.assertEqual((self.i.claims, self.engine._manual_hold_pending), ([1, 2, 3], False))
        trace = self.i.trace()
        self.assertAlmostEqual(trace.end(NEXT, trace.onset(NEXT) + 0.3) - trace.onset(NEXT), 4.0, delta=0.01)

    def test_manual_after_the_early_opening_holds_the_item_after(self):
        self.held(lambda: self.engine._set_manual_mode(True), lambda: self.engine._set_manual_mode(False))

    def test_a_microphone_after_the_early_opening_holds_the_item_after(self):
        self.held(lambda: self.i.mic(True), lambda: self.i.mic(False))

    def manual_before(self, hold, release):
        """The same just before the opening: nothing starts, and the release starts one item."""
        self.i.queue(self.tone(1, 6, SONG), self.tone(2, 4, NEXT), self.tone(3, 4, TEMP))
        self.i.poll()
        self.i.play()
        self.i.start("A")
        deck = self.engine.decks["A"]
        self.assertTrue(wait_until(lambda: self.engine._get_deck_position(deck) > 5.3, 9))
        hold()
        self.assertTrue(wait_until(lambda: self.engine.decks["A"] is None, 3))
        pump(0.5)
        self.assertEqual((self.i.claims, self.engine._manual_hold_pending), ([1], True))
        release()
        pump(0.8)
        self.assertEqual((self.i.claims, self.engine._manual_hold_pending), ([1, 2], False))

    def test_manual_before_the_early_opening_holds_the_next_item(self):
        self.manual_before(lambda: self.engine._set_manual_mode(True), lambda: self.engine._set_manual_mode(False))

    def test_a_microphone_before_the_early_opening_holds_the_next_item(self):
        self.manual_before(lambda: self.i.mic(True), lambda: self.i.mic(False))

    def test_a_pause_after_the_early_opening_starts_nothing_twice(self):
        self.opened_early()
        self.engine._pause_deck("A")
        pump(1.0)
        self.assertEqual(self.i.claims, [1, 2])
        self.assertTrue(self.engine.decks["A"].paused)
        self.engine._resume_deck("A")
        self.assertTrue(wait_until(lambda: self.i.deck_of(1) is None, 6))
        pump(0.3)
        self.assertEqual((self.i.claims.count(2), self.i.claims.count(3), self.terminal(1)), (1, 0, 1))


def _deck(item, age, cue_out=None):
    from types import SimpleNamespace
    return SimpleNamespace(track=item.track, log_item=item, slot="A", started_at=time.time() - age, paused=False,
                           finished=False, admission_state=None, cue_out_seconds=cue_out, generation=1)
