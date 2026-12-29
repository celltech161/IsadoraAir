# Generation 17

## Contents

| File | Change |
|---|---|
| `isadoraair_updater/analyzer.py` (new) | record, hold, decision, restore, the two lock files; five compiled unit names (analyzer and backup) and one compiled drop-in |
| `isadoraair_updater/chain.py` (new) | the single-pass reader |
| `executor.py` | chooses the reader; confirms generation 17 with the supervisor, holds, waits, settles; bounded output |
| `systemd.py` | reading a unit's state and its conditions; stopping and starting the compiled units; starting the backup service |
| `daemon.py`, `protocol.py` | `CANCEL_UPDATE`, `RECHECK_ANALYZER_HOLD`, `START_BACKUP`; a list of abilities in `PING`; the lock files and a check for a left-over hold at start; a look once a minute whether waiting backups can go on |
| `jobs.py` | wait, cancellation, step durations, failure phase, output within its limits; older files stay readable |
| `protected_bootstrap/policy.py` | a policy may name a unit ending in `.path`, and names are matched whole |
| `release.py` | **unchanged**, byte for byte |
| `updaterd.py` | tells the executor which generation it was started as |
| `__init__.py` | runtime version 14 |
| `protected-policy.json` | **unchanged** |

The supervisor does not change. No migration is needed.

**Protocol 5 is enough.** The manifest format does not change. The socket protocol stays 4 as well: new actions are additions, an older runtime answers "unknown action", and the page
offers only what `PING` lists.

## Rules for the release

1. The manifest uses only what generation 16 can read: no new field, no new service name.
2. The signed policy names no `.path` unit. Generation 16 checks it with its own parser and would refuse the handoff (tested).
3. The descriptor and attestation are in the same commit that introduces the release (r0093 and r0094 show why).
4. Gunicorn is restarted, as in every release.
5. No hold before the supervisor reports generation 17 as active.

## One release

The old worker fetches, plans, verifies the signature, stages and hands over. It changes nothing of the application. The new worker accepts, and only then
begins. So nothing new acts before the runtime is verified and active, and the same job is already protected by it. A second release would only delay that.

| Case | Behaviour |
|---|---|
| Handoff interrupted before the activation is requested | generation 16 comes back, resumes the same job by itself and hands over again |
| Interrupted between the request and the acceptance (seconds), or the new runtime does not start | generation 16 stays active and nothing was changed, but **it leaves its job "running" for ever**; see "If the handoff itself is interrupted". Generation 17 ends such a job by itself |
| Interrupted after acceptance | generation 17 stays and resumes the job. Its files are on the disk by then: it syncs them before it accepts |
| Bad signature, altered file, wrong generation | refused before activation |
| Unknown or newer runtime on the station | existing rule: refused, needs an operator |
| Station several releases behind | one plan; the latest runtime in the range is activated first and then applies all of them, with the analyzer and the backup held |
| Restore from an archive | the captured runtime is restored; no hold, record or lock file exists; the updater makes the lock files when it is started, and the drop-ins appear with the next update |

r0191's own verification still takes about 29 s, since the old worker does it. The gain begins with the next release.

### The plan to expect

Derived from the candidate with a throwaway release and signature, r0190 to r0191. The fingerprint of the real release will differ, because it covers the real commit.

| Field | Value |
|---|---|
| Releases | r0191 only |
| Migrations | none |
| Python or system packages, systemd units, nginx, native components | no change |
| `collectstatic` | not required |
| Restarts | `isadoraair-gunicorn`, nothing else |
| Protected runtime | generation 17, runtime version 14, supervisor protocol 1 or later, manifest protocol 5, socket protocols 3 and 4 |

## Signing on KOGR-SC

Taken from the generation 15 and 16 releases (`docs/releases/r0116.md`, the r0152 assembly script and publication report). **No step was carried out.** Nothing found on this
host describes the paths on KOGR-SC, so they are left to the operator: `KEY` is the private key there and `PUB` its public half.

**A. Engineering workstation: the unsigned files.** After the review has accepted an exact commit, from a `git archive` export of it, never from a working tree:

```bash
python3 deploy/updater_bootstrap/tools/sign_release_bundle.py build-descriptor --runtime-root deploy/updater_runtime --generation 17 --runtime-version 14 --manifest-protocol-version 5 --wire-protocol 3 --wire-protocol 4 --output protected-runtime-descriptor.json
```

```bash
python3 deploy/updater_bootstrap/tools/sign_release_bundle.py statement --descriptor protected-runtime-descriptor.json --release-id r0191 --previous-release-id r0190 --generation 17 --output r0191-primary.statement
```

```bash
sha256sum protected-runtime-descriptor.json r0191-primary.statement
```

The reviewer builds both again from the same commit and must get the same two hashes. The statement holds four facts: release r0191, previous release r0190,
generation 17, the descriptor's hash. Its first line is the fixed text `ISADORAAIR-PROTECTED-RUNTIME-V1`.

**B. Transfer.** Only `r0191-primary.statement`, the descriptor and the export go to KOGR-SC. The two hashes travel by another way, for instance read out from the review.

**C. KOGR-SC: check, then sign.** All of it must agree before the key is used: both hashes; the statement's text; and the key's identity.

```bash
sha256sum protected-runtime-descriptor.json r0191-primary.statement && cat r0191-primary.statement
```

```bash
openssl pkey -pubin -in "$PUB" -outform DER | sha256sum
```

The second must print `1e2de11e254dcc66406277f018d4b4fbf05a0896c6dfe7d47bccedbca8fec9cc`, the station's trusted `primary-release` key. Then, in the export:

```bash
python3 deploy/updater_bootstrap/tools/sign_release_bundle.py sign --statement r0191-primary.statement --private-key "$KEY" --public-key "$PUB" --output r0191-primary.signature
```

The tool refuses a key that others can read, and checks its own signature.

**D. Back.** Only `r0191-primary.signature` (64 bytes) and its SHA-256 return. **The private key never leaves KOGR-SC**, and no copy goes to the workstation, the
repository, the evidence or a station.

**E. Workstation: verify and assemble.** Against the station's trusted key, not one that came with the signature:

```bash
openssl pkeyutl -verify -pubin -inkey /etc/isadoraair/updater-trust/primary-release.pem -rawin -in r0191-primary.statement -sigfile r0191-primary.signature
```

It must fail for a statement with one byte changed, and with the recovery key. The attestation `deploy/updater_attestations/r0191-primary.json` holds `schema_version` 1,
`signer_id` `primary-release` and the signature in Base64. Manifest, descriptor and attestation go into **one** release commit. If anything in the runtime changes
afterwards, the signature is void and all of this starts again.

**F. After publication**, in a fresh public clone: the validator accepts under the real trust policy, the chain is whole, and plans from the supported releases have no
blocker and the announced fingerprint.

## Installation and acceptance (each station separately)

Before: installed release and commit, clean checkout, generation 16 active and no activation under way, enough space, no upload or CD rip. **The preceding backup has succeeded and was verified.**
The stored recovery payload validates and is of generation 16. Record the state of the analyzer's three units and of the backup timer. **Do not stop them:** if they are stopped, the update leaves them stopped.

**During this one update nobody runs `manage.py analyze_tracks`, with or without `--force`, or `backup_isadoraair.sh` by hand.** The application that is still
installed is r0190's; it does not know the hold or the new lock files. Runs through systemd are covered. From r0191 on, commands by hand are covered as well.

**Plan the refresh of the recovery payload (step 6) for the same day.** Backups wait until it is done.

| # | Check | Accept when |
|---|---|---|
| 1 | Start the job while a harmless Reanalyze is running | the page shows that it waits, and for how long; the analysis ends normally |
| 2 | Job | succeeds; only the declared services have new process IDs; the engine does not |
| 3 | Runtime | generation 17 active, 16 kept as the previous one; `analyzer.lock` and `backup.lock` in `/var/lib/isadoraair-updater`, both root's, mode 0644 |
| 4 | Analyzer | watcher and timer active, `20-fallback.conf` still listed, no `analyzer.hold`, waiting work done once |
| 5 | Backups | the page says that they wait for the recovery payload; `backup.hold` is there and the nightly timer is stopped. This is as intended |
| 6 | **Refresh the recovery payload** (`docs/RUNTIME_BACKUP_PAYLOAD.md`) | plan, apply, activate, validate. Within about a minute, once the payload names exactly generation 17 and its descriptor, `backup.hold` is gone and the timer runs. If the nightly time passed meanwhile, one backup starts by itself |
| 7 | *Run Backup Now*, after step 6 | *uploaded*; then `deploy/verify_backup_roundtrip.sh` passes and the page says *verified*; the nightly time is unchanged; the page's notice about the payload is gone |
| 8 | Next ordinary release | no SSH before or after; validation takes about a second |

**Generation 17 is not fully accepted on a station before steps 6 and 7 are done.** Step 6 cannot be left out: every new generation makes the stored payload stale, and there are no backups until it is refreshed. This is the one manual step that remains, and
only for releases with a new runtime. Automating it belongs on the roadmap as its own item; the payload's validation must not be weakened for it.

### If the handoff itself is interrupted

Generation 16 has a gap that no new release can close, because it is generation 16 that runs at that moment. If its supervisor is stopped, or the machine loses power, after it has requested the
activation and before generation 17 has accepted it, it comes back, recognizes that the job is no longer its own, and does nothing more. The page then shows the job as running, without progress, and no
other update can start. Nothing has been changed. Only if the job has made no progress for ten minutes **and** generation 16 is still the active one, end it with these three commands. They
use generation 16's own code, end only a job in exactly this state, and change nothing else. Then start the update again.

```bash
sudo systemctl stop updater-bootstrapd
```

```bash
sudo /usr/bin/python3 -I -B -c 'import json, sys; from pathlib import Path; b = Path("/var/lib/isadoraair-updater-bootstrap"); sys.path.insert(0, str(b / "slots" / json.loads((b / "runtime-state.json").read_text())["active_slot"])); from isadoraair_updater.config import load_config; from isadoraair_updater.jobs import JobStore; c = load_config(Path("/etc/isadoraair/station.json"), enforce_protection=True); s = JobStore(c.jobs_root, c.logs_root); jobs = [j["job_id"] for j in s.list_states() if j["state"] == "running" and "runtime_activation_requested" in j["milestones"] and "runtime_activation_accepted" not in j["milestones"]]; [s.fail(j, "HANDOFF_INTERRUPTED", "the change of the updater runtime was interrupted before it was accepted; nothing was changed", manual=False) for j in jobs]; print("ended:", jobs)'
```

```bash
sudo systemctl start updater-bootstrapd
```

They were tried on the real generation 16 in the virtual machine (IMPLEMENTATION.md).

### If the job stops, or something needs attention

**Needs attention** means: the update is over, and a unit named on the page did not start again. Look at that unit (`systemctl status`), start it, and press *Recheck*. The next update does not have to wait for that.

**`HOLD_NOT_ESTABLISHED`** means: nothing was changed, because a unit would have started in spite of a hold, or a lock file cannot be relied on. The message names it. A drop-in with an empty `ConditionPathExists=` has to go; a lock
file that was removed while in use is made again once the work that used it has ended.

**Held:** a migration or the change of the source did not end well.

Updates go forward only. If the page says that the analyzer is held, leave it so until a following job succeeds. Do not delete the hold by hand.

One case has no following job: **power was lost just after the new source was installed.** Git does not force its files onto the disk, so some can be missing or empty afterwards. The job then ends
with `LIVE_CHECKOUT_DIRTY`, everything stays held, and the release already counts as installed. Look at `git status` in the application folder; if it lists only files of that release, restore them as the application user with
`git reset --hard HEAD`, restart Gunicorn, and press *Recheck*. If git says that `.git/index.lock` exists,
or that the reference `ORIG_HEAD` is broken, an interrupted git left that file behind: make sure that no git process runs, remove the file, and repeat the command. The same leftover makes an update end with
`LIVE_SOURCE_ADVANCE_FAILED`. The hold is released only if the check then finds release and database in agreement.

**If power was lost during the very first seconds of the update to r0191** (while r0190 and generation 16 fetch), a Git store can be left with empty objects. Nothing of the release has been changed then. The signs
are "could not check for updates", or a job that ends with "trusted fetch failed" although the network is fine. From generation 17 on this no longer happens. The repair, with no update running:

- The updater's own store is the folder that `trusted_repository` names in `/etc/isadoraair/station.json`, on a normal installation `/var/lib/isadoraair-updater/repository.git`: `sudo systemctl stop updater-bootstrapd`, rename that folder to `repository.git.damaged`, `sudo systemctl start updater-bootstrapd`. The next job makes a new store from
  the canonical repository and verifies the whole chain again. Nothing trusted is kept only in the old one. Delete the renamed folder once an update has succeeded.
- The application folder, as the application user: `find .git/objects -type f -size 0 -delete`, `rm -f .git/refs/remotes/origin/main`, `git fetch origin`, then `git fsck` (dangling objects are harmless).
