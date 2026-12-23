# Cue Out Phase B: engineering handoff

Detection, configuration and marker integration. **No playout change.** Baseline r0174 (`0c25b07`), on the accepted Phase A
investigation (`8a53201`). Operation and rules: [CUE_OUT.md](../CUE_OUT.md).

> **Correction after the independent review (B1).** An analysis that found exactly the position a Track already had left the
> old record when the audio had been replaced outside the guarded publisher, or when an operator had set and then unlocked
> that position. Both now become automatic for the current audio (`cue_markers.restates_cue_out`), and a waiting job is not
> counted as answered until then. Repeating a calculation on the same audio still changes nothing. The accepted commits
> were carried onto r0175 unchanged; hashes below are those of the reviewed branch.

## What changed

| File | Change |
|---|---|
| `library/services/cue_out.py` (new) | tail scan, stored table, proposal, settings |
| `library/services/stereo_analysis.py`, `audio_identity.py` | the scan watches the native PCM of both D4-P decoding strategies |
| `library/management/commands/analyze_tracks.py`, `library/services/media_publication.py` | the table goes into the waveform cache; the proposal goes to the marker authority |
| `library/services/cue_markers.py` | rules for automatic and locked-empty Cue Out |
| `library/services/analysis_jobs.py`, `analysis_worker.py` | settings and detector version in the job; when a request counts as answered |
| `library/models.py`, migration `0113_automatic_cue_out`, `library/admin.py` | two global and two category settings |
| `library/views.py`, `track_detail.html`, `categories.html` | settings, state, Lock to end, recalculation |
| `updatecenter/tests/test_r0163/64/66/72/73_release.py` | name 0113 as a later migration, as for each earlier one |

Not touched: engine, scheduler, log builder, hour refill, protected updater, systemd units, watcher, timer, dependencies,
static files. No code outside Track Detail, admin and the marker authority reads `cue_out_seconds`.

## Migration

`library.0113_automatic_cue_out`: four `AddField`, all classified **additive** by the protected probe, no data step. Off is the
default. The two category columns are nullable; the two on the single Analysis Configuration row have a literal default. A
service that still runs r0174 code never inserts into that table once the row exists (it does at KOGR), so it can work on
the new schema.

## Publication paths

Every path takes its Cue Out from `analyze_one_track` or the guarded publisher. No caller had to change, and neither did
OGRemote or syndicated-ingest.

| Path | Route | Cue Out |
|---|---|---|
| Weather, AMBER, iWeather | `media_publication.publish` | measured on the published audio; a failure restores marker and cache |
| Syndicated shows, OGRemote, Urgent PA | `sync_track_file` command or `publish_media` | same |
| MITD, guarded | `media_publication.publish` | same |
| `prep_mitd_show` | clears its markers, then background analysis | empty until analyzed; "plays to end" kept |
| Road conditions | `analyze_one_track(media_replaced=True)` | measured |
| Announcements, dedications | `analyze_one_track`, then the speech marker reset | the reset supplies none, so the finding is removed: speech airs whole, as its Next Start does |
| Spoken delivery | its own exact-grant writer | always empty, as before |
| Active Messages | `sync_track_file(ready2air=False)` in the worker | measured after that worker restarts |
| Aircheck registration | `sync_track_file(immutable_path=True)` in the recorder | measured after the recorder restarts |
| Library, Contributor, CD and CLI imports; Reanalyze; category reset | background jobs | measured |
| `fix_unknown_artists` WAV/AIFF conversion | `copy_for_equivalent_media` | copied only when the audio is proven the same; "plays to end" always |

## Qualification

**Tests**, all in the isolated runner (disposable database and media):

| Group | Tests | Result |
|---|---|---|
| New: detector, formats, settings, markers, publication, Repick, jobs, mixed versions | 47 | pass |
| New: Track Detail and Categories in a real browser | 3 | pass |
| Affected suites in total, the above included | 4,352 | 303 fail, all inherited |

Inherited: 215 Active Messages and 73 Spoken/Produced Content failures (sandbox limits) are the same tests, by name, that fail
on untouched r0174 in the same run layout. The other 15 (Aircheck 8, Monitoring 4, Library 2, r0167 contract 1) are in the
recorded r0172/r0173 runs. System check and migration drift check are clean. The complete repository suite was not run.

**Real KOGR files, read-only.** 323 comparisons on 319 files from the Phase A selection (all up to 700 s, all formats), on
the final code: waveform, envelope, duration and audio identity identical to r0174 in all. The tail table equals the Phase A
measurement except for two weather announcements that the station republished in between; for those it equals an independent
brute-force search of the decoded audio.

**Cost against r0174**, one process per analysis, alternating, median of 5 (3 for long files), on KOGR in normal operation:

| File | Length | r0174 | Phase B |
|---|---|---|---|
| Chillout 5421 | 21 s | 0.153 s | 0.155 s |
| 70's Rock 885 | 14 s | 0.259 s | 0.268 s |
| 10's Rock 1169 | 261 s | 0.774 s | 0.781 s |
| 80's Rock 22568 | 293 s | 0.747 s | 0.802 s |
| Vinyl 37911 | 27 min | 1.82 s | 1.91 s |
| MITD 35654 | 55 min | 3.36 s | 3.71 s |
| generated: noise, never above -70 dBFS | 55 min | 3.84 s | 4.19 s |
| generated: noise around -50 dBFS | 55 min | 3.97 s | 4.16 s |
| generated: 54 min of silence after 1 min | 55 min | 3.69 s | 4.08 s |

Peak memory rises by about 1 to 3 MB. The quiet recording first took **11.5 s**: the Phase A scan searched every quiet chunk.
It now keeps only the chunks that can still matter (at most 52) and searches them once at the end. Rows for 885, 1169, 37911
and the last two generated files were measured before that change, which leaves less work, not more.

## Changed marker expectations

No existing test expectation had to change. New behavior that a reviewer should know:

1. A Cue Out from before cue-point protection (unknown provenance) is now marked for **review** when the audio is replaced.
   Other markers without provenance keep their earlier treatment. KOGR has no Track with a Cue Out today.
2. An analysis may clear a marker, but only an automatic Cue Out.
3. Lock and Unlock now work on an empty Cue Out.
4. A Cue Out an operator typed and then unlocked is not cleared by "none found" or Off, but a found position replaces it.

## Limitations

- -90 dBFS still depends on the operator's listening test. It is only the default of a feature that is off.
- **Existing Tracks need a reanalysis** before Repick can give them a Cue Out. Nothing requests one automatically.
- **Save Changes on Track Detail also writes the file's tags** (as in r0174), after which the saved analysis no longer counts
  as verified and Reset Cue Points needs a Reanalyze first. The Cue Out hint says so.
- After giving way to a later cue point, an automatic Cue Out returns only with the next recalculation.
- A locked Cue Out before a newly detected Next Start still makes a reanalysis of the *same* audio refuse its markers (r0174).
- More than two channels, several audio streams and the legacy backend get no automatic Cue Out.

## Expected release

- One additive migration, `library.0113`.
- Restart **Gunicorn** (always) and the **Active Message worker**. Without its restart the worker keeps running consistent
  r0174 code: messages are published as before, without the tail measurement.
- **Manual Aircheck**: by hand when idle, as for r0174. Until then its recordings have no tail measurement.
- No engine, Monitoring, RBDS or encoder restart. Nothing is installed by hand. Command-line producers and the analyzer
  start fresh each time.

## Proposed production qualification

With the feature Off, at both stations: reanalyze one song; its waveform, Cue In and Next Start do not move and Cue Out stays
empty. Then, at KOGR first:

1. Set **one** music category to Below threshold in Categories. No cue point moves.
2. Reanalyze three or four of its Tracks from the Phase A audition list. Cue Out appears as Auto; listen around it.
3. Change the category's threshold and use Update Cue Points: values move without a new analysis, and Tracks not yet
   reanalyzed are counted as needing it.
4. On one Track: Lock to end, Reset Cue Points (stays empty), unlock, Reset (returns).
5. Move Next Start behind an automatic Cue Out and save: accepted, and Cue Out moves with it.
6. Play one of these Tracks on air: it still plays to the end of its file.
7. Let one natural Weather or syndicated delivery and one Active Message pass normally.

No bulk reanalysis is needed for this phase.
