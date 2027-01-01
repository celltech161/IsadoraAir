# Rotation weights, new music and Category Health: engineering summary

Baseline r0197 (`0d31ca65`). Roadmap 2.8-A, with the selection, diagnostics and Category Health parts of 2.8. For operators:
[ROTATION_WEIGHTS.md](../ROTATION_WEIGHTS.md), [ACCEPTANCE_KOGR.md](ACCEPTANCE_KOGR.md), [ACCEPTANCE_WRJE.md](ACCEPTANCE_WRJE.md).

## 1. What was found

| Path | Uses the weight | Now |
|---|---|---|
| Ordinary slot, `_weighted_order` | random draw, in SQL | the new scale, same draw |
| Exact fit at the end of an hour, `_pick_best_fit` | draw among the candidates of fitting length | the new scale |
| Landing pairs, lookahead | draw among the pairs or ways that fit | the new scale |
| Live fill, `fill_remaining_hour` | the same functions | the new scale; still writes nothing |
| Holiday slot | the same draw in the holiday pool | the new scale; the boost of a holiday keeps its strength |
| Hour Refill | no: best fit in length, deterministic | unchanged |
| Queue Swap | no: the operator chooses | unchanged |
| Fixed Tracks, playlists, dedications, announcements | no | unchanged |

**Why a higher weight seemed to do little.** No path ignored the weight or overrode it. Four things together made it weak:

1. The scale was flat: (weight + 1), so that a 5 had 1.5 times the chance of a 3.
2. At the station that was examined, over 90 days, nearly every Track had the same weight. Then weights cancel out.
3. Pools are large against the number of slots. Most Tracks air less than once in 90 days, whatever they weigh.
4. The time since the last play works against a Track that plays often. That is intended.

**Two defects**, each shown by a test that fails on r0197 and passes now:

* A Track with additional categories was drawn several times over: one chance for each of them. With four additional categories it came first in 467 of 600
  draws against an equal Track, which should give about 300.
* A slot that the holiday share gave to holiday music stayed empty when no holiday Track could play there. In a day on which every music slot is a
  holiday slot, and without holiday Tracks, the whole hour was empty. It now falls back to the ordinary pool.

## 2. What was built

| Part | Where |
|---|---|
| The formula, in Python and in SQL, and the settings of one build | `library/services/rotation_policy.py` |
| When a Track is new: one durable record each | `library/services/new_music.py`, `NewMusicTrack` |
| Settings, presets, exceptions by category | `RotationPolicy`, `RotationPolicyCategory`, Django Admin |
| Use in the scheduler | `library/services/log_builder.py` |
| Weight in the list, filter, sort, export and bulk edit | `track_filters.py`, `track_bulk_edit.py`, `library.html` |
| New Music Performance, Category Health | `new_music_report.py`, `category_health.py`, `views_rotation.py` |

**Decisions**

* *One setting for one build.* `HourBuildContext` loads the policy once, with the plays and upcoming items of new music as they then are.
* *Installed means off.* Promotion is off. The new scale and the 3 for never played do apply from the first build after the installation, as the workorder asks.
  The preset restores the former chances.
* *Existing music is not new.* The moment of installation is written after the migration. No data migration touches Tracks.
* *The same recording* is the same artist and title, whatever its file. Two different recordings with the same artist and title count as one. An operator
  can promote the second on purpose.
* *One entitlement for a recording.* Every Track has its own record; copies, the parts of a split and a converted Track have the same `entitlement` in it, and so
  one window, one end and one sum of plays and upcoming items. In each category one of them at a time is preferred: an enrolled one first, else the oldest record
  that is Ready to Air and not on hold.
* *Who decides, decides alone.* Registration, a split or conversion, enrollment and the end of a promotion hold one advisory lock until they are committed, so two copies that are
  approved at the same moment cannot each begin a promotion.
* *A deleted Track* leaves its play times and its last name in its record, because the play records lose their Track with it.
* *Repair and replacement* keep the Track, and so its window.
* *Credit* comes from the play records. An upcoming item counts only against scheduling the Track again, and only if it is in time.
* *The first play and the number of plays are two targets.* A Track that never aired is owed a slot before its first play is due, also if enough later plays are
  already planned. One planned play in time settles that. After the deadline, whatever is planned is enough.
* *Only what the engine would load is reserved.* An approved item whose Track is on hold is passed over when a deck comes to it, so it reserves nothing for the copies
  and takes no part of the share; once the hold is released, it counts again. One that a deck took before the hold counts. One whose Track is no longer
  Ready to Air counts too, because an approved log plays it. The log itself is never changed.
* *Membership decides,* not the pool. Who may be preferred is asked for the category of the slot, so a holiday pool of the whole station cannot bring in others.
* *The share* is counted over the category's slots that aired or still can, in the 7 days before the slot, with the hour that is being built. Later hours that are already
  built do not count. A slot is one of new music if it aired (or, still to come, is planned) within the window of its Track: what an enrolled Track played before its
  enrollment was ordinary rotation. Enrolling again begins again, here too.
* *Preference comes last.* It is given in the first draw only, before separation is loosened, and not in the last 12 minutes of an hour (`PAIR_LANDING_THRESHOLD_SECONDS`), where pairs and
  exact lengths are chosen. So no pair can take two places of the share, and promotion cannot move the landing.
* *Spoken and imaging categories* use the same scale of weights, because there is one formula for all draws: two would make a weight mean two things. They are never promoted.
* *The day a Track was added* was asked for by the station's operator during the corrections, in addition to the workorder: a column, a sort and a filter in
  the Library (`track_filters.parse_added`). It reads `Track.created_at`; no migration and no new index. A wrong day is refused, in a bulk edit too, so that it can never mean every Track.
* *Library sorting* has a fixed second order, so that no Track is on two pages or on none. The existing sorts gained it too.

## 3. Simulation

Every music slot of 90 days of a station, filled again in order by each policy, with the same separation, the product's own policy classes and three seeds.
Length is not simulated. The model gives new music somewhat more than the station really had: 36% aired within 30 days, against 31%.

| | r0197 | new scale | + never played 3 | + weighted | + targeted |
|---|---|---|---|---|---|
| New: aired within 7 days | 11% | 11% | 14% | 36% | 64% |
| New: aired within 14 days | 18% | 18% | 25% | 57% | 82% |
| New: aired within 30 days | 36% | 35% | 43% | 82% | 95% |
| New: plays in 7 / 14 / 30 days | 0.11 / 0.19 / 0.40 | 0.11 / 0.19 / 0.41 | 0.15 / 0.26 / 0.49 | 0.38 / 0.68 / 1.17 | 0.65 / 1.17 / 2.23 |
| New: 3 plays in 30 days | 0.3% | 0.7% | 0.7% | 7% | 54% |
| New: median days to the first play | 72 | over 90 | 39 | 11 | 4 |
| Share of all music slots that new music takes | 1.3% | 1.3% | 1.4% | 2.8% | 4.7% |
| Repeats within 24 hours, of all plays | 0.9% | 0.9% | 0.8% | 0.9% | 0.8% |

That promotion stays out of the last 12 minutes of an hour costs the weighted preference about a fifth of its effect in the first week (36% instead of 42%) and targeted
exposure nothing that can be measured: it uses an earlier slot. Without that rule the simulation gives exactly the figures of the first engineering candidate.

The same with weights spread over the Library (plays for each Track in 90 days):

| Weight | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| r0197 | 0.30 | 0.52 | 0.74 | 0.95 | 1.16 | 1.31 |
| New scale | 0.17 | 0.31 | 0.57 | 0.80 | 1.45 | 2.50 |

A 5 airs 4.4 times as often as a 2, before 1.8 times. Low weights still air. The cost: 7% fewer different Tracks in 90 days, and 14.7% instead of 11.8%
of plays repeat within a week. In a category of 46 Tracks with 24 slots a day, all Tracks air, also those with weight 0. In one of 14 Tracks with 30 slots
a day, separation decides almost everything, and weights matter little. With 4,000 Tracks, 20 slots a day and 100 new ones, all of them
air within 30 days, but only 38% three times: the share is the limit, and the reports say so.

## 4. Cost

The real scheduler on a generated library, the same random seeds on both releases, promotion off, weighted and targeted. The processor was throttled, so processor
time is the comparable number. Mean and standard error for one hour built (79 hours with 190 Tracks, 23 hours with 50,000):

| One hour built | r0197 | off | weighted | targeted |
|---|---|---|---|---|
| 50,000 Tracks: processor time | 2.71 ± 0.57 s | 2.47 ± 0.48 s | 1.76 ± 0.33 s | 2.05 ± 0.30 s |
| queries | 151 ± 17 | 152 ± 14 | 135 ± 10 | 142 ± 9 |
| 190 Tracks: processor time | 0.19 ± 0.01 s | 0.21 ± 0.01 s | 0.20 ± 0.01 s | 0.24 ± 0.02 s |
| queries | 132 ± 6 | 147 ± 6 | 141 ± 6 | 164 ± 9 |

With 50,000 Tracks nothing is measurably slower. In the very small library targeted promotion costs about 0.05 s and 31 queries more for each hour. The hours differ
much from each other, because landing on the full hour takes more or fewer attempts; a comparison of a few hours says little. Memory at most 50 MB, as in r0197.

Pages on 50,000 Tracks (`library/tests/measure_rotation_policy.py`): the list by title 0.50 s and its page 1,000 0.81 s (r0197 in the same session 0.80 and 0.92 s), by weight 0.38
and 0.71 s, by the day added 0.21 and 0.33 s, one week of added Tracks 0.08 s; Category Health 0.25 s with 19 queries; New Music Performance with 250 Tracks 0.05 s with
20 queries. The number of queries does not grow with the Tracks.

## 5. Installation

* **Migration** `library.0126_rotation_policy_new_music`: three new tables and a help text. Additive; no approval.
* **Restarts: Gunicorn and the audio engine.** The engine builds logs and live fill in its own process, with the code it started with. Without a restart it would
  go on with the former weights, ignore the settings, and not promote. *Changing a setting* never needs a restart.
* **Between the migration and the restart** r0197's code runs with the new tables. It does not know them, and reads and writes Tracks as before. Only for a Track that
  is already recorded as new would its deletion be refused by the database; such records are written by the new code alone.
* No encoder restart, package, signature, recovery payload or protected updater change.

## 6. Limits

* Targets are a best effort. Three plays for each new Track are out of reach in a category with many new Tracks and few slots.
* Promotion stays out of the last 12 minutes of an hour and out of live fill at a boundary, where length decides.
* A recording is recognized by artist and title alone. Another spelling makes it another recording.
* The report says what is preferred at this moment. A slot hours ahead is judged by its own time and may come out differently.
* A slot that is left empty on purpose cannot be told from one that failed; only the reason differs.
* A Track that somebody else is changing at the moment of a log build gets its record at the next one.
* The estimate of *artists resting* in Category Health assumes that plays are spread evenly.
* A hand-written database update that sets Ready to Air is noticed at the next log build, and the window begins then.
* Scores in the preview of a log leave out the boost of a holiday.

**Still open in 2.8:** tempo, key, energy and vocal rules, new kinds of separation, and the combined hour editor.

## 7. Found meanwhile, not part of this release

With the audio-gap diagnostics on, the encoder script has two writers that use one temporary file (`file.write(atomic=true)` always names it `atomic.write`). When they
meet, the once-a-minute status report of the encoder stops for good: the Airtap Audio Monitor and Encoder Stream Health become *unknown*, while the streams go on.
Until it is corrected: leave the diagnostics off; after switching them off, restart the encoders. The correction (a temporary folder for each writer, and a
report that survives an error) changes the encoder script and needs an encoder restart, so it belongs in a later release.
