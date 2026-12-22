# Combined Weather/AMBER spoken alert (r0137, iWeather)

One spoken announcement, `WxAlert/wx_alert.flac` (one Library Track, title **Weather Alert**), reads every new or
materially changed NWS watch/warning and AMBER-family alert in full and mentions the other NWS alerts in effect by
their reminders (iWeather; "Announcements, delivery and reminders" below). It is an ordinary track inserted at the next track boundary;
nothing is mixed over, ducked or interrupted, and the Weather Alert Beep is unchanged.

## Pieces

| Piece | Role |
|---|---|
| `weather_ingest/update_local_wx_data.py` | NWS poll (every 5 min) for the configured areas. Writes `active_watches_warnings.json` (iWeather: "The snapshot" below): entries in effect with `key`, spoken fields, `material`, validity and `segments`, in station order. Then runs the coordinator, then renders again routine audio whose alert words are no longer current, then (on a headline change) `current_temp.py`. |
| `weather_ingest/amber_poll.py` | IPAWS poll (every 5 min). Writes `active_amber_alerts.json` only when the feed AND every candidate CAP message were retrieved AND interpreted (a transport failure, unparseable XML, a missing/empty/undefined mandatory root element -- identifier, sender, sent, status, msgType, scope --, malformed `<references>` (any entry that is not a well-formed `sender,identifier,sent` with a valid CAP dateTime; one bad entry rejects the whole message), an Actual Alert/Update without `<info>` or whose `<info>` lacks a valid category, event, urgency, severity or certainty, or an Actual Cancel referencing nothing keeps the previous snapshot; optional CAP elements are not required). Candidates are the feed entries classified with a configured event AND state, plus -- only while an Actual alert of interest is held -- entries whose summary LACKS an event and/or state classification (an info-less Cancel can look like that); at most `MAX_UNCLASSIFIED_CAP_FETCHES` (25) of those per cycle, above which the cycle keeps the previous snapshot. Entries classified with another event or state are never fetched. Root fields are parsed without `<info>` (a Cancel may have none). Only `status` Actual messages have authority: an Actual Cancel retires what it references, an Actual Update supersedes what it references (chains, any feed order). A reference names a message by its complete CAP 1.2 identity -- the referenced sender, identifier and sent time -- never by identifier alone: sender and identifier match exactly, `sent` is compared as the instant it denotes (16:00-06:00 equals 22:00+00:00), and the referencing message's own sender is irrelevant; another sender's alert sharing an identifier is left active; Test/Exercise/System/Draft messages never air and never cancel or supersede anything. Writes `[]` when AMBER is disabled. Then runs the coordinator. |
| `weather_ingest/wx_alert.py` | **The coordinator** and the only producer of `wx_alert.flac`. `amber_alert.py` is a wrapper that runs it. |
| `WEATHER_DATA_DIR/wx_alert_state.json` | The coordinator's record (`isadoraair/wx_alert_state.py`, schema 2): `generation`, `items` (what it says: source, key, kind full/reminder, text) and their `fingerprint`, `active`, `valid_until`, `published_at`, the published file's `audio` identity, `announced`, `delivered_at`, `last_delivered_at`, `sources`, `excluded`, `last_error`. |
| `manage.py wx_alert_delivery` | Read-only: when the generation published at a given time first aired (`played_at`), for the coordinator. |
| `library/services/wx_alert_playout.py` + engine | Idempotent synchronization of `insert_urgent` WxAlert nudges, the final deck-open check, and carrying a pending occurrence across hour adoption. |

## Coordinator pass (under `WEATHER_DATA_DIR/.wx_alert_coordinator.lock`, bounded wait)

1. Read both snapshots. Source states: a readable list (possibly a confirmed-empty one) is known; an AMBER snapshot that
   is absent because `AmberAlertConfig.enabled` is False is known and empty (`disabled`). Everything else is
   UNKNOWN and never means "no alerts": a missing file (never produced yet, or lost), a pre-r0137 NWS snapshot
   (entries without `key`; rewritten by the next NWS poll), or a malformed one. While any source is unknown the pass
   changes nothing: no first-run baseline is recorded (it waits for every source), and an existing announcement is
   neither withdrawn nor shrunk (`last_error` records a missing/unreadable snapshot). The engine refuses to start an
   occurrence it cannot verify against the current sources (below), so nothing obsolete is authorized meanwhile.
2. Apply validity (NWS: an entry's description while `detail_until`, its reminder while `valid_until`; AMBER and
   older entries: `expires`/`ends`) -- this keeps working during a feed outage -- and exclude entries with no
   authoritative end at all (listed in `excluded`).
3. If the pending generation has aired (`wx_alert_delivery`), retire it and record its full readings as `announced`.
4. Decide what to say: the full description of every alert that is new or materially changed, then the reminders of
   the other NWS alerts; else, with timed reminders on and their interval passed, the reminders; else nothing.
5. * **First run** (no record) and **upgrade** (an r0165 record): the alerts in effect are recorded as already
     announced (the existing "first run is silent" rule). Every later genuine change is announced.
   * **Unchanged and not yet aired**: no synthesis and no publication; refresh `valid_until` and send the idempotent
     engine nudge (this is the retry path).
   * **Nothing to say**: new generation, `active: false`. No pending occurrence may start.
   * **Changed**: synthesize every clip (all-or-nothing), concatenate one calibrated FLAC, re-check that the sources
     did not change meanwhile (else discard the candidate unpublished; the next pass publishes the latest), publish
     through the guarded `publish_weather_asset` command, record the new generation
     (`published_at`, confirmed `audio` identity, `valid_until` = earliest end, `fingerprint`, `sources`), then nudge the engine
     unless the sources changed while publication ran, in which case no nudge is sent (the generation is already
     refused by the engine) and the pass the changing poller started replaces it.

   The steps are separate, and each failure is retried differently (a delivery question that cannot be answered
   leaves everything as it is, records `last_error` and is asked again next pass):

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
  audio must be the file on disk, every item must still be exactly what the current source snapshots say for that
  alert (description still current, or reminder still in effect), AND no current alert with new content may be
  missing from it (`isadoraair.wx_alert_state.playback_decision`, local file reads only). A cancellation, update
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
* `weather/diagnostics.py` identifies a local processing/publication failure immediately, even when the previous
  snapshot is fresh. Both `watch_warnings` and `nws_alert_coverage` require attention, and the watch/warning summary
  is labelled as the last committed snapshot. For an upstream outage, the existing freshness allowance applies.
  The status record must be a coherent, fresh failure: `ok` exactly false, a known `kind`,
  timezone-aware `checked_at` and `failing_since`, neither in the future, `failing_since` not after `checked_at`, and
  `checked_at` within 15 minutes (an older record means the updater stopped, which stays plain staleness). Any invalid
  record is ignored and the original plain staleness text stands -- no cause is inferred. `upstream`: `... The NWS
  alerts fetch has been failing for 14 min (HTTP 503); the last snapshot is kept until it succeeds.` `local`: `...
  The NWS alerts answer could not be processed or published on this station for 14 min (<error>); the last snapshot
  is kept until it succeeds.` The fact's evidence carries `nws_alert_fetch`. A successful complete snapshot
  publication clears the local failure.
* The Weather Health probe (`monitoring.services.probes.probe_weather`) adds `degraded_details` (and, when critical,
  `needs_attention_details`): each fact's own summary keyed by fact key. `reason` and `degraded_keys` /
  `needs_attention_keys` are unchanged. Recent Events and notifications therefore show the cause when the row is
  expanded.

Not covered: `amber_poll.py` has its own failure handling and is unchanged.

Since iWeather the record has two more kinds, `config` and `partial`, and the fields `counties` (the areas polled)
and `last_complete` (the last complete answer: time and areas), shown by Weather Diagnostics' NWS coverage fact.

## iWeather NWS alerts

iWeather (first release) is the native alert foundation: several areas in one request, one snapshot, spoken text that
says where and until when, announcements of what is new only, delivery from the engine's own evidence, timed
reminders for stations without Weather rotation slots, and routine audio that attempts to drop ended alerts within one poll.
No personal weather station is needed for any of it.

### Coverage and the new-station gate

`WeatherConfig.nws_alert_areas` is one home county followed by up to seven more NWS counties or public forecast zones,
in any states (8 at most). NULL (the state after the upgrade) means the single `nws_alert_zone`, exactly as before.
`isadoraair/nws_counties.py` holds the only validation rules (admin form, model and poller), with the shipped county and
zone catalogues (`docs/NWS_COUNTY_CATALOGUE.md`) and no network request.

* The home area must be a county: a forecast-zone query omits county-based alerts such as tornado and severe
  thunderstorm warnings. Additional forecast zones are allowed.
* A list is usable as a whole or not at all. An unusable one is a failed poll of kind `config`: the last snapshot is
  kept, with no fallback to the single code and no empty success.
* Admin: the home county with a type-ahead list; additional areas in Django's searchable two-box selector (name, state
  and code), duplicates and the limit refused. NWS discovery's Apply makes the discovered county home and keeps the old
  home as an additional area.
* **New station:** `WeatherConfig.load()` creates a new station's row with `alert_confirmation_required`. Until an
  operator confirms the areas (`alerts_confirmed_at`), alerts are polled and recorded, but nothing is announced,
  reminded, beeped or sent as alert text (`alerts_enabled` is False in `dump_weather_config`; every spoken field of the
  snapshot is empty and `beep` is False). An upgraded station keeps alerts on, unchanged. Weather Diagnostics' NWS
  coverage fact says when alerts are held.
* **Alert types** (`WeatherAlertType`, drag-sortable): announce, reminder, beep and critical, each independent.
  Filled in once from the earlier rules (Watch/Warning announced and reminded, the beep trigger list's substring
  match -- an empty list stays empty -- and the WRJE priority order). Types not in the list: announced when a Watch or
  Warning, reminded, and beeped by the trigger list.
* **Order:** critical types first when `critical_override_enabled`, then alerts in the home county, then the type
  order.

### Request

One request per cycle with one comma-separated `zone` parameter, sorted and without duplicates (NWS honors only the
last of several `zone` parameters). A connection error, timeout, 429 or 5xx is retried after 5 s and 10 s. Each attempt
may take 12 s and everything together 45 s of real time. HTTP 400 means the code list was refused (`config`) and is not
retried. Records whose `status` is not Actual are never used.

### The snapshot

`active_watches_warnings.json` is the one NWS record every consumer reads: the coordinator, the engine, the beep, the
temperature announcement and the forecasts. It is replaced atomically. There is no second state file and no history
across polls.

| Answer | Adds alerts | Absent alert | Explicit update or cancellation |
|---|---|---|---|
| Complete | yes | over | applied |
| Partial: a damaged record, a further page, unusable pagination, contradictory messages (kind `partial`) | yes | kept until its own end | applied, per VTEC event and area, as far as that message is valid evidence |
| Failed: no answer, not a valid alert list, unusable setting; or the snapshot cannot be written (`local`) | no | kept until its own end | none |

* Within one answer, live messages are grouped per VTEC event (office.phenomenon.significance.number, the entry's
  `key`; a message without VTEC is identified by its CAP id, and an update that references it keeps the key). One
  event can consist of several live messages for different areas with different details; each stays.
* An answer is complete only if it has no `pagination` member. A valid `pagination.next` means further pages (not
  fetched); anything else there makes the answer partial.
* A message ends or replaces an earlier one only for the VTEC events it names, in the areas it names, or by reference.
  A VTEC element counts only as a whole; a damaged one makes the answer partial and ends nothing.
* A partial answer carries the earlier segments still in effect, less the areas a message of this answer, at least as
  new, ends or restates; it never merges different descriptions, areas or deadlines of one event.
* Carried segments are dropped once provably outside the configured areas (a county removed by the operator ends its
  alerts at once). The current answer is trusted as NWS selected it.
* Segments of one event with the same description, advertised end and reader deadlines become one entry with a
  `segments` list. Different endings or validity deadlines remain separate entries and expire independently.
  Each geographic opening is spoken. Identical detail within one event is read once per recording.
  NWS siblings with one text and the same areas (Extreme Heat Warning and Watch) are read once, by the first in
  order; the other keeps its own validity and reminder and is read in full when the first has ended.

### Validity

Every segment carries two deadlines, applied by each consumer at each use (the engine, the coordinator, the beep, the
temperature announcement and the forecasts), so they hold between polls and during an outage:

* `detail_until` -- the full description may be read: the earlier of the message's `expires` and `valid_until`.
* `valid_until` -- the alert is in effect (its short reminder, the beep): the earlier of the event's end (`ends`, else
  `expires`) and **24 hours after the newest NWS evidence** for it (`evidence_at`).

`evidence_at` is the poll time for a complete answer. For a partial answer it is the newest message's `sent`, and an
earlier identical segment keeps its own evidence only if that is newer: the same old information appearing again in
another incomplete answer never extends it. A genuinely new message in a partial answer is valid on its own, also after
a long incomplete period.

After `detail_until` the description is not read again as though it were current; the reminder becomes "According to
the last update from the National Weather Service, a ... remains in effect for ... until ...". Weather Diagnostics
names such alerts ("only its short reminder airs").

### Spoken content

Each entry opens with the hazard, this station's affected areas and the end in the station's time zone, followed by
what NWS says and its instructions:

> A Severe Thunderstorm Warning is in effect for Kent and Sussex counties in Delaware and Caroline and Talbot counties
> in Maryland until 10:15 PM. At 9:23 PM Eastern Standard Time, a severe thunderstorm was located over Agner, ... For your protection move to
> an interior room on the lowest floor of a building.

* Areas follow local usage: counties and parishes said together, independent cities, Alaska boroughs and territories
  as named, "the ... area" for a forecast zone, the state when states mix; home area first.
* The end is said without a day within 12 hours, else with the weekday (within 6 days) or the date.
* Statements continuing a convective warning speak the storm's current position. NWS narrative times ("923 PM EST")
  preserve the stated source time and speak the named time zone. Structured warning ending times use the station's
  configured time zone.
* `reminder` is the opening sentence; `reminder_stale` its "according to the last update" form.
* `material` decides whether an alert is new: the event, what NWS says and advises (without the storm's latest
  position), the advertised end and the NWS areas. Message ids, send times, headline wording, the order and the
  station's own coverage are not material. An added area is material; a removed one is not.

### Announcements, delivery and reminders

The coordinator (`weather_ingest/wx_alert.py`, "Coordinator pass" above) reads an alert's full description when it is
new or materially changed, and only until that reading has actually aired. Delivery is the engine's air-start
evidence: the earliest `played_at` of an occurrence claimed for the generation, asked through the read-only
`manage.py wx_alert_delivery --published-at` while a generation is pending. An aired generation is retired and its
readings are recorded in the state's `announced` (pruned once each alert has ended), so a restart never replays them.

* An announcement reads what is new first, then mentions the other NWS alerts in effect by their reminders.
* A reading that has not aired is never dropped: if another alert ends first, the replacement still reads it.
* Failure to enqueue an engine synchronization command is recorded in the pending generation's `last_error`
  and reported by Weather Health. A later successful retry clears the error without republishing unchanged
  audio. Normal pending, already-delivered and duplicate-prevention outcomes follow the existing authority.
* The engine refuses a pending generation while a current alert with new content is missing from it; the poll that
  committed it runs the coordinator, which replaces the generation.
* **Announce and Reminder per alert type** decide what each product says (below). Beep and RadioText eligibility are
  independent of both.
* **Timed reminders** (`timed_reminders_enabled`, `timed_reminder_interval_minutes`, default 30, 10-240), for stations
  without Weather rotation slots: a reminder of every NWS alert in effect once the interval since the last alert that
  actually aired has passed. A pending reminder stays due; it never replaces an announcement that has not aired; an
  initial or changed alert does not wait for the interval. AMBER alerts are never reminded. Off by default.

#### What Announce and Reminder do, per product

All four are subject to the NWS master switch, the coverage confirmation of a new station, validity (message and event
ends, the 24-hour ceiling) and announcement safety.

| Announce | Reminder | WxAlert (urgent) | WxTemp | WxObs and WxForecast |
|---|---|---|---|---|
| off | off | nothing | nothing | nothing |
| off | on | no full announcement; a timed reminder only when timed reminders are on and due | short reminder | short reminder |
| on | off | full announcement when new or changed; no timed reminder | no alert wording | current full description |
| on | on | full announcement, and timed reminders when on and due | short reminder | full description while current; after its NWS message expires the stale-source reminder ("According to the last update from the National Weather Service ..."); never both for one alert |

A reminder-only alert (Announce off, Reminder on) therefore needs **no** `wx_alert.flac`: it is carried by the routine
products. Two segments of one event with different deadlines or areas are separate lines; identical lines are spoken once.

#### How Weather Health tells an active alert from an announcement that needs an artifact

`generated_artifact:wx_alert` asks the coordinator's own decision (`isadoraair/wx_alert_decision.py`, shared with
`weather_ingest/wx_alert.py`, read-only) whether an announcement is required **now**, not whether an alert is active:

* nothing in effect, or alerts in effect that need no announcement now (reminder-only, already announced, recorded at the
  baseline, timed reminders off or not yet due): *not applicable*, with the reason in the summary;
* an announcement required and published (the coordinator's record, fingerprint and file identity agree): *ready* when
  the file and a Ready-to-Air Track exist, otherwise *needs attention*;
* required and not yet published: *not applicable* yet (being prepared: the summary gives the elapsed and the allowed time;
  before r0170 *degraded*, which notified the operator of every timed reminder) for one bounded, non-renewing allowance (one poll cycle, 300 s, plus one
  coordinator run, 330 s) from `required_since` -- the first coordinator pass that found it required, kept through polls,
  retries and changed content until a generation is published or nothing is required (`wx_alert_state.json`, additive and
  optional) -- then *needs attention*; at once when the coordinator recorded a failure or the published file is missing or
  was replaced. Before a pass has recorded it, the allowance runs from the newest poll that could have brought the alert;
  a timed reminder from its due time. A run of the coordinator that fails before recording anything (cannot be launched,
  exits nonzero, or is stopped at its timeout) is recorded by the poller that started it (`wx_alert_coordination_nws.json`,
  `wx_alert_coordination_amber.json`, one writer each, atomic, evidence only). While the newest run of either poller
  failed, a required announcement is *needs attention* at once; the next successful run overwrites the failure;
* a source that could not be read at the first run (`awaiting_baseline`) is baselined by the coordinator the first time it
  can be; Health applies the same shared policy (`wx_alert_decision.finish_baseline`), so that source's alerts are not
  "required" while the other source stays independent;
* a source that cannot be read, is stale or unconfirmed, or an unreadable coordinator record: *degraded* (unknown is
  never "no alerts").

An older playable file never satisfies a newly required announcement. Provenance, Track readiness and a failed delivery
stay critical. Diagnostics write, render, publish and acknowledge nothing.

### Routine audio with alert words

The temperature announcement and the forecasts are rendered on their own schedules (a forecast only a few times a day)
and air in rotation until the next render. Each records, after a successful delivery, the alert lines it spoke and its
own command (`WEATHER_DATA_DIR/alert_words/<product>.json`; only `current_temp.py` and `wx_forecast.py` may be named).
After every NWS poll, a product whose recorded lines are no longer what it would say now -- cancelled, ended, message
expired, description changed -- is rendered again at once (synchronously, 300 s limit; retried after the next poll on
failure). When regeneration succeeds the target is one poll (5 minutes) plus a render. A product that spoke no alert
is never re-rendered by this; new
alerts reach the forecasts at their next scheduled (or manual) render, and the temperature keeps its headline-change
trigger. A forecast's record also lists the short **reminders** it spoke (`reminders`, optional; an older record has
none): it is rendered again once one of them is no longer current -- cancelled, expired, replaced by a description or by
the stale-source wording, or its source or type switched off -- but a newly current reminder does **not** render a
forecast; it appears at the next scheduled or manual regeneration. One selection (`nws_alerts.forecast_lines`) both
renders the forecast and decides whether a recorded one is outdated.

If a render fails, guarded publication retains the last-known-good audio. That audio can temporarily continue to
contain outdated warning wording. The poller retries stale products on subsequent cycles and records unresolved
failures in `WEATHER_DATA_DIR/routine_alert_refresh.json`. Weather Health reports these as degraded (warning).
Automatic retry subprocesses use the ordinary Monitoring notification transitions, cooldowns and recovery instead
of sending their own render-failure emails on every retry. A successful exit alone does not prove recovery; the
delivered alert-word record must show that the outdated wording is gone. This accepted policy requires Weather
Health monitoring to be enabled, with appropriate warning notifications configured and operational management
email delivery available; it is an installation and WRJE cutover prerequisite.

If regeneration remains unsuccessful and obsolete warning words are airing, the operator can temporarily suppress
only the identified product. Identify its canonical Track and the relevant rotation slots or scheduled log entries,
record their current settings, then remove/suspend those selections and check the upcoming log for any already
queued entries of that Track. Clear Ready to Air if appropriate; a subsequent successful publisher may set it again,
so do not rely on that flag alone. Leave the NWS poller, WxAlert, beep, unaffected routine products and independent
weather/EAS coverage operating. Diagnose the observation, voice, forecast or guarded-publication failure, confirm
the replacement and current wording, and restore the recorded selection/schedule only after verifying recovery.
No deletion, renaming, Track recreation or bypass of the guarded publisher is required.

### Weather media analysis (D4-P)

`Category.analysis_backend` (nullable) overrides the global analysis backend for one category, through one resolver
(`library/services/analysis_backend.py`) used by guarded preparation, Track synchronization and every reanalysis entry
point. Weather categories (including WxAlert) are set to D4-P when blank; an operator's explicit choice is kept. D4-P is
not activated globally and existing media is not reanalyzed.

### Alerts without local observations

Alerts are polled, reconciled and coordinated whether or not `latest_weather.json` exists.

### Installation notes

* Migrations `library.0110` and `weather.0010` are additive (nullable or literal-default fields, one help-text-only
  change, one new model).
* Before installing, confirm Weather Health monitoring is enabled with warning notifications configured and
  management email delivery working (the routine-regeneration policy depends on it).
* Restart Gunicorn, the **engine** and Monitoring (the updater's order): the shared reader changed (state schema 2,
  per-item validity).
  An engine still running older code refuses every schema 2 record (no alert can start) until it is restarted.
* The first coordinator pass replaces an r0165 record silently: alerts in effect count as already announced, the
  generation continues. Install when no spoken alert is pending.
* Until the first NWS poll after installation, the beep and the alert wording of routine audio rely on the new
  snapshot fields and stay off (`alert.txt`/`warn.txt` are no longer read); they return at that poll (5 minutes).
* Quiesce, recording each timer's state first: the NWS and AMBER pollers, the temperature announcement, the four
  forecast timers, the WxAlert beep timer and the analyzer, and wait for running one-shot services and coordinator children. Restore
  exactly the recorded states afterwards.
* The Update Center only moves forward. Putting back only the old code on a station with several areas would silently
  monitor one of them.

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
* Alerts present at the first run after installation, or at the upgrade from r0165, count as already announced and
  are read in full only when they change materially.
* There is no history across polls: an event that ended and is listed again in a later incomplete answer (an older
  message still served) is in effect again until its own end, and read in full again if its material differs from
  what aired.
* While AMBER is enabled but its snapshot is missing or unreadable, no NWS alert can start either (the sources are
  verified together). Weather Diagnostics names this; a station must either run the AMBER poller or turn AMBER off.
* Routine audio is refreshed after its alert words stop being current. Failed regeneration retains last-good audio
  and can leave outdated wording airable until successful retry or operator suppression; Weather Health reports
  the unresolved condition.
* Routine regeneration runs synchronously after the coordinator (300 s limit per stale product). A regeneration
  that hangs to its limit delays the next NWS poll; the current poll's urgent announcement is published first.
* Weather Health is one combined Monitoring check. A routine regeneration failure that coincides with another
  degraded Weather fact is listed in its details but does not produce a separate transition email.
* A material change is decided by the normalized text: an NWS rewording of the hazard or instructions is read in full
  again, as is an extension of the end.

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


## RadioText

NWS and AMBER alerts can also appear on RBDS RadioText, from the same snapshots, validity and switches as the
announcements: [IWEATHER_RBDS_RADIOTEXT.md](IWEATHER_RBDS_RADIOTEXT.md). It adds a per-type RadioText choice and a
separate AMBER RadioText switch, both off or blank until chosen. An unreadable snapshot is unknown there as here: it
never counts as "no alerts".
