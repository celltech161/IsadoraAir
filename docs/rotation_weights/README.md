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
* *The same recording* is the same artist and title, whatever its file. Two different recordings with the same artist and title count as one: the second
  is not new. An operator can promote it.
* *Repair and replacement* keep the Track, and so its window.
* *Credit* comes from the play records. An approved item that has not aired yet counts only against scheduling the Track again.
* *The share* is counted over what a category had scheduled in the last 7 days and the hour that is being built.
* *Library sorting* has a fixed second order, so that no Track is on two pages or on none. The existing sorts gained it too.

## 3. Simulation

Every music slot of 90 days of a station, filled again in order by each policy, with the same separation, the product's own policy classes and three seeds.
Length is not simulated. The model gives new music somewhat more than the station really had: 36% aired within 30 days, against 31%.

| | r0197 | new scale | + never played 3 | + weighted | + targeted |
|---|---|---|---|---|---|
| New: aired within 7 days | 11% | 11% | 14% | 42% | 64% |
| New: aired within 14 days | 18% | 18% | 25% | 62% | 83% |
| New: aired within 30 days | 36% | 35% | 43% | 83% | 95% |
| New: plays in 7 / 14 / 30 days | 0.11 / 0.19 / 0.40 | 0.11 / 0.19 / 0.41 | 0.15 / 0.26 / 0.49 | 0.45 / 0.75 / 1.28 | 0.66 / 1.19 / 2.23 |
| New: 3 plays in 30 days | 0.3% | 0.7% | 0.7% | 9% | 54% |
| New: median days to the first play | 73 | 57 | 40 | 10 | 4 |
| Share of all music slots that new music takes | 1.3% | 1.3% | 1.4% | 3.0% | 4.8% |
| Repeats within 24 hours, of all plays | 0.9% | 0.9% | 0.8% | 0.9% | 0.8% |

The same with weights spread over the Library (plays for each Track in 90 days):

| Weight | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| r0197 | 0.30 | 0.52 | 0.74 | 0.95 | 1.16 | 1.31 |
| New scale | 0.17 | 0.31 | 0.57 | 0.80 | 1.45 | 2.50 |

A 5 airs 4.4 times as often as a 2, before 1.8 times. Low weights still air. The cost: 7% fewer different Tracks in 90 days, and 14.7% instead of 11.8%
of plays repeat within a week. In a category of 46 Tracks with 24 slots a day, all Tracks air, also those with weight 0. In one of 14 Tracks with 30 slots
a day, separation decides almost everything, and weights matter little. With 4,000 Tracks, 20 slots a day and 100 new ones, all of them
air within 30 days, but only 37% three times: the share is the limit, and the reports say so.

## 4. Cost

The real scheduler, a generated library, the same helper on both releases (`library/tests/measure_rotation_policy.py`); the processor was throttled, so processor time is
the comparable number.

| One hour built | r0197 | former weights | defaults | targeted |
|---|---|---|---|---|
| 50,000 Tracks: processor time | 1.74 s | 1.67 s | 1.49 s | 1.61 s |
| queries | 127 | 124 | 121 | 124 |
| memory at most | 50 MB | 44 MB | 38 MB | 50 MB |
| distance from the full hour, median | 3.9 s | 2.7 s | 3.5 s | 2.7 s |
| 190 Tracks: processor time | 0.15 s | 0.15 s | 0.17 s | 0.15 s |

Differences between the columns are within what chance gives. Pages on 50,000 Tracks: the list sorted by weight 0.31 s, its page 1,000 0.69 s (by title 0.39 and 0.51 s; r0197 0.45 and
0.62 s); Category Health 0.25 s with 15 queries; New Music Performance with 250 Tracks 0.03 s with 20 queries. The number of queries does not grow with the Tracks.

## 5. Installation

* **Migration** `library.0126_rotation_policy_new_music`: three new tables and a help text. Additive; no approval.
* **Restarts: Gunicorn and the audio engine.** The engine builds logs and live fill in its own process, with the code it started with. Without a restart it would
  go on with the former weights, ignore the settings, and not promote. *Changing a setting* never needs a restart.
* **Between the migration and the restart** r0197's code runs with the new tables. It does not know them, and reads and writes Tracks as before. Only for a Track that
  is already recorded as new would its deletion be refused by the database; such records are written by the new code alone.
* No encoder restart, package, signature, recovery payload or protected updater change.

## 6. Limits

* Targets are a best effort. Three plays for each new Track are out of reach in a category with many new Tracks and few slots.
* Targeted exposure stays out of the last part of an hour and out of live fill at a boundary, where length decides.
* The estimate of *artists resting* in Category Health assumes that plays are spread evenly.
* A hand-written database update that sets Ready to Air is noticed at the next log build, and the window begins then.
* Scores in the preview of a log leave out the boost of a holiday.

**Still open in 2.8:** tempo, key, energy and vocal rules, new kinds of separation, and the combined hour editor.
