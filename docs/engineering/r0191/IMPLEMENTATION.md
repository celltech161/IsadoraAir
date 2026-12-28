# What was built

**An unsigned engineering candidate for review.** It is not numbered or published, nothing is signed with a station's key, and no station has it. Baseline: r0190; design: the documents
beside this one, accepted on December 27, 2026. An independent review of `eaf150b3` then named four blocking findings; what they were and how they are corrected is in
[CORRECTIONS.md](CORRECTIONS.md). This report describes the corrected candidate.

## Commits

| # | Subject | Main files |
|---|---|---|
| 1 | Analyzer: one lock for every way in, and nothing under an update's hold | `library/services/analyzer_admission.py` (new), `analysis_worker.py`, `analyze_tracks`, `publish_media` |
| 2 | Protected runtime: hold the analyzer for the length of an update | `isadoraair_updater/analyzer.py` (new), `executor.py`, `daemon.py`, `jobs.py`, `systemd.py`, `protocol.py` |
| 3 | Protected runtime: read the trusted release chain in one pass | `isadoraair_updater/chain.py` (new) |
| 4 | Update Center: what an update is doing, how long it took, and what it left | `updatecenter/presentation.py` (new), page, `executor.py`, `jobs.py` |
| 5 | Backup Now, and backups and updates that exclude each other | `analyzer.py`, `daemon.py`, `deploy/backup_isadoraair.sh`, page |
| 6 | Runtime 14: compatibility, documents and qualification | `protected_bootstrap/policy.py`, runtime version, `docs/` |
| 7 | B1: the analyzer's exclusion lasts as long as its process | `analyzer_admission.py`, `analysis_worker.py`, `analyze_tracks` |
| 8 | B2 to B4: durable drop-ins, a debt apart from a hold, required locks, backups that wait for the payload | `isadoraair_updater/analyzer.py`, `systemd.py`, `executor.py`, `daemon.py`, `deploy/backup_isadoraair.sh` |
| 9 | The page tells a hold from a debt | `updatecenter/presentation.py`, `views.py` |
| 10 | The page against a real Gunicorn | one test module |
| 11 | Operator documents | `docs/` |
| 12 | A trigger with an unreadable unit file is owed, not forgotten (found by the rehearsal) | `isadoraair_updater/analyzer.py` |
| 13 | Generation 17 syncs its own slot before it accepts the handoff (found by the rehearsal) | `updaterd.py` |
| 14 | What an update fetches is synced (found by the rehearsal) | `isadoraair_updater/chain.py`, `executor.py`, `updatecenter/git_adapter.py` |
| 15 | Only the page's fetch asks for the sync; its read-only Git calls are as in r0190 (found by the complete suite) | `updatecenter/git_adapter.py` |
| 16 | Reports, and the restore guide | `docs/` |
| 17 | B5: backups that wait go on only with the current payload | `isadoraair_updater/analyzer.py`, `daemon.py`, `updatecenter/presentation.py` |
| 18 | These reports | `docs/` |

Commits 1 to 6 are the reviewed candidate, unchanged; 7 to 18 come after it. Since commit 8, Run Backup Now can no longer be reverted by itself, because the corrections of the backup's lock and timer build on commit 5. The review kept it.

## Deviations from the investigation

| Investigation | Built | Why |
|---|---|---|
| A backup by timer may run during an update | It cannot. The backup is held by the same means as the analyzer, and one that falls due runs once afterwards | required by the authorization |
| An interrupted wait gets a new waiting period | One wait per job; restarts and reboots continue it | required by the authorization |
| The backup's lock shared with password rotation decides | It stays as it is. A second lock and hold file are only for updates against backups | that lock is shared among readers and is taken by the page itself; an exclusive use would have blocked both |
| Watcher and timer are stopped after the hold is written | For the backup timer, before it | a timer that fires into a held service counts the night as done; stopped first, systemd catches it up |
| The reader is chosen in `release.py` | in `executor.py` | `release.py` does not change at all |
| `.path` may appear in manifests as well as in policies | only the parser of the signed policy accepts it | r0172 added `isadoraair-analyze.path` without declaring it, since no runtime counted it as a unit. A wider pattern for manifests refuses r0172 and every update that crosses it. The complete suite found this; it is now a test |
| Old and new reader refuse the same histories, except altered manifests | the same, and replacement refs are ignored as well | required by the authorization |
| Confirmation by the supervisor is read once | read up to six times over 30 s, and the acceptance repeated if it was not recorded | a start in which the job resumes before readiness is reported would otherwise fail for no reason |
| (not foreseen) | the page now shows Django's messages | it never did, so refusals and confirmations of any action there were invisible |
| (not foreseen) | a job whose handoff was abandoned now ends with `RUNTIME_HANDOFF_ABANDONED` | until now it stayed "running" for ever and blocked every other update. The rehearsal found it. For generation 16 itself only a recovery command is possible (GENERATION17.md) |
| (not foreseen) | *Cancel update* now really disappears when the changes begin | a style rule kept it visible; the browser test found it. The updater would have refused the click |
| (not foreseen) | a notice when the recovery payload holds another generation | asked for by the authorization |

## The pinned `release.py`

The authorization allowed the byte-for-byte test to be updated openly. That was not necessary: `release.py` and `updatecenter/manifest.py` are the files of r0190, byte for byte, and the pinning test is
unchanged. A new test holds both to r0190.

Four other tests stated that nothing in the runtime had changed "since r0151/r0152", or that the runtime version is 13. They now say what they meant: generation 16 changed no code
between r0151 and r0190, the policy is still the same, and the version is 14.

The parser of the signed policy now matches the whole name. Before, it accepted a name that ended in a line break, as generation 16 does. No policy ever held one.

## Measurements

Release chain and plan, on this development host, old reader against new. Both gave the same chain, plan and fingerprint every time, and the new reader never had to fall back.

| Case | Old: wall / CPU / processes | New: wall / CPU / processes |
|---|---|---|
| published chain, r0001 to r0190 | 15.9 s / 12.9 s / 1138 | 0.12 s / 0.08 s / 11 |
| generation 17 candidate, plan r0190 to r0191 | 17.8 s / 13.8 s / 1159 | 0.14 s / 0.10 s / 26 |
| ordinary release, plan r0192 to r0193 | 17.4 s / 13.9 s / 1171 | 0.14 s / 0.10 s / 26 |
| several releases, plan r0189 to r0193 | 17.8 s / 14.1 s / 1218 | 0.25 s / 0.19 s / 73 |
| new trusted repository (fresh installation, restore), 193 releases | not measured | fetch 1.1 s from a local copy; chain 0.08 s; plan 0.17 s / 57 |

Memory: 22 MB at most, for the process and for its largest child. The releases after r0190 are rehearsal releases. The old reader still does the verification for r0191 itself.

## Results

Kinds of proof: **M** model or unit test, **P** real PostgreSQL in the guarded runner, **V** disposable virtual machine, **B** browser. No physical machine was used, and **no physical power cut was made**.

**Virtual machine.** Ubuntu 26.04 with real systemd as root, PostgreSQL 18, r0190's application, the real supervisor and the published generation 16 (same descriptor as at the stations), with a throwaway
signing key. No network. The analyzer and backup units were the shipped ones, with a pause added that stands for long work. A power cut there is a simulated one: the kernel resets at once, without writing anything out.

| Rehearsed | Outcome |
|---|---|
| Installed generation 16 brings generation 17 while the analyzer works | hold only after the supervisor names 17 as active; analyzer not ended; r0190 untouched until it was quiet; 16 kept |
| Supervisor and workers killed in the handoff phases `candidate_staged`, `candidate_verified`, `activation_requested` | never a hold or a change under 16. The first two resume by themselves; the third leaves the job behind (known limit), the documented commands end it, the next attempt succeeds |
| Killed again as soon as 17 was active | 17 resumes the job and finishes it |
| Generation 17 to 18, killed after the request | 17 ends the job as `RUNTIME_HANDOFF_ABANDONED`; the next attempt succeeds |
| Wrong signature | refused before activation, nothing held |
| Cancelled while waiting | nothing changed, analyzer not ended, units back |
| `analyze_tracks`, `--force`, backup script by hand under the hold | nothing starts |
| 75 minutes over (clock put forward, updater restarted twice) | still waiting at 70 minutes on the same allowance; then `ANALYZER_BUSY`, nothing changed |
| Failed analyzer; timer stopped before | update goes on; the timer stays stopped, and that is said |
| Gunicorn does not come back | job reports it; analyzer and backup run again |
| Migration fails | everything held, also after a restart and a recheck; the next update, over two releases, completes and brings the first state back |
| Migration done, source cannot be advanced | everything held; the next update completes |
| Simulated power cut while waiting | held at boot; the job goes on and finishes |
| Simulated power cut during the migration | held at boot; the job ends as `AMBIGUOUS_INTERRUPTED_MIGRATION`; everything stays held, also after a recheck; the next update completes and releases it |
| Simulated power cut after the source was advanced | held at boot. Git's files had partly not reached the disk: `LIVE_CHECKOUT_DIRTY`, everything stays held; after restoring them and a recheck, all is back |
| Analyzer's start and the hold at the same moment, 200 times | 199 times seen as running and waited for, once refused, never started after the quiet moment. The slow machine favours the first outcome; the refusal is shown on its own above |
| Backup against update, both orders; backup time passing during an update | Backup Now refused during the update; an update waits for a running backup; the backup that fell due ran once afterwards. The backup itself fails in this machine, as it has no remote |

The table above is from the reviewed candidate. The one below was made with commits 9 to 14; commit 15 changes nothing in the protected runtime. After the corrections, in the same kind of machine, but now with the real programs instead of a pause, a local SFTP destination, and an application with Tracks:

| Rehearsed on the corrected candidate | Outcome |
|---|---|
| 16 to 17 during a D4-P analysis of 20 minutes; updates during integrity and playback checks, a FLAC repair, a media replacement and a Track split | each operation ended by itself and is complete; the update waited; waiting requests were kept and done afterwards; nothing ran in the quiet part, looked at ten times a second |
| Analyzer, `--force` and `publish_media --recover` started by hand before and during an update | waited for, or refused; `--force` hands over between two Tracks |
| Backup before the update, by the timer, by the page, by hand; one killed; both orders against an update | uploaded and verified by the round trip; lock held to the end; free again at once after the kill |
| Recovery payload of generation 16 under 17 | backups wait, the page and the refused backup say why; after the refresh the one that was due runs by itself and is verified |
| A trigger that does not come back; a reset; the operator stops, disables and masks others; a second update with and without migrations; one that fails; the update that repairs it | as in CORRECTIONS.md, B3 |
| A station's drop-in that undoes the hold | `HOLD_NOT_ESTABLISHED`, nothing changed |
| The machine reset at eight points of eight updates | 58 of 58 checks. Held wherever changes had begun; all back at the end, twice after restoring Git's files as documented |
| One update from r0190 over nine releases, generation 16 to 18, four migrations | one job, one hold |
| **Power cuts at 221 points of two updates**, in two variants each | see below |
| Archive of a generation 16 station, restored on an empty machine | no unit enabled or started, no hold, record or lock in it, generation 16 in its slot; then updated to generation 17 |
| Archive of a generation 17 station, restored the same way | the same with generation 17; the analyzer refuses until the updater runs and has made its lock; one leftover job had to be ended by hand (see the limits); then an ordinary update succeeds |
| A lock file removed, or replaced by a link, while an analyzer holds it | the update ends as `HOLD_NOT_ESTABLISHED`, a second analyzer refuses, no other file is put in its place; made again once that work has ended |
| No watcher and no backup units installed; a generation with a wrong signature | the update succeeds and Backup Now says that there is no backup service; refused before activation, nothing held |

**Power cuts, on recorded storage.** Everything an update changes lay on one virtual disk, and the host recorded each write and flush. From that record 442 disks were rebuilt, each as it is when power fails at one flush: once with
every later write lost, once with a random half of them kept. On each, the file system was repaired and the state read: holds, drop-ins, record, jobs, release, the active slot against its descriptor, both Git stores. **Under
generation 17: no fault.** Under generation 16, which fetches before it hands over: 10 disks with a Git store that needs the repair in GENERATION17.md, and nothing else changed. The same check on the candidate
before the last two corrections found 146 of 434, so it does see such faults. This is a model of a disk that honours flushes. **It is not a physical power cut**, and none was made; the operator has accepted it in place of one (see the limits).

**Tests, on the program as of commit 15.** B5 (commit 17) changed `analyzer.py`, `daemon.py` and one condition on the page after that; for it a targeted selection was run, see below.
The runs on virtual machines were not repeated either.

 Complete updater suite: 2,805 tests in 169 modules. Nine do not pass, and the same nine do not pass on the accepted investigation commit either, whose program is r0190's:

| Module | Tests |
|---|---|
| `test_active_message_worker_policy` | 3 |
| `test_gen7_heterogeneous_probe_compatibility`, `test_migration_hardening_postgres` | 1 each |
| `test_r0124_release`, `test_r0158_release`, `test_r0159_release`, `test_r0167_release` | 1 each |

Neighbours (library, media, weather, backup, restore, recorder, produced content): 5,495 tests in 156 modules, in three groups. The second passes. In the first 189 and in
the third 87 do not pass, and the same ones, by name, fail on the baseline in this environment. Many of them are restore, retention and recorder tests, so this says little about those parts; the virtual machine does.

Browser tests of the update page, the analysis and the media pages: 35 pass, each module run by itself, one of them against a real Gunicorn that
restarts. Run together in one database, three modules stop while being set up, on a duplicate key; the baseline shows the same kind of error in another module.

`manage.py check` finds nothing, and `makemigrations --check` finds no change.

Chain reader against the old one: 1,363 generated histories on the reviewed candidate and 3,905 on this one, with no difference except 60 and 181 that only the new one refuses.

A first complete run found one regression in the corrections themselves (the page's read-only Git calls had been changed along with its fetch). It is corrected in commit 15, and the suite was then run again from the start.

**B5, on commit 17.** The new tests fail on the program before it, for each of 18 kinds of unusable payload on each of four paths, and pass on this one. Targeted selection: 143 tests of the lifecycle, Backup Now, the
page's status, the generation contract and analyzer admission, 7 browser tests, and 428 updater tests (daemon, protocol, executor, handoff, slots, signing tools, security contract) all pass. Of 304 backup and recovery
tests 39 do not pass, all in `test_phase_d_recovery`, and the same 39, by name, fail on the baseline: this environment gives their fixture files mode 0600.

## Final contents of the protected runtime

30 files; 28 in generation 16. 19 are the same, byte for byte, among them `release.py`, `protected-policy.json`, `runtime_handoff.py`, `updaterctl.py` and the signature checks. These differ:

| File | | SHA-256 |
|---|---|---|
| `README.md` | changed | `03d672b1dc4c00d10c00b39f9811b230fe964d7f889986c89fc265b1d715d3a5` |
| `isadoraair_updater/__init__.py` | changed | `0f9e52117bd13797ceed30898e16ee082020e93ba265ef1aef7e9d20edddf242` |
| `isadoraair_updater/analyzer.py` | new | `3fa37169b4bf2845ed62932d60da168f61cc494b25cb57880f0ca956fb8792bd` |
| `isadoraair_updater/chain.py` | new | `a1ac19c8be2b3318f2645255122cc5e9f84ec5e2eb6b168099e459b67e68b8c5` |
| `isadoraair_updater/daemon.py` | changed | `f1d142465183ae98a8a9c5aa904776c9e736737343512645d06804e2283dc6d9` |
| `isadoraair_updater/executor.py` | changed | `5b123ff6c8df3253c4ed9b99cfc47c3af1562ae4a80d4a5bf5adad979df23f57` |
| `isadoraair_updater/jobs.py` | changed | `cf669403411c6ba0362c18d2a9ed4b6419039741f0c08751c8809435e73276cb` |
| `isadoraair_updater/protocol.py` | changed | `fc3b4dc6fad75e5ddb882cb30f92f04cebdc11c4393b05e36f6e1090f1b3449e` |
| `isadoraair_updater/systemd.py` | changed | `1cd4f20a296a18bccf9b6fcab7f6c3ec4ef97ce895ed224b200cd8f29403f5a5` |
| `protected_bootstrap/policy.py` | changed | `7b3f09d1dc23962eb9f9ee62b5d8884501645c75c2dbe267883d66194be618f2` |
| `updaterd.py` | changed | `c3f2d6f1d57c30bfc17c629e022d707a5e2a379c2618b6ca82d1cf595314346e` |

Descriptor for generation 17, runtime version 14, manifest protocol 5, socket protocols 3 and 4: SHA-256 `91c79ad484a966bc0cad67e1633755521104a63a23dd668d9c8dd9c29ef014d5`.
Its statement: SHA-256 `bb47f65ba58edb17e6063e7fd908223e8b0664363670ad1ef92880290ad40c3e`. The descriptor is not in the repository; the
unsigned file and its statement are in the evidence. Any change to a file above makes another descriptor.

## Limits that remain

- **During the update that brings generation 17**, the installed application is still r0190's. It knows neither the hold nor the lock files, and `--force` there takes no lock. Direct analyzer commands and the backup script are
  therefore excluded by instruction, not by the program.
- Uploads, CD rips, shows and weather publish through their own processes. Gunicorn's restart ends an upload that is under way, as before.
- `isadoraair-backup-verify` is not held; it reads the remote archive only.
- A station that has switched `Persistent` off for its backup timer loses a backup that falls due during an update.
- "Code and database belong together" is decided from the installed commit, a clean checkout and Django's own migration state. A database changed by hand in another way is not seen.
- Refreshing the recovery payload stays a manual step after a new generation, and **there are no backups until it is done**.
- A `.git/index.lock` that an interrupted git left in the application folder makes an update end after its migrations with `LIVE_SOURCE_ADVANCE_FAILED`. That is so in every release up to now. Everything
  stays recoverable; GENERATION17.md says how. Checking for it before any change would be a small improvement for later.
- **Generation 16 leaves a job behind** if the handoff to 17 is interrupted in the seconds between request and acceptance. Nothing is changed, but an operator must end it.
- **The fetch that brings generation 17 is still made by generation 16**, which does not ask Git to sync. Power lost in the minute or so after it can damage a Git store. Nothing is installed by then; GENERATION17.md has the repair.
- **No physical power cut was made.** On December 28, 2026 the operator accepted the qualification on recorded storage in its place. The limit remains: it shows that everything needed has been handed to the storage and its
  flush confirmed. Whether a drive or controller really keeps what it has confirmed, for instance one with a volatile write cache and no protection against power loss, it cannot show.
- WRJE was not looked at.

Found while restoring, all of it r0190's and left as it is. **The operator has deferred these three to an ordinary release of their own.** DISASTER_RECOVERY_RESTORE.md now says how to get past each:

- **An archive can list an ended update as still running**, if nobody opened the Update Center between the update and the backup. After a restore the page then accepts no update. r0191 makes this more likely, because a
  backup that fell due starts right after the update. The guide has a step, tried on the restored machine, that ends only a job the updater does not know. The page should do this by itself; when it may release that lock needs its own review.
- `95-validate.sh` reports GStreamer's Python namespaces as missing although they are there (PyGObject 3.56), so the stage fails on a sound machine. It does so on this host too.
- `30-postgresql.sh` stops without a reason if `.env` has no `DB_PORT` line.

## Proposed roadmap items

1. Under 1.2: **prepare the recovery payload automatically after a new updater generation**, with the existing builder and its unchanged validation. Until then the page only points out that it is stale.
2. End an update job by itself that came with a restored archive, and correct the two restore stages named above.
3. Pending manual service actions (1.28-C1), managed `.path` units (3.3, generation 18 at the earliest) and controlled Python packages (1.32), as accepted for later.
