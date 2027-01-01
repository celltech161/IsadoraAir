# Rotation weights, new music and Category Health

How the scheduler chooses between the Tracks that may play, and how new music gets its first plays. Settings: Django Admin, **Rotation
Weights and New Music**. A change applies to the next hour that is built. It needs no restart, changes no Track, and never touches an hour
that is already built.

## What comes first

A Track is only ever drawn from those that may play in the slot: it is in the slot's category, Ready to Air, not on hold, not blocked at
that hour, and far enough from the last play of its artist, related artists and title. Weights decide between what is left. They
never make a Track eligible.

## The chance of a Track

```
effective weight = (multiplier of its weight + holiday boost)
                 x (1 + ln(1 + hours since it last played))
                 x (never played: 3, or not in the last 365 days: 2, or 1)
                 x (new music, while promotion is on: 6, or 1)
```

Its chance is its effective weight, divided by the sum for all Tracks that may play in the slot.

| Weight of the Track | 0 | 1 | 2 | 3 | 4 | 5 |
|---|---|---|---|---|---|---|
| Counts for (default) | 0.25 | 0.5 | 1 | 1.5 | 3 | 6 |
| Before r0198 | 0.33 | 0.67 | 1 | 1.33 | 1.67 | 2 |

* **Only differences count.** If every Track of a category has weight 3, it is as if none had a weight.
* **A weight is a chance, not a number of plays.** The time since the last play works against it: a Track that just played is less likely
  than one that rested. So a 5 airs about four times as often as a 2, not six times, and less in a small category, where separation decides.
* **0 is seldom, not never.** To keep a Track off the air, take away Ready to Air.
* A never-played Track counts as idle for 365 days. Never played and long dormant do not add up.
* One point of a holiday's weight boost adds a third of weight 2, as it always has.

Numbers must be between 0.01 and 100, and a higher weight must not count for less than a lower one. Two buttons load a whole set: the
defaults, and the weighting from before r0198, which gives exactly the former chances. Neither switches promotion on or off.

**Where weights count:** the ordinary draw, the exact fit at the end of an hour, landing pairs, lookahead and live fill. **Where they do not:**
Hour Refill picks the best fit in length, Queue Swap plays what the operator chose, and fixed Tracks and playlists are not drawn.

## New music

**When a Track is new.** From the first time it is Ready to Air, for 30 days. That moment is written down once. Taking the Track off the air
and back, new metadata, a new analysis, and a repaired or replaced file do not start it again. Importing the same artist and title again
continues the earlier window, also when the earlier Track was deleted. The parts of a split Track and a converted file are as new as their
original.

**What is not new:** everything that was in the Library when r0198 was installed, whenever it is approved. To promote an older Track on
purpose, tick it in the Library and choose **Promote as new…** (at most 500 at once). *End promotion* in the report ends a window early.
Both are recorded in System Events.

**Promotion** is off until you switch it on.

| Setting | Effect |
|---|---|
| Off | New music is drawn like any other Track. The report still shows what it got. |
| Weighted preference | New music counts for 6 times as much. With the 3 for never played, its debut counts for 18. |
| Targeted exposure | A slot goes to a new Track that still waits for its debut, or is behind its target, if one may play there. Without one, the slot is drawn as usual. |

Targeted exposure aims for 3 plays in 30 days, the first within 7. The more overdue a Track, the more likely it is chosen; its weight and
rest count too. Only plays that aired count. One that is scheduled is taken into account, so that the same Track is not
scheduled twice for the same target, but it is never a play; if it is skipped, the Track is owed its play again.

**The limits of promotion.** Only music categories take part. New music gets at most 20% of a category's slots, measured over 7 days; above
that it is drawn like any other. Nothing is loosened for it: separation, holds, blocked hours and dates hold, and promotion stays out of
the last part of an hour, where the length decides. Under *Category exceptions*, a category can be left out, or have its own target and share.
Targets are a best effort: where they cannot be met, the report and Category Health say so.

*Why these defaults:* in a simulation over 90 days of a station's real slots, 43% of new Tracks aired within 30 days without promotion, 83% with the
weighted preference, and 95% with targeted exposure, at less than 5% of all music slots. About half then had their 3 plays. With a largest share of
10% it was one in six, with 30% seven in ten, and 40% gained little more. 20% is the cautious choice; raise it where new music matters more.

## Library

The list shows each Track's weight (*Wt*), sorts by it, and filters by one or more weights. The filter also applies to the .csv export and to
*Select all Tracks matching this filter*. **Set weight…** changes the ticked Tracks after a preview. More than 100 at once need a tick to confirm.
Only the weight changes.

## Reports

**New Music Performance** lists each new Track: when it was added and became new, its first play, plays in the target period, upcoming
plays in approved logs, days left, weight, the factors that count for it now, and what stands in its way. States:

| State | Meaning |
|---|---|
| Awaiting its debut | may be promoted, has not aired |
| Behind its target / On schedule | has aired, fewer / at least as many times as the days that have passed call for |
| Target reached | aired as often as meant to |
| Window over | the time passed before that, or an operator ended it |
| Cannot be promoted | not Ready to Air, on hold, without a category, or in a category that takes no part |

**Category Health** compares what a category can do with what the schedule asks of it: Tracks that may play, different Tracks and artists, how
long one pass takes, how many artists separation rules out at a time (estimated), plays by weight against theory, and what new music still needs.
Categories with a problem come first, such as one that a rotation names and that has nothing to play. *Aired* is measured; *theory* assumes
that every Track is free to play.

**Hour log selection needs attention** in Monitoring names each slot that stayed empty: the hour, the slot, the category and the reason, at most
12 for each hour.

## Holidays

A slot that the holiday share gives to holiday music is filled from the ordinary pool if no holiday Track may play there; before r0198
it stayed empty. A category that holds only holiday Tracks keeps them during its holiday.

## For developers

`library/services/rotation_policy.py` holds the formula, once in Python and once in SQL; a test compares them on real rows. `load()` runs once for
each log build, so a change of the settings cannot fall within one. `new_music.py` writes the windows, `new_music_report.py` and
`category_health.py` read. The moment of installation (`RotationPolicy.baseline_at`) is set after the migration and is part of a database backup; an older
backup that is restored gets its own at its migration, so its Library is not new either.
