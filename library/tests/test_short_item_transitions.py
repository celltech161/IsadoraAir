"""r0193: no avoidable silence around short items, or after items without a tail.

The real engine paths (queue, position poll, ``_create_deck``, completion) run on a real GStreamer pipeline, and the
recorded program samples are measured. A gap here is a stretch of digital silence in the program."""
import time

from django.test import SimpleTestCase, override_settings

import library.services.engine as eng_module
from library.services import playout_end
from library.tests._vt_b0_lab import pump, wait_until
from library.tests._vt_integration_lab import IntegrationLab, report
from unittest.mock import patch

SONG, TEMP, JINGLE, NEXT, FIFTH = 400, 1200, 1500, 700, 900
QUIET = 0.002                # full scale; the tones are at 0.4
CONTINUOUS_S = 0.060         # a hand-over with a free deck leaves no more silence than this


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
        self.assertLess(wait, 0.40)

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
            return round(eng_module._transition_point(_deck(a, 0, cue_out), b), 3)
        lead = eng_module.HANDOVER_LEAD_SECONDS
        self.assertEqual(point(200, 195.0, 0.5), 194.5)                     # as r0192
        self.assertEqual(point(200, 195.0, None), 195.0)
        self.assertEqual(point(200, 200 - lead, 0.0), round(200 - lead, 3))
        self.assertEqual(point(200, None, 0.0), round(200 - lead, 3))       # only what would be silence
        self.assertEqual(point(200, 199.9, 0.0), round(199.9 - lead + 0.1, 3))
        self.assertEqual(point(200, None, 0.0, cue_out=190.0), round(190 - lead, 3))
        self.assertEqual(point(5.5, 5.0, 0.4), 4.6)
        self.assertEqual(point(5.5, 5.0, 4.0), 2.75)                        # never before the guard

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
    def test_manual_holds_after_a_short_item_and_auto_releases_it_once(self):
        self.i.queue(self.tone(1, 3.0, SONG), self.tone(2, 5, NEXT))
        self.i.poll()
        self.i.play()
        self.engine.manual_mode = True
        self.i.start("A")
        self.assertTrue(wait_until(lambda: self.closed, 8))
        pump(0.6)
        self.assertEqual((self.i.claims, self.engine._manual_hold_pending), ([1], True))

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


def _deck(item, age, cue_out=None):
    from types import SimpleNamespace
    return SimpleNamespace(track=item.track, log_item=item, slot="A", started_at=time.time() - age, paused=False,
                           finished=False, admission_state=None, cue_out_seconds=cue_out, generation=1)
