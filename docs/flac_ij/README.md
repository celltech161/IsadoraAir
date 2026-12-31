# FLAC-I and FLAC-J: engineering summary

Baseline r0194 (`8fa40891`). [AUDIT.md](AUDIT.md) is the entry-point matrix, [INTEGRITY_EVIDENCE.md](../INTEGRITY_EVIDENCE.md) the description for operators
with the measurements.

## Commits

| Part | What |
|---|---|
| Diagnostics | the audio-gap analysis no longer calls ordinary encoder blocks notable. Reporting only |
| FLAC-I audit | the matrix |
| FLAC-I | `import_songs` and `sync_track_file` ask for the integrity check of an existing Track's damaged file |
| FLAC-J scan | evidence rows beside the reconciliation report; FLAC mismatches in Media review |
| FLAC-J census | the census in the background analyzer; one additive table |
| FLAC-J page | *Integrity evidence* in Library Reconciliation; tests; measurements |
| Correction B1 | a decode that a command saw fail is not hidden by an earlier clean answer, and not lost if the check that follows fails |
| Correction B2 | a FLAC discrepancy stays in Media review until newer evidence settles it; checksum and length are judged independently |
| Correction B3 | the census looks again immediately before it opens a file, needs both low priorities, and stores no answer for another file |

Unchanged: admission of deliveries and imports, what a hold does, incomplete last MP3 frames, repair and replacement, cue points, Ready to Air,
scheduling, playout.

## Decisions for the reviewer

1. **One new table.** A census needs a place, an allowance and a scope that survive the analyzer's end. Its results are not in it.
2. **The evidence rows are a file beside the scan's report**, not a table: they are derived, and the scan writes them.
3. **A census asks for no confirmation beyond its button.** It is limited to 200 files and 60 minutes unless changed, and changes nothing but
   stored answers.
4. **A census finding puts a Track into Media review**, as every integrity check does. After the first large census that list can grow considerably.
   Nothing else follows from it.
5. **`integrity_evidence` joins the register of modules that read range-verified results** (`test_range_analysis`). It shows them, always
   apart from *Whole file verified*, and passes them to nothing that needs a strict identity.
6. The reconciliation scan now also reads the waveform files. The first scan is longer; `--max-evidence-seconds` limits it.

## Limits

- A byte that changes while size and times stay the same is found only by `--all-evidence` (waveforms) or by a new census after a change of rules
  or decoder (media).
- The waveform part of the list is as old as the last scan, and nothing schedules a scan.
- Audio that a producer cut before it reached the station leaves no trace that a check could find.
- WAV, AIFF, Ogg and raw AAC have no completeness check: *Format not assessed*. M4A is checked for missing bytes.
- An update can only be seen up to the moment a file is opened. One that begins an instant later waits for that file, as for any analyzer work.
- FLAC findings that only an earlier scan had seen are in the evidence file alone; whoever deletes that file, or a release that changes its rules, forgets them.
- `request_after_failure` (background analyses) still compares files without the change time. The failed analysis itself stays in Media review, so nothing is hidden.
- A census is one file at a time. At a station with a slow processor and disk, a whole Library takes many evenings; that is intended.

## Installing, when it is released

Expected plan: **Gunicorn restart only**, one additive migration (`library.0121_integrity_census`), no new package, no protected updater change, no
recovery payload refresh, no manual step. The engine, the encoders and the monitoring keep running: none of them reaches the changed code
except the model definitions, which only gained a table. The analyzer is held and released by the updater; its next run has the new code.

### Acceptance at a station

After the update, as an operator who may manage Tracks. Allow half an hour. Choose a quiet time for steps 2 and 5.

1. **Program:** playing without interruption; the engine was not restarted.
2. **Library Reconciliation, Run reconciliation.** It finishes, and says when. Listen meanwhile: no effect on the program. Record the duration.
3. **Integrity evidence** shows about as many Tracks as the Library has. Record the numbers of *Current*, *Outdated* and *Unknown*. Many *Older waveform* Tracks
   are expected where a Library was analyzed long ago; they are no sign of damage.
4. Choose *FLAC checksum does not match* and one other finding. Open *Review* on one Track: it plays, and its answers agree with its Track page.
   Decide nothing for the sake of the test.
5. **Census:** filter to one small Category, set 5 files and 10 minutes, start. The progress moves after other analyzer work. *Pause*, then *Continue*.
   At the end the five Tracks are *Checked as it is now*. Ready to Air, cue points and holds of these Tracks are unchanged. Listen meanwhile.
6. Start the same census again: it is finished within a minute, with *from before* equal to the number of Tracks.
7. Import one ordinary file. Its analysis is not delayed by the census.
8. The next nightly backup succeeds.

**No census of the whole Library is part of the acceptance.** Later: Category by Category, at night, beginning with 200 files. At a station with a
mechanical disk watch the first one: if the program or the pages suffer, press *Pause* and report it.

**Going back:** the previous release's code ignores the table and the file. An open census simply does not go on.

## Remaining in Tier 1, in this order

| Next | Why there |
|---|---|
| 1. **FLAC-G:** refresh waveform without new cue points, approval or Ready to Air | the evidence list names its candidates now. Uses the "analysis without cue points" step of the repair. Needs its own review of marker authority and active decks |
| 2. **R9:** one admission for command-line imports | removes the second decode of `import_songs`, accepts verified ranges, and refreshes the analysis of replaced good files. Shared need: an analysis job that takes over an identity already measured for the same file status |
| 3. **R8:** WAV to FLAC | uses R9's hand-over; closes *ready before analysis* in `fix_unknown_artists` |
| 4. **Retirement of the legacy backend** | only when *Older waveform* and *Waveform names no verified audio* are at or near zero at every station, after FLAC-G |

Interfaces they share: `media_integrity.inspect`, `integrity_checks.record` and `request_after_refusal`, `analysis_jobs`, `upload_history`, and the conditions
of `integrity_evidence`.
