# Range-verified analysis

Roadmap 2.29 R10-B. Some files hold intact audio, but the strict decoder refuses them because of other data around it: Lyrics3 or
APE tags behind an MP3, ID3 tags around a FLAC, malformed text or artwork. The background analyzer can measure the audio alone.

**Four separate questions**, and an answer to one is not an answer to another:

| Question | Where it is answered |
|---|---|
| Does the whole file pass the strict decoder? | outcome `verified`; `Verdict.trusted` |
| Does the audio's own part of the file pass it? | outcome `range_verified`; `Verdict.range_verified` |
| Is any audio missing? | completeness: `complete`, or `no_loss_found` if the file does not state its original length |
| May the Track air? | Ready to Air, as before. **Nothing here changes it** |

## How it works

1. D4-P analyzes the file as always. If it succeeds, nothing else happens: same results, same number of programs.
2. If it refuses the file's *contents*, the inspector ([MEDIA_INTEGRITY.md](MEDIA_INTEGRITY.md)) reads the file's structure, and D4-P
   decodes exactly the audio's bytes, strictly, from the same open file. Probe, digest, waveform, envelope and the table for
   Cue Out all come from those bytes. The original file is never written.
3. The inspector's rules decide. Every byte outside the audio must be accounted for, and nothing may suggest missing audio.
   Unknown bytes, missing or damaged frames and **an incomplete last MP3 frame** are refused: the job fails, nothing is stored.
4. The inspector's report is kept as the Track's integrity check, so the file is not decoded for it again.

A failure of the host or a program (killed, no memory, time limit, file replaced meanwhile) says nothing about the file and keeps
its retries. If only the waveform part of a decode failed, the strict decoder is asked by itself before anything is said about
the audio; if it passes, the job says `waveform_failed`.

**Only the background worker does this.** Weather, road reports, syndicated shows, OGRemote and Urgent PA, Active Messages,
announcements, Aircheck, imports and `analyze_tracks --force` stay strict (R10-C). So do files with several audio streams, and the
legacy backend.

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
| Track Detail; `/api/waveform/` | separate wording; `trusted` stays false there |
| `analysis_jobs.analyzed_since` | an answered request keeps the outcome `range_verified` |

| Stays strict | Effect for a range-verified Track |
|---|---|
| Playout's Cue Out (`playout_end`) | see below |
| Guarded publication, imports, road reports | refused as before |
| Reconciliation, duplicates, relink, markers for equivalent media | no usable identity |
| Scheduler, hour refill, Ready to Air | never looked at waveforms or trust |

A test fails if any other module starts to use the new capability.

## Cue Out

A Cue Out can be detected, stored, shown and approved on such a Track, but it is **not used on air** until R10-C: the Track plays to
the end of its file, and Track Detail says so.

One case is different on purpose. An operator may have locked a Cue Out before the audio was ever identified. Such an entry has no
audio revision, and playout has always accepted it as the operator's decision. It is kept, unchanged and in use. Approving it
again on a range-verified Track, or Lock All, leaves it alone, because recording the range would silently end its use. Entering
**another value** is a new decision on range-verified audio, and that one is not used on air.

The other direction is closed: approving a range-derived Cue Out at a moment when nothing identifies the audio, for example after a
tag edit, keeps its `range:` revision, so it cannot become an entry without one.

Next Start and Cue In are used on air as for any Track.
