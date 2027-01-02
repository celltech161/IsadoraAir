# r0199 engineering: maintenance, and the end of 2.8-A

Based on r0198 (`fec6808a`). Station procedures: [ACCEPTANCE_KOGR.md](ACCEPTANCE_KOGR.md), [ACCEPTANCE_WRJE.md](ACCEPTANCE_WRJE.md).

| | Milestone | For operators | Code |
|---|---|---|---|
| A | 1.31 Encoder status and gap diagnostics | [audio-gap-diagnostics.md](../../audio-gap-diagnostics.md) | `encoders/services/encoder_manager.py`, `lkg.py` |
| B | 3.11 ISRC | [ISRC.md](../../ISRC.md) | `library/services/isrc.py`, every import path, `backfill_isrc` |
| C | 3.31 Mixer controls | [MIXER_CONTROLS.md](../../MIXER_CONTROLS.md) | `hardware/devices.py`, `admin.py` |
| D | 2.8 Hour-log warnings | [HOUR_LOG_WARNINGS.md](../../HOUR_LOG_WARNINGS.md) | `selection_warnings.py`, `SelectionDiagnostics` in `log_builder.py` |
| E | 3.11 Bitrate in Track Detail | | `library/services/bitrate.py` |
| F | 2.8-A Weight 2 is the default | [ROTATION_WEIGHTS.md](../../ROTATION_WEIGHTS.md) | `Track.rotation_weight`, `0127` |
| G1 | 2.8-A *Wt.* and *New* in Coming Up | [QUEUE_SWAP.md](../../QUEUE_SWAP.md) | `LogItem.new_music_selection`, `0128` |
| G2 | 2.8-A Hybrid promotion | [ROTATION_WEIGHTS.md](../../ROTATION_WEIGHTS.md) | `rotation_policy.py`, `new_music_report.py`, `0129` |

## What was wrong, and what was decided

**A.** Liquidsoap's `file.write(atomic=true)` stages every file as `atomic.write` in the temporary folder. The minute heartbeat and the gap diagnostics used the
same folder, so they spoiled each other's file, and a recurrent task ends at its first uncaught error. Now: one writer and one staged name with the process number for
each file; errors are caught, logged once per trouble, tried again each second, and the recovery is logged. While writing fails the file grows old, so Monitoring
says Unknown. The silence callbacks and the startup check wrote the status file as well, each from its own task; now they only
state what they found, and the one task writes. The now-playing reader only reads, and a failed read does not end it. Last-known-good scripts of earlier releases are repaired when
they are launched, and remove their own temporary file when a write fails. The audio graph, encoders and capture input are unchanged, and the rule of r0194 holds: nothing beside the audio thread asks a source for audio.

**B.** One reader for ID3 `TSRC`, Vorbis, MP4 and Apple `xid` (only the form that names an ISRC). A file's code fills an empty one. A different code on the same recording is
reported and the Track's kept. Under a Track whose *audio* is proven to have been replaced, the former recording's code does not stay; without proof it stays, and the operator is told. Parts of a split get none.
`backfill_isrc` is a preview unless `--apply` is given; `--overwrite` is gone. The update does not run it.

**C.** What a control can do comes from its capabilities, never its name, and only a control that the card confirms as writable is ever written. Each written control is read back and only the card's value is stored, so a refused change can be tried again.
Through r0198 the first save of a page also wrote every control of the card; now only changed ones.

**D.** Diagnostics only: the decisions, thresholds and the moment of a warning are the same. Details are stored with the event. There is no "optional" mark for slots, so the event says
what is the case and never that it is intended.

**E.** Read from the file's header when the page is opened, never for lists. Average, constant, lossless and uncompressed are told apart.

**F.** The default only. No Track is changed by the update, and no normalization is in it. The Library's bulk edit can do it (1,000 Tracks at a time, with preview and audit).
A utility with an export of the former weights is not part of the release.

**G1.** The method is stored when the slot is filled, with the Track it was said of; it is shown only while that Track is in the slot. Swap, web request, insert, fixed slot, refill and replay
have none. Old logs stay blank. A process of r0198 that swaps a Track does not know the fields; the stored Track number then no longer fits, and nothing is shown.

**G2.** No second budget and no change in the log builder: it has always asked first who is owed a slot and then who is preferred. In Hybrid both questions have an answer. The
three other modes answer as before. Nobody is switched to Hybrid. If it is chosen while a process of r0198 still runs, that process promotes nobody until its restart.

## Update plan

* Restarts: Gunicorn, the audio engine **and the encoders**. The engine builds the hours (D, F, G); A needs the encoders.
* Migrations: `0127`, `0128`, `0129`. None touches a row; `0127` and `0129` issue no SQL.
* **A deviation from the expected plan: `0127` needs a migration authorization.** The Update Center calls a changed field default *manual*. That is right in general, and the
  classifier was not changed. The release therefore needs the reviewed authorization in a commit of its own, as in r0196. With it, nothing is asked of the operator.
* No dependency, protected updater, signing, recovery payload or unit change.

## Measurements

**Encoder telemetry (A).** With very dense writes for 120 s, r0198's heartbeat ended after one update; r0199 made all 120, without an uncaught error.

| | r0199 |
|---|---|
| One day of writes: 346,213 diagnostic and 1,664 status files, in 21 minutes | no failed write, no uncaught error |
| 50,091 status files read meanwhile | none damaged, the oldest 0.78 s old at an interval of 0.72 s |
| Decoded HD and SD streams against the source: 604 s with diagnostics on, 305 s with captures running | no skip, repeat or damaged block |
| CPU of the encoder process with diagnostics on / off | 2.6% / 2.1% (r0198 with them on: 2.6%) |
| Liquidsoap overruns | 0 |

**Log building (D, F, G).** With the same random numbers, r0198 and r0199 chose the same Tracks with the same number of queries in all 120 hours tried, in the three existing
modes. Timing at 190 and at 50,000 Tracks (CPU time of one hour's build) shows no cost that stands out from the noise:

| CPU ms per hour | Off | Weighted | Targeted | Hybrid |
|---|---|---|---|---|
| 190 Tracks, r0198 | 206 ± 11 | 235 ± 11 | 220 ± 10 | |
| 190 Tracks, r0199 | 221 ± 13 | 250 ± 16 | 240 ± 12 | 214 ± 11 |
| 50,000 Tracks, r0198 | 3235 ± 479 | 3490 ± 652 | 2477 ± 410 | |
| 50,000 Tracks, r0199 | 1532 ± 252 | 2692 ± 460 | 1356 ± 154 | 1894 ± 355 |

The lower figures at 50,000 are the state of the machine, not a gain of r0199.

**Promotion over 90 days (G2).** The data and seeds of r0198, three runs each. Weighted and targeted give exactly the results of r0198.

| | Weighted | Targeted | Hybrid |
|---|---|---|---|
| First play within 7 days | 35.5% | 63.9% | 63.7% |
| First play within 30 days | 81.5% | 95.1% | 94.9% |
| Three plays in 30 days | 7.0% | 54.3% | 54.5% |
| New music's share of the plays | 2.77% | 4.70% | 4.83% |
| Different Tracks aired | 14,983 | 14,753 | 14,768 |
| Library covered | 49.6% | 49.3% | 49.4% |
| Plays of a new Track in 30 days, small category | 35.2 | 15.4 | 34.6 |

In a large Library Hybrid is close to targeted. In a small category it goes on preferring a Track that has reached its target, and comes close to weighted.

## Tests

Every affected suite ran on `d1a8f1e3`; the commits after it change tests, text and one style rule, and their files were run again.

| Group | Tests | Result |
|---|---|---|
| Encoders, monitoring, hardware | 1,454 | 21 errors, all also on r0198 |
| New features, rotation, web requests, Active Messages, voice tracks | 2,000 | 2 failures, 92 errors, all also on r0198 |
| Library, queue, hour refill | 2,102 | pass |
| Engine, Aircheck, analysis | 1,655 | 7 failures, 4 errors: 3 and 4 also on r0198; 1 older test corrected; 3 engine tests, see below |
| Browser | 449 | 3 failures, 1 error: 1 also on r0198; 3 tests corrected |
| Release contracts | 435 | pass |
| The code of r0198 on the database of r0199 | 412 | 1 failure, 46 errors, all also on r0198 with its own database |

Each file with a failure was run on r0198 and compared by test name. What fails on both is the test environment (no browser in the ordinary lane, no service manager, the database state
after migration tests, an empty fixture, a raised `nice`) or a list in an older test that later releases had outgrown.

* Corrected tests: two lists of fields (Coming Up, File Info), one wording in *New Music Performance*, and the new Hybrid browser test, which enrolled a Track twice.
* Three engine tests (`GatedSeekRejectionTests`, `GatedSeekSuccessTests`, `ReloadAudioOutputCommandDispatchTests`) failed once in the long run. Their two files then passed twice, 101 tests each time.
  Two of the three have failed in the same way on earlier releases; the third, a position 0.44 s off, had not been seen before. The engine's only change here is two display fields.
* `TrackDetailBrowserTests.test_the_cards` reads the details before they have loaded: it failed in 2 of 3 repeats on r0198 and in 1 of 3 on r0199. `test_the_cue_points_card` timed out once and passed in
  the three repeats.
* Django's system check and the migration drift check are clean.
* Each confirmed defect has a test that fails on r0198; that of A was reproduced with Liquidsoap itself.

## Corrections after the engineering review

The review of `9ce20a10` found three faults. Each has tests that fail on that commit and pass now.

| | Fault on `9ce20a10` | Now |
|---|---|---|
| ISRC | Without evidence about the earlier audio, a file counted as another recording and the Track lost its code. The code was settled without the path lock, for whatever file was there by then. A value was cut to 80 characters before it was judged, so a valid code followed by spaces and other text passed. | [ISRC.md](../../ISRC.md): given up only on proof; settled under the path lock and row lock for the file that was read; judged whole |
| Mixer | A control without access information counted as writable, and so did every control of a card that did not list its access. A page without a signature, or a card that could not be identified, was written. | [MIXER_CONTROLS.md](../../MIXER_CONTROLS.md): only confirmed controls of an identified card |
| Saved scripts | After a complete write, a failed rename left the temporary file, each time under a new name. | The writer removes its own file |

**Negative controls for the ISRC:** no waveform, a waveform of another decoder, a replacement that was not analyzed, audio that does not decode, a code entered or removed during the sync, an edit
that is being saved at that moment, a newer delivery, a moved or deleted Track, a path that stays locked. **For the mixer:** no access list, an empty one, one without the control, entries that
disagree, an inactive control, an unreadable card list, a missing card, another card under the same number before or during the save, a control that became read-only, no signature.

**Saved scripts** were tested on `encoders/tests/data/r0198_airtap.liq`, which the code of `fec6808a` rendered. In a separate lab run with both encoders, renames failed for 20 seconds: the repair of
`9ce20a10` left 80 files and never removed them, the present one none. In both runs the two streams, decoded, had no skip and no repeat.

### Index of test evidence

| Kind | Where | Seen |
|---|---|---|
| Baseline failures | 123 tests: Active Messages playout and retention, voice track enforcement and production media, two lists in older tests (`test_vt_b7`, `test_release_b`), sound hardware readiness and sample rates (17), the validation service, ordinary-lane deletion browser tests (4), a manual Aircheck reference, one standalone AGC test, reconciliation launch priority | the same names fail on r0198 |
| Corrected before the review | `test_console_log_display`, `test_track_detail_browser` (File Info), `test_rotation_pages_browser`, `test_r0199_browser` | expectation or the new test itself |
| Intermittent, engine | `GatedSeekRejectionTests.test_resume_seek_rejection_replaces_generation_and_stays_unpaused`, `GatedSeekSuccessTests.test_second_request_while_one_is_in_flight_is_dropped_not_applied`, `ReloadAudioOutputCommandDispatchTests.test_reload_audio_output_caches_agc_before_identity_device_swap` | once in the long run, then passed twice |
| Intermittent, browser | `TrackDetailBrowserTests.test_the_cards`; `test_the_cue_points_card` | 2 of 3 on r0198 and 1 of 3 on r0199; one timeout, then passed three times |
| Expectation replaced in the corrections | `test_without_the_access_list_every_control_is_left_to_the_card`, `test_a_file_that_cannot_be_analyzed_does_not_keep_it_either` | they demanded the faults above |
| Fixture corrected in the corrections | two tests in `test_config_audit_admin`, one in `test_audio_output_recovery_reload_signal` | they built the mixer form by hand, without access information and card signature, which is now refused; what they assert is unchanged |

### Runs of the corrections

| Group | Tests | Result |
|---|---|---|
| Encoders and hardware, with the r0146 contract | 824 | 17 errors, all also on r0198 (3 skipped) |
| ISRC, import, sync, guarded publication, source identity, integrity, conversion, deletion | 854 | pass |
| Release contracts, r0125 to r0198 | 342 | pass (3 skipped) |

The second and third group ran on `aed6f06c`; the one commit after it that is not text changes three test files of the first group, which ran on that commit. The first run of the first group had
shown the three fixtures above. Django's system check and the migration drift check are clean. The browser and engine suites were not repeated: the corrections do not touch their code.

## Limits

* A was measured with the station's Liquidsoap build, a test signal and a file-backed input, without a sound card. Whether the heartbeat lasts for days with diagnostics on is for the station
  to show; diagnostics stay off until the operator turns them on.
* C was tried with recorded inventories, a simulated `amixer` and the real `amixer` on a simulated card. **No Scarlett Solo was at hand**, and none of its real inventory; its controls are modelled on the reported ones.
  A control with both a level and a switch still offers only its level.
* B cannot say whether a valid code belongs to the recording. Files without tags need the online lookup, which is a separate feature.
* Tracks that came in with the former default of 3 count half as much again as new ones until they are leveled.
* Hybrid differs little from targeted exposure where slots are scarce: see the simulation.

## Found, not changed

* In weighted mode, *New Music Performance* says *Window over* when the target period ends before the window does, although the preference goes on (r0198).
* On a phone, *Wt.* and *New* in Coming Up are reached by scrolling the list sideways, like the other columns beyond the title.
* `hardware.tests`: 16 tests fail in this environment in the same way on r0198.
