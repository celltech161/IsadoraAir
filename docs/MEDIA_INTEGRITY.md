# Media integrity: inspection and staged FLAC repair

A read-only service that says whether a media file's audio is whole and what surrounds it, a command for operators,
and two lossless repairs that are written *beside* the library, never into it. Roadmap 2.29 (FLAC-F/H, R10-A).
The research behind it is in [flac_fh_r10a/REPORT.md](flac_fh_r10a/REPORT.md).

**It only reports.** Imports, publication, reconciliation and playout never call it. One caller goes by its answer: background
D4-P, after it has refused a file, analyzes the audio alone if the answer is `strict_audio_range`
([RANGE_ANALYSIS.md](RANGE_ANALYSIS.md)). A file that passes is never inspected.

## On the Track's page

**Integrity** under File Info is one status, worked out from what the analysis and the checks have already found:

| Status | When |
|---|---|
| Excellent | the whole file passed strict decoding and nothing adverse is known, both for exactly this file: same path, size, modification **and change time**, or a waveform proven to belong to it. Also a FLAC without a checksum. **Not** a proof that the recording was complete when the file was made |
| Needs Review | only the audio inside the file is verified (foreign metadata, Lyrics3); incomplete last MP3 frame; FLAC checksum differs, or it holds more than it states; refused with unknown extent; a problem of the file before it was changed |
| Damaged | audio missing or broken; a FLAC with fewer samples than it states; GStreamer refused it twice; it failed on air and has not played in a check since; missing or empty file |
| Analyzing | an analysis or a check waits or runs |
| Unknown | nothing is known about the present file, or only that a check could not be done |

An operator's decision stands beside it (*Damaged · Accepted as-is*, *· Held*, *· Earlier acceptance outdated*) and never changes its
colour. **A click** asks the background analyzer for an integrity check and an on-air playback check of the same file
(`POST /api/tracks/<id>/verify/`). What waits, runs or is already known about exactly this file is not done twice; if both are
known, a click repeats both, except within 20 seconds. The status stays *Analyzing* until both have an answer, also after a refresh. Nothing else
changes: no decision, cue point, Ready to Air or playout. *Reanalyze Track* is something else.

**Technical details and review history** has everything behind it, and says so if the file has changed since. Three answers stand beside each
other, because none follows from another: **Audio completeness** (is any audio missing or broken), **Strict decoding** (does
the whole file decode without errors) and **Verification method** (whole file, the audio alone, or none). A file can pass
strict decoding and still be cut short, and intact audio can sit in a file that strict decoding refuses. A check runs

- **by itself, as part of a background analysis** that D4-P refused. The same unchanged file is not looked at again;
- **by itself, once, when a background analysis is given up** without such an answer (the legacy backend, for example);
- **when an operator clicks the status**, for any Track (needs the permission to manage Tracks);
- **once, when `import_songs` or `sync_track_file` finds that the file of an existing Track does not decode**. Media review lists the Track
  from that moment. An earlier answer that found nothing wrong does not prevent the check; one about exactly this file (including its change time) that agrees does;
- **as part of an integrity census** ([INTEGRITY_EVIDENCE.md](INTEGRITY_EVIDENCE.md)), after all other work.

The background analyzer runs it (`library.services.integrity_checks`), one file at a time. An operator's check goes after
operators' analyses and before new Tracks and category reanalyses; one after a failed background analysis waits until no
analysis is due. One file gets at most 10 minutes, during which nothing else is analyzed. An interrupted check is started
once more. There is one row per Track in `library_trackintegritycheck`, without paths or tag contents; it is not a history.

**FLAC verification**, below it in the details, is something else: what every D4-P analysis of a FLAC finds out on the way
([FLAC_VERIFICATION.md](FLAC_VERIFICATION.md)). It needs no check, and a check does not change it.

## Checking files

```
manage.py check_media_integrity --track 1234
manage.py check_media_integrity --file /absolute/path/song.mp3
manage.py check_media_integrity --category Oldies --limit 50 --minutes 15
manage.py check_media_integrity --category Oldies --limit 50 --after-track 20411 --json
```

It changes nothing: no media, Track, Ready-to-Air, cue marker, waveform or queue. A category run

- always has a limit: 20 files and 10 minutes unless stated, at most 500 files and 120 minutes;
- lowers its own priority (CPU niceness 19, idle disk class), including every decoder it starts, and rests half a
  second between files (`--pause`);
- prints each result at once and says how to go on (`--after-track`) if the time ran out;
- gives one file at most 300 seconds (`--per-file`).

There is no option for the whole library; that is the census in the web interface ([INTEGRITY_EVIDENCE.md](INTEGRITY_EVIDENCE.md)). `--json` prints one object per line: `{"file": …}` for each file, then
`{"summary": …}`.

## What the answers mean

These are separate questions, and none of them decides whether a Track may air.

| Field | Values |
|---|---|
| `status` | `inspected`; or `source_changed`, `time_limit`, `operational_failure`, which carry no answers |
| `strict` | whether today's strict decoder accepts the file. FFmpeg also accepts files that were cut |
| `completeness` | see below |
| `method` | how the samples were verified: `strict_file`, `strict_audio_range`, `none` |
| `findings` | code, area (audio, metadata, artwork, structure) and detail |
| `regions` | every byte outside the audio: `parsed`, `padding`, `bounded`, `partial` or `unidentified` |
| `terminal_frame` | only if the last MP3 frame is incomplete: is that the only defect? |
| `repair` | whether a staged FLAC repair applies, and what stands in its way |

| Completeness | Meaning |
|---|---|
| `complete` | an independent count agrees: the MP3 encoder's frame count, or FLAC's sample count and checksums |
| `no_loss_found` | nothing is wrong, but the file does not state how long it should be |
| `incomplete_or_damaged` | evidence of missing or broken audio |
| `unproven` | something could not be identified |
| `not_assessed` | the format's structure is not parsed (WAV and others) |

`strict_audio_range` means that the same strict decoder accepts the audio's own bytes, that every other byte is
accounted for, and that nothing suggests missing audio. The file itself is not changed. A file can be `strict_file` *and*
`incomplete_or_damaged`: that is a report, not a change of readiness.

## Staging a FLAC repair

For a Track of the Library, use its page ([MEDIA_REPAIR.md](MEDIA_REPAIR.md)). The commands below only stage a file; they never apply it.

```
manage.py stage_flac_repair --track 1234 --operation unwrap_flac --staging-dir /home/you/flac-stages
manage.py stage_flac_repair --file /absolute/path/song.flac --operation replace_artwork --staging-dir /home/you/flac-stages
```

| Operation | What the copy lacks or gains |
|---|---|
| `unwrap_flac` | foreign metadata (ID3, APE, Lyrics3) around the FLAC stream is removed and kept in `foreign-metadata.bin` |
| `replace_artwork` | each malformed but readable JPEG becomes a PNG of the pixels it still yields. Lost pixels are not recovered |

The staging folder must be private (mode 700; it is created so) and outside the library, waveform and media folders. Each
stage gets its own new folder with the copy and `evidence.json`. A folder that exists is never touched.

A stage is kept only if all of this is proven on the finished copy; otherwise nothing is left:

1. the compressed audio is byte for byte the same;
2. `flac -t` passes;
3. the strict decoded identity equals the original's, which itself had to be proven complete;
4. STREAMINFO and all other metadata are unchanged;
5. every picture is accounted for, and nothing foreign is left;
6. the original file is unchanged (SHA-256 and file witness).

If the foreign tags hold values that the FLAC's own tags lack or contradict, the operation stops and lists them.
`--accept-metadata-loss` goes on. A foreign TLEN is never offered, because it is routinely wrong.

**There is no command that installs a stage.** Refused: damaged, incomplete or ambiguous files, unreadable artwork,
rotated artwork, artwork that would need a colour conversion, a FLAC that is both wrapped and has malformed artwork,
and every MP3. An MP3 is never "repaired" by dropping a frame.

## An incomplete last MP3 frame

In 72 of 200 sampled WRJE failures the only defect found is a last frame whose end is missing (at most 26 ms at
44.1 kHz). `terminal_frame.isolated` is true if

- the frames before it are contiguous and pass the strict decoder;
- every byte before the audio and after the partial frame is accounted for;
- an encoder's frame count, if there is one, is missing no more than that frame.

Such a file **stays `incomplete_or_damaged` with method `none`**. The count is usually absent, so nothing shows that the
recording was complete before it was cut.

**Possible later policy (R10-B/C/D, not implemented):** D4-P may analyze the whole frames of such a file under its own
method name, for example `strict_terminal_frame_excluded`. It would not edit the file, call the result lossless or
complete, or hide the finding. Whether such a Track may be admitted is a separate decision.

## For developers

| Module | Role |
|---|---|
| `library/services/media_structure.py` | formats: where the audio is and what every other byte is. Standard library only, no decoding |
| `library/services/media_integrity.py` | `inspect(path, timeout=…) -> Report`; the policy. `audio_range(fd, structure)` gives FFmpeg the audio alone |
| `library/services/media_repair.py` | `stage(source, staging_root, operation, …) -> evidence` |
| `check_media_integrity`, `stage_flac_repair` | thin commands |

`inspect` never raises because of a file; a fault in the inspection itself is an `operational_failure` for that file only.
Time limits include every subprocess. An `ffmpeg` or `flac` that is missing, killed or timed out, and an `ffprobe` that
is missing or timed out, give `operational_failure` or `time_limit`, never "damaged".

An `ffprobe` or `ffmpeg` that is killed, cannot start, or names an error of the host (no memory, too many open files, and so
on; `library/services/decoder_errors.py`) is an `operational_failure` too. **One exception remains:** an `ffprobe` that fails
without saying why, or with an input/output error, still looks like an unreadable file, because FFmpeg says the same of a file
that ends too early. If a file gets that reason unexpectedly, inspect it again before acting on it.

The strict decode is `audio_identity`'s own code, used unchanged for the file and for the range.

**Cost:** one strict decode; a second one, of the range, if the first was refused or the last frame is partial; `flac -t`
for FLAC. Median 1.0 s per refused file at WRJE and at most 7.2 s; about 0.5 s at KOGR.

**Integration points**

- **R7:** a durable job can store `status`, `completeness`, `method`, the finding codes and `witness` once, instead of
  decoding a refused file every minute. `witness` tells whether the answer still belongs to the file.
- **R10-B:** implemented, [RANGE_ANALYSIS.md](RANGE_ANALYSIS.md). FLAC's own checksum and sample count come from D4-P's decode:
  [FLAC_VERIFICATION.md](FLAC_VERIFICATION.md). That needs no inspection, and this service does not read it.
- **R10-C/D, FLAC-I/J:** operator review is implemented, [MEDIA_REVIEW.md](MEDIA_REVIEW.md). It and later admission decide from these fields and do not add their own
  detection. Range verification must stay visible as such and must not pass for a strict identity.

**Not supported:** the structure of WAV, AIFF, Ogg, ALAC and raw AAC; free-format MPEG; the cause of AAC decoder errors
(M4A is checked only for missing bytes). See the report for the limits of what can be proven.
