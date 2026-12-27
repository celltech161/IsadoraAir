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

### Outcome for the candidate

"V" below is the virtual machine described in [IMPLEMENTATION.md](IMPLEMENTATION.md); "P" the guarded runner with real PostgreSQL. A case is **done** when every kind the matrix names was carried out.

| Cases | Outcome |
|---|---|
| A1, A2, A7, A9, A10, A11, A12, A14, A15 | done. A9: "failed" in M and V, missing units in M only |
| A3, A8 | done; in V the queue was empty, so "runs once with the new code" rests on M and P |
| A4, A5, A6 | **M and P only.** In V a pause stood for the work; no long file was replaced or split there |
| A13 | M at every step; V at the three handoff phases, right after activation, while waiting, during the migration and after the source was advanced |
| A16, A17 | done |
| U1, U3, U5, U7, U8, U12, U13, U14 | done; U5 in M only |
| U2 | V over two and three releases. **Not from r0152**; that plan was derived and compared (M) |
| U4 | done for the phases that can be met by a kill from outside; the shorter ones in M |
| U6 | V: wrong signature; altered file and `.path` in the policy in M |
| U9 | done (Gunicorn does not come back) |
| U10 | done, with the stricter rule of the authorization: a backup by timer waits until the update is over. In V the backup itself ended with an error, as there is no remote to upload to |
| U11 | **fresh installation only in part, and no restore from an archive in V.** In P, 14 tests of the existing restore and backup modules fail in this environment, the same 14 as on the baseline |
| P2, P5, P6 | done; in B against a stand-in for the updater's socket |
| P3 | reload in B; **not with a real restart of Gunicorn under an open page** |
| P1, P4, P7 | **M only**: rights, two requests at once, older and newer runtimes |

**Before any station**, the investigation asked for U3, A13 and A14 in a virtual machine restored from an r0190 archive, with the published runtime and a throwaway trust root. They were done with the published
runtime and a throwaway key, but in a machine **installed** from r0190, not restored from an archive.
**Still open:** that restore, long real media work in the virtual machine, a complete successful backup there, and a real power cut. The simulated ones reset the kernel without writing anything out; the virtual disk itself was never cut off.
