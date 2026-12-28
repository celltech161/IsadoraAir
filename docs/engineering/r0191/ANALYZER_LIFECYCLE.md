# Holding the analyzer during an update

> The accepted design. What was built differently is in [IMPLEMENTATION.md](IMPLEMENTATION.md#deviations-from-the-investigation): the backup is held by the same means, and an interrupted wait
> continues with the time it has left instead of a new period.

## What has to be held

`isadoraair-analyze.service` runs `manage.py analyze_tracks`: analysis, integrity and playback checks, repairs and replacements, splits, Upload History
and recovery of interrupted publications. They are all one process, one operation at a time. Four ways lead into it:

| Way in | Held by |
|---|---|
| the watcher (`.path`), when a request leaves a wake file | the hold, and the stop |
| the timer, about every 30 minutes | the hold, and the stop |
| `systemctl start` of the service | the hold |
| `manage.py analyze_tracks` typed by hand | waiting on its database lock now; the hold, once the application reads it |

Two gaps exist in the application today. `--force` takes no lock at all, and every run recovers interrupted publications *before* it takes the lock. Both are
closed by the application's part below.

**Not covered, on purpose:** uploads, CD rips, shows and weather publish through their own processes. Gunicorn's restart ends an upload that is under way, as
it does now. The page should say so.

## The hold

A file, `/var/lib/isadoraair-updater/analyzer.hold`, and in each of the three units a fixed drop-in, `05-update-hold.conf`:

```ini
[Unit]
ConditionPathExists=!/var/lib/isadoraair-updater/analyzer.hold
```

The runtime writes the drop-ins itself (content compiled in, root-owned, `daemon-reload` only if one changed). `20-fallback.conf` and other drop-ins are not touched.
The folder is readable by the application, so the worker and the page can see the hold. It survives a reboot, which a hold in `/run` would not.

Measured on systemd 259 (`systemd/rehearsal.txt`):

- Stopping the watcher and timer leaves a running analysis alone. A oneshot at work reads `activating`.
- A wake file made while the watcher is stopped is kept. Starting the watcher runs it once. Without a wake file nothing starts. **So "resume only if there is work"
  needs no code.**
- With the hold on the service alone, the watcher retries in a loop and ends in `failed` (`trigger-limit-hit`). **The hold must be on all three.**
- `systemctl mask --runtime` reports success and **does nothing** for a unit whose file is in `/etc`. It cannot be used.
- A hold placed during a run, with a `daemon-reload`, does not disturb the run.

## Sequence

```mermaid
sequenceDiagram
    participant P as Update Center
    participant W as Worker (generation 17)
    participant S as systemd
    participant A as Analyzer
    P->>W: START_UPDATE
    W->>W: fetch, plan, fingerprint, blockers, handoff if any
    W->>W: 1. write record: state found (durable)
    W->>W: 2. write hold (durable)
    W->>S: 3. stop watcher and timer
    loop every 2 s, at most 75 minutes
        W->>S: 4. is the service idle? is the worker lock free?
        W-->>P: waiting_for_analyzer, seconds, limit
    end
    A-->>S: ends by itself
    W->>W: analyzer_quiet
    W->>W: schema, staging, checkpoint, migrations, source, restarts, postflight
    W->>W: do code and database belong together?
    W->>S: remove hold, start what was active before
    W-->>P: analyzer_resumed, then succeeded
```

The hold comes **directly after the mutation gate and before the schema checks**. All later checks are then made after the wait and cannot be stale. The
analyzer rests about 10 s longer for it.

```mermaid
stateDiagram-v2
    [*] --> holding: state found is recorded
    holding --> quiet: idle seen
    holding --> resuming: cancelled or timed out
    quiet --> resuming: code and database agree
    quiet --> held: they do not, or it is unknown
    held --> holding: the next job (keeps the first record)
    held --> resuming: checked again and in order
    resuming --> resumed
    resuming --> attention: a unit did not start
```

## Rules

**The analyzer is never stopped or killed.** A run hands over after 10 minutes, but only between operations. One operation may take up to 30 minutes (decoding) or 60
(repair). The limit is therefore 75 minutes. In practice it is short: 233 runs in three days at KOGR, median 1.1 s, longest 59.5 s.

**No database lock is held while waiting.** Since the review the worker's lock is a file, `analyzer.lock` (CORRECTIONS.md, B1). r0190's own lock in the database is still looked at (`pg_locks`), through the existing
read-only path, because r0190 is what runs during the update that brings generation 17.

**Cancel** is possible only while waiting. It is a new closed action, `CANCEL_UPDATE` with the job's ID, for a superuser. Afterwards the units are back and the job ends as
`CANCELLED_BEFORE_CHANGES`. A timeout ends as `ANALYZER_BUSY`. Both can simply be started again.

**When may it resume?** Only when the installed code and the database are known to belong together:

| Situation | Decision |
|---|---|
| success | resume |
| failure, cancel or timeout before any migration, source unchanged | resume |
| source at the target and schema clean, but a restart or postflight failed | resume |
| migrations begun, source still the old one | **stay held** |
| source is neither the old nor the new commit | **stay held** |
| schema cannot be read | **stay held**, ask again later |

"Additive migrations are safe for the old code" is usually true, but the updater cannot know it, so it does not assume it. The next successful job clears the
hold. When the updater starts and finds a record without an active job, it checks the same table again. A closed action, `RECHECK_ANALYZER_HOLD`, asks for the same
check from the page; **it cannot override the answer.**

**What comes back** is what was found *before the first hold*, however many jobs followed. A unit that was stopped or disabled stays so; one that an operator
disables meanwhile stays disabled. Then the watcher and timer must really be `active`; otherwise the page shows that attention is needed.

> An operator who follows the old habit and stops both units first will find them still stopped after the update. The page must say "were already stopped before
> this update".

**Every release or only some?** Every release that changes the source. A program that imports modules lazily must not see them change under it, whatever the
release contains. It usually costs about a second. A manifest field would be unreadable for generation 16 and could be forgotten.

## Interruptions

| Cut short | What remains | What happens |
|---|---|---|
| after the record, before the hold | units active | the job resumes and continues; nothing lost |
| after the hold, before the stop | hold set | a start is refused already; the job stops the units again |
| while waiting | hold, units stopped | the job resumes, with a new waiting period |
| during a migration | hold | existing rule: needs an operator; the analyzer stays held |
| after the source, before the restarts | hold | the job resumes and finishes |
| Gunicorn fails | hold until the decision | code and database agree, so the analyzer resumes; the job reports the failure |
| reboot at any point | hold, record | watcher, timer and service do not start; the updater decides when it starts |
| after the hold was removed, before both units started | record `resuming` | repeated at the next start |
| handoff to generation 17 fails | nothing | the hold is not placed before the supervisor confirms generation 17 as active |

The last row is a requirement for the implementation: today the new worker goes on when the supervisor cannot be told of the acceptance. Before the first
hold it must read the supervisor's state and see its own generation there. Otherwise generation 16 could come back and would not know the hold.

## The application's part

Same release, no authority involved:

- the worker looks for the hold where it checks its 10 minutes, so a wait shortens to one operation;
- `analyze_tracks` refuses to begin under the hold, `--force` included, and before `recover_all()`; `--force` also takes the worker lock;
- the page shows the current step in words with elapsed time, a Cancel button while waiting, and a line when the analyzer is held outside an update.

The very first update to generation 17 runs with r0190's application code. It relies on systemd and the lock alone, so `--force` must not be running then.
