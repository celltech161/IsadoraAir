# Cue Out Phase C: engineering handoff

Cue Out as the logical end of a Track during playout, off by default. Baseline r0176 (`460424329b2c7e884bbcb6e9d675d086e89a5d12`).
Operation and rules: [CUE_OUT.md](../CUE_OUT.md), section Playout.

> **Corrections after the independent review.** C1: restart recovery moved a saved position back to a Cue Out that the
> resumed deck then ignored because of its file format (an MP3 saved at 130 s with a Cue Out at 100 s resumed at 99.75 s
> instead of 129.75 s). It now asks the same rule first. C2: the test for a seek well behind Cue Out used a Track without
> one; it now starts with a valid Cue Out and shows that the new deck drops it and plays to the end of the file. The engine
> already did that. New: uninterrupted playout of generated MP3s (constant rate, variable rate, variable rate without a seek
> table) with the Cue Out that analysis measured on them. Each ended there with all of its sound heard.

## Lifecycle audit

| Stage | Today | With Cue Out |
|---|---|---|
| Opening | `_create_deck` under the publication and speech locks; a file always starts at position 0 behind a 0.3 s silent primer | reads and checks the Cue Out once, before the file is opened, under the same locks |
| Next item | the position poll (250 ms) starts it at Next Start minus its Cue In, **if the other deck is empty** and the leading deck is older than 5 s | unchanged |
| End | the deck's output pad sees EOS, `claim_completion("eos")`, `_handle_deck_finished` | the same pad sees the Cue Out position, `claim_completion("cue_out")`, the same `_handle_deck_finished` |
| After the end | voice-track, Start Next or Fade to Stop owner first; else nothing if the other deck plays; else hold in Manual; else start the next item | unchanged |
| Eject, Start Next, fade, error, watchdog | whoever claims the completion first wins | unchanged; `cue_out` is one more claimant |
| Pause, resume, seek | a new deck generation for the same item | the new generation checks again |
| Accounting | one PlayEvent, one segment per generation, free-text reason | reason `cue_out`, evidence `complete`; not a skip or failure |
| Watchdog, seek plausibility, media identity | physical length | unchanged on purpose |

No architectural conflict was found. `_handle_deck_finished` is reused whole; there is no second lifecycle.

**What a silent tail really costs.** The engine does not stand still: when an element ends while the tail still occupies the
other deck, the poll starts the next item on the element's own deck. What is lost is the overlap: Next Start of the incoming
item cannot act while the other deck is occupied, so each transition during the tail becomes a hard cut after the item ends.

## Integration point

The deck's output pad already watches every buffer and the EOS event. Its segment gives a buffer's position in the file, so
pause, seek and the primer need no special cases and nothing has to be re-armed. Reaching Cue Out only schedules a check on
the main loop. The deck runs ahead of the mixer (a first version lost up to 62 ms of FLAC that way), so the check waits until
the mixer's own clock has passed Cue Out by 0.1 s. Audio is never blocked: if the check failed, the file would play on.

## Changed files

| File | Change |
|---|---|
| `library/services/playout_end.py` (new) | which Cue Out counts, for which file, after which start |
| `library/services/engine.py` | the check at opening, the output pad, `_on_deck_cue_out`; Cue Out instead of the file length where there is no Next Start (poll, voice-track planning, remaining time); restart recovery; two state fields |
| `isadoraair/settings.py` | `PLAYOUT_CUE_OUT_ENABLED`, default False |
| `isadoraair/test_isolation.py` | a station's switch never reaches test runs |
| `dashboard.html`, `categories.html` | countdown without a Next Start; one sentence |
| `library/tests/test_cue_out_playout.py`, `bench_cue_out_playout.py` (new) | tests; measurement |

**Why `.env` and not Django admin:** a database switch needs a migration, which the workorder reserves for review, and the
station already arms Hour Refill this way. Changing it takes an engine restart (a short interruption of the program), so it
belongs in a quiet moment. A live switch in admin would be one additive column on the transport configuration, if wanted.

## Scheduling and duration

| Consumer | Finding |
|---|---|
| Log generation, landing, hour refill, queue replace, Swap | airtime is Next Start minus Cue In. A Cue Out is never before Next Start, so nothing changes and nothing is counted twice |
| The same without a Next Start | they use the file length and would plan the tail as airtime. Left alone: they run in other processes and cannot cheaply prove the marker. KOGR has no such Track |
| Remaining time, queue ETAs, live fill runway | from Next Start; without one now from the deck's Cue Out |
| Console | countdown likewise. Total time, waveform and seek range show the whole file |
| Elements shorter than 5 s | the engine ignores their Next Start (existing 5 s rule), so the item after them follows a cut of about 0.3 s with or without Cue Out. Not changed |

## Measurements

Real engine queue, real GStreamer pipeline on the live clock, recorded program audio, KOGR host at low priority. Song with 6 s
of sound and a silent tail, element, next song with Next Start 0.5 s before the element's end:

| Tail / element | Cue Out | Song's deck free after its sound | Next deck opened (into the element) | Heard |
|---|---|---|---|---|
| 12 s / 7 s | off | 11.91 s | 6.98 s, after it ended | 0.36 s silence |
| 12 s / 7 s | **on** | **0.15 s** | 6.54 s, at Next Start | overlap |
| 2 s / 7 s | off | 1.91 s | 6.73 s | 0.11 s silence |
| 2 s / 7 s | **on** | **0.15 s** | 6.55 s | overlap |
| 12 s / 1.5 s | off | 11.92 s | after it ended | 0.32 s silence |
| 12 s / 1.5 s | **on** | **0.15 s** | after it ended | 0.29 s silence |

- 0.15 s is the detector's 0.05 s plus the 0.1 s for the mixer. All sound up to Cue Out was present to within 12 ms.
- A generated FLAC with the shape of Track 7437 (Cue Out 320.422 s of 926.968 s), joined at 312 s: deck free 0.10 s after Cue
  Out with 606 s of file left. The station's own files were not played for this.
- CPU 7 to 10 % of a core and 165 to 186 MB for the whole test process, no difference between off and on.
- Checking the marker reads the waveform cache: 6 ms median, 32 ms at most over 245 real Tracks. It happens once per deck.
- KOGR on December 23, read-only: 245 Tracks had a Cue Out, all automatic, unlocked, proven current, behind Next Start. Median
  1.7 s removed, 13 Tracks 5 s or more, 606.5 s at most.

**Positions after a seek** (generated 200 s files, the engine's seek flags, true end of a sound 181.0 s):

| Format | from the start | after a seek to 60 s | to 150 s |
|---|---|---|---|
| FLAC, M4A | 181.000 | 181.000 | 181.000 |
| MP2 | 181.011 | 181.008 | 180.990 |
| MP3 constant rate | 181.025 | 180.865 | 181.030 |
| MP3 variable, with table | 181.025 | 181.231 | 181.004 |
| MP3 variable, no table | 181.025 | **118.720** | not found |

Hence the FLAC, WAV and M4A rule. Next Start has the same uncertainty after a seek today; that is not changed here.

## Replacement audio

The Cue Out is read from the database when the deck opens, not from the hour's queue, which can be an hour old.

| Case | Result |
|---|---|
| Weather, road report, syndicated, OGRemote, Urgent PA: guarded publisher | marker and audio change together under the lock the deck holds; the new recording gets its own Cue Out or none |
| Active Messages, Aircheck, imports | `sync_track_file` or a job; until a trusted waveform belongs to the file, it plays to the end |
| File swapped by hand, longer, shorter or equal | the file witness no longer matches: plays to the end until analyzed |
| Announcements, dedications, spoken delivery | have no Cue Out |
| Approved Cue Out, other audio | plays to the end until an operator has reviewed it |
| Approved without any known audio (no trusted waveform at the time) | honored; the audio cannot be compared |

A tag edit also changes the file, so such a Track plays to its physical end until it is analyzed again.

## Qualification

All in the isolated runner with a disposable database and generated audio.

| Group | Tests | Result |
|---|---|---|
| New: real pipeline (transitions 14, operator controls 10, voice tracks 2), database, publication, MP3 and accounting 6, rules and stored markers 9 | 41 | pass |
| 101 related files: engine, voice tracks, transport, refill, log builder, publication, state, isolation | 2609 | see below |
| Console, Start Next, Fade to Stop, log display in Chromium, with a new countdown test | 142 | pass |
| Migration drift, Django check, r0176 contract, Gunicorn rule | | no drift, pass |

Failures in the 101 files, each group repeated on exact r0176:

| Failure | r0176 |
|---|---|
| 64 errors and 1 failure in five voice-track media files; 3 errors in the voice-track page in Chromium | the same |
| the list of state-file keys in `test_vt_b7_qualification` | the same test fails (stale since Fade to Stop); its message now also names `cue_out_playout` |
| one reload race, one injected seek rejection, once each while four lanes ran | not repeated: 2 of 2 passes alone, on both |
| browser files in the plain environment | need a browser; run again in Chromium as above. Firefox was not run |

The complete suite was not run; that belongs to the release candidate.

## Expected release

- **No migration**, dependency, static file, systemd, updater, watcher or timer change.
- Restart **Gunicorn** and the **engine**. The Active Message worker and Aircheck do not load the changed code.
- After the release nothing changes on air until the switch is set.

## Production qualification (proposed)

1. Install with the switch absent. `cue_out_playout` is false; an ordinary hour plays as before.
2. In a quiet moment add the line to `.env` and restart the engine. The interrupted Track resumes.
3. Pick three to five analyzed FLAC Tracks with a tail of 5 s or more, for example 7010 (tail 19.7 s) and 7659 (32.9 s), each followed by an element
   longer than 5 s and a song. Listen to the ending and the transitions.
4. Check the engine journal for `Cue Out at`, one PlayEvent per item, and `cue_out` as the segment's reason.
5. During one hour: a seek before and behind a Cue Out, pause and resume near it, Start Next, and Manual until after it.
6. Watch one top of the hour, one weather or road announcement and one syndicated item.
7. Leave it on for a day; look for `plays to the end of its file` lines that surprise. WRJE only after that.

**Rollback:** remove the line, restart the engine. If the engine code itself is at fault, the usual release rollback.

## Limitations

- MP3 and other formats end at the file's end after a seek, pause or restart.
- Elements under 5 s gain a free deck, but no overlap: the position poll ignores Next Start until a deck is 5 s old. **Future
  investigation, separate from this release:** why that limit exists, what depends on it, and whether short elements could
  use their Next Start.
- Tracks without a Next Start are still planned with their file length (see Scheduling); accepted for now.
- After a file swap by hand, analysis refuses a Next Start behind an approved Cue Out, as in Phase B; the Track plays to its end meanwhile.
- MP3 sound comes out 25 ms later than analysis measured it (decoder delay), within the detector's 50 ms.
- The mixer's 0.1 s was measured on an idle KOGR; a mixer that ran later than that could lose the end of the 50 ms margin.
- No test used the live station, its media or a real broadcast hour.
