# r0170 maintenance candidate: review handoff

Engineering candidate only. No release, merge, install, restart or production change. WRJE was not accessed.

| | |
|---|---|
| Baseline | r0169, `180aba156d4819e05b16e245bfcc89e4af35e71a`, tree `f8a2cfb8369ed750dd03d153ecde16f811221430` |
| Branch | `engineering/r0170-maintenance` |
| Candidate | the branch head; commit and tree are in the handoff message, as a file cannot contain its own commit |

| Commit | Item |
|---|---|
| `1583876` | M1 Weather Health |
| `06a5eb8` | M2 publication reports |
| head | this document |

| Item | Disposition |
|---|---|
| M1 Weather Health notification spam | **FIXED** |
| M2-A "previous audio untouched" | **FIXED** for the case that remains; the documented one is **ALREADY CORRECT** |
| M2-B final failure hidden by the cooldown | **FIXED** |
| M3 RadioText trailing characters | **NOT REPRODUCED** in the sender; needs a receiver capture |
| M4 scheduler landing diagnostics | **NOT REPRODUCED** |
| M5 Aircheck end reasons | **ALREADY CORRECT** |

## M1

`_check_wx_alert_artifact` (`weather/diagnostics.py`) returned `degraded` while a due announcement was not published yet.
Every timed reminder passes through that, and Monitoring turns `degraded` into a warning.

Three ordinary reminder cycles through Monitoring's real cycle and notifier, on a simulated clock:

| | Status events | E-mails |
|---|---|---|
| r0169 | ok → warning → ok | WARNING, RECOVERED, three times |
| Candidate | none | none |

Within the existing 630 s allowance the fact is now `not_applicable`: healthy, and documented as "this event-driven audio
is not expected to exist". `ready` was considered and rejected, because the Admin panel would show a green "Ready" for an
unpublished alert. The summary is unchanged: what is due, for how long, and the allowance.

Every check that comes before it is unchanged, as are the allowance and `required_since`: published audio missing or
replaced, a recorded coordinator error, a failed coordinator run of either source, a failed insertion, unreadable sources.
One second past the allowance is still critical.

**Changed expectations:** 14 assertions in `test_wx_alert_requirement.py` and `test_wx_alert_coordination.py` said
`degraded` for ordinary preparation and now say `not_applicable`. Assertions about unknown sources were not changed.

**Not changed, for information:** if a published announcement is still waiting when its alert expires, `wx_alert_state` is
critical until the next poll retires it (up to five minutes). That is r0169 behaviour and was not in the evidence.

## M2

**A, as documented** (a disk error while closing the journal, after the commit): correct since `b426c64` (r0165 line).
A test now pins it.

**A, remaining:** an interrupted delivery leaves a fenced file. If the retry then fails before settling it, for example
because PostgreSQL is down, the alert said "Yes, the previous audio was not touched". The new audio may be at that path.
`failure_facts` now says "Not confirmed" while a journal exists for the file.

**B:** the recovery scan reports an overdue delivery as "UPDATE NOT CONFIRMED". When its publisher then failed for certain,
"NOT UPDATED" was suppressed by the cooldown, so the last word was "not known yet". A definite failure now gets through
once. Repeats, still-unsettled retries and later ordinary failures wait for the cooldown as before.

Both were reproduced on r0169 first. Only `failure_facts`, `report_failure` and `_alert` changed; publication, recovery,
journal and fencing did not. Weather publication does not use these reports.

## M3

The payload builder and manager were driven through long to short, short to long, equal length, unchanged, 64 characters
and an alert line. Each change sent the exact text length after "flush the buffer, then load", with one A/B toggle.
Unchanged text sent no toggle. Existing tests cover resends and reconnects.

IsadoraAir does not append the end-of-message 0x0D. RDS receivers use it to blank the rest of the display. Whether the
UECP encoder must add it, and whether StereoTool does, could not be established: the specification text was not available
and the repository has no capture of the transmitted groups. Adding it blindly could double it.

**To settle it:** capture groups 2A with the TEF6686 across one long-to-short change. If the A/B flag does not change, or
no 0x0D follows the short text, that decides between the encoder setting and a one-byte sender change.

## M4

The "worst landing error" in "Hour log selection needs attention" is measured by the rotation walk, before the hour's final
fill, and the final projection is not in the event. In KOGR's 496 recorded warnings, two contain it (45.6 s and 104.2 s).
Both also report a slot without an eligible track, so both would have been sent anyway, and the stored logs of those hours
are still about 70 s over target. No warning was found that turned a recovered deficit into a deficiency. The 247 s case
was not found in the evidence on this host.

A patch would also change `library/services/log_builder.py`, which the audio engine has loaded, so it would need an engine
restart that this release excludes.

**For the operator, unrelated to M4:** nearly every hour at KOGR warns "1 slot(s) had no eligible track survive selection".
That is a real rotation or category setting worth looking at.

## M5

From the r0155 qualification report:

- **O2** (`duration_limit` / `limit_reached` for a stalled source): the recording did stop at its limit. It is true, and the
  gap is reported. At the default 240 minutes the grace path concludes first.
- **O3** (`next_program_not_observed` although another program aired): this is internal evidence about the *scheduled* next
  program. The History data never shows it.

Changing either means changing how an occurrence is concluded, which is excluded.

## Qualification

Disposable database and sandbox (`production/tests/run_with_validation_service.sh`). The full suite was not run.

| Tests | Result |
|---|---|
| `weather`, coordinator, RadioText, Weather probe, notifier, recovery state, the new M1 module | 775 run, 1 inherited failure |
| Media publication, `rbds`, Monitoring watchdog and self-health | 635 run, OK |
| r0169 release contract, updater manifest | 53 run, OK |
| `manage.py check` / `makemigrations --check` | no issues / no changes |

`weather_ingest` was also run in full before the state was changed from `ready` to `not_applicable`; only the failure below
was outside the assertions discussed under M1. That change touches no `weather_ingest` code.

**Inherited:** `test_radiotext...test_places_are_named_while_they_fit_then_counted_never_cut_or_dropped` fails on pristine
r0169 too, at times of day whose clock text is one character longer. It was left alone.

## Proposed release contract

| | |
|---|---|
| Previous release | r0169 |
| Migrations, packages, static files, systemd units, protected updater | none |
| Restart | `isadoraair-gunicorn` (Weather Setup Status), then `isadoraair-monitoring` |
| Not required | audio engine, RBDS, active-message worker, manual aircheck |

The engine, Gunicorn, the active-message worker and manual aircheck load `media_publication.py`, but only call its fence,
which did not change. The changed reporting runs in `publish_media` and the analysis timer, which are new processes.

## Post-install checks

**Both stations:** updater ready, no failed service, engine process unchanged, Weather Health OK.

**WRJE:** at the next natural Reminder-only advisory, Weather Health stays OK through one complete reminder: due, prepared,
aired. No warning or recovery message arrives. During preparation, the WxAlert Audio line in Weather Setup Status says
"is being prepared". Do not create an alert for this.

**KOGR:** timed reminders were off when last recorded, so the same check applies to its next announced alert. The next
scheduled deliveries publish normally. M2 shows only in a real failure; do not provoke one.
