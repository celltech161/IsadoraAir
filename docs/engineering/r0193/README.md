# r0193 — Audio continuity and short items (engineering candidate)

Baseline: r0192, `25a527843f087d5ae4c0ec6413182fe2ca5be4af`. Not a release: no number, manifest or guide is published by this branch.
How future gaps can be traced is proposed in [DIAGNOSTICS.md](DIAGNOSTICS.md).

## The faults

A next item is first heard about 0.3–0.4 s after its deck is triggered (0.3 s of silent primer, then the opening). Under an outgoing tail that is not
noticed. It was heard as silence in these cases:

| | Mechanism on r0192 |
|---|---|
| 1 | The trigger ignored a deck for its first five seconds. A shorter item never triggered; its successor was opened after it had ended. |
| 2 | An item of any length whose Next Start is unset, or at the end of its sound, could not trigger before its end either. |
| 3 | For short items the incoming Cue In was ignored, so a quiet head was added. |
| 4 | The position is looked at every 250 ms, so a start came up to 250 ms late. |
| 5 | A short item ended while an older item still held the other deck. The start then waited for the next look. |
| 6 | A deck was removed when its file had been read to the end, while the mixer still held its last sound: the last 45–85 ms of every item that sounds to its end were not played. The silence was that much longer, too. |

Mechanism 5 had been reported as wrong transition ownership. The position used is indeed the older deck's, but only once the newer deck is gone, and the
start it leads to is the right one. `_leading_deck()` is therefore unchanged; VoiceTrack planning and seek use it too.

## The correction (`library/services/engine.py`)

Two separate things decide when the next item is opened (`_transition_point`):

- **Cue In compensation**, as on r0192: the incoming Cue In falls on the outgoing Next Start. If that point is below ten seconds, Next Start itself counts.
  The one exception is an item shorter than ten seconds, which has no such point: there it counts from half the item's length on, and a Next Start before
  that half is not believed.
- **Advance**, new: if the outgoing item sounds for less than 0.5 s after its Next Start, the deck is opened earlier by what is missing, never by more than
  0.5 s. The next item is not heard earlier for it: its deck is placed so that its sound begins one primer after the unadvanced point, as
  always, or when the outgoing sound ends, if that is sooner (`_apply_handover_wait`). A marked overlap is kept.

Further:

- **Guard** (`_transition_guard`): five seconds as before; half the length of an item shorter than ten. It applies to the clock and to the position, so an
  unstarted deck that reports 0, or a Next Start near 0, still cannot cascade (the purpose of `25c94cac`).
- **Timer**: a point between two looks is hit by one one-shot timer. The timer, and a deck that ends while the other plays, do nothing of their own: they run
  one ordinary position poll early. Commands, the queue, holds and VoiceTrack planning come first there, and `_next_triggered` allows one start.
  A timer whose deck was paused, replaced, finished or retired does nothing.
- **End of a file**: the deck is removed once the mixer has passed its last buffer, as Cue Out has done since 2.29 (`_mixer_holds_ns`).

Cue Out, holds, VoiceTrack ownership, Manual, the primer and the two decks are unchanged.

## Measurements

Real engine paths on a real GStreamer pipeline without sound hardware, at the mixer's output. Every item is its own noise or generated speech, found again in
the recording by correlation. An item's end and start are located to 128 samples (2.9 ms); silence is what stays below −60 dBFS. That is not a proof of
sample-perfect playback.

| Hand-over (deck free) | r0192: silence / end cut off | first candidate: overlap / cut | this candidate: overlap / cut |
|---|---|---|---|
| song → temperature → jingle → song | 286–304 / 73–84 ms | 96–97 / 0–81 ms | 0.0 / 0 ms |
| speech → speech → speech → music | 286–307 / 46–84 ms | 95–96 / 0–12 ms | 0.0 / 0 ms |
| hard-ending music → music | 287–290 / 78–81 ms | 96–97 / 76–78 ms | 0.0 / 0 ms |
| speech → item with 0.45 s quiet head | 763 / 84 ms | 81 / 3 ms | 0.0 / 0 ms |
| fading music, Next Start 2 s before the end | first audio 0.30 s after the trigger | same | same |
| both decks in use: from the true end of the short item | 411 ms, 76 ms cut (up to 250 ms more, by luck of the poll) | 209 ms, 78 ms cut | 411 ms, nothing cut |

Overlap is that of the item as it is on file. Generated speech itself has up to 40 ms below −60 dBFS at its edges.

## Limits

- When both decks hold valid audio, the next item is heard about 0.4 s after one of them ends. This is the primer, the mixer's margin and the opening.
- If opening a deck takes more than 0.2 s (p99 at a station 0.12–0.18 s), the difference is silence.
- A seek or pause in the last half second before a hand-over meets a next deck that is already open.
- A deck plays its file from the start; Cue In only places it. An item with a late Cue In is therefore not a short one.
- The lab has no loopback or processor. Nothing after the mixer was measured.
