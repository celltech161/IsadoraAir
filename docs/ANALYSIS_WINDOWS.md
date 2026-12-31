# D4-P measuring windows

Cue points and the waveform are read from an envelope: one level per RMS window. The window, not the sample rate, sets their
resolution. A window of 50 ms gives 20 points a second, so audio shorter than 50 s could not fill the 1,000 points of the
display, and its cue points could only fall on a 50 ms grid.

| Decoded length | Window | Samples at 4410 Hz | Cue point step |
|---|---|---|---|
| under 20 s | 10 ms | 44 | 10 ms |
| 20 s to under 50 s | 20 ms | 88 | 20 ms |
| 50 s and longer | 50 ms, as before | 220 | 50 ms |

## The rule

- `stereo_analysis.effective_window` is the only place that decides. `stereo_analysis.analyze` applies it, so background
  jobs, imports, guarded publication, Weather, road reports, announcements, Active Messages and Aircheck all get it without
  choosing anything themselves.
- The length is that of the **decoded audio** (frame count and rate of the strict identity), not a tag or a database value.
  The same audio therefore always gets the same window. Exactly 20 s gets 20 ms; exactly 50 s gets 50 ms.
- It applies only to the default settings, 4410 Hz and 0.05 s. A station that set another rate or window gets exactly that,
  for every length. The configured maximum number of waveform points always applies.
- Waveforms of the analysis that r0197 retired have the configured window for every length. They stay valid.
- The sample rate stays 4410 Hz: D4-P's single decode is qualified for that rate only.

## How it works

The length is known only when decoding ends. Until then the reduced PCM of up to 51 s (under 1 MB) is kept; if the audio
turns out short, it is measured again from memory. There is no second decode and no extra probe. Longer audio passes through
the same code as before.

The cache records the window that was used in `analysis.window_seconds`; its format is unchanged, and r0172 and later
services read it. Repick reads the stored envelope with its own times, so it needs no rule. A queued request is settled by
another analysis only if that used the window this rule gives for the audio.

## Mono

ffmpeg's ordinary conversion to stereo lowers a mono source by 3.01 dB. Until r0180 D4-P measured its envelope after that
conversion, so Next Start could come early and Cue In late. Now the one channel is copied unchanged to both, and mono is
measured at the level at which it is played. Stereo files are measured as before, also those with the same sound in both
channels. A file with several audio streams gets the copy only if every one is mono, because ffmpeg chooses the stream.

The envelope method keeps its name, `stereo_m2_v1`: r0180 services refuse a cache with another. The tail table carries the mark
`envelope_gain: "unity"` instead, which they ignore.

**Older waveforms stay valid, and nothing is analyzed again by itself.** Repick, and the check whether a queued request is
already answered, lower both thresholds by 3.01 dB for an envelope that is known to be too low: made by D4-P, with a tail table
for exactly this audio that names one channel and one stream, and without the mark. Every other envelope is compared as it is:
legacy, stereo, marked, and also a D4-P one without such a table, because its source is then unknown.

That is a close correction, not a new analysis. The lowered samples were rounded to 16 bits, and peaks over full scale were
not clipped. A level within a few hundredths of a dB of a threshold (more below about -60 dBFS) can therefore fall on
the other side, and the cue point can then differ. Reanalyze Track measures it exactly.

## What an operator may notice

- **Nothing changes by itself.** An existing waveform stays until its Track is analyzed again. No category or library
  reanalysis is started or needed.
- On reanalysis, unprotected cue points of short audio may move. A short window sees a brief peak that a longer one averages
  away, so Next Start can move later on a quiet, uneven ending, and Cue In earlier on a quiet beginning. Locked, approved
  and legacy cue points stay as they are.
- Files that the analyzer refused before are still refused. The two ways of measuring a file's length must now agree within
  70 ms (under 20 s) or 90 ms (under 50 s) instead of 150 ms; the largest difference found in 150 Tracks was 0.2 ms.

## Qualification (engineering candidate, 2026-12-22)

Old and new analyzer on the same KOGR files, read-only, with the station's global thresholds:

| Length | Tracks | Median points | Mean time per file | Next Start moved (median, range) | Cue In moved (median, range) |
|---|---|---|---|---|---|
| under 20 s | 60 | 96 to 478 | 0.099 s, 0.101 s | -20 ms, -60 to +220 ms | 0, -224 to +20 ms |
| 20 s to under 50 s | 60 | 604 to 1,000 | 0.170 s, 0.179 s | -5 ms, -45 to +1,112 ms | 0, -2,429 to +25 ms |
| 50 s to 15 min | 30 | 1,000 | 0.506 s, 0.506 s | identical | identical |

- In each short group 8 of 60 Next Starts moved by more than 50 ms.
- For the 30 longer Tracks, and for a 34-minute MP3 and a 57-minute FLAC, times, levels, waveform and audio identity (the
  identity not compared for the last two) were equal value for value. Mean times of those two: 2.8 s before and 2.6 s now,
  3.4 s and 3.4 s.
- No file was refused by either version.
- Tests with generated audio cover one sample either side of 20 s and 50 s at 44.1 and 48 kHz, FLAC, MP3 and AAC, exact window
  times to the end of the file, other settings, legacy, guarded publication, synchronous import, job settlement, Repick and
  protected cue points.
- **Not measured:** WRJE, and announcements heard on the air with the finer cue points.
