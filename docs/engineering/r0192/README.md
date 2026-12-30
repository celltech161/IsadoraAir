# r0192 — Restore corrections and Track Splitting polish (engineering candidate)

Baseline: r0191, `f8bf4b4c8830f8d51ac995813bef99da90fd115d`. Not a release: no number, manifest or guide is published by this branch.

## What changed

| ID | Before | Now | Where |
|---|---|---|---|
| A1 | A restored database can list an update as running. The new machine's updater never had that job, so the page could not end it and every later update was refused. | Restore stage 30 ends it right after it has loaded (or adopted) the database: *Ended by a restore* (`interrupted`, `RESTORED_FROM_ARCHIVE`), with its former state and step kept in the reason. | `deploy/restore/30-postgresql.sh`, `updatecenter/presentation.py` |
| A2 | Stage 95 reported installed GStreamer namespaces as missing. PyGObject 3.56 loads `gi.repository` namespaces only on import; the check looked for them as attributes. | The check imports them, as the engine does, with the application's own Python. Stage 95 runs the check of the *restored* release, so for archives of older releases it imports them first in the same process. | `isadoraair/deploy_baseline.py`, `deploy/restore/95-validate.sh` |
| A3 | Without `DB_PORT` in `.env`, stage 30 ended with status 1 and no message. | The port is read by the application's own rules; without the line it is 5432. A value that is no port is refused. Every failure names the operation. The `postgres` commands use the same port; before, they always used 5432. | `deploy/restore/30-postgresql.sh` |
| B1 | The headings *First part (A)* and *Second part (B)* sat on the border of their cards. | Inside, as headings of a labelled group. | `library/templates/library/track_split.html` |
| B2 | After a split the operator was back at the editor. | See below. | `library/views_split.py`, five templates |
| 1 | The Backup panel showed what was true when the page was opened. | It asks again while the page is open: every 4 seconds while a backup runs, else every 30. | `updatecenter/` |
| 2 | A complete update after which only the recovery payload was outstanding said *Needs Attention*. | *Succeeded, recovery payload refresh needed*. Anything else outstanding, or not certain, still says *Needs Attention*. | `updatecenter/presentation.py` |
| 3 | `GENERATION17.md` named the updater's Git store wrongly. | It says where the name is set, and the usual one. | document only |
| 5 | Tests of the updater, restore and backup suites that failed on r0190 as well. | Repaired, except those under "Tests that still fail". | tests only |
| R | An archive could not rebuild a station alone: it lacked the companions' code, their histories and the station's own units, and the restore ended on no branch. | One archive, one command. See "One-command restore". | `deploy/backup_isadoraair.sh` (3.5.0), `deploy/recover_from_backup.sh`, `deploy/finish_recovery.sh` and their helpers |

### A1: what is touched, and what is not

One row of the page's own table, only while a restore loads or adopts a database, and only the row that holds `active_lock = 1`. A job that this
machine's updater has a record of (a restore in place) is left alone; the page reads its end from that updater. Nothing below `/var/lib/isadoraair-updater`
is changed, neither jobs nor holds, and admission of updates is the same code as before. A second run finds nothing to do.

### B2: after a split

The three places that open the editor say where they are; the editor returns there when, and only when, it sees the operation `completed`.

- **Media Upload History:** its filters, sort order, page and open session are in its address, so the same view opens again.
- **Hidden Track Detection:** the last scan is kept in the browser tab (`sessionStorage`, per user) and shown again with its time. **Nothing is scanned again.** The Track that was split is marked.
- **Track Detail:** the Track that was kept, or the first new one if neither part kept it. This is also the way back if there is no valid origin.

The return address is accepted only if it is a path of this site that resolves to one of four known pages; the server builds the address it redirects to. The
completion page only reads: it redirects for a completed split of that Track and shows anything else on the editor, where failures and pending work stay
visible. A completed split keeps its links on the editor too, for someone who left early; a new split has to be asked for with its own button.

### One-command restore

- **The backup** also holds the code of all three repositories as Git bundles, the station's own units, drop-ins, list of enabled units and crontab, and the
  companions' histories. What may hold a login goes only into the encrypted part (B1 of the review, below).
- **The restore** ends on `main`, puts back ignored runtime files, histories and missing units, installs the archive's recovery payload, and lists what is left
  for the operator. It enables and starts nothing and overwrites nothing that is there.
- **`sshpass`** is added to the package list; the backup already used it. It matters to a restore only.

**Corrected after the independent review of `20bd9b30`.** Its findings were reproduced first, with invented data:

- **B1, logins in the plain part.** A companion's `login.json` and a unit with a token in `Environment=` were stored in plain, because only file names were
  looked at. Now a file is plain only if it is known to be harmless (`deploy/restore/plain_contents.py`): a unit or crontab in which every setting and command
  is understood, a unit file IsadoraAir itself publishes, a history that holds nothing but episode numbers and dates. The rest is encrypted, or without
  encryption not stored; either way it is named. A comment or description in doubt is left out of the plain copy, so it does not cost the unit.
- **B1, bundles.** They are made only of commits that are part of the published `main`, without tags. Otherwise the backup succeeds and says why it has none.
- **B2, half files.** A file that stopped in the middle was taken for restored. Files are now written beside their place, flushed, noted in a journal and only
  then named (`deploy/restore/whole_files.py`). A file of this restore that is damaged is put back whole; one the station has gone on with is left alone;
  one that differs and is not known to be ours is a conflict: named, not touched, and not a success. The payload is flushed before it has its name, too.
- **B3, the result.** A payload that could not be selected or validated was a `TO DO` followed by PASS. A payload is now judged before it is selected, also
  against the installed updater. `FAILED` lines end in `recovery INCOMPLETE`, status 4. An archive that never had a payload says so and is not called PASS.
- **B3, companions.** A checkout that is there already must be at the archive's commit and unchanged, or the restore ends before it changes anything.

**Corrected after the targeted review of `cdf22dfc`,** again reproduced first, with invented data:

- **C1, permissions.** A decrypted unit with a login was installed readable by everyone. What comes from the encrypted part is now readable by its owner
  only, from the first byte on. A damaged file that is put back whole never gets wider permissions than it had. The encrypted part unpacks into one folder,
  `~/station-private`, with a list of checksums at its start, so unpacking that was cut off is noticed; the companions' files go from there to their places
  as whole files, like the units.
- **C2, histories.** An address with a secret in its path passed for harmless. A history is now plain only if every field is one of four known ones and
  every value an episode number or a date. All others, also `downloaded.json` and `manifest.json`, are encrypted, or without encryption named and not stored.
- **C3, the branch.** An archive made while `main` was further on than the running release left the application on no branch, with PASS. A new checkout now
  gets its `main` at the archive's release. An existing `main` elsewhere is never moved: the restore ends before it changes anything. At the end the
  branch, commit and tracked files are looked at; if the Update Center could not work with them the result is `INCOMPLETE`.

**Corrected after the targeted review of `be39a591`,** reproduced first, with invented data. There, a private folder without its list, with a unit too many
or of another archive was installed and called complete; so was an empty folder, or none:

- **The private part belongs to its archive.** The backup seals it with a list of all its files and their checksums, and records that list's own checksum in
  the archive's plain part. A restore compares the whole folder with it before it uses any of it. Without the list, or with a file missing, damaged, added,
  a link, a pipe or an unsafe name, or with the private part of another archive, nothing of it is used and the result is `INCOMPLETE`, status 4.
- **Still encrypted is not done.** Until the private part has been decrypted the command ends with `PRIVATE PART PENDING`, status 6, without PASS. An empty
  folder counts as not decrypted.
- **Again afterwards.** A finished restore is recorded, so `~/station-private` can be deleted and a later run is still complete, also when the station has gone
  on with its files. If one of the restored files is gone or empty, the private part is asked for again.
- **A private unit that is there already and differs** was left alone and named as a `TO DO`; this was corrected once more, see below. A companion's file
  that differs is a conflict and `INCOMPLETE`.
- **Archives made before script 3.5.0** have no private part. They take a path of their own: nothing is asked for, and a private folder that happens to be
  there is not used.

**Corrected after the review of `55cf05c3`,** reproduced first: a private unit or drop-in that differed was left alone, but the record of the finished restore
named it as put back, and the run ended complete, also after `~/station-private` was deleted.

- `units` now writes down for each private unit whether it is verified, unresolved, or accepted by the operator. While one is unresolved there is no record
  of a finished restore and the result is `INCOMPLETE`, status 4, also after the folder was deleted. The machine's file and its permissions stay as they are.
- The operator moves the machine's file away, so that the archive's is installed, or keeps it with `finish_recovery.sh ARCHIVE --keep-unit NAME`. That is
  remembered for this archive, and the record lists it as accepted, not as put back.
- A unit identical to the archive's, as an earlier stage installs the StereoTool unit, is verified. One that differs only by the comment left out of the plain
  copy is, too.
- Private units made for another account's folder are not installed. They, too, are unresolved until accepted; before, the record passed over them.

A unit that only root can read is not in the restored machine's next backup, which runs without root; the backup names it. The restore document says how to
let the backup's account read it.

The older plain copies in `etc-live/` are not covered by this policy: the web server's configuration and the units of the five core services and StereoTool are
stored there as they are, if the backup's account can read them. A login must not be written into those units themselves; a drop-in goes through the policy.

What this policy cannot do: a secret that is used as a name (of a file, a user) looks like any other name; so does a lower-case word without digits, as an argument of a command, or a plain number. Inline shell, unknown variables, unknown values of
known variables, values of one-letter options and arguments that mix letters and digits are always sealed.

Corrected in review and rehearsal before that; the code changes have tests:

- A companion that Git cannot read ended the nightly backup. The backup now goes on and says `One-command restore: no`, with the reason.
- After a failed run the checkouts pointed at GitHub, so the promised second run would have needed a login there. A rerun points them at the archive again.
- A run cut off inside a stage could not be resumed: after `.env` was written, or during the load of the database, the next run refused what it found. The
  file is now put in place in one step and accepted if it is the archive's own; the database is loaded in one transaction; an unfinished Python environment
  is made again.
- After a power cut the ledger could call a stage complete whose files had not reached the disk. Everything is now flushed before an entry is made, and a
  checkout or Python environment that was cut off is recognized and made again.
- A restore from an archive without speech engines could not be resumed after stage 70: the stage was complete, but the
  resume looked for the receipt of a component the archive does not hold. A missing receipt for an engine the archive does
  declare is still refused.
- The restore used the tools of the archive's release. Those before r0192 cannot finish, so the tools of the script's own checkout are used for them; a lone
  script says so before it changes anything further.
- The document did not say how to get the script out of an archive.

## Scope of a release

No protected runtime file changes (generation 17 stays, nothing to sign, no payload refresh), no migration, dependency, static file, systemd or nginx change.
Gunicorn is the only restart.

The list of Ubuntu packages gains `sshpass`. An update does not read that list, and a station that makes backups has the package already, so
`apt_packages_new` stays empty and the plan has no manual blocker.

The trusted planner, given an example manifest in a throwaway clone, answers: r0191 to r0192, Gunicorn, no manual blocker. The readers of generations 16 and 17
derive the same plan.

## Reproduction

On unmodified r0191 the new tests of A1 to A3 fail. The first restore rehearsal ran r0191's restore tools by mistake, on a complete archive: stage 30 ended
without a word for both archives, exactly the defect.

The rehearsal also found what the tests had not: stage 95 runs the check of the *restored* release, so A2 as first corrected did nothing for an archive made
before r0192. `95-validate.sh` was corrected and the restores were done with that.

## Rehearsals

Disposable virtual machines with real systemd and PostgreSQL, the published r0190 and r0191 with their real signatures, generated music and an SFTP destination
of their own. The updates to "r0192" are this branch with an example manifest. Logs and scripts are in the evidence folder.

**Restore**, stages 00 to 95 without a workaround for A1 to A3; both archives have no `DB_PORT` line:

| | Archive of generation 16 (r0190) | Archive of generation 17 (r0191) |
|---|---|---|
| Update listed as running in the archive | none | one, ended with its reason, history kept |
| Stage 95 | passes | passes |
| GstWebRTC removed; Gst damaged | refused, named | refused, named |
| Units enabled or started, holds, jobs or locks brought along | none | none |
| Bring-up, analyzer, interrupted publication | works, settled | works, settled |
| Update afterwards | to the real r0191 (generation 17), then "r0192" | to "r0192" |

Restore tools: `870323cd`, before the one-command restore was added; that one is rehearsed below. The "r0192" installed afterwards was built from `26298364`; the two differ in `95-validate.sh`, a test and documents.

**An ordinary update under generation 17**, with a current recovery payload:

- Nothing was stopped by hand. The update waited 112 s for a running D4-P analysis, which finished; in 178 samples of the protected interval no held work ran.
  Requests that had been waiting were kept and done afterwards.
- Watcher, timers and the station's own timer setting came back. A nightly backup that became due meanwhile ran once, afterwards.
- The payload stayed current, and no refresh was asked for. The page says *Succeeded*.
- Only Gunicorn was restarted; the engine unit (a stand-in), the updater and PostgreSQL kept their process.
- From submission to the validated plan, on the emulated machine: **176.4 s under generation 16, 5.6 s under generation 17**. On this workstation the release chain
  takes about 17 s with the older reader and 0.12 s with the newer.
- Steps of an update with nothing to wait for (emulated, slower than a station): quiet 10 s, database check 24 s, staging cleanup 25 s, final checks 22 s,
  Gunicorn 0.7 s; 76 s from submission to success, before the cleanup.

**One-command restore**, `recover_from_backup.sh` with nothing but one archive on the machine and no way to reach the station:

| Rehearsal | Machine | Checks | Tools |
|---|---|---|---|
| One run | bare Ubuntu | 26 of 26 | `9d650d49` |
| Power cut in stages 20, 30 and 60, run killed in stage 50, a GStreamer file missing; then the same command | bare Ubuntu | 18 of 18 | `ca779562` |
| Archive made before script 3.5.0, completed with `make_recovery_ready_archive.sh`, script from a newer checkout | Ubuntu with the packages | 22 of 22 | `ca779562` |

- Each ends in PASS, on `main` at the archive's release, with the recovery payload installed by root and valid, and nothing of the station enabled.
- After the documented bring-up of the first and third machine, the Update Center recognized the release, a backup to a test destination passed its independent
  verification, and a later update installed.
- Backups with a companion checkout missing, changed or unreadable succeed and say `One-command restore: no`, with the reason.
- The interruptions found two of the corrections above. A power cut while Ubuntu's own package tool installs was not tried; that tool may then ask for
  `sudo dpkg --configure -a`.

**Repeated after the corrections of B1 to B3**, on the corrected code (`1417c1de`), again with one archive and nothing else:

| Rehearsal | Machine | Checks |
|---|---|---|
| A station of generation 17 with invented logins in a misleading file, a nested folder, a unit and the crontab makes the archive | Ubuntu with the packages | 36 of 36 |
| Recovery with three power cuts, a damaged payload and a companion at another commit | bare Ubuntu | 32 of 32 |
| Archive made before script 3.5.0, completed with the tool | Ubuntu with the packages | 23 of 23 |

- No invented login was anywhere in the plain part, and the archive passed its independent verification. The logins came back out of the encrypted part.
- The machine was cut off while an ignored sound, a companion's history and the payload were being put in place. Each time only the unfinished piece was
  there, without its final name. The same command then went on, and at the end the files were whole and no piece was left. The files were still empty at the
  cut; files that stopped half way are covered by the tests of the helpers.
- With a damaged payload in place the command ended with `recovery INCOMPLETE`, status 4, no PASS, and the payload was not selected. Without it: PASS, and the
  payload of generation 17 valid.
- A companion at another commit was refused by name and not touched.
- The recovered machines recognized their release, made a verified backup of their own and installed a later update through the Update Center's updater.

**Repeated after the corrections of C1 to C3**, on the corrected code (`f2e141ac`), again with one archive and nothing else:

| Rehearsal | Machine | Checks |
|---|---|---|
| A station whose release is a published ancestor of its `main` makes the archive | Ubuntu with the packages | 26 of 26 |
| Recovery from that archive, the operator's part, a backup, an update, `finish_recovery.sh` again | bare Ubuntu | 31 of 31 |

- The command ended with PASS and the application on `main` at the archive's release; the archive's later `main` is known as `origin/main`. The Update Center's
  updater then installed a later update.
- The decrypted units and companion files were readable by their owner only, and systemd ran the private unit.
- Unpacking and restoring private files that was cut off is covered by the tests of the helpers, not by a power cut on a machine. The rehearsals with power
  cuts and with an older archive were not repeated.

**Repeated after the correction of the private part**, on the corrected code (`91fbd210`), again with one archive and nothing else:

| Rehearsal | Machine | Checks |
|---|---|---|
| A station with invented logins in its companions and units makes the archive | Ubuntu with the packages | 26 of 26 |
| Recovery, the private part, two backups, an update, `finish_recovery.sh` again | bare Ubuntu | 52 of 52 |

- The first run ended with `PRIVATE PART PENDING`, status 6, and no private file in place. After decryption, a missing list and a unit too many each gave
  `INCOMPLETE` with nothing used, and an empty folder stayed pending. With the right contents the same command ended with PASS; the private files were
  readable by their owner only, and the result stayed complete after the decrypted folder was deleted.
- The machine's next backup named the private unit and its drop-in as unreadable. After the documented remedy a second archive passed its independent
  verification, held both in its encrypted part, and no invented login anywhere in plain. Its private part was refused for the first archive.
- An update installed in between, and `finish_recovery.sh` after it overwrote nothing.

The last correction, of private units that differ, came after these rehearsals. It is covered by tests of the real scripts and helpers, in which `sudo` is a
stand-in; no machine was recovered with it.

Limits of the rehearsals:

- The machines are emulated, without sound hardware; the engine did not run.
- In the restores of the table above, the checkout was on no branch and the companions were empty stand-ins. The one-command restore was rehearsed with both.
- The companions of the one-command restore are small stand-ins with a history, a login file and an ignored sound; their real programs did not run.
- A run cut off in the second or two between the finished load of the database and its entry in the ledger is refused by the next run, which names the
  remedy (`--adopt-pre-ledger`).

## Tests

Guarded test runner. What the last correction touches was repeated on `80e6605a`; what follows it changes this document only. The others are from `ca779562`.

| Group | Commit | Tests | Result |
|---|---|---|---|
| Restore, backup, recovery payload, runtime | `80e6605a` | 1397 | 2 failures, listed below; 7 skipped |
| Update Center modules that mention the changed files | `80e6605a`, again on `f7605a25` | 188 | first run 1 error, a race in a test, listed below; second run pass; 2 skipped |
| Update Center, protected updater, release contracts | `ca779562` | 1676 | pass, 2 skipped |
| Track splitting, upload history, hidden tracks, media integrity | `ca779562` | 360 | pass |
| Browser: split, uploads, hidden tracks, remediation, Update Center | `ca779562` | 31 | pass |

The tests of all releases and the full repository suite were not run.

## Tests that still fail

They fail on r0190 and r0191 as well and are not counted as passing.

- **Real media validation in the test sandbox** (`active_messages` playout publication, 14, and other tests that need a valid upload): the test process and the
  validation service are separate sandboxes, and the service may not reopen a file of the other (`docs/TEST_ISOLATION.md`). The station has one file system
  view; there the same confinement opens the file. Repair means changing how the sandbox separates its processes, which this work may not do.
- **`WeatherDataDirDjangoImportRegressionTests`** (2): they need a child process with settings that the test-safety guard refuses.
- **`test_explicit_media_root_is_deterministic_non_tty`** (1, now and then): it compares two outputs including their time of day, and fails if the second
  changes between them. r0191 fails the same way.
- **`SupervisorIPCDefaultAuthorizationTests`** (1, seen once): it connects as soon as the socket's file exists, which is a moment before the server listens.
  Neither the test nor the updater differs from r0191.

## Left for later

- `.git/index.lock` left by an interrupted git makes an update fail after its migrations: generation 18.
- Restore: the web certificate and address, the assignment of sound cards, the StereoTool program, a standby role, and the 503 page while a backup starts.
- Each backup grows by the code of the three repositories, about 99 MB at a station.
- The items excluded by the workorder: update sequencing, dependency handling, managed `.path` units, pending manual actions, automatic payload refresh,
  VoiceTrack tests, tag synchronization, more split formats.
