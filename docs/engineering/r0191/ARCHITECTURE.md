# The update lifecycle as it is (r0190, generation 16)

## Who decides what

| Part | Runs as | Authority |
|---|---|---|
| Update Center (`updatecenter/`) | the application's user | shows a plan, asks for a job, mirrors its state. Its plan is never authority |
| Worker (`deploy/updater_runtime/isadoraair_updater`) | root, one of two slots | fetches, derives its own plan, compares fingerprints, applies it |
| Supervisor (`deploy/updater_bootstrap`) | root, installed once | verifies and activates a signed runtime; never touches the application |
| Release manifest | data in Git | says what a release needs, in a closed vocabulary |
| Signed descriptor and policy | data, Ed25519 | the exact files of a runtime, and the units it may manage |

The twelve audit points:

1. **Signing boundary.** The signature covers a 172-byte statement: release, previous release, generation, descriptor SHA-256. The descriptor lists every
   runtime file with hash, size and mode. The station's trust policy (threshold 1) names `primary-release` and `recovery-release`.
2. **Planning and execution.** Both sides derive the plan; the fingerprints must agree. Three fingerprint forms exist (ordinary, direct protected target,
   intermediate transition).
3. **Manifest.** 22 fields. **An unknown field, or an unknown service in `services_requiring_restart`, makes the whole chain unreadable** for the runtime that reads it.
4. **Services.** A compiled list with a fixed restart order. Each restart has a started and a completed milestone; an interrupted one needs an operator.
5. **Update and backup.** They share a lock only against credential rotation, and both take it *shared*. **So nothing stops a backup and an update from running
   together.** The documentation asks operators to avoid it. A migration that meets `pg_dump`'s lock gives up safely and can be retried.
6. **Checkpoint and migrations.** `pg_dump` first, then one guarded transaction per migration with a receipt. An interruption is never retried blindly.
7. **Generations.** Staged into the idle slot, verified by worker and supervisor, activated, then accepted by the new worker. Return to the old slot is possible
   only before acceptance, and nothing is changed before acceptance.
8. **Python.** The protected runtime uses only the system Python's standard library. The application has its own environment, owned by its user.
9. **Progress.** Milestones in the root job file and a log with times; the page polls and shows the current one.
10. **Fresh installation and restore.** Restore renders every unit, the analyzer's watcher and its drop-in included, and installs `requirements.txt` with pip.
    Catch-up over several releases is one plan; only the latest runtime of the range is activated.
11. **Old contracts.** Every manifest since r0001 is read by every runtime. `INSTALL_ONLY` and `ENABLE_NOW` keep their meaning.
12. **Broker.** Three closed maintenance actions, one at a time: restart a service named in the station's root-owned list, store the ALSA state, read a result.
    **It can run during an update job**; only the page shows that it is busy.

## Order of a job

fetch → derive plan, compare fingerprint, blockers → *(new runtime: stage, verify, activate, hand over)* → mutation gate → current schema → stage target → target
schema → preflights → checkpoint → migrations → source → static files → units → restarts → postflight.

r0190 at KOGR, from its own log (41.0 s in all): plan validation 29.2 s, fetch 0.6 s, everything else 11.2 s. The checkpoint took 2.8 s and the migration 2.8 s.

## Past generations

| Generation | Release | Why |
|---|---|---|
| 1 | r0026 (manual bootstrap) | supervisor and signed runtime |
| 2, 3 | r0027, r0061 | first signed handoff; release identity |
| 4, 5 | r0082, r0084 | Aircheck units; bridge for skipped runtimes |
| 6 to 10 | r0090 to r0094 | reviewed migrations, and four corrections within days |
| 11 | r0105 | guarded migrations, runtime version 11 |
| 12, 13 | r0107, r0109 | iPortal and spoken content |
| 14, 15 | r0112, r0116 | restart authority for new workers |
| 16 | r0152 | policy only: the Manual Aircheck unit, `INSTALL_ONLY`; code unchanged, runtime version 13 |

Three lessons matter here. Generations 6 to 10 followed each other because the first live use found what tests had not: hence a rehearsal with the *installed*
runtime. r0112 and r0116 show the bridge rule: **a release that brings a runtime is still read by the old one**, so it may use nothing new. Generation 16
shows that a policy change alone costs a full signing cycle.

## What each request touches

| Request | Protected runtime | Application | Manifest | Units | Migration |
|---|---|---|---|---|---|
| Analyzer lifecycle | yes | worker reads the hold; page | no | three fixed drop-ins, written by the runtime | no |
| Diagnostics (1.30) | durations, phase | page | no | no | no |
| Python dependencies (1.32) | yes | yes | yes, later | every service, if the environment moves | no |
| Chain verification (1.33) | yes | no | no | no | no |
| Backup Now (1.2) | one action | page | no | no | no |
| Pending actions (1.28-C1) | no | yes | no: a companion file | no | optional |
| Managed units (3.3) | parser, later policy | no | later | yes, later | no |

## Managed units

The signed policy names 22 units. Everything else is rendered by restore or installed by hand. The full table for KOGR is in the evidence
(`units/kogr-unit-audit.txt`). What it shows:

- **Not managed:** the analyzer (service, watcher, timer), backup and its verification, and almost all timers for shows and weather. A changed template of these
  reaches a station only by hand.
- **`.path`:** two are in use (analyzer, road conditions). Generation 16 can neither install them nor read a policy that names one (tested:
  `units/policy-path-unit.txt`).
- **Switched off on purpose:** the two Aircheck timers and the old road-condition timer are `ENABLE_NOW` in the policy and disabled at KOGR. That is
  respected today, because `ENABLE_NOW` acts only when a unit is *newly required*. Any later "reconcile everything" would undo it.
- **Station drop-ins** exist for the analyzer's timer, the backup and one show. The updater writes only complete unit files, so it never touches them.

For the analyzer, managing the *unit files* is not needed: they already exist on both stations. What is missing is the authority to stop, start and hold them,
and that belongs in the runtime's code as three fixed names, not in a manifest.
