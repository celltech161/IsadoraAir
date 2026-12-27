# What was built

**An unsigned engineering candidate for review.** It is not numbered or published, nothing is signed with a station's key, and no station has it. Baseline: r0190; design: the documents
beside this one, accepted on December 27, 2026.

## Commits

| # | Subject | Main files |
|---|---|---|
| 1 | Analyzer: one lock for every way in, and nothing under an update's hold | `library/services/analyzer_admission.py` (new), `analysis_worker.py`, `analyze_tracks`, `publish_media` |
| 2 | Protected runtime: hold the analyzer for the length of an update | `isadoraair_updater/analyzer.py` (new), `executor.py`, `daemon.py`, `jobs.py`, `systemd.py`, `protocol.py` |
| 3 | Protected runtime: read the trusted release chain in one pass | `isadoraair_updater/chain.py` (new) |
| 4 | Update Center: what an update is doing, how long it took, and what it left | `updatecenter/presentation.py` (new), page, `executor.py`, `jobs.py` |
| 5 | Backup Now, and backups and updates that exclude each other | `analyzer.py`, `daemon.py`, `deploy/backup_isadoraair.sh`, page |
| 6 | Runtime 14: compatibility, documents and qualification | `protected_bootstrap/policy.py`, runtime version, `docs/` |

Commit 5 can be left out: it reverts cleanly (tried), and only the documents and one test of commit 6 mention it.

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
| published chain, r0001 to r0190 | 16.6 s / 13.2 s / 1138 | 0.086 s / 0.074 s / 11 |
| generation 17 candidate, plan r0190 to r0191 | 18.1 s / 14.2 s / 1159 | 0.14 s / 0.11 s / 26 |
| ordinary release, plan r0192 to r0193 | 21.1 s / 15.8 s / 1171 | 0.11 s / 0.10 s / 26 |
| several releases, plan r0189 to r0193 | 18.1 s / 14.6 s / 1218 | 0.26 s / 0.21 s / 73 |
| new trusted repository (fresh installation, restore), 193 releases | not measured | fetch 1.1 s from a local copy; chain 0.09 s; plan 0.20 s / 57 |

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

**Tests.** Complete updater suite: 2,774 tests in 169 modules. Nine do not pass, and the same nine do not pass on the accepted investigation commit either, whose program is r0190's:

| Module | Tests |
|---|---|
| `test_active_message_worker_policy` | 3 |
| `test_gen7_heterogeneous_probe_compatibility`, `test_migration_hardening_postgres` | 1 each |
| `test_r0124_release`, `test_r0158_release`, `test_r0159_release`, `test_r0167_release` | 1 each |

Library, weather, backup and restore: 1,793 tests in every module that touches analysis, publication, backup or restore. The browser modules among them pass in the environment that has a browser (39 tests, the update page included). 14 tests in the
restore and backup modules do not pass; **the same 14 fail on the baseline here**, so this environment says little about restoring. Chain reader against the old one on 1,363 generated histories: no difference, except 60 that only the new one refuses.

A tenth difference was a real regression (the `.path` pattern, above) and is corrected.

## Final contents of the protected runtime

30 files; 28 in generation 16. 19 are the same, byte for byte, among them `release.py`, `protected-policy.json`, `runtime_handoff.py`, `updaterctl.py` and the signature checks. These differ:

| File | | SHA-256 |
|---|---|---|
| `README.md` | changed | `03d672b1dc4c00d10c00b39f9811b230fe964d7f889986c89fc265b1d715d3a5` |
| `isadoraair_updater/__init__.py` | changed | `0f9e52117bd13797ceed30898e16ee082020e93ba265ef1aef7e9d20edddf242` |
| `isadoraair_updater/analyzer.py` | new | `7455ab5412fd7e9dc94f9ba6d5deb18b6101b44b4ec401359fd4256b243fa1e2` |
| `isadoraair_updater/chain.py` | new | `2a3d5c31e6565bb3acb7074294c8470b3a6b081f8d079908d2b5eb87a12f3265` |
| `isadoraair_updater/daemon.py` | changed | `4c9249b4491162ef0d5857c1d05446308a28b756da7372083b61deee7a9337d2` |
| `isadoraair_updater/executor.py` | changed | `1561844d649d0e50ce527e5e6b4b58eb55f9103c6318c55d25b867f73c126e5a` |
| `isadoraair_updater/jobs.py` | changed | `cf669403411c6ba0362c18d2a9ed4b6419039741f0c08751c8809435e73276cb` |
| `isadoraair_updater/protocol.py` | changed | `fc3b4dc6fad75e5ddb882cb30f92f04cebdc11c4393b05e36f6e1090f1b3449e` |
| `isadoraair_updater/systemd.py` | changed | `abffabe6e7ea7ab159c7079aa82566a475a83e9b32f6b52645c1ca2da8b7331a` |
| `protected_bootstrap/policy.py` | changed | `7b3f09d1dc23962eb9f9ee62b5d8884501645c75c2dbe267883d66194be618f2` |
| `updaterd.py` | changed | `e65ba16d8585296bc264ffd860fdd22881d3337baa6598b1c1e7e3865d8b2f7f` |

Descriptor for generation 17, runtime version 14, manifest protocol 5, socket protocols 3 and 4: SHA-256 `431b044bee5d5a2aa166071baed5bb8316a7b341e9f8e496b9aa294750c5c876`. It is not in the repository; the
unsigned file and its statement are in the evidence. Any change to a file above makes another descriptor.

## Limits that remain

- **During the update that brings generation 17**, the installed application is still r0190's. It does not know the hold, and `--force` there takes no lock. Direct analyzer commands and the backup script are
  therefore excluded by instruction, not by the program.
- Uploads, CD rips, shows and weather publish through their own processes. Gunicorn's restart ends an upload that is under way, as before.
- `isadoraair-backup-verify` is not held; it reads the remote archive only.
- A station that has switched `Persistent` off for its backup timer loses a backup that falls due during an update.
- "Code and database belong together" is decided from the installed commit, a clean checkout and Django's own migration state. A database changed by hand in another way is not seen.
- Refreshing the recovery payload stays a manual step after a new generation.
- **Generation 16 leaves a job behind** if the handoff to 17 is interrupted in the seconds between request and acceptance. Nothing is changed, but an operator must end it.
- WRJE was not looked at.

## Proposed roadmap items

1. **Prepare the recovery payload automatically after a new updater generation**, with the existing builder and its unchanged validation. Until then the page only points out that it is stale.
2. Pending manual service actions (1.28-C1), managed `.path` units (3.3, generation 18 at the earliest) and controlled Python packages (1.32), as accepted for later.
