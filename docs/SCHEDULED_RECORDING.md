# Scheduled program recording (2.1-B, Release B)

Release B records programs automatically, using the recorder from Release A
(see `docs/AIRCHECK_RECORDER_FOUNDATION.md`). Nothing about manual recording
changes. There is still one recorder process with one shared PCM capture and
at most one open recording intent. Scheduled recordings are ordinary
recordings whose authority is `scheduler:<occurrence UUID>`. They use the same
command authentication and ownership, the same durable idempotent receipts,
linked legs, asynchronous finalization and publication, formats, destination,
maximum duration, slow-storage handling and interruption recovery.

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
* **No clock margins.** A follow-program recording gets no clock pre-roll or
  post-roll.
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

## Manual recordings

* **A manual recording is already open when an occurrence is due.** The
  occurrence is associated with it (coverage role `manual`). The manual
  recording is never stopped, renamed or split, and no competing recording is
  started. Coverage is reported from the manual recording's actual capture.
* **A manual Start while a scheduled recording is open.** The recorder answers
  busy, exactly as before.
* **Console Stop.** Stopping a manual recording asks for no confirmation.
  Stopping a scheduled recording returns 409 with the exact text "A scheduled
  recording is in progress! Cancel anyway?". Confirming cancels the affected
  occurrence(s) first (`operator_stopped_recording`), then sends the Stop.
  Declining leaves it recording.
* **Unchanged controls.** Manual Start, Stop, Cancel and Admin disable are
  unchanged. Disabling Aircheck stops scheduled recordings too, and the due
  occurrences are reported missed with the reason `recorder_disabled`.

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
* **Active.** *Cancel* requires the same confirmation. It stops the recording
  unless the recording also carries another active occurrence; then only this
  occurrence's coverage ends. An operator's own manual recording is never
  stopped by a cancellation.
* **Never revived.** A cancelled occurrence is never recorded again, even after
  a restart.

## Operator surfaces

* **`/recording/` workspace.** Tabs for Now (active and waiting), Upcoming
  (7 days, including excluded airings and which rule excluded them), History
  (completed, partial, interrupted, recovered, missed, cancelled, combined,
  with captured coverage, gaps and reasons) and Rules. Files play in the page
  and download through `/recording/file/<leg>/`, which opens the file with
  `O_NOFOLLOW` inside the published destination only. Library links appear
  when a file is registered.
* **Schedule cassette.** Each hour shows a mark: a **solid** cassette for an
  explicit weekly or single-date rule, a **dashed** one for a Rotation or
  Playlist rule, and a **struck** one for an exception. The dialog lists the
  rules that apply there and their exceptions. It can add a weekly, single-date
  or every-airing rule with mode, Library preference and name, skip a date,
  except a position, or delete a rule. The same cassette appears in Date
  Override rows and on phone rows.
* **Console.** The caption reads "Recording · Scheduled: <program>", and Stop
  asks for confirmation as described above. Nothing else changes.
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

The file name is `<program label>-<local date>-<HHMM>` in recorder-safe
characters. The recorder appends the recording ID, so names never collide
or overwrite. Publication, retention and Library registration are Release A's.
Only the Library decision consults the occurrence's preference.

## Permissions

* **`aircheck.control`.** Required to read the workspace and its API, to
  cancel, and to see Schedule marks.
* **`aircheck.control` and `schedule.edit`.** Both are required to create,
  change or delete a rule.
* **Staff and superusers.** Keep full access, as everywhere.
* **Groups.** The new paths (`/recording/`, `/api/recording/`) are not in any
  group's GroupAccess. A non-staff group reaches them only after an
  administrator adds them.
* **Remote DJ.** Gains nothing.

## Migrations

* **`library.0104_program_provenance`.** Two nullable `AddField`s:
  `PlaylistLog.segment_plan` and `LogItem.segment_minute`. Existing rows stay
  `NULL`, which means "unverified provenance". Old code ignores the columns.
* **`aircheck.0006_scheduled_recording`.** Three new tables. Old code ignores
  them.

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
