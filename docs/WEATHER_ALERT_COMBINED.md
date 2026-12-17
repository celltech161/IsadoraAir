# Combined Weather/AMBER spoken alert (r0137)

One spoken announcement, `WxAlert/wx_alert.flac` (one Library Track, title **Weather Alert**), contains every
currently valid NWS watch/warning and AMBER-family alert. It is an ordinary track inserted at the next track boundary;
nothing is mixed over, ducked or interrupted, and the Weather Alert Beep is unchanged.

## Pieces

| Piece | Role |
|---|---|
| `weather_ingest/update_local_wx_data.py` | NWS poll (every 5 min). Writes `active_watches_warnings.json` on a successful fetch only: Watch/Warning entries in effect (not `status` Test/Exercise, not `messageType` Cancel, not VTEC CAN/EXP/UPG, not a non-operational product), with `key` (VTEC office.phen.sig.etn), `expires`, `ends`, and the unchanged `text`/`text_core`, sorted most severe first. Then runs the coordinator, then (only on a headline change, as before) `current_temp.py`. |
| `weather_ingest/amber_poll.py` | IPAWS poll (every 5 min). Writes `active_amber_alerts.json` only when the feed AND every candidate CAP message were retrieved AND interpreted (a transport failure, unparseable XML, a missing/empty/undefined mandatory root element -- identifier, sender, sent, status, msgType, scope --, malformed `<references>` (any entry that is not a well-formed `sender,identifier,sent` with a valid CAP dateTime; one bad entry rejects the whole message), an Actual Alert/Update without `<info>` or whose `<info>` lacks a valid category, event, urgency, severity or certainty, or an Actual Cancel referencing nothing keeps the previous snapshot; optional CAP elements are not required). Candidates are the feed entries classified with a configured event AND state, plus -- only while an Actual alert of interest is held -- entries whose summary LACKS an event and/or state classification (an info-less Cancel can look like that); at most `MAX_UNCLASSIFIED_CAP_FETCHES` (25) of those per cycle, above which the cycle keeps the previous snapshot. Entries classified with another event or state are never fetched. Root fields are parsed without `<info>` (a Cancel may have none). Only `status` Actual messages have authority: an Actual Cancel retires what it references, an Actual Update supersedes what it references (chains, any feed order). A reference names a message by its complete CAP 1.2 identity -- the referenced sender, identifier and sent time -- never by identifier alone: sender and identifier match exactly, `sent` is compared as the instant it denotes (16:00-06:00 equals 22:00+00:00), and the referencing message's own sender is irrelevant; another sender's alert sharing an identifier is left active; Test/Exercise/System/Draft messages never air and never cancel or supersede anything. Writes `[]` when AMBER is disabled. Then runs the coordinator. |
| `weather_ingest/wx_alert.py` | **The coordinator** and the only producer of `wx_alert.flac`. `amber_alert.py` is a wrapper that runs it. |
| `WEATHER_DATA_DIR/wx_alert_state.json` | The coordinator's record (`isadoraair/wx_alert_state.py`): `generation`, content `fingerprint`, `active`, `valid_until`, `published_at`, the published file's `audio` identity, `sources`, `excluded`, `last_error`. |
| `library/services/wx_alert_playout.py` + engine | Idempotent synchronization of `insert_urgent` WxAlert nudges, the final deck-open check, and carrying a pending occurrence across hour adoption. |

## Coordinator pass (under `WEATHER_DATA_DIR/.wx_alert_coordinator.lock`, bounded wait)

1. Read both snapshots. Source states: a readable list (possibly a confirmed-empty one) is known; an AMBER snapshot that
   is absent because `AmberAlertConfig.enabled` is False is known and empty (`disabled`). Everything else is
   UNKNOWN and never means "no alerts": a missing file (never produced yet, or lost), a pre-r0137 NWS snapshot
   (entries without `key`; rewritten by the next NWS poll), or a malformed one. While any source is unknown the pass
   changes nothing: no first-run baseline is recorded (it waits for every source), and an existing announcement is
   neither withdrawn nor shrunk (`last_error` records a missing/unreadable snapshot). The engine refuses to start an
   occurrence it cannot verify against the current sources (below), so nothing obsolete is authorized meanwhile.
2. Drop entries past their authoritative end (NWS: earliest of `expires`/`ends`; AMBER: `expires`) -- this keeps
   working during a feed outage -- and entries with no authoritative end at all (conservatively excluded and listed
   in `excluded`; there is no arbitrary validity extension).
3. Fingerprint the spoken content: `[source, alert identity, exact spoken text]`, NWS first, then AMBER sorted by
   event and identifier. Advisories, headlines and feed order never change it.
4. * **First run** (no record): record the current content as an un-announced baseline (the existing "first run is
     silent" rule). Every later genuine change is announced.
   * **Unchanged**: no synthesis and no publication. While an announcement is active, refresh `valid_until` if the
     sources extended it and send the idempotent engine nudge (this is the retry path).
   * **Nothing in effect**: new generation, `active: false`. No pending occurrence may start.
   * **Changed**: synthesize every clip (all-or-nothing), concatenate one calibrated FLAC, re-check that the sources
     did not change meanwhile (else discard the candidate unpublished; the next pass publishes the latest), publish
     through the guarded `publish_weather_asset` command, record the new generation
     (`published_at`, confirmed `audio` identity, `valid_until` = earliest end, `fingerprint`, `sources`), then nudge the engine
     unless the sources changed while publication ran, in which case no nudge is sent (the generation is already
     refused by the engine) and the pass the changing poller started replaces it.

   The steps are separate, and each failure is retried differently:

   | Step | On success | On failure |
   |---|---|---|
   | Synthesis + concatenation | candidate FLAC | nothing published, record unchanged (`last_error`); next cycle retries |
   | Publication (`publish_weather_asset`) | file, Track and waveform committed together | refusal or unknown outcome leaves the generation unchanged. Recovery uses the journal and receipt. The next cycle retries. |
   | State persistence | new generation recorded | the file is ahead of the record: the engine refuses it (audio mismatch) and the next cycle republishes |
   | Command enqueue (nudge) | queued for the engine | the generation STAYS recorded (publication succeeded); every later unchanged cycle re-sends the nudge |
   | Engine insertion | one LogItem queued | the engine retries briefly; every later nudge re-checks |
   | On-air start | the occurrence's `played_at` | a claimed occurrence whose deck failed before its first real buffer is retried by the next nudge |

## Engine

* **Authorization** (both synchronization and deck open): the generation must be active and unexpired, its recorded
  audio must be the file on disk, AND the current source snapshots must still produce exactly this generation's
  content fingerprint (`isadoraair.wx_alert_state.playback_decision`, local file reads only). A cancellation, update
  or expiry committed by a poller therefore takes effect immediately -- also while publication runs and in the
  interval before the coordinator has replaced the announcement -- without any lock shared between pollers and the
  coordinator (snapshots are replaced atomically and read whole). Unknown sources never authorize.
* **Delivery**: an occurrence belongs to the generation published at or before its CLAIM (`playback_claimed_at`). A
  deck is authorized and claimed only under both shared publication locks and only while the record
  names the file on disk, and a newer generation's `published_at` is stamped after its publication finished. A
  generation is delivered only when such an occurrence has its own authoritative air-start evidence (`played_at`,
  the first real buffer) -- an earlier generation's late first buffer never counts. A claimed occurrence still owned
  by a live deck (not completed/finished/retiring) is in progress; one whose deck failed or vanished before its
  first real buffer (deck creation error, a bin that cannot start -- `sync_state_with_parent()` failure is completed
  as an error immediately -- media or decoder error) is retryable.
* **Synchronization** (`insert_urgent` with category `WxAlert`): the payload is ignored; the engine reads the record.
  It queues one occurrence of the exact `wx_alert.flac` Track only if the generation is authorized, no unclaimed
  occurrence is already pending (that one will play the newest audio), the generation has not aired (persisted: an
  engine restart does not repeat it) and no live deck owns one of its occurrences. Other `insert_urgent` categories
  are unchanged.
* **Deck open** (`_deck_open_authority`, WxAlert occurrences only): takes the Weather sidecar
  (`.wx_alert.flac.publish.lock`) and then the generic publication lock, both shared and nonblocking. It holds
  both until `filesrc` opens the file. A generic lock conflict or unsettled journal can use the engine's existing
  bounded media-admission retries. An unavailable generic lock fails closed. The Weather authority also checks
  the active generation, deadline, audio identity, source fingerprint, canonical Track and prior delivery or live
  deck claims. It reads fresh Track timing inside the locks. The next coordinator nudge can queue a still-due
  current occurrence if the engine has skipped an earlier attempt.
* **Hour adoption**: `_advance_to_next_hour_log` moves a pending, unclaimed occurrence into `_forced_next_items` (same
  LogItem, ahead of any other forced item, as an urgent insertion already is). The next hour's approved log is not
  modified. Exhausted-queue rollover has nothing ahead of the cursor to carry.

Already opened or airing audio is never touched: the deck keeps the file it opened (atomic rename; see
`library/tests/test_wx_alert_gstreamer_single_file.py`).

## Guarded publication and lock order

Routine Weather assets and the combined announcement use the same prepared decode, Track synchronization,
waveform installation and journal/receipt transaction as other recurring media. FLAC and matching-extension
MP3 still publish to their individual Tracks. Track synchronization continues to apply category cue thresholds
and the existing Ready-to-Air policy. Weather provenance is written under the Weather destination sidecar after
commit and failure to write it produces a nonfatal warning.

- **Publisher.** The alert coordinator holds its coordinator flock, then the Weather command takes the destination
  sidecar, generic delivery lock and generic publication lock in that order. The generic publication lock is held
  only for initial recovery and final commit. The decoder runs during private preparation. The commit orders the
  database path lock, Track row and waveform cache underneath the generic publication lock.
- **Recovery.** The analyzer or recovery command takes the generic publication lock before the database and
  waveform locks and never takes the Weather or coordinator lock. Both deck-open locks are necessary because a
  crashed publisher releases its sidecar while recovery can still be fixing the file and waveform.
- **Deck open.** The engine takes the Weather sidecar and then the generic publication lock, each with a
  nonblocking shared flock. It checks the journal before reading the Weather state and Track. The admission
  path performs no separate decode, content hash, recovery or network access.

The announcement keeps the existing `{size, mtime_ns}` state format. Before decoding, the service assigns the
staged file an mtime above both the previously authorized generation and the current last-good file. This
separates successive announcements even if the renderer supplies the same size and mtime. The command's
`--audio-identity` output describes the inode that the acknowledged transaction published. The coordinator
checks that identity against the destination and records it before nudging the engine. Abort recovery restores
the last-good hard link with its original size and mtime. Commit recovery verifies the receipt and trusted
waveform and keeps the new inode. Recovery never updates the alert generation. If a writer died before handing
off a confirmed identity, the old generation cannot authorize the recovered new inode. The next coordinator
pass may render again and records the new generation only after its confirmed delivery.

An acknowledged database commit remains a success if journal cleanup fails. A surviving journal keeps deck
opening fenced until recovery verifies it. If PostgreSQL's outcome is unknown, the command returns a failure
with an unconfirmed status and the coordinator retains its generation. Weather callers keep their existing
error reporting. The Weather adapter avoids duplicate synchronous alerts. A confirmed, settled publication closes
an open destination incident through the generic reporter. A surviving journal defers closure to receipt and
waveform verification during recovery. A reporting failure cannot undo the media commit.

## KOGR cutover and rollback

Use the [r0165 installation procedure](releases/r0165_installation.md) for the executable inventory,
drain, process verification and restoration steps. Update Center manages the release and service restarts.
The station operator coordinates the Weather maintenance window separately.

Prepare the plan, restart-safety assessment and independent emergency coverage **before** pausing timers.
Choose a quiet window with no active or pending spoken alert. Keep it brief. Pausing the NWS and AMBER pollers
stops **new detection**, including cancellation and supersession updates. Stopping only the scheduled audio
jobs would still let either poller invoke the coordinator. Retain both snapshots, the generation record and
existing delivery evidence. Never reset the baseline to perform this upgrade.

1. Capture active and enabled states for `wx-update-local-data`, `amber-alert-poll`, `wx-current-temp`,
   all four `wx-forecast-{1day,3day}-{day,night}` timers and `isadoraair-analyze.timer`. Stop those timers
   without disabling them. Wait for services, queued starts, coordinator children, publication and recovery
   work to drain. Inspect jobs and processes. Let in-flight publications finish. The FX cart beep timer
   does not publish Weather assets.
2. Exclude manual Weather work, `publish_media --recover`, `analyze_tracks` and any other global recovery
   entry point until the refreshed processes are verified. Ordinary deliveries also recover the destinations
   they target. Exclude every delivery or recall overlapping Weather paths, including aliases and batches.
   Unrelated destinations have separate journals.
3. Use the protected install. Verify replacement Gunicorn and engine PIDs, invocation IDs and start times
   after source advancement, the exact release, independent downstream audio and empty journal inventory.
   Restore only captured active timers, analyzer first. The persistent polling timers may catch up immediately.
   Compare enablement and effective schedules with the capture, then verify natural jobs.

### Urgent coverage and interruption

- **Before installation**, once there is no advancing job and r0164 source and engine are still authoritative,
  abandon maintenance and restore the captured active timers immediately. Confirm polling resumed.
- **After source advancement**, complete the authorized engine refresh, verify both services and healthy
  downstream playout, then restore the captured triggers. An r0164 engine checks the Weather sidecar and
  identity but cannot see the generic journal or recovery lock. It can admit a matching restored file while
  recovery is still working, or a confirmed generation still fenced after a cleanup error.
- **If refresh is unsafe or the job outcome is unclear**, keep guarded publishers and recovery excluded.
  Escalate to the operator for a decision and activate the station emergency coverage procedure, including
  independent NWS/AMBER monitoring and authorized alternate delivery. Never automatically resume guarded
  publishing with the older engine. A job still able to advance source is part of this uncertain interval.

For rollback, drain the same writers. Retain the dual-fence engine while authorized recovery settles outstanding
journals. Check the on-disk inventory, waveform, Track timing, file identity and generation. Preserve unresolved
journals and receipts and hold rollback on any uncertainty. Update Center advances forward only. Use a corrective
release or separately authorized consistent station recovery. Verify a matching source and running engine
before resuming producers. Preserve confirmed media and generation history.

### Natural acceptance and damaged records

Record deployment and routine Weather acceptance separately from spoken alerts. The pre-release KOGR review
found a silent generation 0 baseline from 2026-11-14, no canonical FLAC and no WxAlert Track. Recheck at
installation. If still absent, record the first genuine creation's ID, canonical path, category, readiness,
metadata, marker revision, trusted waveform, confirmed size and mtime, generation, source fingerprint and expiry.
Record the first real audio from the occurrence's `played_at` separately. Verify ID reuse on the second distinct
natural publication. Keep missing evidence pending. Never manufacture an alert for acceptance.

Invalid UTF-8 or an unrepresentable integer timestamp can stop publication before replacement. Last-good media
and Track data survive. Unverifiable state denies admission. Preserve the original bytes, ownership, timestamps,
source snapshots, file identity and logs. Investigate storage, clock and record provenance under operator control.
Use verified consistent evidence for any authorized repair. Do not delete, reset or clamp a record. The coordinator
can prefix a definite refusal with “publication not confirmed” and retain server paths in its error text. Keep
that evidence private. Check the underlying command diagnostic and journal outcome before deciding what happened.

## Why a stale watch/warning snapshot is stale: NWS fetch status (r0145)

When `api.weather.gov` fails (HTTP 5xx/4xx, a connection error, or an unreadable answer), the NWS poll keeps the
previous `active_watches_warnings.json` (a retrieval failure is not a cancellation). After 15 minutes that snapshot is
stale, so Weather Health reports `watch_warnings` and `generated_artifact:wx_alert` as degraded (a stale snapshot,
even an empty one, is never read as "no active alert"). r0145 makes the cause visible; it changes no announcement
logic and no state:

* `update_local_wx_data.py` logs `NWS alerts API returned HTTP <code>; keeping the previous watch/warning snapshot.`
  and records every cycle's outcome in `WEATHER_DATA_DIR/nws_alert_fetch_status.json`:
  `{"ok", "kind", "checked_at", "status_code", "error", "failing_since"}`. `ok: true` is recorded only after the
  authoritative snapshot was written AND renamed into place (`write_json_atomic`, which raises; the destination
  merely existing proves nothing, it may be the previous snapshot). A failure has a `kind`: `upstream` (an HTTP
  status other than 200, a network error, or an unreadable answer) or `local` (NWS answered but this station could
  not process or publish the answer -- e.g. a full disk). A failed publication leaves the previous snapshot in place
  and records `local`; the rest of the cycle (warn.txt, alert status, fingerprint, headline trigger, coordinator) is
  unchanged. `failing_since` is the first failed attempt of the current unbroken run of the same kind; it is carried
  forward only from a coherent previous record (timezone-aware `failing_since` <= `checked_at` <= now, same kind,
  checked within 15 minutes), otherwise a new run starts. The file is evidence only; failing to write it never
  affects the cycle.
* `weather/diagnostics.py` appends the cause to the `watch_warnings` summary only when that fact is already degraded
  (snapshot missing or stale) AND the status record is a coherent, fresh failure: `ok` exactly false, a known `kind`,
  timezone-aware `checked_at` and `failing_since`, neither in the future, `failing_since` not after `checked_at`, and
  `checked_at` within 15 minutes (an older record means the updater stopped, which stays plain staleness). Any invalid
  record is ignored and the original plain staleness text stands -- no cause is inferred. `upstream`: `... The NWS
  alerts fetch has been failing for 14 min (HTTP 503); the last snapshot is kept until it succeeds.` `local`: `...
  The NWS alerts answer could not be processed or published on this station for 14 min (<error>); the last snapshot
  is kept until it succeeds.` The fact's evidence carries `nws_alert_fetch`. A fresh snapshot is never degraded by
  this file.
* The Weather Health probe (`monitoring.services.probes.probe_weather`) adds `degraded_details` (and, when critical,
  `needs_attention_details`): each fact's own summary keyed by fact key. `reason` and `degraded_keys` /
  `needs_attention_keys` are unchanged. Recent Events and notifications therefore show the cause when the row is
  expanded.

Not covered: `amber_poll.py` has its own failure handling and is unchanged.

Since the multi-county work the record has two more kinds, `config` and `partial`, and the fields `counties` and
`last_complete` (next section).

## Multi-county NWS alerts

### Setting

`WeatherConfig.nws_alert_counties` is a list of 1 to 50 NWS county codes, in any states. NULL (the state after the
upgrade) means: monitor the single `nws_alert_zone`, exactly as before. `isadoraair/nws_counties.py` holds the only
validation rules; the admin form, the model's `save()` and the poller all use it, with the shipped catalogue
(`docs/NWS_COUNTY_CATALOGUE.md`) and no network request.

* A list is usable as a whole or not at all. An unusable one is a failed poll of kind `config`: the last snapshot is
  kept, and there is no fallback to the single code and no empty success.
* Forecast-zone codes (`KSZ034`) are refused in a list, because a zone query omits county-based alerts, among them
  tornado and severe thunderstorm warnings and watches. An existing single forecast-zone code keeps working as
  before; Weather Setup Status reports it as degraded.
* `nws_alert_zone` is kept inside a saved list, so software that knows only the single code (a rollback) still
  watches a selected county. Saving a list without it sets it to the first county, and the admin says so.
* NWS discovery's Apply sets `nws_alert_zone` as before. If a list is saved and lacks the discovered county, Apply
  **adds** it and leaves the other counties alone. If the list is unusable or full, nothing at all is applied. Without
  a list, none is created.
* The list does not affect AMBER alerts, which have their own six-digit SAME codes.
* `dump_weather_config` returns the effective list (`nws_alert_counties`), the stored value
  (`nws_alert_counties_configured`) and `nws_alert_zone`.
* Weather Setup Status, "NWS Alert Counties", compares the saved counties with those of the last complete answer.

### Request

One request per cycle with one comma-separated `zone` parameter, sorted and without duplicates. (NWS honors only the
last of several `zone` parameters.) A connection error, timeout, 429 or 5xx is retried after 5 s and 10 s. Each attempt
may take 12 s and everything together, including name lookup, body and delays, 45 s of real time. HTTP 400 means the
code list was refused (`config`) and is not retried.

### What an answer may change

| Answer | Adds alerts | Absent alert | Explicit update or cancellation |
|---|---|---|---|
| Complete | yes | over | applied |
| Partial: a damaged record, a further page, unusable pagination information, contradictory messages (kind `partial`) | yes | kept until its own end | applied as far as that message is valid evidence |
| Failed: no answer, not a valid alert list, unusable setting | no | kept until its own end | none |

* One event (VTEC office.phenomenon.significance.number, the entry's `key`, and its year: see "Identity") can consist of several live messages for
  different areas with different details. Each stays; they are never reduced to the newest message of the event.
* An answer is complete only if it has no `pagination` member, as every recorded complete NWS answer. A valid
  `pagination.next` means further pages (they are not fetched). Anything else there, including `null`, `{}` and
  `"next": false`, is invalid and makes the answer partial.
* A message loses an area only to a strictly newer message whose CAP fields are all valid, which names the same area
  code and ends or restates the same event, or, where one of the two has no VTEC, references it and is a CAP cancellation
  or about the same kind of alert. Areas are compared as NWS issued them: if one of a county's forecast zones is
  cancelled, the rest of the county stays under the warning.
* A VTEC element counts only as a whole (NWSI 10-1703: class, action, office, phenomenon, significance, number and both
  time groups). NWS omits the parameter when a message has no VTEC, so a supplied `null`, empty or otherwise unusable
  value is damaged, not absent. A damaged one makes the answer partial and is never a reason to end, replace or extend anything. It
  does not weaken the valid elements beside it, nor a CAP cancellation that references its message.
* Every element applies to its own event, in the areas of its message, whatever the order. A message with `UPG` or
  `CAN` for one event and `NEW`, `EXA`, `EXB`, `CON`, ... for another therefore ends the first and starts the second.
  An `UPG` ends nothing while the event it upgrades to may be the unreadable element. If one message both ends and
  continues an event, the event continues. A message about several events stays until all of them have ended.
* What ended stays ended for older messages, also in later answers and after a restart: see "State".
* What is left of a partly ended alert is dropped once it covers no monitored county. For county codes that is exact.
  For forecast zones it can only be proven by the state, so such an alert stays until NWS drops it or it ends; NWS
  normally removes the superseded message from the active list itself.
* If two messages contradict each other (one id with different contents, or a cancellation exactly as old as the
  warning), the warning is kept and the answer counts as partial.
* An event without VTEC is identified by its CAP id. An update that references it keeps the key, also across the
  upgrade. Equal sender, name and text never make two such messages one event.
* Segments of one event with the same text are one entry that lasts until the last of them ends. Different events
  whose whole text is identical, places and protective instructions included (Extreme Heat Warning and Watch), are
  spoken once, as the more severe one; the others are preserved in `absorbed` with their own area and
  deadline. Each is updated, cancelled and expired on its own. When the spoken one ends, the next poll gives the other
  its own entry and it is announced, also when that poll fails. Only the generated opening "A <its own event> is in effect." is left out of
  the comparison; any other difference, also in the first sentence, makes both be spoken. A text of one sentence is
  never shared.

The snapshot entries have the additional fields `ugc`, `counties`, `segments` and, where needed, `absorbed`. They are
outside the spoken fingerprint: a different polling order or coverage alone never repeats an announcement. Removing a
county that had an alert of its own does change the content, so the alerts still active are announced again.
`counties` can name a county too many after a partial cancellation of forecast zones, never one too few.

### Identity

* **A CAP id is one message with one content.** If an id returns with other content, the version received first counts
  for endings; the new one is no evidence and the answer is partial.
* **An event is its VTEC key and the year (UTC) NWS issued it in.** The numbers start again at 0000 UTC on January 1,
  and an event that began before keeps its old number until it is over (NWSI 10-1703). The year comes from, in this
  order: the action `NEW` (year of `sent`); a message it references; the earliest of its begin time and the `sent` times
  of its references; an end in an earlier year; the end time it shares with a known event of that key (only `EXT` and
  `EXB` change an event's end). Otherwise it is the current year, except in January: there an ending that fits no known
  event ends nothing, and a live message is an event of its own.
* The entry's `key` in the snapshot stays without the year, as before.

### State

`WEATHER_DATA_DIR/nws_alert_state.json` holds all that one answer led to: the snapshot entries, the beep and headline
records, and the evidence (for each valid message its id, a digest of its content, times, areas, VTEC elements and
references). `active_watches_warnings.json` is the part the coordinator, the engine and the forecast read, unchanged in
place, name and format.

**Commit point.** A revision of the state names the SHA-256 of its snapshot and is valid only while exactly that
snapshot is in place. The poller first replaces the state file, which then holds the new revision and the one still
valid, and then the snapshot. The replacement of the snapshot is the one moment at which the announcement, the beep,
the wording and the history change.

| Interrupted | Readers until the next poll | Next poll, also without an answer from NWS |
|---|---|---|
| before the state was replaced | old revision | old revision; the answer is fetched again |
| after that, before the snapshot was replaced | old revision | finishes the prepared revision first |
| after the snapshot was replaced | new revision | new revision; `warn.txt` and `alert.txt` are rewritten |

* A failed write of the snapshot changes nothing; it is recorded as `local` and the next poll finishes it.
* If the state itself cannot be written, an ending could not be remembered, so none is applied. New warnings are still
  added to the snapshot, which keeps its old time and therefore soon shows as stale in Weather Health.
* Evidence is used on every answer, complete or partial. A message is refused only for an event and an area that a
  **newer** message has ended, or whose newer validity (the earlier of `expires` and `ends`) has passed. Anything sent
  later, other areas and other events are unaffected. It is not a list of blocked events.
* A newer message that is still in effect does not refuse an older one from the history alone: if the newer alert were
  lost, an older version is better than silence.
* **Evidence is kept for 7 days after a message was sent, and a message older than 7 days is not used.** The two limits
  are one constant, so no message can outlive the evidence against it, whatever end it states. There is no limit by
  number. Messages expire about 30 hours after they are sent at the latest (recorded national answers).
* A message dated more than an hour in the future can be announced but ends nothing and is not remembered.

### Cold start and recovery

A missing, unusable or outdated state cannot say which alerts NWS has ended since. The poller then works with what it
has, but marks it: `unverified_since` in `nws_alert_fetch_status.json`, and "NWS Alert Counties" in Weather Setup Status
shows "Earlier NWS cancellations may be unknown here". **Only a complete answer from NWS clears this.** Until then
warnings are announced and known ends apply, but an older message in a partial answer could announce an ended alert
again, until that message's own end.

| Situation | What happens |
|---|---|
| Fresh installation, first poll after the upgrade | No state. Entries of the old snapshot are carried. Unverified until the first complete answer. |
| Normal restart | Nothing is lost; an interrupted publication is finished. |
| State missing, unreadable or not valid | Logged. The snapshot's alerts are carried to their ends. Unverified. |
| Snapshot missing or damaged | Restored from the state. |
| Files from a backup | Alerts past their end stay ended. Unverified if the last answer in them is more than an hour old or the two files do not belong together; a younger copy counts like a short outage. |
| NWS unreachable | Known alerts run to their ends. Unverified once the last answer is more than an hour old. |
| NWS reachable again | The next complete answer replaces everything and clears the mark. |

**Procedure** after an installation, a restore or a long outage:

1. Keep an independent source of emergency alerts monitored (the EAS receiver, a NWS weather radio).
2. Start the NWS poller and wait for one complete answer. In Weather Setup Status, "NWS Alert Counties" must be ready,
   name the right counties and show a current time.
3. Compare the alerts on the station with the current list for these counties at weather.gov.
4. Only then end the independent monitoring.

**Backups.** Do not add these files to the station backup, and do not copy them from an older station directory. They
describe minutes, not configuration; a restored copy is at best unverified, and one complete answer rebuilds everything.
If a copy was restored anyway, nothing needs to be deleted: follow the procedure. Do not delete the files during active
weather.

### Invariants

Permanent tests: `test_nws_alerts_state.py` and `test_nws_alerts_authority.py`. `InvariantTests` checks them together,
with random deliveries, partial answers, outages and interruptions across a new year.

* **A.** Distinct events keep independent identities, also with the same number in another year.
* **B.** A message changes only the areas it names.
* **C.** Older or contradictory information never reverses a newer valid update.
* **D.** An incomplete answer never establishes an all-clear.
* **E.** An expired message is never eligible again, and none is eligible longer than 7 days.
* **F.** What is spoken once for several events is identical in every word about place and protection.
* **G.** Announcement, beep, wording and history belong to one revision at every moment, also after an interruption.

### Installation notes

* Quiesce every program that reads or writes these files, and record each timer's state first. The set differs per
  station, so take it from `systemctl list-timers --all` and `list-units --all`, not from this list. On KOGR: the NWS
  and AMBER pollers, the temperature announcement, the four forecast timers and the WxAlert beep timer. Wait for running
  one-shot services to finish. Afterwards restore exactly the recorded states; a timer that was off stays off.
* Until polling has resumed and Weather Setup Status shows a current complete answer, follow "Cold start and recovery".
* Restart Gunicorn first, then Monitoring. The engine needs no restart for this change: it reads the same snapshot and
  state contracts as before. (It does load the Weather model and admin at its next start, like every Django process.)
* The Update Center only moves forward. Recover an interrupted update by running the same target again or by installing
  a corrective release; returning a whole station to an earlier state is a restore from backup. Putting back only the
  old code on a station with several counties would silently monitor one of them.
* A fetch whose time limit was reached can leave its worker thread waiting until the one-shot program exits; it cannot
  change any file.

### Alerts without local observations

Alerts are polled, reconciled and coordinated whether or not `latest_weather.json` exists. A damaged file still fails
the unit, after the alerts were processed.

### End of the beep and of alert wording

The state holds every alert in effect with its headline, beep flag and deadline. The beep, the
temperature announcement and the forecast check the deadline when they run, so they stop on time during an NWS
outage too. `alert.txt` and `warn.txt` are still written; they are read only while no state belongs to the snapshot
(first poll after an upgrade, lost state), and then only if at most 15 minutes old.

The deadline is the existing one, the earlier of `expires` (when the message expires) and `ends` (when the event
ends). For a long event, `expires` can come first: if NWS then cannot be reached, or still lists only the old message,
the references stop before the event is over. Using the event's end instead is a separate change (E2).

Audio that was already generated is not changed: a temperature or forecast recording made while the alert was in
effect keeps its wording until the next one is generated. AMBER wording in the forecast is unchanged.

## Known limitations

* An occurrence carried into `_forced_next_items` from a previous hour's log is not restored after an engine crash or
  restart (no new persistence); the next coordinator nudge re-queues a still-valid generation unless it already aired.
* Generation attribution relies on one host clock (claims and `published_at` are both wall-clock stamps on the
  station); a backwards clock step during an alert could misattribute a claim.
* While a source snapshot is missing or unreadable, a pending announcement is refused (it cannot be verified); it is
  re-queued by the next nudge once the source is readable again. A permanently unparseable qualifying CAP message
  holds the AMBER snapshot at its last complete state (known expirations still apply) until it is fixed or leaves
  the feed.
* An Actual Cancel listed in the IPAWS Atom feed with a DIFFERENT event or state classification than the alert it
  cancels is not fetched (only missing classifications widen the prefilter); the alert still ends at its `expires`.
* While an AMBER alert is held, more than 25 unclassified feed entries in one cycle hold the snapshot at its last
  complete state (logged as a warning) rather than fetch them all or commit a set whose cancellations were not all
  seen. The live feed's typical count of unclassified entries has not been measured from this host.
* Validity follows the upstream feeds with up to one poll interval of lag (5 minutes); within that, the engine applies
  each committed snapshot and every known expiration immediately.
* Alerts present at the first run after installation are recorded as the baseline and are not announced until the
  effective content changes.

## Read-only preflight before release acceptance (each station)

1. Old MP3 / canonical FLAC Tracks (read-only):

   ```bash
   cd /opt/isadoraair && venv/bin/python manage.py shell -c "
   from library.models import Track, LogItem
   for t in Track.objects.filter(category__code='WxAlert').order_by('id'):
       print(t.id, t.filepath, 'ready2air=%s' % t.ready2air,
             'pending_rows=%d' % LogItem.objects.filter(track=t, played_at__isnull=True,
                                                         playback_claimed_at__isnull=True).count())
   "
   ```

   Expected: the old `WxAlert/wx_alert.mp3` Track (if any) has `ready2air=False` (retired per
   `docs/WEATHER_SPEECH_FLAC.md`). r0137 never selects it, but it should not stay eligible.
2. Only `amber_poll.py` is scheduled for AMBER (never `amber_alert.py` directly):
   `systemctl cat amber-alert-poll.service | grep ExecStart` and `grep -rl amber_alert /etc/systemd/system`.
   The AMBER poll timer/service are station-installed (not in `deploy/`); check KOGR and WRJE separately.
3. After installation, inspect the existing `wx_alert_state.json` and Weather Diagnostics' `wx_alert_state`
   fact. An unchanged silent baseline can legitimately survive the first coordinator pass.
