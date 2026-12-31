# Media analysis and import workflows: engineering summary

Baseline r0195 (`8b0f1f36`). This completes the functional part of roadmap 2.29 Tier 1 and extends 3.11. The retirement of the legacy
analyzer is **not** part of it. For operators: [ACCEPTANCE.md](ACCEPTANCE.md).

| Milestone | What | Described in |
|---|---|---|
| A, FLAC-G | **Refresh Waveform**: new waveform and audio evidence, no cue point touched; one Track or many | [WAVEFORM_REFRESH.md](../WAVEFORM_REFRESH.md) |
| B, R9 | one measurement for admission and analysis; `import_songs` decodes a clean file once and notices replaced audio | [MEDIA_ANALYSIS.md](../MEDIA_ANALYSIS.md) |
| C, R8 | `fix_unknown_artists` converts WAV and AIFF through guarded publication, proven lossless, analyzed before it is ready | [FLAC_CONVERSION.md](../FLAC_CONVERSION.md) |
| D, 3.11 | import of unregistered files where they are, one or up to 50 | [LIBRARY_RECONCILIATION.md](../LIBRARY_RECONCILIATION.md#importing-unregistered-files-r0196) |
| E, 3.11 | a scan says what it does; an expired sign-in is named and survived | [the same](../LIBRARY_RECONCILIATION.md#progress-and-answers-the-page-cannot-use-r0196) |

Each milestone is one commit with its own tests.

## Decisions for the reviewer

1. **A refresh is an analysis job with a mark, and a bulk refresh is a census with another kind.** No new worker, queue or table. A complete
   analysis that somebody asks for is never lost to a refresh.
2. **A refresh that contradicts the Track's length keeps the earlier waveform** and says so. Publishing it would only have produced a waveform the
   station does not trust, and writing the length would be a correction.
3. **Replaced audio in `import_songs`** is new media to the cue-point authority, takes Ready to Air away, and stands in Media Review until an operator
   decides. The same audio with other tags keeps everything. See *Policy for replaced audio*.
4. **Command admission is strict, as before.** A file whose audio could only be verified as a range is refused.
5. **A conversion no longer grants Ready to Air.** The new Track has the original's.
6. **Registered files are analyzed by the background analyzer,** not in the web request. Damage is therefore found after the registration, exactly as for a
   browser upload, and the Track is not ready for air meanwhile.
7. **Every WAV or AIFF is converted under guard,** whichever way it came. The original goes only after the FLAC is proven equal, analyzed and published.
   A Track that may be on a deck waits, because the original is deleted.
8. **Whoever analyzes holds the analyzer's lock,** also the two commands, for one file at a time. The publishing functions refuse to run without it.
9. **A complete analysis outlasts a refresh,** also one that has failed.

## Corrections after the first engineering review

| | Was | Is |
|---|---|---|
| B1 | uploads, imports, registration and Reanalyze Track deleted the original before the FLAC was analyzed, and cut 32-bit samples to 24 | one guarded conversion for all; refused instead of cut |
| B2 | `import_songs` and `fix_unknown_artists` only looked at the hold | they take the lock; without it they validate and register, or convert nothing |
| B3 | a refresh replaced a running or failed complete analysis; an import replaced an operator's request; a rolled-back import kept its new waveform | none of these |
| B4 | the command accepted range-verified files; replaced audio stayed on air with only a warning | strict again; see decision 3 |

On a host with the updater installed, tests that run the analyzer could take its real lock. The test runner now gives every run a lock of its own.

## Corrections after the second engineering review

| | Was | Is |
|---|---|---|
| B5 | without the analyzer's lock, an import looked twice whether an analysis was current, and analyzed if that changed in between; `--dry-run` analyzed without the lock, too | one look that only answers or does not; `media_import.read` refuses to run without the lock; what is out of date goes to the background analyzer |
| B6 | replaced audio could be accepted, or simply switched to Ready to Air, before its analysis; with another length and no record none was even requested | a succeeded complete analysis of exactly this audio first, then an operator's acceptance, on every way to Ready to Air |

## Policy for replaced audio (decided)

| The audio | Ready to Air | Media Review |
|---|---|---|
| proven identical | kept, approval too | nothing |
| proven different | taken away; needs its analysis and an operator's acceptance | listed |
| earlier audio unknown, the length fits | kept | listed as uncertain |
| earlier audio unknown, clearly another length | taken away; as for proven different | listed |

A re-encoded collection is other audio, sample for sample: importing it takes every such Track off air until it is accepted. `--dry-run` does not announce that.
The rules are `media_import.review` and `media_review.analysis_owed`.

## Measured

Generated audio in memory-backed storage, the same script on both versions (`library/tests/measure_media_workflows.py`). *Decodes* are decoder runs over
the whole file. *Processor* and *read* include the decoders; *read* counts their output too, so it is more than the file.

| | r0195: decodes, processor, read | Now |
|---|---|---|
| import, clean FLAC, 4 min | 2, 1.4 s, 208 MB | **1**, 0.9 s, 107 MB |
| import, MP3, 4 min | 2, 2.0 s, 205 MB | **1**, 1.3 s, 111 MB |
| import, FLAC, 60 min | 2, 18.1 s, 3,081 MB | **1**, 11.1 s, 1,579 MB |
| import, WAV, 4 min (its analysis converts it) | 3, 1.7 s, 278 MB | 3, 2.1 s, 422 MB; staged and proven |
| import again, nothing changed | 1, 0.6 s (60 min: 7.1 s) | **0**, under 0.1 s |
| import, audio was replaced, 3 min | 1, 0.4 s; analysis of the old audio stays | 1, 0.7 s; analysis renewed |
| `fix_unknown_artists`, WAV, 4 min, with its analysis | 4, 2.3 s, 378 MB | **2**, 1.8 s, 293 MB |
| refresh, FLAC, 4 min | not available | 1, 0.9 s |
| registration of 50 files: preview, then import | not available | 0, 0.1 s, then 0.3 s; the analysis afterwards 50, 15.6 s for 53 min of audio |
| scan of 20,000 files, 18,000 Tracks | 13.7 s of processor, progress file written 68 times | 13.7 s, 15 times |

Memory: the process grew to about 250 MB with both versions, also for the 60-minute file. On a mechanical disk the bytes read matter most;
that was not measured.

## Limits

- `sync_track_file` is unchanged except for WAV and AIFF: its callers replace files that are on the air, and each needs its own move to guarded publication.
- A WAV or AIFF with 32-bit or floating-point samples, or more than two channels, is no longer converted. It is imported, and its analysis fails with the reason.
- Taking Ready to Air away does not remove a Track from an hour that is already built: it can still be played there. A hold in Media Review does keep it from a deck.
- The rule for replaced audio works where `import_songs` noticed the replacement. A new file path entered in Admin keeps its own earlier rule (a
  warning), and recurring deliveries and `sync_track_file` keep theirs.
- An automatic refresh is skipped if the Track is on a deck at that moment. The next import, or *Refresh Waveform*, renews the waveform.
- `sync_track_file` analyzes FLAC and MP3 without the analyzer's lock, as before.
- `fix_unknown_artists` writes names into FLAC and MP3 files in place, as before. The waveform's record of the file is outdated then; a refresh or an
  import renews it.
- The original WAV of a conversion stays with its Track until an operator deletes them. Playlists keep naming the original.
- A refresh needs the playout engine's state to be sure that no deck has the Track. While the engine is down, refreshes wait.
- Registration needs a scan of this release; older reports have no file identities.
- The year in a FLAC is read from `YEAR`, not `DATE`, in every import. The preview lets the operator correct it.
- A sign-in that expires is recognized for the scan status, the findings and the actions of the first tab. The other two tabs say that the list is unavailable.
- Not tested: a station's real Library, a mechanical disk, a real power cut, and a real sign-in service in front of the application (its redirect was simulated).

## Installing, when it is released

Expected plan: **Gunicorn restart only**, two additive migrations (`library.0122_waveform_refresh`: three columns, with database defaults or empty;
`library.0123_registration_source`: a choice, no change of the database), no new package, no protected updater change, no recovery payload refresh, no
manual step. The engine and the encoders reach the changed modules only through functions they never call, and rows they might write have the new
columns' defaults. The recorder registers finished recordings with `sync_track_file`, which is unchanged; its new imports load beside the older models of a process that keeps running.

**Going back:** the previous release's code ignores the new columns. It would take an unfinished single refresh for a complete analysis, and an open
bulk refresh for a census. Cancel an open bulk refresh and let single ones finish first.

## Later: Bidirectional Metadata Synchronization (3.11)

A fourth tab that compares the tags in the files with the database, field by field, and corrects either side, one Track or many, optionally for
one Category. **Not implemented here.** What it can use:

| Needed | Exists |
|---|---|
| reading tags of every supported format, with the station's rules for missing ones | `import_songs.parse_tags`, `related_artists.resolve_fallback_metadata` |
| writing tags | `tag_edits.write_tags` |
| keeping waveform, approval and cue points after tags were written | `tag_edits.Edit`: one decode, bound to the new file only if the audio is the same. It is sized for one waiting operator; many need the background analyzer |
| database changes for many Tracks, with preview, token and per-Track answer | `track_bulk_edit` |
| preview of many files with editable fields and an answer for each | the registration panel and `library_registration` |
| collecting per file in a scan, reading only what changed | `integrity_evidence.collect`, whose key is the file's whole status |
| a bounded, resumable background run over many files | `integrity_census`, with a third kind |

Open questions for its design: which side is right when both changed, `DATE` against `YEAR`, several artists in one field, and that writing tags changes the file and
therefore every record that names it.
