# FLAC-F/H and R10-A: media integrity, strict versus tolerant decoding, staged repair

Engineering qualification, 2026-12-22. Baseline r0170 `ade513cdf9cd955bb83fc99297eae04cc35b7bf1`.
The investigation changed no production file, Track, marker, cache or setting.

**Status.** Accepted at `7e6354dcf14eb4ebfcb863388212390bdd4504ab`, where the prototype scripts named below can still be
found. They have been replaced by a shared service, commands and tests: see
[MEDIA_INTEGRITY.md](../MEDIA_INTEGRITY.md) and section J.

## Summary

1. **Most of what was tested does not need tolerant decoding.** FFmpeg refuses these files because of bytes *around*
   the audio. Decoding only the audio's own byte range, with the same strict settings, succeeds and gives the exact
   samples. All 22 real failures from KOGR behave this way.
2. **An FFmpeg error message, or its absence, proves little either way.** Strict decoding accepts MP3s cut in half and
   refuses undamaged ones. Exit status 0 from a tolerant decode proves nothing: every damaged file FFmpeg could open
   returned it.
3. **Recommendation:** leave the strict identity as it is. When it refuses a file, inspect the structure, then decode
   the verified audio range strictly. Label the result *range-verified*, never *strict*. Clean files cost nothing extra.
4. **Repair is rarely necessary.** Two lossless repairs of native FLAC were qualified on copies: removing a foreign
   ID3 wrapper, and replacing a malformed but readable JPEG by a PNG. Lyrics3, APEv2 and ID3 text need no repair.
5. **WRJE is different from KOGR.** In a sample of 200 of its 4,788 failures, 78 are intact audio by range verification,
   98 are incomplete or damaged and 24 are unproven. The commonest single defect is an incomplete last MP3 frame
   (section G).

## Corrections after review

| | Before | Now |
|---|---|---|
| B1 | A known signature after the last frame was enough. Only the first 64 KB of zeros were read. | Every excluded byte belongs to one region: *parsed*, *padding* (all of it read), *bounded*, or *unidentified*. A signature alone is *unidentified*. |
| B2 | `complete` meant that strict decoding passed. A file with half its frames could be "complete". | Decoder success, completeness and verification method are three fields. A count more than 1 frame short is evidence of missing audio and blocks range verification. |
| B3 | Unknown bytes *before* the audio were ignored. ID3v2 was trusted for its size alone. | Both sides count. An ID3v2 tag is walked frame by frame; one whose size reaches over audio is refused. |
| B4 | A name already taken in the staging folder led to deleting the existing stage. The collection budget was checked only between files. | Only files made by the same call are removed. The budget covers every read and subprocess, and the report is saved after each file. |

*Bounded* means malformed contents whose two ends are both fixed by something else, with no run of audio frames inside:
Lyrics3 with both markers at exactly the ends; APE whose recorded size reaches exactly to the last frame; ID3v2 whose
size leads exactly to the first frame.

## A. Current architecture (r0170)

| Caller | Check | Refuses audio damage | Also refuses harmless metadata |
|---|---|---|---|
| `audio_identity.compute*` (strict identity) | `ffprobe` rate, then `ffmpeg -xerror`; any stderr text refuses | where FFmpeg notices it | **yes** |
| `stereo_analysis.analyze` (D4-P) | the same rule, probe and decode; one decode for most FLAC and stereo 44.1 kHz MP3/MP2, otherwise two passes | same | **yes** |
| `analyze_tracks` legacy path | tolerant decode; identity only if it can be had | no | no |
| `media_publication` prepare, `road_conditions` | strict identity | same | **yes** |
| `import_songs`, `library_reconciliation`, `fix_unknown_artists` | strict identity | same | **yes** |
| Browser and Contributor upload, CD rip | Track is created; the analysis timer finds out later | through analysis | through analysis |
| `media_health` | `-xerror` diagnosis and a GStreamer probe, on request | partly | reported only |
| Aircheck finalizer, production validator | their own `-xerror` checks | same | own output, not affected |
| `waveform_cache` | source witness and stored identity; no decode | n/a | n/a |

Answers to the audit questions:

- **A, B:** the same components do both. None can tell the two apart, because they all use FFmpeg's error stream.
- **C:** legacy analysis, and D4-P if it were given the audio range (section C).
- **D:** import, publication, D4-P and reconciliation could all use a range-verified result. Publication should be last.
- **E:** legacy succeeds on every file in section C that FFmpeg can open, *including the damaged ones*, without saying so.
- **F:** yes. An import can decode once to admit and again to analyze (R8/R9). A new Track that D4-P refuses is
  decoded again every minute (R7). Neither is addressed here.

Reusable as they are: `PCMIdentity`, `same_audio`, `stat_source_fd`, `same_witness`, D4-P's `_decode` (it already
accepts another source string), mutagen and Pillow. No new dependency is needed.

## B. Evidence reused

- KOGR's census (30,686 Tracks, 60 failures) and the 57 verified repairs in `repair-evidence/`. They were not repeated.
- KOGR's library now holds the *repaired* files. 22 of the 23 original Lyrics3 failures were rebuilt byte for byte from
  the recorded tags and match the recorded SHA-256. The 23rd was not rebuilt.
- `mp3-structural-test`: all 24 plain remuxes still failed. Remuxing is not a repair.
- `mp3-1103-recovery`: dropping its incomplete last frame made the file pass and lost 1,152 samples. That is a loss.
- `repair_foreign_id3_flac_v4.py`: the boundary and proof rules for wrapped FLAC.
- **Not available here:** the WRJE census. Only the workorder's totals were used.

## C. Corpus results

71 generated fixtures, each with one known condition and a stated expectation, plus the 22 real files. Full table:
[results.json](results.json). All 71 end as stated. Two of them state a limit: changed MPEG payload bytes, and unknown
bytes after a FLAC. "Method" is how the samples are verified: *file* is today's strict decode, *range* the new one.

| Family | Strict today | Completeness | Method | Lossless repair |
|---|---|---|---|---|
| Lyrics3 v1/v2, valid (22 real) | fails, "Header missing" | 2 complete, 20 no loss found | range | not needed |
| APEv2, valid | fails without its optional header; passes with it | complete | range or file | not needed |
| Lyrics3, APE or ID3v2 malformed but bounded | varies | complete | range or file | not needed |
| Signature alone, or unknown bytes, before or after the audio | varies | **unproven** | none, or file | no |
| Zeros, up to 200,000 bytes, on either side | varies | complete | range or file | not needed |
| Zeros with anything else among them, even after 70,000 | fails | **unproven** | none | no |
| ID3v2 whose size covers 12 audio frames | fails | **unproven** | none | no |
| 40 audio frames between Lyrics3 markers | fails | **incomplete or damaged** | none | no |
| ID3 text without a byte order mark; malformed JPEG in ID3v2 | fails | complete | range | not needed |
| FLAC with malformed JPEG | fails, "unable to decode APP fields" | complete | range | qualified |
| Half a JPEG in FLAC | **passes** | complete | file | no: pixels are gone |
| FLAC with ID3 at the end / only in front | fails, "invalid sync code" / passes | complete | range / file | qualified |
| FLAC whose MD5 contradicts the audio | **passes** | unproven | file | refused |
| FLAC damaged or cut | fails | incomplete or damaged | none | refused |
| MP3 cut in mid-frame, cut between frames, or 5 frames removed | **passes** | incomplete or damaged | file | refused |
| The same with a Lyrics3 tag, so refused today | fails | incomplete or damaged | **none** | refused |
| One frame fewer than the encoder's count | fails (Lyrics3) | no loss found | range | not needed |
| More frames than the encoder's count; two files joined | varies | unproven | none, or file | no |
| MP3 with a zeroed stretch; M4A cut | fails | incomplete or damaged | none | refused |
| MP3 payload bytes changed inside a frame | **passes** | complete (**not detectable**) | file | no |

- **complete:** an independent count agrees: the encoder's frame count, or FLAC's sample count and checksums.
- **no loss found:** frames follow one another and every other byte is accounted for, but the file does not say how long
  it should be. Most of KOGR's Lyrics3 files are like this. They are eligible for range verification.
- A difference of one frame is informational, because encoders differ in whether they count the frame that carries the
  count. A single missing frame (26 ms) can therefore not be told from a different way of counting.
- Tolerant decoding returned exit status 0 for every damaged file FFmpeg could open, with up to half the audio missing.

"Header missing" therefore has at least two causes: harmless trailing tags and real damage inside the audio. Only the
position tells them apart.

**References.** For the generated files, the samples of the undamaged original. For the 22 real files, KOGR's installed
repairs, verified separately in the earlier work: range decode and repair agree in samples and length on 22 of 22.

**D4-P.** Given the audio range, D4-P's own decode gives the same envelope, times and identity as on the repaired file
for 6 of 6 real MP3s tried, and as on the clean original for wrapped FLAC and FLAC with malformed artwork. Markers
computed from them would therefore be the same. Its probe must read the range too: on the whole file, the probe alone
refuses malformed artwork.

**Real files that pass today.** 250 random KOGR MP3s, structure only: 98 of the 100 with an encoder's count match it
exactly and 2 differ by one frame. None has a gap or a partial last frame. 16 (6%) have 300 to 825 unidentified bytes
between the ID3 tag and the first frame. Of 10 examined, 8 look like the remainder of a cut first frame and 2 hold an
encoder's header without its frame start. They would be reported as unproven; their strict result and readiness do not
change. A refused file with such bytes would not be eligible for range verification.

**GStreamer** (`decodebin`) played all 17 files tried to the end without an error, damaged ones included. It cannot
judge completeness and is not recommended as a check. It does show that KOGR-type failures are playable.

**Seeking.** Not tested separately. The range starts at the first audio frame, so sample positions do not move.

## D. Proposed shared service

`library/services/media_integrity.py`, read-only: `inspect(path or fd) -> Report`. Separate answers, no overall boolean:

| Field | Values | Meaning |
|---|---|---|
| `status` | inspected, source_changed, time_limit, operational_failure | could the question be answered |
| `strict` | verified or the reason | today's strict identity, unchanged: the decoder's success only |
| `completeness` | complete, no_loss_found, incomplete_or_damaged, unproven, not_assessed; with its basis | what the structure says about the audio |
| `verification.method` | strict_file, strict_audio_range, none | how the samples were verified |
| `regions` | name, offset, size, parsed / padding / bounded / unidentified | every byte that is not audio |
| `findings`, `repair` | codes; operation or none | details and eligibility only |

`strict_file` together with `incomplete_or_damaged` is possible and is a report, not a change of readiness. The method
says nothing about waveform trust or whether analysis succeeded.

Whether a file may air is **not** in the report. Callers decide that by their own rules.

Order of work: strict decode first (callers already do it) → if refused, read the structure → if the audio range is
exactly bounded, decode it strictly → otherwise report "unproven". The rule for *range-verified*:

1. Every byte outside the range is *parsed*, *padding* or *bounded*, on both sides.
2. No evidence of missing or extra audio: frames follow one another, the last is whole, and a frame count, if there is
   one, agrees within one frame (MPEG); `flac -t` passes and the sample count matches (FLAC).
3. The range decodes with today's strict settings and no message.
4. The source witness is unchanged at the end.

A range-verified identity must be stored and shown as such. It must not satisfy a check that asks for a strict one.

**Diagnostic command** (name open), a thin caller of the service: inspect one Track or file; inspect a category with
a required limit; assess a repair; stage one named repair outside the Library. Read-only by default, one JSON result
per file, and limits for time and scratch space. It would have no option to install anything.

## E. Staged repair

`stage_repair.py` opens the original read-only and writes to a private folder. A stage is kept only if **all** hold:
compressed frames byte-identical; `flac -t` passes; strict identity equals the original's; STREAMINFO unchanged;
all other metadata blocks unchanged; pictures accounted for; nothing foreign left; original unchanged by SHA-256 and
witness. Every operation needs the original's audio to be proven intact first.

| Case (24) | Result |
|---|---|
| Unwrap: ID3 at both ends, front, end, and without MD5 | verified lossless; the three with an MD5 came out byte-identical to the file before wrapping |
| Same four, without accepting the loss of foreign tags | refused, listing the unique and conflicting values |
| Malformed JPEG to PNG, beside a valid JPEG | verified lossless; type, description, tags and the valid picture kept; passes strict decoding |
| Half a JPEG; not an image; valid JPEG | refused |
| Damaged audio; contradicting MD5; not FLAC; nothing to do; missing file | refused |
| Unreadable; no scratch space; stage altered; source changed during staging | refused, no stage left |
| Name of the stage, or of the kept ID3 bytes, already taken | refused; the earlier file is untouched |
| ID3v2 with an unreadable frame | refused: its values cannot be listed |

- The removed ID3 bytes are kept beside a successful stage. A foreign TLEN is never carried over or offered.
- The PNG holds the pixels Pillow reads from the damaged JPEG. It is **not** a recovery of the original picture.
- The first and last rules matter: a wrong MD5 passes strict decoding, so `flac -t` cannot be left out.

## F. Performance

Measured with revision 1; the corrections add header reads, and `flac -t` for every FLAC inspected (before, only refused or wrapped ones). KOGR (i7-8700, NVMe, files cached, low priority). Seconds; median of 5 or 3, long files once.

| Operation | 4-min FLAC, 21 MB | 60-min MP2, 113 MB | 120-min FLAC, 843 MB |
|---|---|---|---|
| Structure | 0.05 | 0.30 | 0.06 |
| Strict decode (today) | 0.32 | 5.6 | 6.6 |
| Strict decode of the range | 0.30 | 5.8 | 7.1 |
| `flac -t` | 0.23 | n/a | 7.1 |
| D4-P analysis | 0.47 | 4.9 | 7.4 |
| Staged unwrap, all proofs | 1.5 | n/a | 44.8 |

Times include about 0.05 s to start Python. Peak memory of the largest process was 56 MB for a 4-minute repair, which
writes one copy of the file.

- **Clean file:** no added cost, because inspection starts only after a refusal.
- **Refused file:** structure plus one more decode, 0.4 s for a real 7 MB MP3.
- **FLAC's MD5 without a second decode:** for 16- and 24-bit stereo it can be computed from the samples the strict
  decode already produces: 0.16 s CPU for 4 minutes, 6.2 s for 120. Not for mono: the strict decode's stereo
  conversion changes the level, so mono needs `flac -t`.
- **WRJE:** measured in section G: median 0.97 s per refused file.

## G. WRJE results

The operator ran the collection on WRJE at the accepted commit. All 200 files were inspected, and all 200 still failed
the strict decoder with the message recorded in the census. The figures below were computed again from the returned file.
It contains Track IDs and is not committed.

| Group | Sampled | Complete | No loss found | Incomplete or damaged | Unproven |
|---|---|---|---|---|---|
| ID3-only MPEG | 73 | 0 | 2 | 56 | 15 |
| Lyrics3 | 40 | 28 | 9 | 3 | 0 |
| APEv2 | 30 | 0 | 0 | 29 | 1 |
| ID3 text | 20 | 17 | 3 | 0 | 0 |
| Artwork | 20 | 1 | 17 | 2 | 0 |
| Other | 17 | 0 | 1 | 8 | 8 |
| **All** | **200** | **46** | **32** | **98** | **24** |

The groups were sampled at different rates. These totals must not be applied to WRJE's library.

**The incomplete last frame.** 80 files end in an MPEG frame whose end is missing. In 72 of them nothing else is wrong
with the audio: the frames before it are contiguous and pass the strict decoder, and every other byte is accounted for.

| | ID3-only | APEv2 | Lyrics3 | Other | All |
|---|---|---|---|---|---|
| Incomplete last frame | 46 | 27 | 3 | 4 | 80 |
| of these, the only audio defect | 44 | 26 | 2 | 0 | 72 |

- 69 of the 72 have no finding about anything else but valid old tags. Two also have a malformed but bounded ID3v2 tag. One
  carries an encoder's count, and it is one higher than the whole frames present: it counted the frame that was cut.
- The other 71 state no length. **Nothing shows that those recordings were complete before the cut.**
- The 8 others also have breaks between frames (6 with audio damage) or unidentified bytes (2).
- This explains most of the ID3-only and APEv2 groups: the cause is the cut frame, not the tag. The hypothesis that
  WRJE's APEv2 files would behave like valid historical metadata was **wrong**: none of 30 could be range-verified.
- The unproven MPEG files mostly have 8 to 39 KB of unidentified bytes after the audio.
- 7 of the 8 unproven "other" files are AAC in M4A, whose decoder errors are not explained here.

**Measured time at WRJE:** structure 25.0 s, strict decode 131.4 s, range decode 120.2 s, together 276.6 s for 200 files.
Median 0.97 s per file, longest 7.2 s, without pauses and screening.

## H. Implementation plan

1. **WRJE sample:** done (section G).
2. **Inspection service, commands, staged repair and tests:** done in the engineering branch (section J). No caller is
   changed.
3. **R7:** durable analysis jobs, so that a refused file is inspected once and not every minute.
4. **R10-B/C/D with FLAC-I/J:** D4-P analyzes range-verified audio; new trust label; quarantine, admission and
   operator review. This needs a decision on how the label is stored, possibly a migration. The policy for an isolated
   incomplete last frame belongs here: see [MEDIA_INTEGRITY.md](../MEDIA_INTEGRITY.md).
5. **R8/R9**, **FLAC-G**, mono envelope, Cue Out, then legacy retirement, unchanged in order.

**Decided in review:** range verification becomes a separate method; the strict path stays; damage in files that pass
today is reported without changing readiness; FLAC MD5 checking within the existing decode is studied under R10-B.

## I. Limits

**Proven**, for the files tested: the results in C and E, and the figures in F.

**From the WRJE sample:** Lyrics3, text and artwork failures behave mostly like the tested ones (75 of 80 verified by
range). APEv2 and ID3-only failures do not.

**Not established or not supported**

- Where WRJE's incomplete last frames come from, and whether more than the cut frame is missing.
- What the 8 to 39 KB of unidentified bytes after some WRJE files are.
- HE-AAC endpoint differences and AAC in general. The two failing KOGR recordings no longer exist, and `-xerror` is
  still the only check for AAC. No generated HE-AAC file was made.
- Changed bytes inside an MPEG frame cannot be detected without a checksum. "Complete" means every frame is present
  and decodes without a message, not that it is what the encoder wrote.
- MP3s cut exactly between frames are detected only if the encoder stored its frame count (100 of 250 at KOGR), and
  a single missing frame not even then.
- Unknown bytes after a whole FLAC are reported as damage, because `flac -t` does not tell the two apart. The error is
  on the safe side.
- *Bounded* metadata rests on both ends and the absence of audio frames. What is inside it is not known.
- WAV and other unparsed formats are `not_assessed`: a cut WAV is not noticed here.
- Free-format MPEG, Ogg, ALAC and APE audio are not parsed; they are reported as unsupported or ambiguous.
- Artwork repair inside MP3 files was not built, because the audio does not need it.
- Staged files were not promoted anywhere, and power loss during staging was not tested.
- `/home/jreed/isadoraair-django`, named as the engineering checkout, is KOGR's live installation. A separate clone was
  used.

## J. From prototype to service

| Investigation script (at `7e6354d`) | Now |
|---|---|
| `media_structure.py` | `library/services/media_structure.py` |
| `media_inspect.py` | `library/services/media_integrity.py` |
| `stage_repair.py` | `library/services/media_repair.py` |
| `fixtures.py`, `qualify.py` | `library/tests/media_integrity_fixtures.py`, `library/tests/test_media_integrity.py` |
| `wrje_collect.py` | removed; its job is done, and `check_media_integrity` covers bounded runs |

**Departures from the accepted investigation**

- The strict decode is `audio_identity`'s own function, also for the range. The prototype had a copy.
- A decoder that is missing, killed or ends without a message is an operational failure. The prototype could call it damage.
- An incomplete last frame has its own region status, `partial`, and the assessment `terminal_frame`. Its range is decoded
  even if the whole file passes, because the assessment needs it. Classification is unchanged.
- Each stage gets its own new folder with `evidence.json`; the staging folder must be private and outside station media.
- Two more refusals: artwork stored rotated, and a FLAC that is both wrapped and has malformed artwork. An embedded colour
  profile is kept.
- Eight fixtures were added for the last frame and four for an incomplete trailing ID3 header, making 83.

[results.json](results.json) is the output of the accepted investigation, for 71 fixtures.

## Reproducing

```
production/tests/run_with_validation_service.sh /path/to/venv/bin/python -B manage.py test library.tests.test_media_integrity
```

The real-file checks and timings are in `/home/jreed/isadoraair-flac-fh-r10a-evidence/` at KOGR and are not committed.
