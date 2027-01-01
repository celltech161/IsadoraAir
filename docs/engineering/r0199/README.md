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
they are launched. The audio graph, encoders and capture input are unchanged, and the rule of r0194 holds: nothing beside the audio thread asks a source for audio.

**B.** One reader for ID3 `TSRC`, Vorbis, MP4 and Apple `xid` (only the form that names an ISRC). A file's code fills an empty one. A different code on the same recording is
reported and the Track's kept. Under a Track whose *audio* was replaced, the former recording's code does not stay. Parts of a split get none.
`backfill_isrc` is a preview unless `--apply` is given; `--overwrite` is gone. The update does not run it.

**C.** What a control can do comes from its capabilities, never its name. Each written control is read back and only the card's value is stored, so a refused change can be tried again.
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

MEASUREMENTS

## Tests

TESTS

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
* `hardware.tests`: 16 tests fail in this environment in the same way on r0198.
