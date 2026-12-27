# Generation 17

## Contents

| File | Change |
|---|---|
| `isadoraair_updater/analyzer.py` (new) | record, hold, wait, decision, restore; three compiled unit names and one compiled drop-in |
| `isadoraair_updater/chain.py` (new) | the single-pass reader |
| `executor.py` | calls to both; step durations; bounded output |
| `daemon.py`, `protocol.py` | `CANCEL_UPDATE`, `RECHECK_ANALYZER_HOLD`, `START_BACKUP`; a list of abilities in `PING`; a check for a left-over hold at start |
| `jobs.py` | two more job fields; older files stay readable |
| `release.py`, `protected_bootstrap/policy.py` | unit names may end in `.path`; the reader is chosen here |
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
| Handoff interrupted before acceptance | back to generation 16; nothing was changed; start again |
| Interrupted after acceptance | generation 17 stays and resumes the job |
| Bad signature, altered file, wrong generation | refused before activation |
| Unknown or newer runtime on the station | existing rule: refused, needs an operator |
| Station several releases behind | one plan; the latest runtime in the range is activated first and then applies all of them, with the analyzer held |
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

Before: installed release and commit, clean checkout, generation 16 active and no activation under way, a successful backup of today, enough space, no upload or CD rip, no `--force` analysis.
Record the analyzer's three units. **Do not stop them:** if they are stopped, the update restores them as stopped.

| # | Check | Accept when |
|---|---|---|
| 1 | Start the job while a harmless Reanalyze is running | the page shows that it waits, and for how long; the analysis ends normally |
| 2 | Job | succeeds; only the declared services have new process IDs; the engine does not |
| 3 | Runtime | generation 17 active, 16 kept as the previous one |
| 4 | Analyzer | watcher and timer active, `20-fallback.conf` still listed, no hold file, waiting work done once |
| 5 | Units found stopped | stay stopped (on the test machine, not on a station) |
| 6 | **Refresh the recovery payload** (`docs/RUNTIME_BACKUP_PAYLOAD.md`) | plan, apply, activate; then a backup and its verification succeed |
| 7 | Backup Now, if included | *uploaded*, later *verified*; the nightly time is unchanged |
| 8 | Next ordinary release | no SSH before or after; validation takes about a second |

**Step 6 cannot be left out:** every new generation makes the stored payload stale, and nightly backups fail until it is refreshed. This is the one manual step that remains, and
only for releases with a new runtime.

If the job stops: updates go forward only. If the page says that the analyzer is held, leave it so until a following job succeeds. Do not delete the hold by hand.
