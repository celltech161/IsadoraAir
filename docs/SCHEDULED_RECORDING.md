# Scheduled program recording (2.1-B, Releases B and D)

Release B records programs automatically, using the recorder from Release A
(see `docs/AIRCHECK_RECORDER_FOUNDATION.md`). Nothing about manual recording
changes. There is still one recorder process with one shared PCM capture and
at most one open recording intent. Scheduled recordings are ordinary
recordings whose authority is `scheduler:<occurrence UUID>`. They use the same
command authentication and ownership, the same durable idempotent receipts,
linked legs, asynchronous finalization and publication, formats, destination,
maximum duration, slow-storage handling and interruption recovery.

Release D adds pre-roll and post-roll handles to Follow Program recordings,
the "Rotation or Playlist Name - YYYY-MM-DD" Program Name default and
identity-based Library artist and title, per-file actions in Recording
History, the operator badge vocabulary (Scheduled, Inherited, Excluded) and
the shared cassette control. See "Release D" notes in each section below.

## Pieces

| Piece | Where | What it does |
| --- | --- | --- |
| Program provenance | `library.0104`, `log_builder` | Each built hour records its segment plan (`PlaylistLog.segment_plan`), and each generated row records its segment (`LogItem.segment_minute`). |
| Rules | `aircheck.RecordingRule` | What to record, in four scopes, with exceptions. |
| Resolution | `aircheck/scheduling/timeline.py`, `resolve.py` | Turns logs and the schedule into program runs, and rules into occurrences. |
| Evidence | `aircheck/scheduling/evidence.py` | Finds a program's actual on-air start and end from the engine's existing play records. |
| Coordinator | `aircheck/scheduling/coordinator.py` | One thread (`manual-scheduler`) in the recorder service. It sends Start and Stop through the recorder's authenticated socket. |
| Occurrences | `aircheck.RecordingOccurrence`, `RecordingCoverage` | Durable record of every airing that was due, and of which recordings covered it. |
| UI | `/recording/`, Schedule cassette, Console, Monitoring | Operator workspace and controls. |

## Rules

| Kind | Scope | Fields | Precedence |
| --- | --- | --- | --- |
| `occurrence` | the program at one schedule position on one date | `date`, `start_minute` | 3 (specific) |
| `weekly` | the program at a weekly schedule position | `weekday` (Mon=0), `start_minute` | 2 |
| `rotation` | every airing of a Rotation | `rotation` | 1 (content-wide) |
| `playlist` | every airing of a Playlist | `playlist` | 1 |
| `clock` | a standalone clock window, on one date or on weekdays | `clock_start`, `clock_end`, `date` or `weekdays` | 3 with a date, otherwise 2 |
| `date` | a whole date (exceptions only) | `date` | 2 |

* **Actions.** A rule records (`record`) or excepts (`skip`). An exception
  with a parent suppresses only that parent rule. An exception without a
  parent suppresses records at its own precedence level and below. For
  example, a weekly position exception stops a Rotation rule there, but not a
  rule for that specific date.
* **Specific-date and position exceptions.** These are `date`, `occurrence`
  or `weekly` skips, usually with a parent.
* **What a rule targets.** A rule names a schedule position or content. It
  never names a log item, a title or an hour.
* **Overlapping rules.** When several rules select the same airing, the airing
  is recorded once. The occurrence lists every rule ID, and the
  highest-precedence rule supplies the mode, Library preference and label.
* **Timing mode.** Each recording rule sets `mode`, either follow program or
  follow clock. A standalone clock window always follows the clock.
* **Library preference.** Each recording rule sets `library`: inherit, on or
  off. It decides whether the published file is registered in the Library.
  Inherit uses the station's Aircheck setting.
* **Validation.** `aircheck/scheduling/rules.py` checks that each kind has
  exactly its own fields, that windows use whole minutes, and that only
  exceptions have parents.

## Occurrence identity

A *program run* is a maximal stretch of the same content (Rotation or
Playlist) on air. Runs come from:

1. `segment_plan` on logs built after this release (provenance `log`);
2. the schedule for hours with no log yet (provenance `schedule`);
3. a log built before this release, which has no plan (provenance
   `unverified`).

Contiguous segments of the same content merge across hour boundaries, so a
three-hour show is **one** occurrence and one recording. It is never split by
hour.

* **Program occurrence key.** `run|<kind>:<id>|<UTC start>`. The key does not
  depend on the run's end, which can change when the schedule is edited.
* **Clock occurrence key.** `clock|<UTC start>|<UTC end>`.
* **ID.** `uuid5(namespace, key)`. The same airing always gets the same ID
  across restarts and rebuilds.
* **No provenance.** The coordinator never guesses which content an unplanned
  log row belongs to. Such an occurrence is recorded **by the clock**, over its
  scheduled window, with the note `provenance_unavailable`. The workspace says
  "Built before program tracking: recorded by the schedule clock".

## Timing

### Follow program (actual air)

* **Start.** The occurrence starts at the first audible element attributed to
  it: `LogItem.played_at` or `PlayEvent.started_at`. That includes opening
  elements and the legal ID.
* **End.** It ends at the start of the next program's first element. If that
  is not observed, it ends at the last attributed element's confirmed end
  (`ended_at`, or `PlayEventSegment.last_confirmed_at`) plus the calibration
  margin Δ.
* **Handles (Release D).** The Admin pre-roll and post-roll (0–15 s, the same
  values Follow Clock uses) also apply to Follow Program recordings:
  * opening = actual on-air start − pre-roll;
  * closing = actual on-air end + max(post-roll, Δ). Δ is the end margin
    below, so a post-roll shorter than Δ changes nothing.
  * With both set to 0 a Follow Program recording is exactly what Release B
    recorded.
  * Handles are applied once per recording. A continuation leg, a rollover
    leg after the maximum duration, and a restart after an operator's manual
    recording never add pre-roll again. Pre-roll is taken from the 120 s ring;
    when the ring no longer holds it, the shortfall is reported, never
    invented.
  * Two adjacent programs whose handles overlap share one file when the
    successor is observed in time (the "Adjacent programs" rules apply to the
    padded windows; see the bounded handoff and its known limitation below).
  * **Closing boundaries (corrections D1.1).** A recording that closes at an
    instant the station already established ends there, once, and is never
    padded again: a scheduled close whose program end had not yet been
    observed, a Start placement the recorder refused, a Stop whose reply was
    lost and is resent, a cancellation from the workspace, and a Console Stop
    of a scheduled recording all close at that instant (a scheduler-opened
    recording gets no extra post-roll there). Only an ordinary Manual Stop of
    a manual recording keeps the configured post-roll. A cancelled occurrence
    stops at the cancellation, not at its post-roll, and cancelling never
    restarts a post-roll already under way.
  * **Handle snapshot (corrections D1.2).** An occurrence keeps the handles in
    force when it was admitted to a recording. A waiting occurrence that has
    not yet been admitted takes the current Admin values, so a change made
    before a program begins applies to it, and a change made while it records
    does not.
  * The occurrence's outcome reports `handles`: requested and actually
    captured pre/post seconds. Captured coverage of the program itself is
    unchanged by handles.
  * Handles are not latency or StereoTool compensation. They add station
    audio around the program; they do not shift it.
* **The nominal end does not stop it.** While the program is still on air the
  recording continues. A program that is never observed to end is concluded
  30 minutes past its nominal end. Its outcome carries the note
  `end_not_observed`, which the workspace shows. Fades and overlaps are covered because the end is the next program's first
  audible start.
* **Δ.** Δ is `AIRCHECK_SCHEDULE_END_MARGIN_MS`, a setting that defaults to
  500 ms. It is the station boundary calibration that Release A left to the
  caller.
* **Placement.** Starts are placed at the observed instant with `hold_back`
  set, so audio from before the decision is taken from the 120 s ring. If the
  ring no longer holds that instant, the recorder clamps the Start and reports
  the shortfall. The occurrence then records the late start truthfully.

### Follow clock

* **Window.** The recording runs from the window start minus the Admin
  pre-roll to the window end plus the Admin post-roll. Pre-roll and post-roll
  are the Release A values, 0–15 s.
* **Midnight.** A window may cross midnight, for example 11 PM–1 AM.
* **DST.** A local time in the spring-forward gap moves to the transition. An
  ambiguous fall-back time takes its first occurrence.
* **Late starts.** A Start issued after the window began is placed at the
  window start when the ring still holds it. Otherwise it is clamped, and the
  shortfall shows in the captured coverage. The occurrence is never reported
  complete when it is not.

The capture clock is the recorder's own. Completeness is preferred over
sample-exactness. There is no new clock-sync, drift or reconstruction
machinery.

## Adjacent programs

When B is due while A's recording is open:

1. **Sequential.** If A ends (with its post-roll) at or before B begins, A is
   stopped, then B is started. B's Start is placed back into the ring.
2. **Split.** If they overlap by at most 90 s (`SPLIT_BUDGET`), and the
   recorder's in-process probe says B's begin will still be in the ring with
   at least 15 s to spare, A is stopped at its end and B gets its own
   recording from the ring. The result is two complete files.
3. **Combined.** In every other case B is added to A's recording (coverage
   role `associated`), and the occurrence says *combined*, naming the program
   it shares a file with and why. The reasons are
   `overlap_beyond_split_budget`, `previous_program_still_airing` and
   `within_open_recording`. A combined recording ends at the last end of the
   programs it carries.

No part of either program is given up. There is never a second pipeline.

**Bounded handoff (corrections D1.2).** When a recording reaches its closing
boundary, it waits at most `HANDOFF_SECONDS` (the recorder's 3 s hold-back
minus one 1 s tick, so 2 s; never more than the file's remaining duration
allowance) for a successor whose pre-roll would reach back into it. A
successor observed in that time joins the open recording (*combined*). The
recorder hands audio to its encoder 3 s late, so a Stop placed at the boundary
after that wait still cuts at exactly the boundary. If no successor is
observed, the recording closes at its boundary as before.

**Duration allowance (corrections D1.3).** A program that joins an open
recording is charged its padded opening once against the file's maximum
duration, so the allowance is a fixed deadline. A duration rollover carries
that deadline into the next file instead of granting a fresh allowance.

## Manual recordings

* **A manual recording is already open when an occurrence is due.** The
  occurrence is associated with it (coverage role `manual`). The manual
  recording is never stopped, renamed or split, and no competing recording is
  started. Coverage is reported from the manual recording's actual capture.
* **A manual Start while a scheduled recording is open.** The recorder answers
  busy, exactly as before.
* **Console Stop (corrections D7).** Who may stop which recording is
  described in `docs/MANUAL_AIRCHECK.md` ("Recording ownership"). In short:
  an operator stops the manual recording they started, without confirmation,
  as long as it does not carry scheduled coverage. A scheduled recording, or
  a manual recording carrying scheduled coverage, can be stopped only by an
  account holding the station override `aircheck.stop_any`. For a scheduled
  recording the server returns 409 with the exact text "A scheduled recording
  is in progress! Cancel anyway?"; confirming cancels the affected
  occurrence(s) first (`operator_stopped_recording`), then sends the Stop.
  Declining leaves it recording.
* **Admin disable (corrections D7).** Disabling Aircheck while a recording is
  open needs the same authority as stopping that recording: the account that
  opened it (when no scheduled coverage is attached) or the override.
  Disabling stops scheduled recordings too, and the due occurrences are
  reported missed with the reason `recorder_disabled`.

## Recovery

* **Continuation gate.** The recorder's continuation step asks the coordinator
  before it continues a scheduler-opened recording after an interruption. This
  is `Recorder.continuation_gate`, the only change to the foundation; see that
  document. The coordinator answers:
  * **wait** (no answer yet). For a program, that means not yet observed back
    on air. For a clock window, it means the window is not active by the
    plausible clock.
  * **continue**. The program is airing again (`airing_now`), or the clock
    window is active.
  * **decline**, with the reason `scheduled_occurrence_ended`,
    `scheduled_occurrence_cancelled` or `scheduled_occurrence_unknown`.
    `Authority.decline` then ends the waiting intent.

  A recorder without a coordinator only waits. It never continues a scheduled
  recording on its own.
* **Release A safeguards.** RTC plausibility, the maximum duration, the
  continuation window and count, and restart suppression all still apply
  first. NTP is not required.
* **Closed recordings stay closed.** A recording that was durably closed is
  never reopened. If an occurrence is still eligible, it gets a **new**
  recording, linked as more coverage and reported *recovered*, up to
  `MAX_STARTS` (6) Starts per occurrence.
* **No duplicate Starts.** Every Start and Stop has a durable ID derived from
  the occurrence: `uuid5(occurrence, "start:<n>")` and
  `uuid5(occurrence, "stop:<root>:<attempt>")`. The ID is stored before the
  command is sent. A resend after a lost reply or a crash gets the recorder's
  receipt back instead of a second recording. A scheduled recording that no
  active occurrence wants is stopped (`stop_orphan`).
* **Playback recovery.** Unchanged and not driven by the coordinator.

## Cancellation and suppression

* **Upcoming.** *Skip this one* in the workspace cancels that one occurrence.
  Its rule and every other airing are untouched. An upcoming occurrence that
  was never materialized is created in the `cancelled` state so it stays
  suppressed.
* **Who may cancel (corrections D7).** A scheduled occurrence is authorized
  independently of the operator, so `aircheck.control` alone cannot cancel
  it. An upcoming occurrence (nothing recording it yet) can be skipped by a
  rule editor (`aircheck.control` and `schedule.edit`) or an override holder.
  An occurrence that has begun (active, ending, or with open coverage) can be
  cancelled only with the override `aircheck.stop_any`, freshly checked. This
  is decided, under the occurrence's row lock, before any occurrence row is
  created or changed. A cancellation that must stop a recording is refused
  with "The recorder is not running the same release as this page…" (503)
  until the recorder speaks the same command contract. Every override
  cancellation is audited.
* **Active.** *Cancel* requires the same confirmation and records the
  cancellation of the selected occurrence. The recorder's coordinator first
  checks whether independently authorized coverage still needs the recording.
  When none does, it closes the scheduled recording at the cancellation
  time if the encoder can still place that cut, or closes it immediately
  with zero added post-roll. A manual recording continues.
* **Never revived.** A cancelled occurrence is never recorded again, even after
  a restart.

## Operator surfaces

* **`/recording/` workspace.** Tabs for Now (active and waiting), Upcoming
  (7 days, including excluded airings and which rule excluded them), History
  (completed, partial, interrupted, recovered, missed, cancelled, combined,
  with captured coverage, gaps and reasons) and Rules. Files play in the page
  and download through `/recording/file/<leg>/`, which opens the file with
  `O_NOFOLLOW` inside the published destination only.
* **Recording History per file (Release D).** Every published file is its own
  entry under its occurrence. Continuation legs ("Part 2") and recovered legs
  are separate entries, and a combined file is listed under every program it
  holds ("Holds 2 programs").
  * **Which programs a file holds (corrections D4).** A file holds a program
    only when the file's own recorded span (the first and last sample the
    recorder reported for that file) overlaps confirmed program air or the
    nominal Follow Clock window, with supporting coverage. A short portion of
    genuine coverage counts. A neighboring handle is incidental when the
    coverage and its boundary establish that explanation. Inferred closing
    times can leave a leg's placement uncertain. The same decision sets the file's Library artist and
    title, where History lists it, the programs its row names and the Delete
    confirmation. A file whose span or whose programs' air is not known stays
    reachable under its recording, marked *coverage unknown*; no program is
    claimed for it, and its Library title is the neutral
    "Aircheck - YYYY-MM-DD HH:MM" (station-local start).
  * **Playback through polls (corrections D5.5).** The page refreshes every
    10 s. Unchanged rows and their players are kept, so a preview keeps
    playing (position, play/pause state and focus survive). A player whose
    file is removed, replaced or deleted is stopped and released. Each entry shows preview, Download, duration,
  publication and recovery status, Library status and whether the file is
  still available (available, missing, replaced by a different file, deleted).
  The actions are:
  * **Preview and Download (corrections D5.4).** Only the verified
    publication is served from the descriptor whose identity and content
    were checked. History suspends file actions when the file needs
    verification, including for older publications without a saved witness.
    **Verify file** checks that publication on demand. Verified actions return
    if its content still matches.
    * *Older publications* (made before Release D, with no saved witness)
      need one Verify each before Preview, Download, Add or Delete become
      available. Verification happens only when an operator asks for it, one
      file at a time; there is no automatic or bulk verification.
    * *Metadata changes.* The witness binds the file's device, inode, size,
      modification and change times and type. A change to the file's
      metadata, even without a content change (for example `touch`,
      `chmod`, `chown`, or copying or restoring the file), invalidates it.
      The file then shows that it needs verification, and its player is
      withdrawn at the next refresh, until it is verified again. A file whose
      content changed fails verification and stays unavailable.
  * **Open in Library.** Only when the file's Library entry still exists and
    still points at this file, and the Library page is reachable for the
    viewer. A removed or re-pointed entry is shown as such, never linked.
  * **Add to Library.** For a settled, available file that is not registered
    (registration off, failed, or a recovered file awaiting review) and lies in
    a Library category folder. It queues the recorder's own registration path
    (`sync_track_file`, one Track per path, the same metadata as automatic
    registration). A recovered file asks the operator to confirm they reviewed
    it. A second or concurrent request is refused while one is pending.
    (Corrections D5.2) Registration is bound to the bytes Aircheck verified:
    the expected identity is checked again under the path lock, an existing
    Library entry at that path is adopted only if it is this recording's, and
    the file is bound to its recording in the same transaction.
  * **Delete.** After an explicit confirmation that names the physical file,
    its part, the Library effect and every program the file holds. A
    registered file is deleted through the Library's Track deletion authority
    under the Track row lock and the engine's existing LogItem claim locks.
    It yields to in-flight playout and refuses protected entries: a Rotation, Playlist or
    protected subsystem owner, a voice track, a current or upcoming log hour,
    a deck, the queue or recent play, or an engine state that cannot be
    confirmed. Before the file is removed its verified identity (device,
    inode, size, modification and change time, type), link count and any
    other Library owner are checked again; anything unsafe is kept and
    reported. An unregistered file goes through the same source-cleanup
    safeguards (`remove_unregistered_source`). A file changed in the last
    minute, now owned by another Library entry, or replaced is kept, and the
    page says why.
    * *References being created at the same moment.* Django foreign keys are
      `DEFERRABLE INITIALLY DEFERRED`. An operation that is creating a new
      reference to the Track (for example a log item or Swap naming it) but
      has not committed yet holds no lock on the Track, so it does not make
      Delete refuse. Instead that operation fails at its own commit with an
      integrity error and changes nothing. A committing reference waits for
      the deletion's Track lock and fails the same way. Either way no
      reference to a deleted Track can commit. Explicit row locks held by
      other work (a locked Track or log item) still make Delete refuse with
      409.
  * **Interrupted deletion (corrections D5.3).** Deletion is recorded before
    the Library entry is removed, and the file removal is authorized and
    recorded separately. A deletion interrupted by a restart, or stopped
    because the file was busy, is shown as such with **Finish deletion**,
    which completes that deletion only and never removes another file. If a
    replacement appears after unlink authorization, History retains the
    deletion record and reports when removal of the original is uncertain.
  * Deleting a file never erases or alters the occurrence, its captured
    coverage, or its state: the airing stays recorded (not missed or failed),
    and the entry shows "File deleted" with who deleted it.
  * Every action re-checks on the server: the file name the page showed, the
    Library entry it showed, that the recorder is not still working on the
    file, and the file's published identity (inode and size).
* **Schedule cassette.** Each hour shows a mark: a **solid blue** cassette
  where a weekly or single-date rule records that position, a **dashed gray**
  one for a Rotation or Playlist rule, and a **struck amber** one for an
  exception. The dialog lists the rules that apply there with a badge:
  **SCHEDULED** (blue) for a rule on this position, **INHERITED** (gray) for a
  Rotation or Playlist rule, and **EXCLUDED** (amber) for an exception. Red is
  reserved for recording and errors. The same badges appear in the
  workspace. They are presentation only: rule levels (`explicit`,
  `recurring`, `skip`) and resolution are unchanged. The dialog can add a
  weekly, single-date or every-airing rule with mode, Library preference and
  Program Name, skip a date, except a position, or delete a rule. The same
  cassette appears in Date Override rows and on phone rows.
* **Console.** The caption reads "Recording · Scheduled: <program>", and Stop
  asks for confirmation as described above. The cassette control itself is
  described in `docs/MANUAL_AIRCHECK.md` (Release D).
* **Monitoring.** The Aircheck card shows scheduler health (running, stalled,
  fault or recorder unreachable), and the missed, partial and failed
  occurrences of the last 24 hours, with a link to the workspace. Each problem
  raises **one** deduplicated Monitoring event:
  `aircheck|scheduled-{missed|partial|refused}|<occurrence>`,
  `aircheck|scheduler-unavailable` and `aircheck|scheduler-stalled`. Repeats
  are spaced 15 minutes apart.
* **Navigation.** The workspace is not added to the navigation automatically.
  An administrator can add a Nav Menu item for `aircheck:recording`
  (Config › Nav Menu).

## Naming and publication

### Program Name (Release D)

* **Default.** A rule's Program Name defaults to
  "Rotation or Playlist Name - YYYY-MM-DD", for example
  "Morning Show - 2027-01-11". A Follow Clock rule uses "Clock recording".
  The dialog fills the field in as a preview and the operator may change it.
* **Generated or custom.** A rule saved with the default keeps an empty
  label, which means "generated". Its date is the station-local date of each
  occurrence's nominal start, resolved when the occurrence is created, so a
  weekly or every-airing rule names each airing with its own date, including
  across midnight and DST changes. Typing a name makes it custom; a custom
  name is used as typed. No migration was needed: existing rules with a label
  keep it as their custom name, and rules without one become generated.
* **File name.** `<program>-<YYYYMMDD>-<HHMM>` in recorder-safe characters,
  built from the program name when the name is generated (so the date is not
  repeated) or from the custom name otherwise. The recorder appends the
  recording ID, so names never collide or overwrite. Existing files are never
  renamed.
* **Occurrences** store the resolved identity (`evidence.name`:
  program, generated). Occurrences created before Release D keep their
  labels and file names.

### Library metadata (Release D)

Registration takes artist and title from the recording's own identity, never
from the file name:

| Recording | Artist | Title |
| --- | --- | --- |
| Scheduled, one program | Rotation or Playlist name (identity; legacy rows: the content's current name) | The occurrence label, e.g. "Morning Show - 2027-01-11" |
| Scheduled, combined | Opening program's artist | Labels of the programs it holds, in order, joined with " + " |
| Follow Clock | "Clock recording" or the custom name | The occurrence label |
| Manual | "Aircheck" | "Manual Aircheck - YYYY-MM-DD HH:MM" (station-local start) |
| Continuation leg | as above | as above + " (part N)" |
| Recovered file | as above | as above + " (recovered)" |

Titles are limited to 255 characters (truncated with "…"). Registration
preferences, the per-rule Library opt-out, the review requirement for
recovered files and one-Track-per-path duplicate protection are unchanged.

### Publication

Publication, retention and Library registration are Release A's. Only the
Library decision consults the occurrence's preference.

## Permissions

* **`aircheck.control`.** Required to read the workspace and its API and to
  see Schedule marks. Cancelling an occurrence needs more (corrections D7,
  "Cancellation and suppression" above).
* **`aircheck.stop_any` (corrections D7).** The station override: stop or
  cancel a recording the account did not open, a scheduled recording, or a
  manual recording carrying scheduled coverage. Seeded for Station
  Administrator only (`authz.0011`). See `docs/MANUAL_AIRCHECK.md`.
* **`aircheck.control` and `schedule.edit`.** Both are required to create,
  change or delete a rule.
* **`aircheck.control` and `library.manage_tracks` (Release D).** Both are
  required, server-side, for Add to Library and Delete on a recorded file.
  The page hides the buttons otherwise, but the buttons are not the
  boundary. Preview and download need `aircheck.control` only.
* **Staff and superusers.** Keep full access, as everywhere.
* **Groups.** The new paths (`/recording/`, `/api/recording/`) are not in any
  group's GroupAccess. A non-staff group reaches them only after an
  administrator adds them.
* **Remote DJ (corrections D7).** The Remote DJ page shows the same
  cassette as the Console for an account that holds `aircheck.control` and
  can reach both Aircheck API routes; see `docs/MANUAL_AIRCHECK.md`. It gains
  nothing in the Recording workspace.

## Migrations

* **`library.0104_program_provenance`.** Two nullable `AddField`s:
  `PlaylistLog.segment_plan` and `LogItem.segment_minute`. Existing rows stay
  `NULL`, which means "unverified provenance". Old code ignores the columns.
* **`aircheck.0006_scheduled_recording`.** Three new tables. Old code ignores
  them.
* **`authz.0011_aircheck_stop_any_capability` (Release D corrections).** A
  data-only (`RunPython`) seed of the `aircheck.stop_any` capability and its
  Station Administrator binding, append-only on top of `authz.0010`. Like
  0010 it needs a trusted migration-authorization companion or local approval
  at release time (`docs/UPDATE_CENTER.md`).

## Settings

* **`AIRCHECK_SCHEDULE_END_MARGIN_MS`** (default 500). The Δ added to an
  observed program end. Calibrate it per station during native qualification.

## Known limitations

* **Provenance needs a build.** Hours built before installation have no
  segment plan. They record by the clock until the logs are rebuilt.
* **Unattributed rows.** Rows inserted later without `segment_minute`, such as
  manual inserts or refills, inherit the segment of the row before them.
* **One open intent.** Two adjacent programs that overlap by more than 90 s, or
  whose split cannot be confirmed in the ring, share one combined file.
* **Overlap seen only through a later pre-roll (corrections D1.2-B, approved
  as Option A).** When the only overlap between two programs is the later
  program's pre-roll reaching back into the earlier one's post-roll, and the
  later program is first observed on air after the bounded handoff (2 s) has
  passed, the earlier file has already closed. The later program then starts
  its own file from the ring, so the overlapping handle audio is in both
  files. Both files are complete and correctly attributed; the station gets
  two files rather than one combined file. This is the approved behavior: the
  2 s handoff is kept, and the earlier file's post-roll may run up to about
  2 s past its requested length while the late observation is resolved
  (native qualification measured 1.929 s). A single combined file in this
  case is not offered.
* **Start placement.** Start placement is limited to the 120 s ring. A
  coordinator that is down for longer than that while a program begins records
  a late start, and reports it.
* **Unobserved ends.** If the engine stops writing play evidence, a
  follow-program occurrence's end is not observed. It is concluded 30 minutes
  after its nominal end. The workspace marks it "Program end not observed"
  (`end_not_observed`).
* **Schedule marks.** The marks follow the hour's base content. A content rule
  applied to a minute-level transition inside an hour is shown in the dialog
  and workspace, but not as a mark on that hour.
* **Navigation.** The navigation link is not added automatically (see above).
* **Handles and the ring (Release D).** Pre-roll comes from the 120 s ring.
  An occurrence that starts more than about 105 s before its Start reaches
  the recorder gets less pre-roll, reported in `handles`.
* **File deletion (Release D).** A file deleted outside the workspace (for
  example from a shell) shows as "File missing". Its occurrence stays
  recorded. A file changed within the last minute is kept by the Library's
  freshness safeguard; delete it again later.
