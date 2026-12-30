# r0194: encoder diagnostics and the continuity of the streams

## What was heard, and the cause

With diagnostics on, the encoded streams of a station skipped repeatedly; FM was clean. With diagnostics off and the encoders
restarted they were clean again.

The diagnostic writer ran in a thread of its own, 20 times a second, and called the method `source.time()`. In Liquidsoap 2.4.0
(`src/lang/lang_source.ml`) that method is not a clock query: it calls `is_ready` and then `get_frame` on the source. Beside the
audio thread it therefore reads the next frame from the sound card. The outputs miss that frame or receive an old one again.

The station's own last diagnostic record agrees: the process had read 4,778 s of audio in 4,779 s, while its media clock stood at
4,748 s. About 30 s had been read and not played, without any overrun in the log. The process that followed, with diagnostics off,
sent what its bit rates require over 7.6 hours, to within a second.

| Part of the instrumentation | Where it runs | Effect |
|---|---|---|
| `source.on_frame`, synchronous | audio thread | counts and compares numbers; no I/O; harmless |
| `source.dB_levels()` | writer thread | reads a stored value; harmless |
| `source.time()` | writer thread | **takes frames; the fault** |
| JSON and atomic file in `/run` | writer thread | RAM; harmless, but blocked for up to 4.7 s together with the above |

## Correction

`source_time` is now computed from the frame counter of the audio thread. The writer runs 4 times a second (audio arrives in
blocks of up to 1.1 s), only reads stored values, and skips a sample when it is late. Records carry `probe: 2`, so the page can
tell old instrumentation from new, and both from none. A script saved by an earlier release is launched with the query neutralized.
A test holds the list of source methods the script may call. Playback with diagnostics off is byte for byte that of r0193.

## Measurement

Liquidsoap 2.4.0 as packaged for the stations, the script as rendered by the application with one HD (AAC) and one SD (MP3)
output, in a sandbox without network or sound devices. A simulated ALSA capture device delivers a noise that never repeats,
at the pace of the real one (periods of 16,384 frames). Two local receivers keep the encoded streams. They are decoded, and every 80 ms
piece is searched in the original: its position must continue that of the piece before. The search was checked with known
defects: it finds a skip of 1 ms and a repeat of 20 ms. A swap inside one piece does not move the position but lowers the match
(0.85): the weakest match of the corrected script is the same as with diagnostics off (HD 0.98, SD 0.93).

| Script, one minute each | HD: skips / repeats | SD: skips / repeats |
|---|---|---|
| Diagnostics off | 0 / 0 | 0 / 0 |
| r0193 diagnostics | **121 / 31** (35 s skipped, 35 s repeated) | **120 / 32** |
| only `source.time()` | **149 / 31** | **143 / 31** |
| r0193 without `source.time()` | 0 / 0 | 0 / 0 |
| only the callback; only the file; only `is_ready()` at 20 Hz (three runs) | 0 / 0 | 0 / 0 |
| **Corrected** | **0 / 0** | **0 / 0** |
| **Corrected, ten minutes** | **0 / 0 in 607 s** | **0 / 0 in 607 s** |

Limited to 20 % of one processor core, with a compressor and constant reading of the diagnostic files competing inside that limit:

| Script | HD | SD |
|---|---|---|
| Diagnostics off | 1 / 0 (one overrun, 2.9 s) | 1 / 0 |
| r0193 diagnostics | 73 / 23 | 79 / 24 |
| Corrected | 0 / 0 | 0 / 0 |

The single overrun is Liquidsoap's answer to starvation, with or without diagnostics. Processor use in one minute was 2.1 % of a
core without and 2.7 % with the corrected diagnostics, memory 461 and 463 MB; counted frames agree with the clock (603.0 s in
602.6 s).

## Limits of this evidence

- The laboratory fault is denser than the station's (about two skips a second against an estimated 19 lost frames a minute); the
  simulated device is not `snd-aloop` with `dsnoop`. The mechanism is the same, the rate is not claimed to be.
- Continuity on a station with the corrected diagnostics has not been observed. That is step 3 of [ACCEPTANCE](ACCEPTANCE.md).
- The reading of the diagnostic files and the compression by a capture were imitated by a constant load inside the sandbox; a
  real capture has not been taken beside real streams. Step 3 of the acceptance does that.
- `is_ready()` and `is_blank()` are still asked beside the audio thread, during the first seconds after an encoder start only, as
  in every earlier release. No effect was measured.
- Rare overruns also occur with diagnostics off. They are a different matter and are not addressed here.
