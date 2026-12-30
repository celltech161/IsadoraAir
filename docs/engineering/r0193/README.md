# r0193 — Audio continuity and short items (engineering candidate)

Baseline: r0192, `25a527843f087d5ae4c0ec6413182fe2ca5be4af`. Not a release: no number, manifest or guide is published by this branch.

## The fault

A next item is first heard about 0.4 s after its deck is triggered: 0.3 s of silent primer and up to 0.1 s to open the deck. With an ordinary
song that time lies under the outgoing item's tail. It was heard as silence in these cases:

| | Mechanism on r0192 | Silence in the lab |
|---|---|---|
| 1 | The trigger ignored a deck for its first five seconds. A shorter item never triggered; its successor was opened after it had ended. | 0.29 s |
| 2 | An item of any length whose Next Start is unset, or at the end of its sound, could not trigger before its end either. | 0.29 s |
| 3 | For items under about ten seconds the incoming Cue In was ignored, so a quiet head was added. | 0.74 s with a 0.45 s head |
| 4 | The position is looked at every 250 ms, so a start came up to 250 ms late. | adds 0–0.25 s |
| 5 | A short item ended while an older item still held the other deck. The start then waited for the next look, on the older item's position. | 0.48–0.50 s from its end |

Mechanism 5 is what had been reported as wrong transition ownership. The position used is indeed the older deck's, but only once the newer deck
is gone, and the start it leads to is the right one. The fault was the wait. `_leading_deck()` is therefore unchanged; VoiceTrack planning and seek use it too.

## The correction (`library/services/engine.py`)

- **Guard** (`_transition_guard`): five seconds as before; for an item shorter than ten seconds, half its length. It applies to the clock and to the position, so
  an unstarted deck that reports 0, or a Next Start near 0, still cannot cascade (the purpose of `25c94cac`).
- **Point** (`_transition_point`): the incoming Cue In falls on the outgoing Next Start, as before. Only if the outgoing item sounds for less than 0.4 s after its
  Next Start is the start moved forward, by what would otherwise be silence and never by more than 0.4 s.
- **Timer** (`_arm_transition_timer`): a point between two looks is hit by one one-shot timer.
- **End of a deck**: if the remaining deck is past its own transition point, the next item starts at once.

All of them go through one function, `_check_transition`, with the same `_next_triggered` flag. The outgoing item is never cut. Cue Out, VoiceTrack ownership,
Manual, the 0.3 s primer and the two decks are unchanged. When both decks hold valid audio, the next item still has to wait for one of them, and is then heard about 0.3–0.4 s later.

## Measurements

Real engine paths on a real GStreamer pipeline without sound hardware; silence counted to the sample in the recorded program (the mixer's output, before the
output tee). `library/tests/test_short_item_transitions.py` repeats them.

| Case | r0192 | Candidate |
|---|---|---|
| song, 3.9 s, 4.4 s, song | 91, 290, 288 ms | none |
| 1.7 s, 1.7 s and 2.2 s items in a row | 287–289 ms each | none |
| 4.9 s, 5.05 s and 5.3 s items | 287 ms each | none |
| 9 s items sounding to the last sample | 287 ms each | none |
| 5.5 s item, then a song with a 0.45 s quiet head | 739 ms | none |
| short item last in the hour | 289 ms each | none |
| main loop stalled 80 ms, again and again | 287–306 ms | 32–48 ms once |
| older tail ends during the short item | 288 ms | none |
| older tail ends at its Cue Out | 404 ms | none |
| both decks held (unavoidable) | 483–495 ms | 287–290 ms |
| ordinary songs: first audio after Next Start | 304 and 545 ms | 304 and 304 ms |

Cost of one look at the position: median 372 µs (r0192: 318 µs), four a second, no database query on either.

## Limits

- The lab has no loopback or processor. Nothing after the mixer was measured.
- On a loaded machine opening a deck can take longer than the 0.1 s allowed for; a gap of some tens of milliseconds is then possible.
- Silence inside a file, before its Cue In or after its Next Start, is played as marked.
- Speech that sounds to its last sample can overlap the next item by up to about 0.1 s.
- Earlier reading of the next file for short items was not added: opening a deck took 0.07 s (median of 1,003 starts), most of the silence was the primer.
