# R10-B: FLAC checksum and sample count. Implementation and qualification

Baseline r0182 `60b8b4ec0bd422f530a8e5631a0b0c26535cb7e6`. What it does: [../FLAC_VERIFICATION.md](../FLAC_VERIFICATION.md). Not numbered,
published or installed.

## Different from the prototype

The prototype gave every FLAC a third FFmpeg output with FFmpeg's `md5` writer. Production calculates the digest in Python:

- stereo needs no additional output: the strict identity's PCM is the file's own, shifted. Nearly the whole library is stereo;
- a fault in the calculation cannot fail an analysis. For the additional output of mono files, see the corrections below;
- 12 and 20 bits work too. FFmpeg's writers cannot give what FLAC digests there.

## Changed files

| File | Change |
|---|---|
| `library/services/native_flac.py` (new) | the check, its stored form, the reader, the words |
| `library/services/media_structure.py` | `streaminfo(fd)`: the existing parser, header only |
| `library/services/stereo_analysis.py` | feeds the check; the third output for mono; `Result.native_flac` |
| `library/management/commands/analyze_tracks.py`, `library/services/media_publication.py` | carry it into the waveform cache |
| `library/views.py`, `track_detail.html` | FLAC Verification |

The inspector, its version (`range/1`), the audio identity, waveform trust, playout and the analysis jobs are unchanged.

## Callers

There are two ways into D4-P, and both store the finding.

| Way | Used by |
|---|---|
| `analyze_one_track` | background jobs, Reanalyze Track, imports, `sync_track_file` (Aircheck, Active Messages), announcements, road reports, `analyze_tracks --force` |
| `media_publication` | Weather, syndicated shows, OGRemote and Urgent PA (`publish_media`) |

`check_media_integrity` and `stage_flac_repair` do not use D4-P for their answer; they run `flac -t` as before.

**Services that keep running older code** publish as before, without findings. Mixtures of r0182's and the new modules in one process
gave the same analysis each time; a finding was then right, absent or *failed*. r0182 reads the new waveforms with the same verdicts.

## Against the reference

`flac` 1.5.0, FFmpeg 8.0.1.

| Compared | Result |
|---|---|
| 8, 12, 16, 20, 24, 32 bits, mono and stereo | equals STREAMINFO and an MD5 of the samples the file was made from; `flac -t` passes |
| seven rates, 22.05 to 192 kHz | verified |
| 121 real KOGR FLACs (16 and 24 bits, 24 to 192 kHz, 4 s to 74 min) | 116 verified, 5 (24 kHz mono) count only; `flac -t` passes for all |
| the same 121 against r0182 | same waveform, envelope, identity, cue points and programs; files untouched |
| wrong checksum; cut between two frames | both notice |
| fewer samples than stated | both notice |
| more samples than stated | only this check; `flac -t` passes |
| damaged, or cut inside a frame | refused by the decoder, as in r0182 |

## Performance

KOGR (i7-8700), one file at a time, r0182 and this version alternating; medians of 7 (long: 3).

| File | Wall, s | CPU, s | CPU | Peak MB (Python / FFmpeg) |
|---|---|---|---|---|
| 15 s, stereo, 16 bits | 0.10 → 0.10 | 0.14 → 0.13 | -1% | 88 / 86 → 88 / 86 |
| 4 min, stereo, 16 bits | 0.34 → 0.41 | 0.87 → 0.94 | +8% | 89 / 86 → 89 / 86 |
| 4 min, mono, 16 bits | 0.35 → 0.40 | 0.77 → 0.89 | +16% | 89 / 85 → 90 / 86 |
| 4 min, stereo, 24 bits, 44.1 kHz | 0.36 → 0.54 | 0.93 → 1.11 | +19% | 88 / 85 → 89 / 86 |
| 4 min, stereo, 24 bits, 96 kHz | 0.60 → 0.96 | 1.69 → 2.08 | +23% | 90 / 85 → 90 / 86 |
| 24 min, stereo, 16 bits | 1.66 → 2.02 | 4.68 → 5.04 | +8% | 94 / 85 → 94 / 86 |
| 19 min, mono, 16 bits | 1.25 → 1.47 | 3.15 → 3.67 | +16% | 92 / 86 → 92 / 86 |
| 4 min MP3 (control) | 0.39 → 0.40 | 1.19 → 1.19 | +0% | 89 / 86 → 90 / 86 |

The same programs in every case, no additional decode, no temporary files. 16-bit stereo is below the investigation's 12 to 14%,
mono slightly and 24 bits clearly above it: MD5 has half as much more to digest. The digest runs in the process that reads the PCM, so
wall time grows more than CPU time. WRJE was not measured.

## Tests

All in the isolated runner, on this branch. The full suite was not run.

| Suites | Result |
|---|---|
| `test_native_flac` (new) | 25 passed, 39 with the corrections |
| range analysis | 41 passed |
| jobs, integrity checks, inspector | 89 passed |
| D4-P, mono, windows, imports, road conditions | 760 passed |
| marker authority and controls, Cue Out, trust display, waveform checks | 126 passed |
| Cue Out playout | 41 passed |
| guarded publication, `sync_track_file`; Track deletion | 98 and 54 passed |
| reconciliation, duplicates, waveform integrity | 176 passed |
| Weather publication, Aircheck acknowledgements | 52 passed |
| browser: analysis jobs, Cue Out | 10 passed |
| release chain, schema health, updater probe; `check`; migration drift | 59 passed; no issues; no changes |
| Active Messages, Manual Aircheck, announcements | 58 of 73; the other 15 cannot run in this sandbox, the same 15 on r0182 |

So Active Message publication was not tested with this change by its own suite. `sync_track_file`, which it uses, was.
A guard that lists every user of the range capability had to learn one more: the reader of the findings, which only displays.

## Corrections after the review of `a6083353`

| Finding | Before | Now |
|---|---|---|
| B1: the additional output for mono files | an error in it failed the analysis | the analysis is made without it (guide, *How it works*) |
| B2: malformed findings in a waveform cache | wrong types caused an HTTP 500 on the Track's page, contradictory values were shown | *not verified*; the waveform stays trusted |
| B3: reading STREAMINFO | walked all metadata blocks: 60,008 reads for 60,000 blocks | at most 42 bytes of the FLAC, after the ID3 headers |

B1 was reproduced with real limits of open files. With 11 or 12 left, r0182 analyzes a mono FLAC, `a6083353` failed, and this version
analyzes it with the checksum *failed*. With fewer, all three fail; with more, the checksum is verified.

All three have regression tests (14 new, 39 in `test_native_flac`). Run again with the corrections: native FLAC, range analysis, guarded
publication, waveform integrity, D4-P, mono, windows, jobs, integrity checks, Weather publication, Cue Out and the browser suites; all
passed. The other suites above ran before them. A successful decode runs the same command as before the corrections, in the same time.

## Limits

- If FFmpeg is killed or the time runs out while it also writes the additional output, nobody can tell whether that output was the
  cause. There is no second attempt then: the analysis fails, and a job's usual retries apply.
- No checksum for the kinds listed in the guide; the sample count is there for all of them.
- A wrong STREAMINFO and changed audio look the same. Only the checksum's disagreement is known, not which side is wrong.
- Waveforms made before the update have no findings until something else analyzes the Track.
- KOGR's sample had no mismatch, so real ones were seen only in generated files.

## Expected release

No migration, dependency, static file, unit, timer or protected updater change. No engine restart: playout reads nothing new.

| Service | |
|---|---|
| Gunicorn | mandatory, and it shows the field |
| Active Message worker | recommended in the release: without it, its FLACs simply have no findings |
| Manual Aircheck | by the operator, when idle, for the same reason; not urgent |

The analyzer and the publishers' commands start new processes. Before the update, `isadoraair-analyze.service` itself must be inactive,
as for r0182.

## Proposed production qualification

1. Reanalyze one stereo FLAC: *Checksum: Verified*, *Sample count: Matches*; waveform and cue points as before.
2. Reanalyze one mono FLAC, if one is known: the same.
3. Open an MP3 Track: no FLAC Verification field.
4. Open a FLAC that was not analyzed since the update: *Not verified*, waveform still verified.
5. The next natural FLAC delivery (Weather, for example): published and Ready to Air as before, with findings.
6. No failed service, Monitoring OK, the engine's PID and InvocationID unchanged.

**Recovery:** updates go forward only. If findings turn out wrong, nothing needs to be undone, because nothing uses them. A corrected
version raises `native_flac.VERSION`, and every earlier finding reads as *not verified*. An interrupted job is taken up again as before.

## R10-B

With this phase released and qualified, R10-B can be retired. Left for later phases, by decision: admission and quarantine (R10-C),
producers and Cue Out on range-verified audio (R10-C/D), and an incomplete last MP3 frame.
