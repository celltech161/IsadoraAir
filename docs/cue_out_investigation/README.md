# Cue Out, Phase A: investigation, benchmark and design

Baseline r0174, commit `0c25b07585d2111d7ac1faed553a2e30c78a2df2`, tree `617083436e5903779ab0e28d86286c2c4024025c`.
Investigation only: no product code, setting, Track, marker, waveform or media file was changed. Data: KOGR, read-only,
2026-12-22. WRJE was not accessed.

## 1. Findings

1. **Cue Out does nothing today.** It can be typed and locked on Track Detail, but nothing calculates it and neither the
   engine, the scheduler nor any preview reads it. None of KOGR's 30,932 Tracks has one.
2. **Silent tails are common and short.** In a random sample of 149 Tracks, 52% have at least 0.5 s below -90 dBFS after
   the last sound, typically 2 s. A few files carry minutes of silence.
3. **The benefit on air is real but modest.** In 30 days (16,216 plays) a song still holding its deck delayed the item
   after a short element 91 times, 120 s in all. With Cue Out at -90 dBFS, 40 s of that would go; at -70 dBFS, 67 s.
   The rest is audible fade, which Cue Out must not cut.
4. **Detection needs no extra decode.** Analysis already streams every native-rate sample through Python for the audio
   identity. A detector on that stream added 0.01-0.17 s per song in the benchmark and no meaningful memory.
5. **The 4410 Hz stream cannot do this job.** It contains nothing from 3 kHz up and only 16 bits. On real files it would have
   placed the -90 dBFS end more than 0.5 s too early in 17 of 99.
6. **Two existing rules must change with it**, or a stale Cue Out could cut new audio (section 6).

## 2. Who uses what

`Track.cue_out_seconds` is a nullable float, in seconds from the start of the file; empty means none. `cue_markers.py` is the only authority:
it validates (0 to file length + 0.05 s; not before Cue In, Next Start or Outro Starts), locks operator values and
keeps provenance. Reanalysis and Repick calculate only Cue In and Next Start. `fix_unknown_artists` copies Cue Out;
`spoken/delivery.py` clears it; `prep_mitd_show` clears all markers.

"Logical end" below means Cue Out if the Track has one, otherwise the physical end.

| Consumer (r0174) | Reads today | Should use |
|---|---|---|
| Deck end: `_on_deck_eos_probed`, `_handle_deck_finished` | physical EOS | **logical end**, whichever comes first |
| Automatic start of the next item: `_poll_position` | Next Start, else duration | Next Start, else **logical end** |
| Free deck and preload: `_free_slot`, `_start_next_track` | deck occupied until EOS | unchanged; the deck is simply free earlier |
| Queue times and deck countdown: `_compute_queue_eta_state`, dashboard | Next Start, else duration; duration | **logical end** as the fallback and the countdown |
| Voice-track transitions: `vt_transition` | duration, Next Start, Cue In, Intro | **logical end** as "duration" for the outgoing item |
| Airtime: `log_builder._effective_airtime`, refill, landing, Swap, Playlists and Rotations pages | Next Start, else duration, minus Cue In | Next Start, else **logical end** |
| Start Next, Skip/eject, Fade to Stop | explicit operator action | unchanged; whichever claims the deck first wins |
| Seek and pause/resume | physical duration | physical; seeking past Cue Out means "play it to the end" |
| Restart recovery: `_sanitize_resume_position` | physical duration | **logical end**: a position past it is a finished item |
| Stuck-deck watchdog, post-seek EOS check | observed or stored duration | physical: they judge the decoder, not the program |
| Play history: `PlayEvent`, `PlayEventSegment` | actual audio time, reason | new reason `cue_out`, counted as **complete** |
| Aircheck program boundaries (`aircheck/scheduling/evidence.py`) | actual play evidence | unchanged; follows the real end |
| Track Detail player and waveform | whole file | physical, with the Cue Out line; transition preview later |
| Produced content, iPortal, voice-track files | their own validated duration | physical |
| Media health, integrity, identity, reconciliation, duplicates, import, export | physical duration | physical |
| Weather, news, syndicated and other recurring publishers | their own markers | section 6: clear or recalculate with every new file |

Every Track at KOGR has a Next Start, so airtime and log building would not change there today.

## 3. What the saved waveforms can tell us

All 30,932 caches were read in under a minute, without decoding: 30,670 have an envelope, 262 do not. 1,948 are current
D4-P caches; 28,282 are from the older analyzer and are not verified against the file.

They are good for **finding candidates**, not for setting a marker:

- Drawing samples are scaled to each Track's own peak in 256 steps. Zero in the drawing is not silence.
- The envelope is an average (RMS) over about 50 ms at 4410 Hz and 16 bits. A single click disappears and high
  frequencies are missing. Its floor of -120 dB is not proof of digital silence: 6 of 99 files had up to 2.8 s of
  non-silent audio after it.
- In the random sample, 95 Tracks looked to have a 0.5 s tail; native audio confirmed 78.

| Estimated tail in caches | below -120 | below -90 | below -70 |
|---|---|---|---|
| at least 0.5 s | 51% | 66% | 83% |
| at least 2 s | 21% | 32% | 56% |
| at least 5 s | 1.3% | 2.1% | 5.5% |
| at least 10 s | 28 Tracks | 44 Tracks | 105 Tracks |

156 Tracks have an internal quiet passage of 2 s or more followed by audible sound; none may be cut there. Two Tracks
have a Next Start later than the estimated start of the tail.

Highest-ranked candidates, Track (category, estimated seconds below -90 dBFS): 7437 (00's Rock, 607), 35746 (20's Rock,
181), 30334 (Country 90s, 124), 3408 (Christmas, 105), 34332 (Country 70s80s, 71), 9132 (70's Rock, 60), 108 (Local
Legends, 60), 6281 (Jazz, 52), 7659 (00's Rock, 35), 35021 (Country 70s80s, 33), 26414 (90's Rock, 32), 27595 (90's Rock,
31), 638 (Chillout, 31), 36262 (10's Rock, 31), 27619 (90's Rock, 31), 28263 (90's Rock, 30), 1919 (60's Rock, 24), 7010
(00's Rock, 20), 26366 (90's Rock, 16), 469 (Chillout, 15). Measuring confirmed 7437, 35746, 30334 and 3408, but not 26414
or 638 at -90: both still carry quiet sound. The top 300 with artist and title are in local evidence only.

## 4. Detection

**Recommended rule:** the time of the last native-rate sample, in either channel, whose absolute value exceeds the
threshold, plus 50 ms. No Cue Out if less than 0.5 s would be removed, or if no sample exceeds the threshold.

| Question | Finding |
|---|---|
| Peak or average? | **Sample peak.** At -90 dBFS a 10 ms average ended 10 of 99 files more than 0.25 s earlier, up to 1.9 s. At -80 it was 29 files, up to 32 s. |
| Channels | The louder of the two. Averaging loses 3 dB on one-channel audio; a mono sum can cancel completely. |
| One late click | Kept. Safe, at the cost of a few missed tails. |
| Internal silence, false endings | Cannot be cut: any later sound replaces the answer. |
| Mono files | FFmpeg's stereo conversion lowers mono by 3.01 dB. The detector corrects for it. More than two channels are mixed down and were not tested. |
| Playback against measurement | GStreamer and FFmpeg agreed within 26 ms on the last sound in 35 of 36 files. The other, an MP3 (Track 697), differed by 131 ms: its last sound, near the threshold, ends earlier in GStreamer. |
| Sample rate and precision | Correct on generated 22.05-96 kHz, 16- and 24-bit FLAC, MP3, MP2 and AAC, mono and stereo. |

**Thresholds** (99 varied Tracks chosen to be difficult; 149 random ones):

| Setting | Get a Cue Out: chosen | random | Typical cut, random | Delay removed in 30 days |
|---|---|---|---|---|
| Digital silence | 22 | 46% | 1.95 s | 35 s |
| -100 dBFS | 24 | 46% | 1.91 s | 36 s |
| **-90 dBFS** | 33 | 52% | 2.01 s | 40 s |
| -80 dBFS | 39 | 56% | 2.10 s | 50 s |
| -70 dBFS | 50 | 70% | 2.29 s | 67 s |

One step of 16-bit audio is -90.3 dBFS, so -90 treats ordinary dithered silence as silence, and -100 does not. That
makes -90 a well-placed, very cautious default. Tape and vinyl noise stays above it, so such Tracks keep their full
length. -80 and -70 are worth hearing before they are ruled out; the sharpest disagreements are 638 (31 s apart),
5120 and 23048.

**Minimum tail:** 0.5 s keeps 98% of all removable time and avoids a marker for tails nobody would notice. At 1 s, 93%
remains; at 2 s, 69%.

**Cost**, against plain r0174 (median of 3-7 runs each, KOGR under normal load):

| Track | Length | Wall time | Python CPU | Memory |
|---|---|---|---|---|
| 885 | 14 s | 0.233 -> 0.246 s | 0.21 -> 0.18 s | 38 -> 39 MB |
| 5421 | 21 s | 0.150 -> 0.162 s | 0.23 -> 0.40 s | 37 -> 37 MB |
| 33353 | 194 s | 0.318 -> 0.353 s | 0.30 -> 0.37 s | 37 -> 37 MB |
| 1169 | 261 s | 0.767 -> 0.778 s | 0.35 -> 0.36 s | 39 -> 41 MB |
| 22568 (96 kHz) | 293 s | 0.751 -> 0.871 s | 0.95 -> 0.83 s | 38 -> 38 MB |
| 30748 | 537 s | 0.659 -> 0.832 s | 0.67 -> 0.78 s | 39 -> 39 MB |
| 37911 | 27 min | 1.81 -> 1.98 s | 1.69 -> 1.88 s | 44 -> 44 MB |
| 35654 | 55 min | 3.32 -> 3.94 s | 3.47 -> 4.09 s | 51 -> 51 MB |

CPU figures for the shortest files are noisy. My first version nearly doubled the time on long files; the committed one
gave identical positions on 323 real files. WRJE's older CPU will be slower and was not measured. A long recording that
stays below -40 dBFS throughout is the worst case and was not benchmarked.

The 13 generated-audio tests cover every fixture in the workorder, equality with a plain search of the whole signal, and
unchanged r0174 analysis results.

## 5. Configuration

One setting with three choices cannot contradict itself, unlike a number plus a checkbox:

| Setting | Global (Analysis Configuration) | Category |
|---|---|---|
| Automatic Cue Out | Off / Digital silence only / Below a threshold | Blank = use global, or any of the three |
| Cue Out threshold (dBFS) | -90; allowed -110 to -60 | Blank = use global; its own number box |

- The threshold is used only when the effective choice is "Below a threshold". It is independent of Cue In and Next Start.
- "Digital silence only" is worth having: it finds almost as many tails and cannot remove any recorded sound.
- "Off" lets a category such as Chillout or a long-form show opt out.
- Keep the 0.5 s minimum and the 50 ms hold as constants until someone needs to change them.
- Changing a setting changes no marker by itself, exactly as today. The operator uses Repick or Reanalyze.
- **Repick** needs the tail positions. Store a small table in the waveform cache: digital silence plus each whole dBFS from -60
  to -110. r0174 already accepts a cache with an extra key. A Track whose cache lacks the table needs a reanalysis
  before Repick can set its Cue Out; Repick must say so and leave the marker alone.
- The durable-job settings record must include the effective choice and threshold, so a changed setting counts as new work.

## 6. Marker rules

1. **An automatic value is unlocked and marked as calculated; an operator's value is locked** and never changed by
   analysis or Repick, as for the other markers.
2. **"None found" must clear an older automatic Cue Out.** Today "a detector that found nothing writes nothing". For Cue Out
   that would leave an old end point in place.
3. **New media must never inherit an automatic Cue Out.** Today a marker that new media does not supply keeps its value.
   A longer weather forecast would be cut at the old position. Every publisher path must supply a value or an explicit
   "none". A locked value whose media changed goes to review, as today, and the engine must not honor it until approved.
4. **Automatic Cue Out gives way.** If Next Start or Outro Starts is later, Cue Out moves up to it; if that leaves less than
   0.5 s, there is none. A stale automatic Cue Out must not make a new Next Start fail validation.
5. **"Play to the end" can be locked.** Clearing an existing Cue Out already saves a locked empty value. Locking an empty one
   before any was calculated needs a small control on Track Detail.
6. **Approved logs are not rewritten.** The engine reads the Track when it loads the deck; a change applies to the next load.

## 7. Engine: the logical end

When a deck reaches Cue Out: claim completion with reason `cue_out`, then use the existing deck-finished path. That path
already handles every "what next" case, including the other deck playing, Manual mode, voice tracks and log exhaustion.

- It must watch **every** sounding deck. `_poll_position` follows only the leading one, and here the outgoing deck matters.
- Time it from the deck's stream position, not the 250 ms poll, and re-arm it after seek, pause and resume.
- No fade: automatic points lie in inaudible audio, so there is nothing to click. A manual Cue Out in audible sound is a
  hard cut; Track Detail should say so.
- Physical EOS before Cue Out behaves as today. The first of EOS, Cue Out, eject, Start Next, fade or error wins.
- If the marker is missing, invalid, awaiting review, or not after Cue In and Next Start, play to the physical end.
- A station switch, "End Tracks at Cue Out", off by default, allows installation without a change on air and an instant
  way back.

### A fading song, a short drop, then another song

Track 21882, drop 20605 (10 s) and the next item, as they aired:

| Seconds after the song started | r0174, measured | With Cue Out at -90 |
|---|---|---|
| Song reaches Next Start; the drop starts on the other deck | 274.1 | 274.1 |
| Song's last sound | 281.8 | 281.8 |
| Drop is ready for the next song | 281.6 | 281.6 |
| Song's deck is released | 284.2, end of file | about 281.9, Cue Out |
| Next song can start | 284.3 | about 282.0 |

The gain is 2.2 s. Next Start is unchanged, and the song's fade under the drop is heard in full. The next song is delayed only
because there are two decks and the silent tail held one.

Limits: the engine ignores Next Start in an element's first 5 seconds, so a shorter legal ID still plays to its own end before
the next item starts. If the song's audible fade outlasts the drop, the next item still waits. In 33 of the 91 cases the
drop had already ended by then, 14 s in total. Whether -70 or a different Next Start suits those songs is a listening
decision.

## 8. Phases

| Phase | Contents | Migration | Expected restarts | Effect on air |
|---|---|---|---|---|
| **B** | Detector, settings, tail table, marker rules of section 6, Track Detail, Repick, every publisher path | Yes, additive | Gunicorn, Active Message worker, Aircheck recorder when idle | None |
| **C** | Engine logical end, `cue_out` reason, recovery, countdown and queue times, the station switch | Yes, additive | Gunicorn, engine | None until switched on |
| **D** | `_effective_airtime` fallback, voice-track planning, previews | None expected | Gunicorn, engine | Only for Tracks without a Next Start |

Detector and marker rules belong together: a detector without the clearing rules is unsafe. The engine stays separate,
because its failures are heard and it needs its own review. B can then be judged on real markers before anything
depends on them. D may join C if review finds it small. Finish with a supervised trial at each station.

No bulk reanalysis is needed. New and changed Tracks get a Cue Out as they are analyzed; categories can follow one at a time.

## 9. Decisions requested

1. The rule: native sample peak, either channel, 50 ms hold, 0.5 s minimum.
2. The default: -90 dBFS after the operator's audition, or another setting.
3. The three-way choice instead of a checkbox.
4. The marker rules of section 6, above all 2 and 3.
5. Phase order B, then C with a switch that is off by default, then D.
6. Whether the modest on-air gain justifies phase C now. I recommend B first and deciding on C afterwards.

## 10. Uncertainties

- Nobody has listened to the proposed positions yet.
- The benefit is modelled from KOGR's play history, assuming the next item starts as soon as the deck is free. 81 of the 91
  songs involved were measured natively, so the savings are slightly understated.
- WRJE: tails, timing and existing Cue Out values are unknown. Before phase C, its operator should count Tracks with
  a Cue Out, because old typed values would start to matter.
- Decoder differences near the end of MP3 files can reach about 0.13 s; the 50 ms hold does not cover that. The affected
  audio was close to the threshold.
- Restart needs come from reading the code and must be derived again from the real changes.

## 11. Files

- `prototype/`: `tail_scan.py` (detector), `integrate.py` (hook into r0174's analysis), `test_tail_scan.py`.
- `measured_tracks.csv`: all 327 natively measured Tracks by ID and category, with markers and every proposed Cue Out.
- `scripts/`: the read-only census, history and measurement scripts, with local paths replaced.
