# D4-P and mono audio: investigation (roadmap 2.29 Tier 1, R6 follow-up)

Baseline r0180, `6662acb3126b53cbda0abfb5aad20e94ec917da1`. December 23, 2026. FFmpeg 8.0.1, GStreamer 1.28.2.
Investigation and prototype only. Nothing here is imported by the product.

**Accepted and implemented** after this report: see [ANALYSIS_WINDOWS.md](../ANALYSIS_WINDOWS.md), "Mono". The scripts compare the prototype with
the r0180 analyzer, so run them at commit `c38275a2aa7f146e2c4a7cc62bdd04cbb94d7e6f`, before the implementation.

## Summary

- **Confirmed.** D4-P measures every native mono file 3.01 dB too low, so Next Start can be too early and Cue In too late.
- **Recommended fix:** in the one conversion that feeds the envelope, replace `-ac 2` by `pan=stereo|c0=c0|c1=c0` when the
  source is mono. The result was bit-identical to native mono in all 31 mono fixtures and all 84 mono library files.
- **Impact at KOGR is small.** 24 of 30,937 Tracks are mono, and 10 of those have an attenuated envelope now. For these ten
  the fix moves Next Start by 0.15 s at most and Cue In not at all. Mono music would be affected more, but KOGR has none.
- **No migration, no engine restart, no bulk reanalysis.**

## 1. Cause and affected paths

`-ac 2` makes FFmpeg's resampler apply its mono-to-stereo matrix, which writes each channel at sqrt(1/2). D4-P's level is
`sqrt((L^2 + R^2) / 2)`, so mono comes out at 0.7071 of its level: -3.0103 dB.

| Path | Mono level |
|---|---|
| D4-P single decode (mono FLAC with a layout, seven sample rates) | 3.01 dB low |
| D4-P fallback (all other mono: MP3, MP2, AAC, Vorbis, WAV, AIFF, FLAC without a layout or at another rate) | 3.01 dB low |
| Every D4-P caller: jobs, Reanalyze, imports, guarded publication, Active Messages, Aircheck | 3.01 dB low (same function) |
| Repick, and the job check for work already done | reads the stored low envelope |
| Hidden-track report | reads the stored low envelope (report only) |
| Legacy analysis (`-ac 1`) | correct |
| Displayed waveform | correct shape: it is scaled to its own peak |
| Automatic Cue Out | correct: it already allows for the gain, on the separate identity branch |
| Playout: the deck's decodebin, audioconvert, audioresample, measured off-air at 44.1 and 48 kHz | unity gain (0.000 dB) |

So the station plays mono at full level, and D4-P is the only one that hears it lower. (A generated MP3 read 0.445 dB low
in the engine test. FFmpeg decodes that file equally low, so this is the MP3 encoder, not a deck gain.)

**Where the difference is not 3.01 dB:** exact digital silence stays exact silence. Below about -60 dBFS, 16-bit rounding makes
single windows vary by a few hundredths of a dB, and by more near the last bit. A mono source that exceeds full scale clips
in the native measurement but not in the attenuated one.

**Not affected:** two-channel files, including dual mono. Older mono recordings stored as stereo files are measured correctly.

**Identifying mono.** The analyzer's own `ffprobe` channel count is reliable; a missing layout does not matter. One exception
needs care: with several audio streams FFmpeg chooses the stream itself, so the fix may apply only if every stream is mono.

## 2. Measurements

Fixtures (`scripts/fixtures.py`, 31 mono files and 4 controls). Marker positions in seconds, thresholds -26 / -32 dB:

| Fixture | Legacy Next / Cue In | r0180 | Corrected |
|---|---|---|---|
| Fades, 12 s (10 ms windows) | 8.11 / 1.87 | 7.81 / 2.03 | 8.09 / 1.84 |
| Fades, 34 s (20 ms) | 22.57 / 3.67 | 21.92 / 4.04 | 22.60 / 3.66 |
| Slow fades, 150 s (50 ms) | 118.01 / 12.75 | 115.61 / 14.14 | 118.01 / 12.75 |
| Quiet ending at -24.5 dB, 31 s | 30.01 / 4.02 | **24.02** / 4.00 | 30.00 / 4.00 |
| 40 minutes | 2392.29 / 5.31 | 2391.59 / 6.21 | 2392.29 / 5.31 |

- Against native mono, r0180's median deviation is -3.0103 dB; the corrected one is 0.000 dB.
- At 50 ms windows, corrected D4-P and legacy agree. Below 50 s they differ only by the finer window.
- The size of the error follows the fade: 3.01 dB divided by its speed in dB per second. A steady quiet passage between the two
  levels is worst: the fourth row loses a whole six-second ending.

## 3. Recommendation and alternatives

`prototype/unity_mono.py` is the complete change to the commands: `pan` on the stereo branch after the split, or as the audio
filter of the fallback decode. Same decodes, same identity branch, unchanged commands for everything that is not mono.

| Alternative | Result |
|---|---|
| **Unity-gain `pan` (recommended)** | Bit-identical to native mono, silence and clipping included |
| Add 3.01 dB (or double the power) afterwards | Accurate within 0.05 dB above -60 dBFS, but a source over full scale can reach +2.2 dB. The cache accepts at most +0.5 dB, so such a file would fail analysis. Also needs an exception for silence |
| Decode the branch as one channel | Same values, but a second PCM layout in the window code and duplicated display data: more change, no gain |

## 4. Marking corrected results, and older ones

**Do not rename `stereo_m2_v1`.** r0180 code refuses an unknown method name (`scripts/compat.py`). The waveform would not
display, and its automatic Cue Out would be ignored, in any service not yet restarted, the engine included.

**Use a mark in the stored tail table,** for example `tail["envelope_gain"] = "unity"`, written by the analyzer itself:

- r0180 reads such a cache as valid and gives the same Cue Out.
- The envelope and its mark leave the analyzer together and every caller already stores the table whole, so a mix of old and
  new code cannot store one without the other.
- `tail["source_channels"]` already says which older envelopes are mono. Caches are files, so backup and restore are unchanged.

| Stored envelope | Meaning | Repick should |
|---|---|---|
| Legacy, or not mono | correct level | use it as now |
| D4-P, tail says one channel, mark present | correct level | use it as now |
| D4-P, tail says one channel, no mark, one audio stream | known to be 3.01 dB low | lower both thresholds by 3.0103 dB while reading it |
| D4-P without a tail table (before r0176, or the scan failed) | source channels unknown | use it as now; Reanalyze gives a new one |

Lowering the thresholds is not a guess: it gave exactly the corrected Cue In and Next Start in 31 of 31 fixtures and 84 of 84
library files. The stored values stay as measured. Put it in `repick_from_payload`, which Repick and the job check share.

Trust, the job settings and the "already analyzed" rules need no change, so no existing analysis becomes invalid and nothing
is queued. Marker protection is untouched, because all results still go through the marker authority.

## 5. KOGR library (read-only)

30,937 Tracks: 30,912 recorded as stereo, 19 as mono, 6 with no channel count (5 are mono, 1 is stereo). The recorded count never
disagreed with the analyzer's own in the 30,460 Tracks that have both.

| Mono Tracks | Count | Length |
|---|---|---|
| News bulletins (KIN, FSN) | 8 | 48 to 51 s, one 299 s |
| Syndicated programs (BPS, MITD) | 5 | 8 s to 19 min |
| Imaging | 4 | 6 to 9 s |
| Spots (promos, dedications) | 7 | 4 to 30 s |
| **Music** | **0** | |

By format: 14 are MP3 or MP2 and 10 are FLAC. Fourteen have a legacy envelope, which is correct. **Ten have an attenuated D4-P envelope.**

The workorder asked for 50 to 100 mono Tracks. Only 24 exist, so all were measured, plus temporary mono copies of 60 stereo
Tracks (deleted afterwards) to show what mono music would do, and stereo controls. Category thresholds were used. Seconds:

| Group | Next Start later: median / p95 / max | Cue In earlier: median / p95 / max |
|---|---|---|
| Real mono (24) | 0.03 / 2.59 / 3.39 | 0 / 0 / 0 |
| of these, the ten affected now | at most 0.15 | 0 |
| Simulated mono (60) | 0.30 / 2.00 / 3.19 | 0 / 3.09 / 7.98 |
| simulated, long fades (14) | 1.25 / 1.70 / 2.00 | 0 / 0.45 / 7.98 |
| simulated, quiet intros (12) | 0.47 / 2.54 / 2.94 | 0.18 / 3.54 / 4.79 |

The real maximum belongs to weekly syndicated parts that still have legacy markers. They are right today; reanalyzing them, or
delivering the next episode through D4-P, would make them 2.6 and 3.4 s early.

**Audition list** (Track ID, r0180 Next Start, corrected): 37269, 931.01, 934.40 · 37267, 1131.40, 1134.00 · 37266, 58.29, 58.69 ·
2340, 297.05, 297.25 · 37550, 28.59, 28.74.

## 6. Stereo and Cue Out

- All 11 stereo library files and 4 controls (stereo, dual mono, left only, a mono stream beside a stereo one): identical results.
- All 99 mono and stereo library and control files, and every fixture: identical strict identity and identical tail table, so
  the same Cue Out. Point counts are unchanged. The displayed waveform moved by at most 2 of 255 steps in library files; more
  only in fixtures near the last bit or clipping.

## 7. Performance

Medians of eight alternating runs on KOGR, one at a time, while other work was running:

| File | r0180 wall / CPU s | Prototype |
|---|---|---|
| Mono FLAC, 19 min, single decode | 1.283 / 3.144 | 1.267 / 3.187 |
| Mono MP3, 5 min, fallback | 0.763 / 1.702 | 0.759 / 1.710 |
| Stereo FLAC, 4 min | 0.371 / 0.929 | 0.382 / 0.942 |

The same number of processes was started each time. The stereo command is identical, so its 3% shows the noise. Memory was only
recorded as one peak for the whole run (99 MB), not separately for each version; the filter adds no buffering of its own.

## 8. Production scope

- `stereo_analysis.py`: the filter and the mark. `analyze_tracks.py`: the threshold shift in `repick_from_payload`. Focused tests.
- **Migration:** none. **Static files, dependencies, systemd, protected updater:** none.
- **Restarts:** Gunicorn (Repick, and the standing rule) and the Active Message worker; the Aircheck recorder when idle. The
  background analyzer and ingest scripts start fresh each run. The engine does not analyze, so it needs none.
- Going back to r0180 is safe: it reads marked caches correctly.

## 9. Existing mono Tracks

No bulk reanalysis is worthwhile. After an update, new deliveries correct themselves. The remaining affected Tracks can be
corrected one at a time if the operator wants to: seven with Repick, and three that have no tail table with Reanalyze Track.
Protected markers stay.

A threshold that was lowered for a category to suit quiet mono files would now act 3 dB more sensitively on them.
KOGR's one mono category with its own thresholds is Hourly Drops (-22 / -23); its two mono files move by 0.15 s.

## 10. Limits

- WRJE is unknown. `scripts/census.py` counts its mono Tracks without decoding. It matters only for priority, not for the design.
- The simulated files are downmixes of stereo recordings, not real mono masters.
- The threshold shift and the mark were tested as prototypes, not through the Django endpoints. That belongs to implementation.

## Reproduce

From the repository root, with a Python that has the project's requirements:

    python -B docs/d4p_mono_envelope/scripts/fixtures.py > fixtures.jsonl
    python -B docs/d4p_mono_envelope/scripts/compat.py
    python -B docs/d4p_mono_envelope/scripts/library.py selection.json > library.jsonl
    python -B docs/d4p_mono_envelope/scripts/summary.py library.jsonl
    python -B docs/d4p_mono_envelope/scripts/perf.py FILE...

`select_tracks.py` and `census.py` run inside a station's `manage.py shell` with a read-only connection. The selection file holds
paths, so keep it private.
