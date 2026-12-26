# Range-verified analysis

Roadmap 2.29 R10-B. Some files hold intact audio, but the strict decoder refuses them because of other data around it: Lyrics3 or
APE tags behind an MP3, ID3 tags around a FLAC, malformed text or artwork. The background analyzer can measure the audio alone.

**Four separate questions**, and an answer to one is not an answer to another:

| Question | Where it is answered |
|---|---|
| Does the whole file pass the strict decoder? | outcome `verified`; `Verdict.trusted` |
| Does the audio's own part of the file pass it? | outcome `range_verified`; `Verdict.range_verified` |
| Is any audio missing? | completeness: `complete`; `no_loss_found` if the file does not state its original length; `incomplete_or_damaged` if the last MP3 frame is cut |
| May the Track air? | Ready to Air, as before. **Nothing here changes it** |

## How it works

1. D4-P analyzes the file as always. If it succeeds, nothing else happens: same results, same number of programs.
2. If it refuses the file's *contents*, the inspector ([MEDIA_INTEGRITY.md](MEDIA_INTEGRITY.md)) reads the file's structure, and D4-P
   decodes exactly the audio's bytes, strictly, from the same open file. Probe, digest, waveform, envelope and the table for
   Cue Out all come from those bytes. The original file is never written.
3. The inspector's rules decide. Every byte outside the audio must be accounted for, and nothing may suggest missing audio.
   Unknown bytes and missing or damaged frames are refused: the job fails, nothing is stored. One defect has its own rule since r0187:
   [an incomplete last MP3 frame](#an-incomplete-last-mp3-frame).
4. The inspector's report is kept as the Track's integrity check, so the file is not decoded for it again.

A failure of the host or a program (killed, no memory, time limit, file replaced meanwhile) says nothing about the file and keeps
its retries. If only the waveform part of a decode failed, the strict decoder is asked by itself before anything is said about
the audio; if it passes, the job says `waveform_failed`.

**Only the background worker and recurring deliveries do this**, the latter as [DELIVERY_ADMISSION.md](DELIVERY_ADMISSION.md) says. Weather, road
reports, OGRemote and Urgent PA, Active Messages, announcements, Aircheck, imports and `analyze_tracks --force` stay strict. So do files with several audio streams, and the
legacy backend.

## An incomplete last MP3 frame

A download or an old rip often ends inside its last frame (at most 26 ms at 44.1 kHz). If that is the **only** defect, the whole frames before it are
analyzed and the finding stays. All of this must hold:

- the inspector finds the incomplete frame, and it is the last one; only known tags may follow;
- every byte before it belongs to a whole frame or a known tag; no gap, no unknown bytes, no missing frame by the encoder's count;
- exactly those frames decode strictly, without a message;
- the file is the same from the first look to the last.

A refusal by the decoder alone is never enough. Everything else is refused as before.

| | |
|---|---|
| Identity | own algorithm `isadoraair-audio-range-incomplete-end/v1:…`, revision `range:cut:<digest>`. r0186 and older only display the waveform |
| Verification | method `strict_audio_range_incomplete_end`, completeness `incomplete_or_damaged`, and where the last frame starts |
| Track Detail | waveform, cue points, Reset Cue Points; "Audio verified except the last frame". Integrity stays **Needs Review** until an operator decides |
| The file | never changed, shortened or converted. Playout plays the original |
| Jobs that failed before r0187 | stay as they are. **Reanalyze Track** makes the analysis; nothing is started by the installation |

Some files with a cut last frame pass the strict decoder. They are analyzed strictly, as in every release; only a recurring delivery looks for
the cut in them, too.

**On air** (measured, `test_incomplete_last_frame.py`): GStreamer plays the same samples as from the intact file up to the last whole frame, starts at 0.0
and ends by itself. It may turn the cut frame into one more frame of sound at the very end, as it always did. The reported duration differs by at most 0.06 s. FFmpeg leaves out the
encoder's delay (25 ms at 44.1 kHz) where GStreamer plays it; that is so for every MP3 with a LAME header and applies to all markers alike. Cue Out is
therefore used on air as for other range-verified audio.

## What is stored

The waveform cache of such a Track has

- `audio_identity.algorithm` = `isadoraair-audio-range/v1:pcm_s32le:2ch:native-rate:sha256`. It is another algorithm on purpose:
  r0181 and older, and every consumer that asks for a strict identity, show the waveform and trust nothing from it;
- `verification`: `method`, `completeness`, `inspector` (version of the rules), `findings`, and `range` with `offset` and `end`: the
  bytes that were decoded.

`waveform_cache.range_problem` checks all of it on every read, with the file witness. If anything is missing, contradictory or of
another inspector version, the waveform is only displayed. Raising `media_integrity.INSPECTOR` therefore withdraws every range
verification made by the older rules; Reanalyze Track makes a new one.

Approvals and calculations on such audio record the revision `range:<digest>`. It never equals a strict revision, even for the same
sound. If the file is repaired, markers locked on the range are kept and shown as approved for other audio.

## Who may use it

`Verdict.trusted` still means the whole file. `Verdict.measurable` means "trusted or range-verified". Its users, and all of them:

| Uses `measurable` | For |
|---|---|
| Reset Cue Points; category Update Cue Points | the envelope is exactly that of the audio |
| Cue-point edits and approvals | record `range:<digest>` |
| `native_flac.current` | shows what the audio's own checksum says ([FLAC_VERIFICATION.md](FLAC_VERIFICATION.md)); decides nothing |
| `hidden_track_detection` | the report does not mark its result as unverified ([HIDDEN_TRACK_DETECTION.md](HIDDEN_TRACK_DETECTION.md)); decides nothing |
| Track Detail; `/api/waveform/` | separate wording; `trusted` stays false there |
| Playout's Cue Out (`playout_end`) | see below |
| `analysis_jobs.analyzed_since` | an answered request keeps the outcome `range_verified` |

| Stays strict | Effect for a range-verified Track |
|---|---|
| Imports, weather, road reports, any publication without `--fetch-again` | refused as before |
| Reconciliation, duplicates, relink, markers for equivalent media | no usable identity |
| Scheduler, hour refill, Ready to Air | never looked at waveforms or trust |

A test fails if any other module starts to use the new capability.

## Cue Out

Since r0185 a Cue Out on such a Track is **used on air** like any other, under the same Admin setting (*Cue Out playout*) and rules
([CUE_OUT.md](CUE_OUT.md)). Until then it was only stored and shown. Existing results count at once; nothing needs to be analyzed again.

- A calculated value, or one that an operator approved for a range, counts only while the waveform file is valid for the present file and
  names the same `range:` revision. Anything else plays to the end of the file: another or rewritten file, an outdated waveform, a
  changed inspector version, no answer.
- A value that an operator locked before the audio was ever identified has no revision. It stays in use as before. Approving it again
  ties it to the present audio.
- Approving a range-derived Cue Out at a moment when nothing identifies the audio keeps its `range:` revision.
- After a seek, resume or restart the limits by file format are unchanged: MP3 plays to its end.

This says which audio the marker was measured on. **It does not say that the recording is complete.**

Next Start and Cue In are used on air as for any Track.
