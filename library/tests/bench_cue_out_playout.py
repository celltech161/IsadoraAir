"""Measurement, not a test (no ``test`` prefix; run it by its label through the test runner): a song with a silent tail, an
imaging element, the next song; Cue Out playout off and on. Prints when the song's deck is free, when the next song's deck
could be prepared and was, what is heard between the items, and the CPU time and memory of the whole process."""
import resource
import time

from django.test import override_settings

from library.tests._vt_b0_lab import pump, wait_until
from library.tests.test_cue_out_playout import IMAGE, NEXT, SONG, _Playout


class Bench(_Playout):
    def case(self, on, tail, image):
        with override_settings(PLAYOUT_CUE_OUT_ENABLED=on):
            cpu, wall = time.process_time(), time.monotonic()
            free = []
            retired = self.engine._retire_deck_respecting_gated_seek
            self.engine._retire_deck_respecting_gated_seek = lambda deck, *a, **k: (
                free.append((deck.log_item.id, self.i.now())), retired(deck, *a, **k))[1]
            self.run_queue(self.song(1, 6, tail), self.song(2, image, 0, IMAGE, next_start=-0.5, cue_out=None),
                           self.song(3, 7, 0, NEXT, cue_out=None), until=lambda: 3 in self.starts(), seconds=1.5)
            wait_until(lambda: any(item == 1 for item, _t in free), tail + 3)
            cpu, wall = time.process_time() - cpu, time.monotonic() - wall
            trace = self.i.trace()
            sound = trace.end(SONG, 2.0)
            freed = next(t for item, t in free if item == 1)
            started = next(t for t, _k in self.i.start_calls[2:])
            gap = trace.onset(NEXT) - trace.end(IMAGE, trace.onset(IMAGE) + 0.3)
            print(f"\nBENCH cue_out={'on ' if on else 'off'} tail={tail:4.1f}s element={image}s | deck free {freed - sound:+6.2f}s after "
                  f"the song's sound | next deck opened {started - trace.onset(IMAGE):5.2f}s into the element | next song "
                  f"{'overlaps' if gap < 0 else 'silence'} {abs(gap):.2f}s | cpu {100 * cpu / wall:.0f}% of a core | "
                  f"peak rss {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024} MB", flush=True)

    @override_settings(PLAYOUT_CUE_OUT_ENABLED=True)
    def test_long_file(self):
        """The shape of the longest real case: Cue Out at 320.422 s of 926.968 s. Joined by a seek to 312 s."""
        song = self.i.item(1, [(320.372, 0), (606.596, 0)], fmt="flac", next_start=318.0)
        self.cue_outs[1] = 320.422
        self.run_queue(song, self.song(2, 7, 0, NEXT, cue_out=None))
        self.engine._seek_deck("A", 312.0)
        self.assertTrue(wait_until(lambda: self.i.deck_of(1) and self.i.deck_of(1).seeked_at and not self.i.deck_of(1).gated_seek, 8))
        deck = self.i.deck_of(1)
        self.assertTrue(wait_until(lambda: self.i.deck_of(1) is None, 14))
        end = self.engine._vtt_running_for_media(deck, 320.422) / 1e9 if deck.pipeline else None
        print(f"\nBENCH long file: {self.reasons(1)[-1]}; deck free {self.i.now() - end:+.2f}s after Cue Out (file has 606 s left); "
              f"items started {self.starts()}", flush=True)


for _on in (False, True):
    for _tail, _image in ((12, 7), (2, 7), (12, 1.5)):
        def _test(self, on=_on, tail=_tail, image=_image):
            self.case(on, tail, image)
        setattr(Bench, f"test_{'on' if _on else 'off'}_{_tail}_{str(_image).replace('.', '_')}", _test)
