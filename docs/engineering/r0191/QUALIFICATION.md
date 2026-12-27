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

**Before any station:** U3, A13 and A14 in a virtual machine that was restored from an r0190 archive, with the published runtime and a throwaway trust root.
**Still open after that:** a real power cut. A machine that is switched off hard by its host tests more than a model and less than that; the report must name which was done.
