# Feasibility

## 1.33 Release-chain verification

Measured on KOGR's hardware, in private clones, at low priority. Station total for comparison: 29.2 s between fetch and validated plan in the r0190 job.

| | Wall | CPU | Git processes | Peak memory |
|---|---|---|---|---|
| `load_chain`, shipped | 16.1 to 16.8 s | 12.9 to 13.6 s | 1,138 | 22 MB |
| `load_chain`, prototype | 0.07 to 0.10 s | 0.06 to 0.07 s | 7 | 22 MB |
| `derive_plan`, shipped | 15.7 to 17.3 s | 12.5 to 13.8 s | 1,154 | |
| `derive_plan`, prototype | 0.10 to 0.14 s | 0.09 to 0.11 s | 23 | |

Where the shipped time goes (`perf/baseline.json`; seconds of the 15.9 in that run):

| Work | Processes | Seconds |
|---|---|---|
| two history walks per release (`git log -- file`) | 378 | 12.65 |
| ancestry of each release | 190 | 2.21 |
| does the commit exist | 379 | 0.69 |
| read each manifest | 190 | 0.31 |
| parse, compare, all else in Python | | below 0.1 |

Signature and descriptor checks are not part of this: they run only when a release brings a runtime. The network fetch took 0.6 s. The job's 29 s against 16 s
here is not explained: the station's own repository is readable only by root and could not be timed. A copy grown by 41 separate fetches was no slower, so
the number of packs is not the reason.

**The prototype** (`chain_single_pass.py`) changes how three questions are answered, not one rule. `load_chain()` runs unmodified on top of it.

- One history walk, with nothing simplified away and merges examined, gives every commit that touched a manifest.
- One read gives all manifests; each must hash to the blob the tip's tree names.
- A release takes the short path only if exactly one commit ever touched its manifest, by adding it. **Anything else goes to the shipped code**, which decides.

**Checked:**

- on the real chain: the same 190 entries, the same plan, the same fingerprint;
- on 932 generated histories (three seeds): edited, deleted, restored, renamed and re-moded manifests, side branches, merges that change a file themselves,
  forks, gaps, links, odd names. No history was accepted by one and refused by the other, with the one intended exception below;
- the existing protected-updater suites with the prototype swapped in: see QUALIFICATION.md.

**A finding in the shipped code.** `git show` does not check that a stored blob matches its ID. A manifest altered *inside the object store* is accepted today. Only root
can write there and a fetch checks what it receives, so this is not an open door, but the prototype refuses it (84 of 84 cases, replacement refs included).

**Verdict: include.** No persistent evidence is recommended. The cost left is about 0.1 s, so a cache would save nothing and would need protection, expiry and
its own tests. The full verification simply stays the only one, for fresh installation, restore and catch-up alike.

`test_runtime11_bootstrap` pins `release.py` byte for byte. The implementation should be a separate module with the smallest possible edit there, and must
change that pin openly.

## 1.32 Python dependencies

`controlled_wheel.py` (about 130 lines) installs an exact authorized set in one environment: name, version, file name, SHA-256, and which version it replaces.
It refuses, before any change: another hash, a source package, a wheel for another interpreter or platform, a requirement outside the set, a version not
expected, a wheel that places files outside its packages. Afterwards it compares every installed file with the wheel and every other package with before. The same
set again changes nothing. Six tests pass with the reviewed Jiter wheel and with wheels made for the purpose, without a network.

What makes it a campaign of its own:

1. **Replacing in place is not safe.** pip removes the old version first. Cut short, neither is there (tested), and the running application, the engine
   included, loses a module it may import later. Adding a new package, as with Jiter, is harmless; NumPy is not.
2. The answer is a second complete environment and a switch. That touches every service's interpreter path, backup, restore, and doubles the space it takes.
3. The station's environment belongs to the application's user. Root must not run its Python; the work has to be done as that user and checked from outside.
4. Where the wheels come from offline, and how they reach a restored station, is undecided. Restore today asks the network with `pip install -r`, without hashes.
5. The authorization needs a new signed document that generation 16 cannot read, so it takes a second release after its runtime.

**Verdict: defer.** Two of 190 releases needed it. `PYTHON_REQUIREMENTS_MANUAL` stays as it is. Proposed first step of the campaign: additions only, never replacements.

## 1.30 Diagnostics

| Item | Where | Verdict |
|---|---|---|
| Duration of each milestone | times are in the log already; keep them in the job file, show them | include |
| What the job is waiting for, since when, up to when | job file; `GET_JOB_STATUS` gets one more key, which older pages ignore | include |
| Where it failed: before changes, during, after | computed from milestones; **classifications do not change** | include |
| Output of successful steps | discarded today. Keep the last 4 KB of collectstatic, migrations and unit work, through the existing redaction, at most 32 KB per job | include |
| collectstatic warnings | from that output: a count and the first lines | include |

Bounds matter because the job file is limited to 1 MB and rewritten at every step. The output belongs in the log, not in that file.

## 1.2 Run Backup Now

What exists: a oneshot service as the application's user, a nightly timer at 03:30, and receipts written only after the remote rename, which the application can
read (`last-attempt`, `last-success` with size, hash, commit, time). A second pair records the independent check that fetches the archive again. Last run at KOGR: 48 s.

- **Protected part:** `START_BACKUP`, no arguments, `systemctl start --no-block` of one compiled unit name, through the existing maintenance worker. Refused while an update is active;
  and an update is refused while the backup runs. This also closes the gap in ARCHITECTURE.md, point 5, for both kinds of backup.
- **Application part:** a button for superusers, recorded in the audit log, and the receipts shown as two separate facts: *uploaded* and *verified by fetching it back*.
- The nightly schedule does not move: it follows the calendar. A backup made by hand also removes expired archives, as every backup does.
- A backup that the timer starts *during* an update is not held back, or that night would have none. The migration's lock timeout already makes that safe.

**Verdict: include, as its own commit.** Its size is modest, but it is not what r0191 is for. WRJE's receipts must be checked first: the r0188 guide already allowed for a station
without them.

## 1.28-C1 Pending manual actions

Example, from KOGR today: `isadoraair-manual-aircheck` has been running since December 25, before the last releases were installed. Whether it needs a restart is
known only to the person who read the release notes.

- A small companion file per release, read by the application only, says which service should be refreshed, why, and whether that is required or can wait. A new
  manifest field would make the chain unreadable for older runtimes.
- **The state is measured, not stored:** the service's start time against the time of installation. The notice goes when the service has really been
  restarted, or is switched off on purpose. "Seen" hides nothing; it only records who saw it.
- States: installed; refresh pending; switched off on purpose; needed before the next update; optional; ready.
- It restarts nothing. The recorder's own rules (1.28-B/C2) are untouched.

**Verdict: feasible, but not in generation 17.** It needs no protected authority.
