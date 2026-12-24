# FLAC checksum and sample count

Roadmap 2.29 R10-B. Every FLAC states in its header (STREAMINFO) how many samples each channel has, and usually the MD5 of all of
them. A D4-P analysis decodes the whole file anyway, so it compares both with what it decoded.

**It only reports.** Ready to Air, scheduling, publication, the outcome of an analysis, cue points, media files, jobs and
notifications are the same whatever the answer is. A file the strict decoder refuses is refused as before.

## On the Track's page

**FLAC Verification** under File Info, for FLAC Tracks only. The two answers are independent.

| Checksum | Meaning |
|---|---|
| Verified | the decoded audio agrees with the stored checksum |
| Mismatch | it does not. The audio changed after it was encoded, was cut between two frames, or the header is wrong |
| Unavailable | the FLAC has no checksum. That is allowed and says nothing about damage |

| Sample count | Meaning |
|---|---|
| Matches | as many samples as stated. This does not say that they are the right ones |
| Mismatch | shorter (usually a file that was cut) or longer than stated |
| Unavailable | the FLAC does not state its length, which is allowed |

**Not verified** means that nobody can say: the Track was last analyzed before this feature or by the legacy backend, its file has
changed since, or this kind of FLAC is not covered. It is not a warning. The reason is shown if there is one.

The findings appear when a Track is analyzed for any other reason. **Do not reanalyze a library for them.**

A mismatch and **Check Media Integrity** can both be asked about the same file: the check also runs `flac -t` and says what else is
wrong. `flac -t` accepts a file that is longer than stated; this check reports it.

## What is covered

| File | Checksum | Sample count |
|---|---|---|
| native FLAC, mono or stereo, 8 to 32 bits, at 22.05, 32, 44.1, 48, 88.2, 96 or 192 kHz | yes | yes |
| other rates (24 kHz speech, for example), more than two channels, unusual channel layouts | no | yes |
| FLAC that is refused as a whole and measured through its audio range ([RANGE_ANALYSIS.md](RANGE_ANALYSIS.md)) | yes | yes |
| FLAC inside Ogg or another container; all other formats | no field | no field |
| the legacy backend; a changed `analysis_sample_rate` | not verified | legacy: not verified; changed rate: yes |

A checksum that would need another decode is never made: Check Media Integrity does that when asked.

## How it works

`library.services.native_flac.Check` gets the decoder's samples while D4-P reads them.

- FFmpeg hands them over as 32-bit numbers with the file's precision in the upper bits. FLAC digests the numbers themselves, signed
  and little endian, in as many whole bytes as the precision needs. If a lower bit is ever set, these are not the file's own samples,
  and the answer is *not verified*, never *mismatch*.
- **Stereo:** the strict identity's PCM already is the file's own. The FFmpeg command is the one of r0182.
- **Mono:** the identity's PCM is stereo and 3 dB lower, so the same FFmpeg process gets a third output, with the encoder and
  format the identity's output uses. Not if the file has no checksum.
  **If that output fails**, or may have, the file is decoded once more by the command of r0182, from the same open file, after another
  check that it did not change, and within the same time limit. What that strict decode says is final; the checksum is *failed*. If only
  the pipe for the output cannot be made, the first decode already runs without it.
- There is no second decode if the decoder refused the file, was killed, or the time ran out.
- STREAMINFO is read by the media structure parser (`media_structure.streaminfo`) from the open file that is decoded: the headers of
  at most 8 ID3 tags and the first 42 bytes of the FLAC, however much metadata follows.
- A fault in the check costs the finding (*failed*) and is logged. It cannot fail the analysis.

## What is stored

`native_flac` in the waveform cache, beside `tail` and written, backed up, replaced and rolled back with it. No migration.

| Field | |
|---|---|
| `version` | 1 |
| `audio_sha256` | the decoded audio it is about |
| `checksum` | `verified`, `mismatch`, `unavailable`, `not_verified`, `failed` |
| `samples` | `matches`, `shorter`, `longer`, `unavailable`, `not_verified`, `failed` |
| `reason` | for `not_verified`: `decode_path`, `streaminfo`, `precision` |
| `stated_md5`, `decoded_md5`, `stated_samples`, `decoded_samples`, `bits` | the evidence |

`native_flac.current(track)` returns it only if the waveform is measurable for the Track's file as it is now, by the usual file
witness, and the finding names the same audio. Replaced audio therefore never has the findings of the earlier file. A waveform without
the field, with another version, or with values of a wrong type or that contradict each other, is as valid as before, and the
findings read as *not verified*. r0182 and older ignore it.

## For R10-C

`native_flac.current(track)` is the one reader to decide from. `None` is not a finding. `mismatch` and `shorter` are evidence;
`unavailable`, `not_verified` and `failed` are not. A policy that wants an answer for every FLAC has to say what happens to the kinds
above that have none. Findings of a file that is not in the library yet are in `Prepared.native_flac` during a guarded publication.
