# r0191 investigation: Update Center modernization and protected runtime generation 17

**Status: the investigation was accepted on December 27, 2026, and has been implemented as an unsigned candidate: see [IMPLEMENTATION.md](IMPLEMENTATION.md).** The text below is the investigation,
as accepted. An independent review of that candidate named four blocking findings; they are corrected and accepted. A second review named a fifth, B5, which is corrected as well: see [CORRECTIONS.md](CORRECTIONS.md). The candidate is unsigned and awaits the authorization to sign.
Where an investigation document says something else than IMPLEMENTATION.md or CORRECTIONS.md, those two are right. Signing, publication and installation each need their own authorization.

Baseline: r0190, commit `2044851560c2162b1b04db18affba3e5bf5fe58b`, tree `39c24e4b66b597c4ac245aeb41a441f5ebb6a230`, protocol 5, generation 16,
runtime version 13. Verified on the canonical remote and, read-only, as the installed release at KOGR. The workorder cites roadmap UPDATED160; that file
was not found in the repository or on this host, so the roadmap items are taken from the workorder's own text.

| Document | Contents |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | the update lifecycle as it is, past generations, roadmap mapping, managed-unit audit |
| [ANALYZER_LIFECYCLE.md](ANALYZER_LIFECYCLE.md) | the design, sequence diagrams, concurrency, failure and recovery |
| [FEASIBILITY.md](FEASIBILITY.md) | release-chain performance, Python dependencies, diagnostics, Backup Now, pending actions |
| [GENERATION17.md](GENERATION17.md) | generation 17, sequencing, the KOGR-SC signing guide, installation and acceptance |
| [QUALIFICATION.md](QUALIFICATION.md) | what the prototypes proved, and the test matrix for the implementation |
| [IMPLEMENTATION.md](IMPLEMENTATION.md) | what was built, deviations, measurements, results, runtime contents, limits |
| [CORRECTIONS.md](CORRECTIONS.md) | the four findings of the independent review: reproduced, corrected, proven |
| `prototypes/` | the prototypes and their tests |

## Conclusions

1. **The manual analyzer procedure can be removed, for every release, in one release (r0191) that carries generation 17.** The new runtime takes over
   before anything is changed, so it already protects the update that delivers it. Protocol 5 stays.
2. **Release-chain verification can fall from about 29 s to well under a second without a cache.** The time goes into 378 walks of the whole Git history,
   two per release. One walk answers the same questions. No persistent evidence is needed, so there is none to protect or invalidate.
3. **Python dependencies should be a separate campaign.** Checking and installing one wheel is easy; replacing a package under a running application is
   not safe in place. The manual blocker stays.
4. **Generation 17 must not name a `.path` unit in its signed policy.** Generation 16 checks the candidate's policy with its own parser and would refuse
   the whole transition. Generation 17 can learn to read such names; generation 18 is the first that may use them.

## Decision table

Ranked by recommended order.

| # | Feature | Benefit | Complexity | Security effect | In generation 17? |
|---|---|---|---|---|---|
| 1 | Analyzer lifecycle | high: removes the SSH steps of every release | medium | new authority to stop and start two named units; never the analyzer itself | **yes, the reason for it** |
| 2 | Chain verification (1.33) | high: about 28 s of a 41 s update | low, about 120 lines | neutral to better: same rules, plus one stricter check | **yes** |
| 3 | Milestone durations, waiting text, failure phase (1.30) | medium | low | none; bounded and without paths | **yes**, the protected part |
| 4 | Run Backup Now (1.2) | medium | low to medium | one closed action that starts one fixed unit | **yes, as a separable commit**; drop it first if the review wants less |
| 5 | Reading `.path` in unit names (3.3) | enables later work | very low | none until a later policy uses it | **yes, parser only** |
| 6 | Pending manual actions (1.28-C1) | medium | medium | none: application only, read-only | **no**: an ordinary release |
| 7 | Managing `.path` units, analyzer and backup units (3.3) | medium | medium | widens the signed unit list | **no**: generation 18 at the earliest |
| 8 | Python dependencies (1.32) | low so far: 2 of 190 releases | high | the largest: installs executable code | **no**: its own campaign |

## Deferred, and why

- **1.32:** see conclusion 3. Needs a second environment and a switch, which touches every service, backup and restore.
- **1.28-C1:** needs no protected authority, so it should not wait for or enlarge a signed runtime. It can follow in any release.
- **3.3 beyond the parser:** not needed for the analyzer, and impossible in generation 17's own policy (conclusion 4).
- **Persistent verification evidence (part of 1.33):** without a cache the check already takes about 0.1 s. A cache would add a trust problem for nothing.
- **Collectstatic detail beyond a bounded summary:** wait for the first real case.

## Sequencing

1. **r0191**: generation 17 (rows 1 to 5) and the application's part of it. One release is enough.
2. **An ordinary release**: pending manual actions.
3. **Separate campaigns**: `.path` management with generation 18; Python dependencies.

## Decisions for the review

1. The waiting limit: 75 minutes is proposed (a 10-minute run plus one repair of up to 60 minutes, and a margin).
2. Whether Backup Now goes into generation 17.
3. Whether a failed restoration of the watcher marks an otherwise complete update as needing attention (proposed), or as failed.

## Changed files

Only additions, all below `docs/engineering/r0191/`: the six documents above and, in `prototypes/`:

| File | Purpose |
|---|---|
| `chain_single_pass.py` | single-pass release-chain reader |
| `bench_chain.py` | shipped against prototype on the real chain |
| `fuzz_chain.py` | shipped against prototype on damaged and unusual histories |
| `analyzer_lifecycle.py` | the hold, wait and restore logic |
| `test_analyzer_lifecycle.py` | its model tests, with an interruption after every effect |
| `rehearse_lifecycle.py` | the same logic on real systemd, with throwaway user units |
| `controlled_wheel.py` | installation of an exact authorized set of wheels |
| `test_controlled_wheel.py` | its tests, in throwaway environments |

Evidence, outside the repository: `~/isadoraair-r0191-evidence/`, sealed with `SHA256SUMS`. The commit and tree of this branch are in its `IDENTITY.txt`,
since a commit cannot name itself.
