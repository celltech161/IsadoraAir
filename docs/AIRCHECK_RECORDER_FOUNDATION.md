# Aircheck recorder foundation (2.1-B, Release A)

Engineering contract for the recorder primitives that program recording will
use, and for the maximum recording duration. Release A adds no scheduler:
nothing in it starts a recording by itself. The station runbook is
[MANUAL_AIRCHECK.md](MANUAL_AIRCHECK.md).

Unchanged: one open recording intent, one capture reader, one active encoder
session, continuation, staging, publication and Library registration. Playout
is not touched.

## Product requirements

This is a broadcast recorder, not an editing system.

* Capturing the whole intended program comes before exact boundaries. Extra audio
  is acceptable; missing intended audio is not. Pre-roll and post-roll exist to
  give an editor that margin.
* The maximum duration protects resources against a runaway recording. A short,
  bounded overrun is acceptable.
* A timestamp is either supported by evidence or reported as unknown. Uncertain
  times are not reconstructed.
* Simple behaviour is preferred over handling rare timing combinations.

None of this permits unbounded recording, dropped or duplicated audio within a
recording, false timestamp certainty, unauthorized operations or weaker storage
protection. Release review judges operational consequences against these
requirements; a minor timing deviation alone does not block a release.

## Scheduler commands

The scheduler is a separate authority, `scheduler:<occurrence UUID>`, stored as
the recording's authority and in each command receipt. It uses the existing
signed Unix-socket path (`protocol.signed_command`, 30-second signature age,
1024-byte request). No HTTP view creates a scheduler command, and only the
station account with the application's secret key can sign one.

* Start and Stop only. No Cancel.
* It may stop a recording the scheduler opened, never one a user opened
  (`scheduler_cannot_stop_manual_recording`).
* Only the scheduler may send a `placement` object. A user command that carries
  one is rejected.

| Field | Actions | Value |
|---|---|---|
| `at_utc_ns` | Start, Stop | Requested instant, integer UTC nanoseconds. Omitted means "now". |
| `generation` | Start, Stop | Expected capture generation (UUID). A mismatch is refused. |
| `pre_roll` | Start | 0 to 15 s, this recording only. |
| `post_roll` | Start, Stop | 0 to 15 s, this recording or this Stop only. |
| `hold_back` | Start | `true` holds audio 3 s before encoding. |
| `name` | Start | File name prefix, `[A-Za-z0-9][A-Za-z0-9._-]{0,86}`; the recording ID is appended. |

The placement is inside the signature and is stored with the receipt. Reusing a
command ID with any different action, target, actor or field raises a command
conflict, both from the in-memory cache and from the database after a restart.
An identical replay returns the stored reply. A refusal is also a stored reply,
so a retry after a refusal needs a new command ID.

## Placement and its evidence

Every capture read carries an anchor: sample index, hardware monotonic time and
the wall-minus-monotonic offset at that read. A requested instant is projected
with the anchors recorded about that stretch of audio, not with the newest
offset. The recorder applies **no station latency correction**: a caller that
knows the engine-to-capture delay adds it to `at_utc_ns`.

A command is refused, with the reason in its receipt, when the instant cannot be
placed. It never falls back to "now".

The requested instant and its 60 s / 25 h range are judged against the command's
arrival. Whether the capture evidence is current is judged against the clock at
the moment of placement. A Start is placed twice, before and after its staging is
prepared; the second placement revalidates the generation, the retained PCM and
the clock evidence. Capture advancing meanwhile is accepted. Audio that left the
ring meanwhile is reported as a shortfall, as for any old instant. A refusal at
the second placement removes the empty reservation. Only the exact directory
still holding that Start's empty source is removed; anything else is left for the
orphan inventory.

| Refusal | Meaning |
|---|---|
| `capture_generation_changed` | Capture restarted, or the stated generation is not current. |
| `capture_geometry_unknown`, `capture_timestamp_unavailable` | No period size or no usable timestamps. |
| `capture_timestamp_stale` | The newest anchor is older than three periods. |
| `capture_timestamp_gap`, `capture_timestamp_inconsistent` | No anchor close enough, or neighbours disagree by more than one period. |
| `capture_clock_step_unsettled` | The wall clock moved (over 50 ms) since the newest read. |
| `capture_clock_stepped_backward` | A backward step inside the ring: one instant could name two pieces of audio. |
| `capture_clock_step` | The instant falls in a forward-step jump. |
| `placement_start_in_future` | A Start more than three periods ahead. |
| `placement_timestamp_out_of_range` | More than 60 s ahead or 25 h old. |

Accepted but not exact is reported, never hidden. The results are in the leg's
manifest (`start_boundary`, `first_sample_utc_ns`, `span`) and result:

| Field | Meaning |
|---|---|
| `start_placement`, `stop_placement` | Method, requested instant and sample, chosen sample, `extrapolated`, clock steps. |
| `start_outcome` | `placed`, `shortfall`, `unconfirmed`, `clock_stepped`; `null` for a manual Start. |
| `start_shortfall_frames` | Requested audio older than the ring. |
| `stop_outcome` | `placed`, `overrun`, `shortfall`, `unconfirmed`, `clock_stepped`; `null` for a manual Stop. |
| `stop_overrun_frames` | Audio already given to the encoder past the requested end. It cannot be cut. |
| `stop_shortfall_frames` | Requested audio that never arrived. |
| `first_sample_utc_ns`, `end_sample_utc_ns` | Capture wall time of the actual ends, or `null`. |
| `first_sample_utc`, `end_sample_utc` | The evidence for them: `status`, `reason`, `sample` and the anchor used. |

An end is dated by the anchors recorded about that sample, so a later clock step
does not move an earlier endpoint. `status` is `witnessed`, `ambiguous`
(`capture_clock_step`: the clock moved between the two neighbouring reads, or
between two reads that reported the same hardware position;
`capture_timestamp_inconsistent`) or `unavailable`
(`capture_timestamp_unavailable`; `capture_timestamp_gap`: no anchor within three
periods). Only `witnessed` carries a time. The audio and the sample numbers are
exact in all three cases. Requested instants stay in `stop_placement`.

`extrapolated` means the instant is older than every retained anchor. The
shortfall is then an estimate, and a clock step before the ring cannot be seen.

A future Stop (up to 60 s) ends the intent when it is accepted and cuts when the
sample arrives; it cannot be amended afterwards. A Stop before the Start is
clamped to the Start.

`status` over the socket reports `ring` (generation, retained frames, bytes,
earliest and latest capture time, anchor residuals), `hold_back`
(`earliest_exact_stop_utc_ns`), `queued_frames` and `duration_limit`.
`Recorder.probe_start()` answers "can this instant still be started, and for how
long?" inside the recorder process; it has no socket command in this release.

## Accepted Stop evidence

Once a Stop or Cancel is accepted, its command ID, request, cancellation witness
and endpoint are the recording's. A later command for a recording that is no
longer open is refused with `manual_recording_is_not_active` before anything is
written or cut, and gets only its own receipt. Replaying the accepted command
returns its stored reply; reusing its ID differently is a command conflict. A
command names itself in the evidence of a draining leg only once accepted. If the
database cannot be read, a user's Stop still ends the audio, as before.

## Ring, hold-back and memory

The ring keeps the last 120 s of native PCM in memory: stereo S16_LE, 4 bytes a
frame. Nothing is encoded to disk while idle. Manual pre-roll still keeps only
the configured 0 to 15 s.

| | 44.1 kHz | 48 kHz |
|---|---|---|
| Ring payload (120 s) | 21,168,000 B | 23,040,000 B |
| Longest session queue (158 s) | 27,871,200 B | 30,336,000 B |
| Ceiling, ring plus queue (278 s) | 49,039,200 B | 53,376,000 B |

The queue is: up to 120 s of replayed ring audio, plus 5 s encoder startup
allowance, 3 s hold-back and a catch-up allowance of a quarter of the replay
(30 s at most). Beyond that the recording fails with `capture_queue_overflow`.
Queue and ring share buffers while the audio is in both, so the ceiling is not
normally reached. A manual recording's bound is unchanged. These are PCM payload
figures; process memory also includes object overhead and has not been measured
on a station. The previous ring held only the configured pre-roll (at most
2,880,000 B).

Hold-back applies only to a Start that asks for it, and its continuations. A
Stop up to 3 s in the past then cuts exactly. When input ends for any reason,
held audio is released. It is never encoded past an accepted Stop target or the
duration limit.

To record two overlapping programs, stop A, wait for its encoder to finish
(until then Start answers `manual_recording_busy`), then Start B at its earlier
instant. The shared audio is replayed from the ring into B. If B then reports a
shortfall, A is already closed and no combined recording can be made.

## Maximum recording duration

`max_duration_minutes`: default 240, 30 to 1440 in steps of 30.

* Snapshotted when a recording is accepted (`applied.max_seconds`). Later
  changes affect later recordings only.
* The span starts at the first recorded sample, so it includes handles and
  replayed audio. It includes interruption gaps and continuation legs; a
  continuation neither resets nor extends it. It is wall span, not encoded audio
  length: a gap uses up the limit without adding audio.
* Within a leg it is counted in samples. Across a gap it uses the monotonic
  clock, or the wall clock across a reboot (see recovery after a reboot, below).
* A continuation is charged up to its own first accepted sample, so the time spent
  preparing staging counts. That one offset sets its sample limit and is the one
  persisted; the commit recomputes it and refuses a manifest that charges less
  (`continuation_duration_unproven`). Without an earlier span record nothing is
  left to grant.
* A clock correction while a continuation is admitted never adds time:
  * The charge already known before staging is carried forward monotonically,
    and the leg is charged at least that. A backward step during staging cannot
    return time.
  * The commit also dates the first sample by its own clock, and the larger charge
    is admitted. A forward step between reservation and commit is charged.
  * When the commit raises the charge, the leg row persists the corrected span,
    and the recorder rewrites `start.json` to match and sets the running sample
    limit from it before the encoder starts. The running limit, the database and
    staging therefore agree.
  * A recorder exit between that commit and the rewrite leaves the two manifests
    different. That recording is then not continued
    (`continuation_progress_unavailable`); its earlier audio is kept.
* Each reboot crossing is charged an extra 5 s, the UTC disagreement the clock
  check accepts, so uncertainty never gives back time already spent. A recording
  can therefore end early by that 5 s plus whatever the clocks really differed by,
  about 10 s per reboot at the edge of tolerance. Later legs in the same boot are
  measured monotonically and are not charged again. The existing age and witness
  checks are unchanged.
* After a reboot the first sample of a continuation is dated by the later of its
  capture-witnessed UTC and the wall clock's offset at admission. A clock step
  between the two, such as time synchronization correcting the RTC while the
  leg starts, therefore costs remaining time and never returns any. It no longer
  refuses the leg (before r0155: `continuation_clock_uncertain` beyond 50 ms). If
  the dating leaves less than 1 s, the intent closes `duration_limit` and the
  audio already recorded is published as recovered. A continuation in the same
  boot is measured monotonically and does not depend on this.

### Recovery after a reboot (r0155 recovery policy)

A recording interrupted by a power loss is already imperfect; the aim is to keep
as much of the remaining programme as practical, not to reconcile clocks
precisely.

* Network time synchronization is not required. The wall clock the new boot has,
  from the RTC, is enough to decide a continuation, synchronized or not, and the
  interruption's own UTC need not have been verified either. The recorder does
  not wait for synchronization (the r0155 preparatory wait, `CLOCK_WAIT_NS` and
  `CLOCK_SETTLE_NS`, is removed).
* Basic protection remains: the clock must be consistent, meaning this boot
  began, by the wall clock, after the interruption. A clock reset to an earlier
  time, missing boot time or a malformed witness closes the intent
  `continuation_clock_uncertain`. A clock far ahead makes the interruption look
  older than 30 minutes and closes it `continuation_expired`. In both cases the
  recorded audio is published as recovered.
* Confidence is reported, never overstated. `utc_verified` is true only when
  `/run/systemd/timesync/synchronized` proves synchronization. Each continuation
  manifest keeps the interruption (`interruption_before`) and its own admission
  clock (`restart_admission_clock`), each with that flag. An RTC timestamp is
  recorded as unverified.
* Duration is charged conservatively: each reboot crossing adds the 5 s
  allowance, and a step while a leg starts is charged (above). An RTC that runs
  slow is the one case that can under-charge: by at most its own error, since a
  clock behind the interruption is refused. A recording can then run that much
  past its limit. The operator policy accepts short, bounded overruns. A later
  synchronization in the same boot does not re-measure a running leg, which
  ends at its sample limit.
* A synchronization step in the same boot, between an interruption and its
  continuation, larger than 5 s still refuses that continuation
  (`continuation_clock_uncertain`), as before r0155. Its age is monotonic and is
  not affected.
* Unchanged: ownership, Stop and Cancel, the maximum duration, the 30-minute
  continuation window, the continuation count, the restart limit (below),
  audio integrity and recovery evidence. Startup never deletes reservations.
* At the limit the input ends on that sample, the encoder drains, the intent
  closes with cancellation reason `duration_limit`, and a healthy source
  publishes normally. An encoder or capture fault still gives a failed or
  recovered recording.
* A continuation with less than 1 s left, before or after staging or at the
  commit, is not started; the intent closes with `duration_limit` and the unused
  reservation is removed. If the commit's outcome is unknown, the reservation is
  kept.
* If an operator Stop arrives while the limit is closing the input, the
  cancellation records `operator_stop` and the leg result `duration_limit`.
* A recording accepted before this release has no snapshot and stays unlimited.
* Free-space and storage checks are independent and unchanged.

## Staging checkpoints and slow storage

About once a second the recorder makes the encoded prefix durable and writes
`checkpoint.json`. The syncs run on their own thread, so a slow sync does not
stop audio reaching the encoder.

* One checkpoint runs at a time and none is queued, so memory does not grow. While
  storage is slow, checkpoints are further apart and a crash loses more audio.
* A failed checkpoint fails the recording, even if later syncs succeed. A
  recording is not reported `staged` until its last checkpoint and its final sync
  have succeeded.
* The 7 s worker stall limit applies to one durable step (one sync), not to the
  several steps of a checkpoint or a close. A step that does not complete in time
  stops the recorder.
* Staging at Start and continuation, and the final sync, are still synchronous.
  Staging and commands run on the control thread, whose own 7 s limit is
  unchanged and covers the whole operation.
* A recording is continued after an unclean recorder exit at most once in ten
  minutes of one boot. A second such exit ends the intent
  (`continuation_repeated_restart`) and leaves the preserved audio for recovery.
  The marker (`applied["recovered"]`) of the first recovery is written durably
  when that recovery's first continuation attempt begins, before any staging
  that can block (`Authority.begin_attempt`), not when ownership is taken (r0155
  operator decision). So exits while the recording is only held, for example
  after a reboot before capture or the encoder check is ready, do not count,
  while an exit during staging does. A marker from this boot still inside the
  ten minutes is never moved or cleared by holding, ownership or a restart. A service restart
  that releases the recording, or a reboot, does not count. This keeps a
  failing continuation inside the unit's start limit of three starts in ten
  minutes, which is unchanged.
* Startup removes nothing from staging. A recorder that exits while staging a
  continuation leaves that reservation: an empty directory, or an empty source
  with `start.json` or `start.json.pending`. The orphan inventory lists it.

### Native qualification (2026-12-03)

Offline QEMU guest. Staging was ext4 on `dm-delay` backed by guest memory; the
delay applies to writes only. Figures are milliseconds per write. Most cases are
single trials. The 10 to 300 ms matrix ran on `31278dd` (checkpoints off the
encoder thread); the rest ran on `b87303f`, which adds the stall measurement and
the continuation bound. FLAC was checked frame by frame; lossy files by duration
and marker spacing.

| Write delay | Result |
|---|---|
| 10 to 300 ms | Recordings ended by Stop or service stop lost no audio. `31278dd` at 48 kHz: FLAC retained and ordinary Starts, HE-AACv2. `b87303f`: FLAC at 60 and 300 ms (48 kHz); MP3, AAC-LC and FLAC at 300 ms (44.1 kHz). The earlier code kept 0.4 s of 36.8 s at 200 ms. |
| 500 ms | No recorder exit. Manual Stop (3 trials at 48 kHz, MP3 at 44.1 kHz) closed in 13 to 15 s with all audio kept. Encoder failure (2 trials, and 1 at 44.1 kHz) was reported `failed`, short by the encoder's unwritten tail (about 2 s, as at 300 ms). A service stop took 9.8 s (unit limit 15 s) with all accepted audio kept. |
| 1000 ms | A running recording continued for 17 minutes and ended `staged` with no breaks. A new Start was refused (`capture_placement_unverified`). A continuation did not fit the control thread's 7 s limit. |
| 3000 ms | The recording tripped the stall limit; 13 s of audio was kept for recovery. |

* Continuation under severe delay (recorder killed at 1000 ms; stall at 3000 ms):
  two exits, then `continuation_repeated_restart`. The unit stayed running, and
  an ordinary recording made once storage was normal ended `staged`. `b87303f`
  also removed the unused continuation reservations at startup. That removal was
  taken out after these runs (it could delete the reservation of a leg still
  being committed, and could stall startup before supervision began), so such
  reservations are now kept. The guest runs were not repeated without it.
* Continuation on normal storage: the first kill was continued; a second within
  ten minutes was not. Both legs were published with no breaks.
* Cause of the earlier 500 ms exits, confirmed from thread stacks and per-sync
  timings: each sync took about 2 s, but the 7 s limit ran across all of them. At
  Stop, the cancellation witness written by the command thread slowed the
  checkpoint's last sync past the limit. At close, the running checkpoint and the
  final syncs added up.

### Limits

* From about 60 ms a manual Stop often cannot be placed. The recording is then
  published as recovered for Library review (`capture_placement_unverified`), with
  its audio. A plain Start is refused the same way from about 300 ms.
* `checkpoint.json` trails the audio by about 6 s at 300 ms, 10 s at 500 ms and
  14 to 16 s at 1000 ms and above. A crash can lose that much.
* A Start while writes take 3000 ms stops the recorder: the operator gets an
  error, the unit restarts, and one empty staging directory remains for
  inventory. Repeated Starts in that state can use up the unit's start limit,
  which then needs `systemctl reset-failed`. Only continuation is bounded.
* Housekeeping: nothing removes an unused reservation left by a recorder exit.
  Each start lists directories without a recorded leg in the orphan inventory
  (recorder status shows the eight most recently found IDs), and nothing alerts
  on them. They hold no audio but accumulate until an OS operator inspects and
  removes them. Do not remove a directory that holds audio or a result, or that
  has a recorded leg.
* A sync that never returns was not tested in the guest.
* Not covered: delayed reads, jittery latency, real hardware, and the storage
  latency of any station.

## Deployment

Controlled order, each step under its own authorization:

1. Confirm no recording is active and let pending finalization finish.
2. Stop the recorder.
3. Update the application, apply the migration and collect static files.
4. Restart Gunicorn.
5. Do not save the Aircheck configuration from old application code meanwhile.
6. Start the recorder explicitly, and check that `status.duration_limit` reports
   the configured value.

No engine restart is needed.

* One additive migration: `aircheck.0005_manualaircheckconfig_max_duration_minutes`.
* One new static file: collectstatic is required.
* Restart Gunicorn. The recorder unit is install-only: an OS operator restarts
  it, with no recording in progress. No new unit and no protected-policy or
  generation change.
* Apply the migration before restarting the recorder. New recorder code does
  not start without the column.
* Until the recorder restarts, the old process ignores the setting and enforces
  nothing. The Admin page says so.
* Old recorder with new schema or new Gunicorn: manual commands are unchanged.
* Old application code with the new schema: it reads and updates the
  configuration row, but cannot create the first row (the new non-null column has
  no database default). A station with no row yet must not be configured by old
  code after the migration.
* Old recorder with state written by the new one: the extra JSON fields are
  ignored. A recording that ended at its limit but whose database close was
  lost would be treated as recovered.

## Native qualification plan (needs separate authorization)

Run on an isolated VM first; each station step needs its own approval. Do not
generate load on a station host. Use the FLAC preset for timing: lossy codecs
add priming delay to file positions.

1. **Install.** Apply the migration, restart the recorder, check `status` has
   `ring` and `duration_limit`, and that manual Start/Stop with handles behaves
   as before.
2. **Memory.** Record the recorder's resident size before the update, then after
   150 s idle, then during one replayed 120 s Start with hold-back. Expect about
   20 to 23 MB more at idle.
3. **Anchor jitter.** Sample `status.ring.timing` every 5 minutes for 1 hour:
   residual minimum and maximum frames and UTC offset spread.
4. **Placement and station delay.** Play a marker element 20 times. For each,
   take the engine's logged start, Start with `at_utc_ns` a few seconds earlier,
   Stop, and compute capture time of the marker as `first_sample_utc_ns` plus
   its offset in the file. Report the median and range of the difference. KOGR
   (44.1 kHz, post-StereoTool) and WRJE (48 kHz, pre-StereoTool) are measured
   separately. ±0.1 to 0.2 s is a hypothesis to test, not a result.
5. **Hold-back and split.** One retroactive Stop at 2 s, one at 10 s (expect an
   overrun), and one A then B overlap of 60 s; verify the shared audio by
   comparison of the two files.
6. **Clock steps (VM only).** Step forward and backward and confirm the refusal
   reasons above.
7. **Limit (VM).** One real 30-minute limited recording, and one with a source
   interruption. No multi-hour run is needed.
8. **Stop under backlog (VM).** Stop the service just after a replayed 120 s
   Start and record the outcome.
9. **Endpoint evidence (VM, then each station).** On ordinary recordings, with
   handles, a historical Stop and a future Stop, both `first_sample_utc` and
   `end_sample_utc` must be `witnessed`. Any other status on healthy capture
   means the real anchors are sparser or less regular than assumed.
10. **Duration across interruption (VM).** With a 30-minute limit, interrupt the
    source, then reboot once. Check each leg's `span.offset_ns` against the
    elapsed time: never less, and no more than about 10 s over per reboot. A
    normal reboot must be continued, synchronized or not, not refused
    `continuation_clock_uncertain`.
11. **Slow staging (VM).** Delay the staging filesystem and Start at a retained
    instant, and continue near the limit. The Start is accepted, the limit holds,
    and no unused staging directory remains. Do not do this on a station.
12. **Repeated Stop.** Send a second Stop during a post-roll. It is refused and
    the leg result still names the first command.
13. **Anchor behaviour.** Record how often hardware positions repeat and reads
    lack timestamps, and the active session's anchor count with resident size.
14. **Boundaries without the recorder's clock.** Locate the marker in the decoded
    file independently of the recorder's timestamps.
15. **Overlap and source change (VM).** Start B while A's finalizer holds its
    claim; change the capture generation and confirm no PCM is mixed.
16. **Backpressure (VM).** Block the encoder until the queue bound, and confirm
    the guarded termination.

Commands for steps 4 and 5 are signed in a station-account shell:

```python
import time, uuid
from aircheck.manual import protocol
actor = protocol.scheduler_actor(uuid.uuid4())
protocol.request(protocol.signed_command("start", uuid.uuid4(), None, actor, {
    "at_utc_ns": time.time_ns() - 30 * 10**9, "pre_roll": 0, "post_roll": 0,
    "hold_back": True, "name": "qualification"}), timeout=5)
```

## Known limitations

* Placement accuracy and station delay are uncalibrated until step 4.
* A recorder crash loses up to 3 s more audio with hold-back.
* A service stop while a long replay is still encoding can exceed the 8 s
  encoder shutdown limit; the recording is then recovered, not normal.
* Admin's Stop column and the console elapsed time are based on command time,
  not the placed instants. Use the leg result for actual boundaries.
* The sample clock and wall clock can drift apart by a few seconds over a
  24-hour recording.
* A Stop for an interrupted, waiting recording only ends the intent.
* A Start without `at_utc_ns` whose staging takes more than about one capture
  period is refused `capture_placement_unverified`, as before this release. It now
  leaves no reservation.
* A Start refused by the database after its manifest was written, or whose commit
  outcome is unknown, still leaves its reservation for the orphan inventory.
* If an Admin disable closes the recording between a Stop's check and its commit,
  the audio is already cut. The recording stays `disabled` and the receipt says
  refused, but the cancellation witness may name the refused command, and if the
  leg's close is also interrupted, recovery can copy `operator_stop` and that
  command ID from `result.json` into the leg result. Accepted limitation.

## Requirements carried to Release B

Not implemented here.

1. A stable occurrence identity that does not depend on mutable end times.
2. Durable suppression that survives occurrence edits and restarts.
3. Coverage linking one occurrence to more than one recording root.
4. Scheduler lookback long enough for 24-hour windows. The assessment's
   6-hour lookback is not.
5. Safe handling of logs built before segment provenance exists.
6. Specific-date exclusions preserved when contiguous runs are grouped.
7. The dedication end-evidence gap and other program boundaries that cannot be
   verified.
8. Clock Stop scheduling in advance, with safe amendment when coverage extends.
   A committed recorder Stop cannot be amended and may lead by at most 60 s, so
   the schedule must be held by the coordinator until it is due.
9. A manual Stop and a scheduled association made transactionally safe.
10. The adjacent-program coordinator: split within a 90 s budget, otherwise
    combined fallback, deciding before A is closed.
11. Station-specific boundary calibration (step 4), applied by the caller.
12. Schedule UI, Aircheck workspace, Monitoring and Remote DJ integration.

13. A precise availability witness for B's instant over the socket. For a
    sequential split the coordinator must hold it **before** irreversibly closing
    program A. This release has only the in-process `probe_start()`, and its
    answer can expire while A drains.
14. The Start shortfall in the Start reply.
15. Take who ended a recording from the recording and its command receipts, not
    from a leg result (see the Admin-disable limitation above).

### Release B recovery contract (r0155 recovery policy)

Requirements for the automated recording coordinator after an unexpected reboot
or power outage. The aim is to preserve as much intended broadcast audio as
practical; recovery boundaries need not be sample-exact.

1. Playback recovery is the playback engine's responsibility. The coordinator
   assumes programming resumes; it does not drive or modify playback recovery.
2. Program-occurrence eligibility is decided by the coordinator. The low-level
   recorder does not interpret Rotations, Playlists or program schedules; it
   only continues, refuses or ends a recording intent it is given, under the
   rules above (ownership, maximum duration, continuation window and count,
   restart limit, plausible clock).
3. A content-based recording resumes when the intended program occurrence
   resumes airing.
4. A content-based recording follows actual program playout. It is not ended
   only because its nominal scheduled end time has passed.
5. A clock-based recording resumes when the plausible system clock (the RTC
   before synchronization is acceptable) shows its recording window is still
   active.
6. If a later network time synchronization moves the clock outside a clock-based
   recording's window, the coordinator ends that recording, normally or as
   recovered, as appropriate.
7. A durably closed recording is never reopened. A further recording for the
   same occurrence is a new recording, linked by the coordinator.
8. Existing audio is preserved, and every interruption is identified truthfully
   (linked `-contN` legs, recorded gaps, `utc_verified` evidence), so an operator
   can review, keep or discard the result.

Recorder behaviour a coordinator has to plan for: command IDs must change on
retry after a refusal; the Start reply does not carry the shortfall (read the
leg manifest, or check `status.ring` first); and B cannot Start until A's
session has finished.

## Release B status

Release B (`docs/SCHEDULED_RECORDING.md`) builds on this foundation and
changes it in one place: **the continuation gate**.

* `Recorder.continuation_gate` is a hook. In `try_continuation`, after the
  existing expiry, RTC, count and restart checks, a scheduler-opened root is
  continued only if the gate allows it.
  * The gate answers `None` (continue), `"wait"`, or a refusal reason.
  * A refusal ends the waiting intent through the new
    `Authority.decline(root, reason)`. That is a `_cancel` with
    `declined_by: scheduler`.
  * With no gate installed the recorder answers `"wait"`, so a scheduled
    recording is never continued without the coordinator's decision. Its own
    continuation window still bounds the wait.
* **Unchanged.** Manual roots, and every command and evidence path, are
  unchanged.
* **Other foundation code touched.**
  * `Recorder.coordinator` and `status()["scheduler"]`, for diagnostics.
  * `runtime.run(coordinator=...)`, which starts the coordinator thread.
  * `protocol.request(address=...)`, so the coordinator can use the same
    authenticated socket.
  * `maintenance.deliver`, which asks `register_library()` for the Library
    decision.

How the requirements carried to Release B (numbers above) are met:

| # | Resolution |
| --- | --- |
| 1 | Program keys use the content and UTC start, with a stable key for continuous programming when no start is observable. Explicit position boundaries can distinguish adjacent uses of the same source. An unambiguous edit can retain a persisted occurrence key. |
| 2 | `RecordingOccurrence.state = cancelled` is durable. Start admission checks occurrence state in the transaction that accepts Start. Pausing a rule can disarm an upcoming occurrence, which can be rearmed before it expires. |
| 3 | `RecordingCoverage`: one row per occurrence per recording root, with roles `opened`, `associated` and `manual`. |
| 4 | A 26-hour lookback expands to eight days for a potentially truncated run so ordinary long programs keep their original start. |
| 5 | A log without `segment_plan` gives a clock-mode occurrence with the note `provenance_unavailable`. Identity is never invented. |
| 6 | Exceptions are rules (`date`, `occurrence`, `weekly` skips). Run grouping does not erase them. |
| 7 | Recent engine segment starts and advancing checkpoints preserve ongoing audio, including resumed segments and closing fades. When end evidence stays unresolved at the 30-minute grace boundary, an immediate Stop records the `end_not_observed` outcome. |
| 8 | The coordinator reevaluates both effective clock boundaries and holds Stop until all eligible combined coverage has ended. A conclusively refused historical placement gets one immediate fallback with a new command ID. |
| 9 | Console Stop on a scheduled recording needs confirmation and cancels the occurrence(s) before the Stop is sent. |
| 10 | When a successor is due while the preceding automated recording is open, combine the coverage. Separate files remain possible when the first recording ends independently before the successor is due. |
| 11 | `AIRCHECK_SCHEDULE_END_MARGIN_MS` (Δ, default 500 ms). Calibrated in native qualification. |
| 12 | `/recording/` workspace, Schedule cassette, Console caption and confirmation, Monitoring summary. Remote DJ is unchanged. |
| 13 | A ring probe describes current availability. The single recorder pipeline cannot guarantee retention through encoder drain and staging, so the coordinator keeps the existing recording open for a due successor. |
| 14 | Not needed from the Start reply. Captured coverage is computed at finalization from each leg result's `first_sample_utc_ns` and `end_sample_utc_ns`, which already reflect any clamped Start. |
| 15 | Who ended a recording, and why, is taken from the recording's `cancelled` record (`reason`, `authority`), never from a leg result. |


### Duration limits for combined recordings

The recorder enforces its configured physical limit. When a combined file
reaches that limit, an eligible joined occurrence can open a linked recording
from the preceding file's last captured sample. The new recording is bounded by
the time remaining in the joined occurrence's original allowance, measured
from its effective opening. If drain finishes late, retained audio before that
cutoff can still be saved. Audio lost from the ring appears as a coverage gap.

### Library registration

An automated recording uses its opening occurrence's Library preference for every
leg and associated occurrence. The recorder saves the preference in the accepted
Start transaction. Inherit uses the station setting captured at Start. Enable
and disable override it. A manual recording uses its existing station preference
even when it covers scheduled occurrences.

### Native qualification after Release B remediation

Run on the authorized native staging system before release qualification.

1. Record a multi-hour program with a legal ID, a late closing fade and no
   recording rule for the successor. Resume a previously interrupted playout
   segment into an overlap and check that it stays in the file until it ends.
2. Exercise delayed scheduler observation and slow encoder drain or staging
   across short overlap, long overlap, and sequential handoffs. Confirm
   both programs' intended audio survives in combined coverage where available.
   Include adjacent programming that crosses more than one physical duration
   limit. Check the remaining allowance and compare the linked sample edges.
   Use a genuine idle gap for an independently started file. Compare capture evidence
   to the output and verify partial or missed reporting for any actual loss.
3. Verify the quiet-idle end and the bounded `end_not_observed` outcome with
   stale active evidence, including after a successor starts. Confirm fresh
   checkpoints keep actual playout open and the maximum duration still applies.
4. Cancel a scheduled occurrence while Start is pending and while it is the
   opener of a combined recording. Verify a known manual Stop with unavailable
   scheduler status and verify scheduled Console Stop confirmation.
5. Exercise backward and forward wall-clock corrections at effective window
   edges, including combined coverage and refusal of a historical Stop.
   Reboot inside and outside eligible program and clock windows with a
   plausible RTC. Include an unrelated legacy successor log and a genuine
   legacy-origin clock window.
6. Verify pausing and re-enabling before airtime, distinct positions using
   one source, schedule edits to an ongoing run, and stable multi-hour grouping.
7. Publish with each Library preference, including after a lost Start reply
   and with different preferences for combined occurrences. Verify the
   unchanged manual registration decision and Monitoring outcomes.
