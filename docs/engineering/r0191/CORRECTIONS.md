# Corrections after the independent review

The review of `eaf150b313a848fac0cae8d8fe21fd308e62eb1b` accepted the architecture and all six components, and named four blocking findings. Each was first reproduced on that commit,
unchanged; **all four are real**. The reproductions and their logs are in the evidence (`corrective/repro`, `corrective/runs`).

## B1: the analyzer's lock did not last as long as the analyzer

**Reproduced.** The lock was a PostgreSQL session lock. Recovering an interrupted publication ends with `connection.close_if_unusable_or_obsolete()`, and with this project's `CONN_MAX_AGE` of 0
that replaces the database session *every* time, not only after an error. A second worker was then admitted while the first was still at work, and an updater would have seen a free lock.

**Now** the lock is a file lock on `/var/lib/isadoraair-updater/analyzer.lock`. It ends with the process and with nothing else.

- Every way in takes it before anything is touched, recovery included: the service, `analyze_tracks`, `--force`, `publish_media --recover`. One worker at a time, as before.
- The updater makes the file, owned by root and readable by the application, which is enough to lock it. The application cannot make, replace or remove it.
- Missing, a link, not a plain file, another owner, writable by others, a second name, or replaced between opening and locking: the worker refuses and says so. The run then fails visibly; waiting jobs stay.
- Where no protected updater is installed (development, tests), a file in the Library's private folder does the same for one worker at a time.

## B2: the condition that makes a hold work could be lost with the power

**Reproduced.** The folders of new drop-ins were synced, but not the folder that lists them. After a power cut the hold could be there and a unit's condition not. With r0190's application, which
does not know the hold, the analyzer would then have started under it.

**Now**, in this order, and each step repeatable:

1. The parent folder is checked. Drop-in folders are made where they are missing. An existing folder, other drop-ins, owners and modes stay as they are.
2. The drop-ins are written and synced, then each folder, then the folder that lists them. This also happens when they look right already, as an interrupted run may have only just written them.
3. systemd reads them, if anything changed or if it says itself that it has not read them yet.
4. **systemd is asked** whether each unit really has the condition. If a station's own drop-in undoes it, the job ends as `HOLD_NOT_ESTABLISHED`, with nothing changed.
5. The record of what was found, then the backup timer's stop, then the two holds, each synced. The backup timer comes first because a timer that fires into a held service counts the night as done.
6. Watcher and analyzer timer are stopped, and running work is waited for.
7. Only when both services are idle and both locks are free may anything change.

**Found on the way: the same weakness in the handoff itself.** The rehearsal reset the machine about 15 seconds after the handoff. Afterwards every file in generation 17's slot was empty, while the supervisor's
record already named that slot as the active one, so no updater started any more. The installed runtime writes the new slot without syncing it. That holds for every generation up to now: until the system has written
the files out by itself, usually within half a minute, a power cut leaves a station without an updater. The application keeps running, and nothing of the release has been changed by then.

Generation 16 can no longer be changed. But the supervisor makes its record only after the new worker has confirmed itself. So generation 17's worker now syncs every file and folder of its own slot, its
descriptor and its signatures (which refreshing the recovery payload needs later), before it does anything else (`updaterd.py`). If that fails, it ends, and generation 16 stays active. This covers the update that brings generation 17 and every later one.

**And in the two Git stores.** Git syncs a pack and a reference, but not the single objects of a small fetch. A reset soon after a fetch left references that named empty files. The updater's own store could then
not fetch again, so every later update was refused: safe, but for good. The checkout's store had the same weakness. Now every Git call of the updater, and the fetch of the Update Center, runs with
`core.fsync=all`, and after each fetch the updater syncs its whole object store, which includes what generation 16 fetched just before the handoff. What stays open is the short time in which r0190 and
generation 16 themselves fetch, before generation 17 runs; GENERATION17.md has the repair.

## B3: what a finished update still owed was treated like an unresolved hold

**Reproduced.** After an update whose timer did not start again, the next update took over the old snapshot and the old migration target. It started a timer that the operator had stopped in between. A second
release that was perfectly consistent could even stay held.

**Now** the two are separate:

| | Unresolved hold | Debt of a finished update |
|---|---|---|
| Meaning | release and database may not fit | the update is over; a unit did not start again |
| Phase in the record | `holding`, `quiet`, `held` | `attention`, with the units by name |
| Hold files | both stay | none (backups may wait for the payload, see below) |
| Next update | keeps the first snapshot and the migration target: it is the repair | takes a new snapshot of every unit. Only a unit that is still owed counts as it was |
| After a reboot | nothing starts | units start as systemd has them |
| The page | *Analyzer held* | *Needs Attention*: "The release is installed. Background work is not fully back.", with the unit named; later *Succeeded*, and that it has been restored since |

A unit is no longer owed once it runs, has run since, or was disabled or masked. No protocol and no database change was needed.

The rehearsal in a virtual machine found one more case of the same kind: a timer that was running although systemd could no longer read its unit file. The update stopped it, did not bring it back, and said
nothing. It is now named like any other unit that does not start again, and it gets the drop-in as well, so that it is held once somebody repairs its file.

## B4: a backup could begin without its lock

**Reproduced.** With the updater's folder there and `backup.lock` missing, the script went on without a lock and uploaded. An updater that then made the file could not see that backup.

**Now** `deploy/backup_isadoraair.sh` ends with status 75, before it does anything, if a protected updater is installed and the lock is missing, unreadable, a link, not root's, writable by others, or
replaced. "Installed" means that the state folder **or** the supervisor's configuration exists, so the time before the first start is covered as well. Without either, the script works as it always did. The shared
lock for password rotation is unchanged.

**One file for good.** The updater makes both lock files before it answers anything, in place and never by renaming, and remembers which files they are for as long as the machine runs. If one was removed or replaced while
somebody still holds the old one, which the kernel's own list of locks shows, it neither makes a new one nor updates nor offers *Run Backup Now*, until that work has ended.

| Situation | What happens |
|---|---|
| Fresh installation, or restore from an archive | no lock file is there or comes with the archive; analyzer and backup refuse until the updater has started once |
| Handoff from generation 16 | generation 17 makes the files when it starts, before it reports itself ready and before any hold |
| Updater cut short while making one | the next start completes it: same file |

## Backups and a stale recovery payload

r0191 itself makes the stored payload stale. A backup that fell due during that update would have used up its night with a certain failure. **Now backups wait instead**: after the update `backup.hold` stays, the
nightly timer stays stopped, and the page, *Run Backup Now* and the script say that the payload has to be refreshed. The analyzer goes on. The updater compares the payload in force with itself once a
minute. When they match, it removes the hold and starts the timer, and if the night has passed, systemd starts that one backup.

The payload is never prepared automatically, and its validation and the backup's are unchanged. When a wait begins and when it ends is described under B5. **The price:** until
somebody refreshes the payload there are no backups at all. The review should weigh that; the alternative is a backup that fails every night with the same result.

## B5: a payload about which nothing can be said ended the wait

Found by the second review, on `11fbc01740b3da29290d698fb4f33f57eec0d8d4`.

**Reproduced.** The updater asked only whether the payload is stale. A payload that was missing, damaged or unreadable counted as not stale, and that ended a wait that had begun rightly: at the look once a minute, at an
operator's *Recheck*, when the updater started, and at the end of the next update. The hold was removed and the timer started, so the backup that was due would have failed its validation and used up its night. Two more faults
came to light: the next update forgot that backups wait, and a file nested deeply enough raised an error in the updater's main loop that nothing caught, which would have ended the updater.

**Now** there are three answers, and only one of them ends a wait:

| The payload in force | Means | A wait that has begun | No wait |
|---|---|---|---|
| **Current** | a plain file that names exactly the generation and the descriptor of the updater that runs | ends; the timer starts, and a night that was missed is made up once | nothing to do |
| **Stale** | it names another generation or another descriptor | goes on | an update ends with a wait, if the nightly timer is in use |
| **Unknown** | everything else: missing, empty, cut short, another form, a link, no permission, a read error, or the updater does not know its own identity | goes on | nothing changes: the backup is tried, and its own validation decides |

- The same rule holds for the look once a minute, *Recheck*, *Run Backup Now*, the start of the updater, and the end of every later update, also one that fails or is cancelled.
- That backups wait is part of the record. It is carried into the next update, and written before anything else is decided, so that an updater cut short at any step does not forget it.
- Switching the nightly timer off no longer ends a wait either. When the right payload comes, the hold goes and the timer stays off, or comes back if it has been switched on again.
- *Run Backup Now* refuses while backups wait, and its button is off. Before, it could say "started" about a service that was still held.
- The page says which of the two it was: of another generation, or missing or unreadable.

An unknown payload does not *begin* a wait. A station that has never had one would otherwise lose its backups by an update. There the backup's own validation refuses, visibly, as in r0190.

The reading by the updater never replaces the backup's validation, which is unchanged and decides about every archive.
