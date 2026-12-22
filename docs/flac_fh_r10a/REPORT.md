# FLAC-F/H and R10-A: media integrity, strict versus tolerant decoding, staged repair

Engineering qualification, 2026-12-22. Baseline r0170 `ade513cdf9cd955bb83fc99297eae04cc35b7bf1`.
Nothing under this folder is production code. No production file, Track, marker, cache or setting was changed.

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
5. **WRJE's 4,788 failures are not explained by this work.** The largest group (2,774 with only ID3 tags) has no
   established cause. Section G has one bounded collection to find out.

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

50 generated fixtures, each with one known condition and a stated expectation, plus the 22 real files.
Full table: [results.json](results.json). All 50 fixtures behaved as stated, including one stated as undetectable.

| Family | Cause | Strict today | Tolerant | Complete? | Recognition enough? | Lossless repair |
|---|---|---|---|---|---|---|
| Lyrics3 v1/v2 (22 real, 3 generated) | valid old tag; FFmpeg passes it to the decoder | fails, "Header missing" | same samples | **proven** by range | yes | not needed |
| APEv2 | valid old tag | fails without its optional header; passes with it | same samples | **proven** | yes | not needed |
| Malformed Lyrics3/APEv2 beginning at the end of the audio | wrong size or count | varies | same samples | **proven** | yes | not needed |
| Unknown bytes after the audio | unknown | fails | same samples | **unproven**: could be damaged frames | no; operator | no |
| ID3 text without a byte order mark | tag text | fails, "Incorrect BOM value" | same samples | **proven** by range | yes | not needed |
| Malformed JPEG in ID3v2 or FLAC | artwork | fails, "unable to decode APP fields" | same samples | **proven** by range | yes | FLAC: qualified |
| Half a JPEG | artwork | **passes** | same samples | proven | yes | no: pixels are gone |
| FLAC with trailing ID3 | foreign tag | fails, "invalid sync code" | same samples | **proven** by range and MD5 | yes | qualified |
| FLAC with leading ID3 only | foreign tag | passes | same samples | proven | yes | qualified |
| FLAC without MD5 | not recorded | passes | same samples | decodes cleanly; MD5 cannot confirm | yes | not a defect |
| FLAC with an MD5 that contradicts the audio | altered or wrong | **passes** | plausible | **not intact** by `flac -t` | no | refused |
| FLAC damaged or cut | damage | fails | exit 0, 1 to 35% missing | **damaged** | n/a | refused |
| MP3 cut in mid-frame, or last frame partial | truncation | **passes** | exit 0, up to half missing | **damaged**, found by frame walk | n/a | refused |
| MP3 cut or spliced between frames | truncation | **passes** | exit 0 | the frames present are whole; only the encoder's own count shows the loss | no; operator | refused |
| MP3 with a zeroed stretch | damage | fails, "Header missing" | exit 0, 1.7% missing | **damaged** | n/a | refused |
| Two whole MP3s joined | tags between frames | passes | both parts | unproven | no; operator | no |
| M4A cut, index intact | truncation | fails | exit 0, 26% missing | **damaged**, found by file size | n/a | refused |
| MP3 payload bytes changed inside a frame | damage | **passes** | exit 0 | **not detectable** | n/a | no |

"Header missing" therefore has at least two causes: harmless trailing tags and real damage inside the audio. Only the
position tells them apart.

**References.** For the generated files, the samples of the undamaged original. For the 22 real files, KOGR's installed
repairs, verified separately in the earlier work: range decode and repair agree in samples and length on 22 of 22.

**D4-P.** Given the audio range, D4-P's own decode gives the same envelope, times and identity as on the repaired file
for 6 of 6 real MP3s tried, and as on the clean original for wrapped FLAC and FLAC with malformed artwork. Markers
computed from them would therefore be the same. Its probe must read the range too: on the whole file, the probe alone
refuses malformed artwork.

**False alarms.** On 120 random clean library MP3s, 119 gave no finding. One differs by one frame from its encoder's
count. That finding is informational and does not change a verdict.

**GStreamer** (`decodebin`) played all 17 files tried to the end without an error, damaged ones included. It cannot
judge completeness and is not recommended as a check. It does show that KOGR-type failures are playable.

**Seeking.** Not tested separately. The range starts at the first audio frame, so sample positions do not move.

## D. Proposed shared service

`library/services/media_integrity.py`, read-only: `inspect(path or fd) -> Report`. Separate answers, no overall boolean:

| Field | Values | Meaning |
|---|---|---|
| `status` | inspected, source_changed, operational_failure | could the question be answered |
| `strict` | verified or the reason | today's strict identity, unchanged |
| `audio` | complete + proof (`strict_file`, `strict_audio_range`, `none`) | are all audio frames present and decodable |
| `findings` | code + detail | e.g. valid_historical_metadata, foreign_metadata, artwork_unreadable, partial_final_frame |
| `repair` | operation or none, whether the audio needs it, why refused | eligibility only |

Whether a file may air is **not** in the report. Callers decide that by their own rules.

Order of work: strict decode first (callers already do it) → if refused, read the structure → if the audio range is
exactly bounded, decode it strictly → otherwise report "unproven". The rule for *range-verified*:

1. Every byte outside the range is a parsed tag, zero padding, or begins with a known tag signature exactly where the
   last whole frame ends.
2. Frames follow one another without a gap and the last one is whole (MPEG), or `flac -t` passes (FLAC).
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

| Case (21) | Result |
|---|---|
| Unwrap: ID3 at both ends, front, end, and without MD5 | verified lossless; the three with an MD5 came out byte-identical to the file before wrapping |
| Same four, without accepting the loss of foreign tags | refused, listing the unique and conflicting values |
| Malformed JPEG to PNG, beside a valid JPEG | verified lossless; type, description, tags and the valid picture kept; passes strict decoding |
| Half a JPEG; not an image; valid JPEG | refused |
| Damaged audio; contradicting MD5; not FLAC; nothing to do; missing file | refused |
| Unreadable; no scratch space; stage altered; source changed during staging | refused, no stage left |

- The removed ID3 bytes are kept beside the stage. A foreign TLEN is never carried over or offered.
- The PNG holds the pixels Pillow reads from the damaged JPEG. It is **not** a recovery of the original picture.
- The first and last rules matter: a wrong MD5 passes strict decoding, so `flac -t` cannot be left out.

## F. Performance

Measured at KOGR (i7-8700, NVMe, files cached, low priority). Seconds; median of 5 or 3, long files once.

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
- **WRJE is an estimate only.** Its i5-4590 has fewer, slower cores, and a cold read from a hard disk at an assumed
  100 MB/s adds about 0.1 s for a song and 8 s for the 843 MB file, per uncached read. Section G records real figures.

## G. WRJE follow-up

**Missing:** the cause for 2,774 MP3s with only ID3 tags, the 83 "other", and whether the Lyrics3 (824) and APEv2 (360)
candidates are bounded as cleanly as KOGR's.

`wrje_collect.py` takes a fixed random sample of 200 from the finished census (70% MPEG, 10% artwork, 8% text, 12%
other), one file at a time at lowest priority. It stops after 30 minutes. It opens no database, changes no media, and
writes Track IDs, tag types and sizes, frame counts and finding codes, but no titles, paths or audio. A trial at KOGR
on 8 files worked. For the operator, on WRJE and only when approved (use the reviewed commit for `COMMIT`):

```
git clone --branch engineering/flac-fh-r10a https://github.com/celltech161/IsadoraAir.git ~/flac-fh-collect
git -C ~/flac-fh-collect checkout COMMIT
ionice -c3 /opt/isadoraair/venv/bin/python -B ~/flac-fh-collect/docs/flac_fh_r10a/qualification/wrje_collect.py --census ~/isadoraair-audio-census/latest-review.csv --output ~/flac-fh-wrje.json
```

Return `~/flac-fh-wrje.json`. Avoid the top of the hour, recordings and active alerts. Assumed, not verified: WRJE's
CSV has the same columns as KOGR's, and `flac` is installed.

## H. Implementation plan

1. **Collect the WRJE sample first.** It decides whether step 2 covers most of the 4,788 or only the 1,184 candidates.
2. **Release 1, inspection only:** `media_integrity.py`, the diagnostic command and the fixture tests. No caller
   changes, no migration, no restart beyond Gunicorn (to be derived then). `stage` for the two FLAC repairs may be
   included, still without any way to install its output.
3. **R7:** durable analysis jobs, so that a refused file is inspected once and not every minute.
4. **R10-B/C/D with FLAC-I/J:** D4-P analyzes range-verified audio; new trust label; quarantine, admission and
   operator review. This needs a decision on how the label is stored, possibly a migration.
5. **R8/R9**, **FLAC-G**, mono envelope, Cue Out, then legacy retirement, unchanged in order.

Tests needed for release 1: this corpus as Django tests, a source replaced during inspection, timeouts, and proof that
no existing caller's result changes.

**Decisions for the reviewer**

1. Is *range-verified* acceptable as a separate trust level that D4-P may analyze later? Recommended: yes.
2. Should MP3s that pass today but are cut or have a partial last frame be reported? Recommended: report only, never
   change readiness.
3. Should FLAC MD5 checking be added to stereo analysis later, from the same decode? Recommended: consider with R10-B.
4. May the WRJE collection run?

## I. Limits

**Proven**, for the files tested: the results in C and E, and the figures in F.

**Hypothesis:** that WRJE's Lyrics3, APEv2, text and artwork groups behave like the tested ones.

**Not established or not supported**

- The cause of WRJE's 2,774 ID3-only failures. Real damage is possible.
- HE-AAC endpoint differences and AAC in general. The two failing KOGR recordings no longer exist, and `-xerror` is
  still the only check for AAC. No generated HE-AAC file was made.
- Changed bytes inside an MPEG frame cannot be detected without a checksum. "Complete" means every frame is present
  and decodes without a message, not that it is what the encoder wrote.
- MP3s cut exactly between frames are detected only if the encoder stored its frame count.
- Free-format MPEG, Ogg, ALAC and APE audio are not parsed; they are reported as unsupported or ambiguous.
- Artwork repair inside MP3 files was not built, because the audio does not need it.
- Staged files were not promoted anywhere, and power loss during staging was not tested.
- `/home/jreed/isadoraair-django`, named as the engineering checkout, is KOGR's live installation. A separate clone was
  used.

## Reproducing

```
python docs/flac_fh_r10a/qualification/qualify.py results.json
```

It needs FFmpeg, `flac`, mutagen and Pillow, takes about 15 seconds, and uses generated audio only. The real-file
checks and timings are in `/home/jreed/isadoraair-flac-fh-r10a-evidence/` at KOGR and are not committed.
