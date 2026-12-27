# Generation 17

## Contents

| File | Change |
|---|---|
| `isadoraair_updater/analyzer.py` (new) | record, hold, decision, restore; five compiled unit names (analyzer and backup) and one compiled drop-in |
| `isadoraair_updater/chain.py` (new) | the single-pass reader |
| `executor.py` | chooses the reader; confirms generation 17 with the supervisor, holds, waits, settles; bounded output |
| `systemd.py` | reading a unit's state; stopping and starting the compiled units; starting the backup service |
| `daemon.py`, `protocol.py` | `CANCEL_UPDATE`, `RECHECK_ANALYZER_HOLD`, `START_BACKUP`; a list of abilities in `PING`; a check for a left-over hold at start |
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
| Interrupted after acceptance | generation 17 stays and resumes the job |
| Bad signature, altered file, wrong generation | refused before activation |
| Unknown or newer runtime on the station | existing rule: refused, needs an operator |
| Station several releases behind | one plan; the latest runtime in the range is activated first and then applies all of them, with the analyzer and the backup held |
| Restore from an archive | the captured runtime is restored; no hold exists; the drop-ins appear with the next update |

r0191's own verification still takes about 29 s, since the old worker does it. The gain begins with the next release.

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
Record the state of the analyzer's three units and of the backup timer. **Do not stop them:** if they are stopped, the update leaves them stopped.

**During this one update nobody runs `manage.py analyze_tracks`, with or without `--force`, or `backup_isadoraair.sh` by hand.** The application that is still
installed is r0190's; it does not know the hold. Runs through systemd are covered.

| # | Check | Accept when |
|---|---|---|
| 1 | Start the job while a harmless Reanalyze is running | the page shows that it waits, and for how long; the analysis ends normally |
| 2 | Job | succeeds; only the declared services have new process IDs; the engine does not |
| 3 | Runtime | generation 17 active, 16 kept as the previous one |
| 4 | Analyzer | watcher and timer active, `20-fallback.conf` still listed, no hold file, waiting work done once |
| 5 | Units found stopped | stay stopped (on the test machine, not on a station) |
| 6 | **Refresh the recovery payload** (`docs/RUNTIME_BACKUP_PAYLOAD.md`) | plan, apply, activate; then a backup and its verification succeed |
| 7 | *Run Backup Now*, after step 6 | *uploaded*, later *verified*; the nightly time is unchanged; the page's notice about the payload is gone |
| 8 | Next ordinary release | no SSH before or after; validation takes about a second |

**Generation 17 is not fully accepted on a station before steps 6 and 7 are done.** Step 6 cannot be left out: every new generation makes the stored payload stale, and nightly backups fail until it is refreshed. This is the one manual step that remains, and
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

### If the job stops

Updates go forward only. If the page says that the analyzer is held, leave it so until a following job succeeds. Do not delete the hold by hand.

One case has no following job: **power was lost just after the new source was installed.** Git does not force its files onto the disk, so some can be missing or empty afterwards. The job then ends
with `LIVE_CHECKOUT_DIRTY`, everything stays held, and the release already counts as installed. Look at `git status` in the application folder; if it lists only files of that release, restore them as the application user with
`git reset --hard HEAD`, restart Gunicorn, and press *Recheck*. The hold is released only if the check then finds release and database in agreement.
