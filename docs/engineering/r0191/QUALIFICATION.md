# Qualification

## What the investigation has shown

| What | How | Result |
|---|---|---|
| systemd's behaviour (8 questions) | real systemd 259, the user's manager, throwaway units | answered; two of them exclude an obvious design (see ANALYZER_LIFECYCLE.md) |
| Lifecycle logic | model of systemd, interrupted after every effect, with and without a reboot: 120 cases, and 8 further tests | pass |
| The same code on real systemd | throwaway user units | 9 of 9 checks |
| Chain reader on the real chain | against the shipped code, two repository layouts | same chain, plan and fingerprint |
| Chain reader on 932 generated histories | against the shipped code | no difference except the intended stricter refusal (84 cases) |
| Existing protected-updater suites, 270 tests in 15 modules | guarded runner; shipped code, then the reader swapped in | shipped: 270 pass. Prototype: 269 pass; the one failure is the test that pins `release.py` byte for byte, which the swap edits |
| Controlled wheel | throwaway environments, no network | 6 of 6 |
| `.path` in a signed policy | generation 16's own parser | refused |

**Not shown.** Nothing ran as root or with the station's units. The lifecycle is not connected to the real executor, database or socket. Power loss was
only simulated by stopping between two effects; no disk or machine was cut off. The page does not exist yet. WRJE was not looked at.

## Matrix for the implementation

**M** model or unit test, **P** real PostgreSQL in the guarded runner, **V** disposable virtual machine with the real units, updater and supervisor, **B** browser. A case
passes only in every kind named.

### Analyzer

| # | Case | Expected | Kind |
|---|---|---|---|
| A1 | idle | held within 2 s; update goes on | M V |
| A2 | ordinary analysis running | waits; it ends by itself | M V |
| A3 | queue waiting | nothing starts; afterwards the queue runs once, with the new code | M P V |
| A4 | integrity or playback check running | waits | P V |
| A5 | replacement running, of a long file | waits; the file is published whole | P V |
| A6 | split running | waits; both parts or neither | P V |
| A7 | analyzer starts in the same moment as the hold | either seen as running, or refused | M V (200 repetitions) |
| A8 | started by hand, and `--force` | waits for the first; the second refuses under the hold | P V |
| A9 | service failed, or units missing | failed counts as idle and is reported; missing is no error | M V |
| A10 | watcher or timer stopped or disabled before | stays so, and the page says so | M V B |
| A11 | operator cancels | nothing changed, units back | M V B |
| A12 | limit reached | `ANALYZER_BUSY`, analysis untouched, units back | M V |
| A13 | updater killed at every milestone | resumes or stays held, as in the table | M V |
| A14 | reboot while held | nothing starts before the decision | M V |
| A15 | migration fails; source cannot advance | stays held; the next good job restores the first state | M P V |
| A16 | Gunicorn does not come back | analyzer resumes; job reports the failure | V |
| A17 | station drop-in | present and in force afterwards | V |

### Protected updater

| # | Case | Expected | Kind |
|---|---|---|---|
| U1 | ordinary update | as today, no SSH | V |
| U2 | several releases at once, from r0152 and from r0189 | one job, one hold | V |
| U3 | generation 16 to 17, by the **installed** generation 16 | one job; the hold only after 17 is active | V |
| U4 | handoff cut short at every step | 16 or 17, never both, never a hold under 16 | M V |
| U5 | supervisor does not answer after acceptance | no hold, no change | M V |
| U6 | wrong signature, altered runtime file, `.path` in the policy | refused before activation | M V |
| U7 | altered history or manifest, altered object | refused; same reasons as before | M (the prototype's generator stays as a test) |
| U8 | package artifact not trusted; failed staging | `PYTHON_REQUIREMENTS_MANUAL` still blocks | M |
| U9 | postflight fails | job says so, after changes; classification as before | M V |
| U10 | update against backup, both orders; backup by timer during an update | one is refused; the timer's backup runs | M V |
| U11 | fresh installation; restore from an archive with 16 and with 17 | no hold; the drop-ins come with the next update | V |
| U12 | every published manifest since r0001, all three fingerprint forms | unchanged | M |
| U13 | restart order | unchanged | M V |
| U14 | long output, output with a password in it | cut, and redacted | M |

### Page

| # | Case | Expected | Kind |
|---|---|---|---|
| P1 | staff, superuser, nobody | see; act; refused | M B |
| P2 | waiting, held, attention, already stopped before | each in plain words, with elapsed time | B |
| P3 | reload, and Gunicorn's restart in between | the same job and time | B |
| P4 | two operators cancel or start together | one effect, both told | M B |
| P5 | nothing secret in page, log or answer | none | M |
| P6 | phone and desktop | usable | B |
| P7 | page newer than the runtime, and older | offers only what `PING` lists; ignores what it does not know | M B |

### Outcome for the reviewed candidate, and what was open then

On `eaf150b3` all cases were done except: A4 to A6 in V (a pause stood for the work), U2 from an old release, U11 (no restore in V), P3 with a real restart of Gunicorn, P1, P4 and P7 in B, a complete
successful backup in V, and a physical power cut. The table that said so in detail is in that commit.

### Outcome for the corrected candidate

**New** was carried out on the corrected candidate; **reused** was shown on `eaf150b3`, for code that has not changed since. Logs are in the evidence under `corrective/`.

| Cases | Result | New or reused | Evidence |
|---|---|---|---|
| A1, A2, A7, A11, A12, A16 | pass | V reused, M new | `../implementation/runs`; `runs/updater-0*` |
| A3 | pass: requests kept during five updates, done afterwards by the new release | new, V | `runs/guest-first/work*`, `media_ops` |
| A4 integrity and playback check | pass | new, V, real check | `work` |
| A5 replacement, and a FLAC repair | pass: file published whole, every file decodes | new, V, real work | `media_ops` |
| A6 split | pass: both parts, right lengths | new, V, real work | `media_ops` |
| A8 by hand, `--force`, `publish_media --recover` | pass | new, P V | `work`, `runs/b1` |
| A9 failed; units missing | pass | failed: reused; missing: new, V | `locks` |
| A10 stopped, disabled, masked | pass | new, V; page B | `debt` |
| A13, A14 interruptions and resets | pass: 58 checks, eight points | new, M V | `resets` |
| A15 failing migration, fix forward | pass | new, V | `debt` |
| A17 station drop-in | pass in every rehearsal; one that undoes the hold is refused | new, V | all, `debt` |
| U1, U13 | pass | new, V | all |
| U2 several releases | r0190 to r0199 over two generations: pass. **From r0152: refused by the existing rule**, see below | new, V | `catchup` |
| U3, U4, U5, U6 | pass | handoff cut at every step: reused; the rest new | `locks`, `resets` |
| U7, U8, U12, U14 | pass | reused; suites repeated | `runs/updater-0*` |
| U9, U10 | pass; backups complete this time | new, V | `work`, `archives` |
| U11 restore with 16 and with 17 | pass, with two faults of r0190 found: see below | new, V | `restore16b`, `restore17b`, `restore17c` |
| P1, P3, P4, P7 | pass: a real Gunicorn restart under the open page; two operators; staff and outsiders; older and newer updaters | new, B | `runs/q5-browser` |
| P2, P5, P6 | pass | reused; P2 new in V | `debt`, `locks` |
| Power loss | recorded storage: pass from generation 17 on. Accepted by the operator in place of a physical power cut | new | `runs/power-cuts-*` |

**From before r0188 there is no single update.** r0161 and r0188 change the Python packages, and `PYTHON_REQUIREMENTS_MANUAL` stops there, as it must. Such a station installs up to that point, follows the manual
procedure, and goes on from there.

**Restoring (U11).** Both archives were restored by the shipped stages 00 to 95 on an empty Ubuntu 26.04, and both machines then took an update. In both, `95-validate.sh` fails on a false report about GStreamer. From
the generation 17 archive one update job was left over and had to be ended by the guide's step. Not shown there: a backup without a recovery payload. The scenario stopped earlier, for want of credentials and a destination; that the
script refuses is read from its code, which is r0190's in this place. FAIL lines about it in the logs, and two about the job list in `restore17c`, are the scenario's own: it could not query that database directly.

**Power loss: accepted alternative.** No physical power cut was made. There is no off-air machine for one, and no station or signing host may be used. On December 28, 2026 the operator expressly accepted the fault injection at the
level of the storage in its place: disks rebuilt from every recorded write and flush of two updates. **What it does not cover:** it assumes that a drive keeps what it has confirmed as written. A real drive or controller that confirms
a flush and loses the data all the same could still lose it.

**B5 (second review).** Shown on the commit before, then corrected; tests of 18 kinds of unusable payload on four paths, of a failed and a cancelled update in between, and of a cut at every step. M; the wider qualification above
is reused, not repeated: B5 changes `analyzer.py`, `daemon.py` and one condition on the page. Evidence: `b5/`.

**Open.** WRJE was not looked at.
