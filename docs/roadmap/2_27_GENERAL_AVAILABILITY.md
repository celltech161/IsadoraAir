# Roadmap 2.27: Song Swap and Interrupted Playback Recovery causes, and general availability

Base: r0178 (`ec23a58`). This amends the Phase A-D contracts; everything they say about the other five causes,
category choice, eligibility, placement, timing margins and install protections still holds.

## 1. Who decides that refill tracks may be installed

Django Admin > Hour Refill Policy > **Installation** (`HourRefillPolicy.install_arming`):

| Setting | Installation allowed? |
|---|---|
| Follow legacy configuration (default) | as `HOUR_REFILL_INSTALL_ARMED` in the station's `.env` says, read when a process starts |
| Allow installation | yes, whatever `.env` says |
| Disallow installation | no, whatever `.env` says |

`library.services.hour_refill_arming.resolve_arming()` is the only place that decides this. The runner, the installer's
re-check under the policy's row lock, the status page and Admin all use it. An unknown value is never allowed.

| Master switch | Observation only | Installation allowed | State shown |
|---|---|---|---|
| off (or no policy row) | any | any | **Disabled** |
| on | checked | any | **Observation Only** |
| on | unchecked | no | **Observation Only**, with the reason |
| on | unchecked | yes | **Live Installation** |

The page also shows what decided it, and what the running engine last reported. A saved change needs no restart: the
engine follows within 15 s, and every install reads the policy again before it writes, so turning it off is never missed.

* **Upgrade:** the migration writes no data. An existing policy gets "Follow legacy configuration", so an armed station
  stays armed and an unarmed one stays unarmed.
* **New station:** no policy row means Disabled. A new row has the master switch off and Observation only checked.

## 2. The Song Swap cause (`operator_swap`)

Its own switch, **Song Swap cause**, is off by default everywhere, including on upgraded stations.

* **What counts:** a committed operator Swap (`queue_replace.replace_upcoming_item`) that leaves a music slot shorter
  than the song it was **scheduled with**.
* **Baseline:** the first live Swap of a row stores the row's track id and effective airtime on the LogItem. It does so
  even with the cause off, so later Swaps are measured correctly once it is on. 300 s swapped to 100 s and then to 150 s
  is a 150 s shortening, not a 50 s gain. Changing the track in a **draft** log is scheduling, so it clears the baseline.
* **No cause:** the original again, or any song at least as long as it.
* **Evidence:** one `HourRefillCause` row per Swap with a random `queue_swap_id`, written in the Swap's transaction inside
  a savepoint. If that fails, the Swap still commits and Monitoring gets "Hour-refill cause capture failed". A repeated
  request answers `changed: false` before any of this, and a refused Swap never gets there.
* **Which one counts:** a cause applies only while the row still holds that replacement. Of several that apply to one
  row, the latest counts. It has its own identity, so a new Swap after an install can lead to another refill.
* **Threshold:** strictly more than 60 s of the hour's **actual net** shortage, alone or mixed with any other cause. The
  shortage is always recalculated from the decks, the queue and the next hour; recorded shortenings are never added up.

### Added in r0186: On Hold

A scheduled song that is passed over because an operator holds its Track has been recorded since r0185 as `automatic_skip` with the reason
`media_hold`. It stays that: same record, key, measurement, threshold and family, so nothing is counted twice and old evidence keeps its
meaning. New is only its own switch, **On Hold cause**: *Follow Automatic skip* (default, as before), *On* or *Off*. Diagnostics name it
`media_hold`. Recorder, runner and installer all ask `policy_cause`. A hold by itself, one that is released in time, one placed during playback,
and a row that was swapped skip nothing and are therefore no cause. The switch counts from the next check, without a restart.

## 3. The Interrupted Playback Recovery cause (`interrupted_playback_recovery`)

Its own switch, **Interrupted Playback Recovery cause**, is off by default everywhere. Playback recovery itself is
unchanged.

* **What counts:** a scheduled music song that was on the air when the engine died (power loss, crash, kill) and that the
  restarted engine did not resume, in the hour it recovered into. The type case is KOGR, 2026-12-23 01:13.
* **Where:** `PlaybackEngine.start()`, after `_reconcile_playback_duration_state()` has marked the unfinished play
  `interrupted` and the resume decision and queue position are settled, and before the first deck exists
  (`hour_refill_interrupted.record_interrupted_playback`).
* **Evidence:** the NEWEST play record, only if its latest segment ended as `process_interrupted`. An orderly stop closes
  that segment, and anything aired since is a newer record, so ordinary restarts and older interruptions never count.
* **Not a cause:** the song is being resumed or is still queued; it belongs to another hour's log; it was not a
  generated music row; its row holds another track now; or it had already played its effective airtime.
* **Once per occurrence:** the key is the LogItem and its play record, so repeated recoveries write one row.
* **If recording fails,** only its savepoint rolls back, Monitoring gets "Hour-refill cause capture failed", and startup
  goes on. With the cause off this costs one primary-key read.
* **Threshold:** strictly more than 60 s of the hour's actual net shortage, alone or in any mix. Neither the outage nor
  the unplayed part of the song is used as the shortage.

## 4. Hour Refill and operational Cue Out

No change was needed.

* **With a Next Start** the next song starts there. Playout ignores a Cue Out that lies before Next Start, so Cue Out never
  moves the transition the projection calculates.
* **Without a Next Start** playout can end at Cue Out while the projection, like the scheduler, counts the whole file. The
  hour then looks longer than it plays: a refill can be missed or come out short, never too long. Analysis gives normal
  tracks a Next Start, so this is the scheduler limitation already accepted for r0177.

## 5. Known limits

* Only a song that aired under the crashed process counts. The switch must be on when the engine starts: turning it on
  afterwards does not record that crash.
* After a seek, the recorded unplayed time can be wrong, because it is counted from confirmed audio. A song replayed for
  at least its full airtime is then no cause. The shortage calculation does not use this figure.

* If a listener request takes over a row that was swapped shorter, only the request's own shortening (against the swapped
  song) counts.
* A Swap made before this release has no baseline. The next Swap of that row starts one.
* The engine reads a Swap into its queue within about 3 s, so an evaluation in that moment reports `superseded` and is
  repeated.
* The engine drops what is left of an hour's queue when it changes hour early (about 20 s before). Accepted for
  noncritical closing items.

## 6. Migration `library.0114_hour_refill_swap_and_arming`

Eight operations are additive. Four need the release's reviewed authorization companion
(`deploy/migration_authorizations/<release>.json`):

| Index | Operation | Why |
|---|---|---|
| 8 | `RemoveConstraint hour_refill_cause_known_type` | replaced by index 9 |
| 9 | `AddConstraint hour_refill_cause_known_type` | the same list plus the two new types |
| 10 | `AddConstraint hour_refill_cause_operator_swap_fields` | requires that cause's identity |
| 11 | `AddConstraint hour_refill_cause_interrupted_fields` | requires that cause's track, position and reason |

Restarts: Gunicorn and the engine. An engine from before the restart keeps working on the new schema, but it does not know
the Installation setting: **do not rely on Disallow until the engine has restarted.**

## 7. Moving a station to Admin control

1. Open Django Admin > Hour Refill Policy and read **Mode** and **Installation allowed (saved settings)**.
2. Choose what matches: **Allow installation** if it says yes, **Disallow installation** if it says no. Save.
3. Within 15 s, **Installation allowed (as the engine reports)** must say the same, "decided by the Installation setting
   on this page". The mode must not have changed.
4. Optionally switch on **Song Swap cause** and **Interrupted Playback Recovery cause**.
5. `HOUR_REFILL_INSTALL_ARMED` in `.env` no longer matters and can stay.

## 8. Turning it off and rolling back

* **Stop installing at once:** choose Disallow installation, or check Observation only.
* **Stop everything:** clear the master switch.
* **One cause only:** clear its switch. While an hour has a recorded cause of that type that still applies, that hour gets
  no refill, because a mixed set is never reduced to a subset.
* **Code:** r0178 code works on this schema, but it knows neither the Installation setting nor the two new causes and
  goes by `.env` again (and it cannot create a missing policy row). **Before going back, make `.env` say what you want.** Do not reverse the migration: it is refused
  while evidence of either new cause exists.
