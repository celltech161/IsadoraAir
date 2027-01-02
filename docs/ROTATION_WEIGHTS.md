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

* **2 is the normal weight, and what a new Track gets** (3 before r0199). The update changes no existing Track. Tracks that came in before still have the 3
  they got by default, which counts half as much again as the 2 of newer ones in the same category: see *Older Tracks with weight 3* below.
* **Only differences count.** If every Track of a category has weight 2, it is as if none had a weight.
* **A weight is a chance, not a number of plays.** The time since the last play works against it: a Track that just played is less likely
  than one that rested. So a 5 airs about four times as often as a 2, not six times, and less in a small category, where separation decides.
* **0 is seldom, not never.** To keep a Track off the air, take away Ready to Air.
* A never-played Track counts as idle for 365 days. Never played and long dormant do not add up.
* One point of a holiday's weight boost adds a third of weight 2, as it always has.
* **Every category uses these numbers,** also spoken items, jingles and other imaging: a jingle with a 5 is now drawn six times as readily as one
  with a 2, before r0198 twice; a never-played one counts for 3, before for 2. In a category where all weights are equal, and which plays often, nothing
  changes. Load the former weighting if your imaging weights were not meant that strongly. New-music promotion never applies there.

Numbers must be between 0.01 and 100, and a higher weight must not count for less than a lower one. Two buttons load a whole set: the
defaults, and the weighting from before r0198, which gives exactly the former chances. Neither switches promotion on or off.

**Where weights count:** the ordinary draw, the exact fit at the end of an hour, landing pairs, lookahead and live fill. **Where they do not:**
Hour Refill picks the best fit in length, Queue Swap plays what the operator chose, and fixed Tracks and playlists are not drawn.

### Older Tracks with weight 3

Until they are changed, older Tracks are favored a little over new imports. To level them, filter the Library by weight 3 and by *Added* up to the day of the
update, tick *Select all Tracks matching this filter*, and choose *Set weight…* 2 (at most 1,000 at a time; the preview shows how many). A weight
of 3 that was given on purpose is indistinguishable from the old default, so leave out the categories where you used it. Nothing else of a Track changes.

## New music

**When a Track is new.** From the first time it is Ready to Air, for 30 days. That moment is written down once. Taking the Track off the air
and back, new metadata, a new analysis, and a repaired or replaced file do not start it again.

**One recording, one promotion.** Tracks with the same artist and title, whatever their case and spacing, share one window and one count of
plays, and only one of them at a time is preferred. So it is when the same song is imported twice, even if both are approved at the same moment; when it is deleted and
imported again, whose earlier plays still count; and for the parts of a split Track and a converted file. A promotion that has ended stays ended for
all of them. The name is all that is compared: two different recordings with the same artist and title count as one, and the same recording under another
spelling counts as another.

If a Track is split *before* it was ever approved, there is nothing to share, and each part is new from its own first approval.

**What is not new:** everything that was in the Library when r0198 was installed, whenever it is approved. To promote an older Track on
purpose, tick it in the Library and choose **Promote as new…** (at most 500 at once). That begins a new window with no plays, also for a Track whose
promotion was over; copies that are still new go with it. *End promotion* in the report ends a window early, with that of its copies and
parts. Both are recorded in System Events.

**Promotion** is off until you switch it on.

| Setting | Effect |
|---|---|
| Off | New music is drawn like any other Track. The report still shows what it got. |
| Weighted preference | New music counts for 6 times as much. With the 3 for never played, its debut counts for 18. |
| Targeted exposure | A slot goes to a new Track that still waits for its debut, or is behind its target, if one may play there. Without one, the slot is drawn as usual. |
| Hybrid | Both, within one share: a slot first goes to a Track that is owed a play, as with targeted exposure. Without one, the slot is drawn with the weighted preference for all new music. |

Targeted exposure aims for 3 plays in 30 days, the first within 7. The more overdue a Track, the more likely it is chosen; its weight and
rest count too. A Track that reached its target is not preferred any more. With the *weighted* preference, it stays preferred until its window ends.

**Hybrid, step by step.** A new Track is owed its first play, then the others up to its target. In the draws where nobody is owed a play, or those who are may
not play, every new Track counts for 6 times as much. Once a Track has *aired* as often as its target, or the target period is over, it is owed nothing more,
but keeps the 6 until its window ends. So Hybrid differs most from targeted exposure when the window is longer than the time Tracks need for their
target. Upcoming plays hold back further targeted ones; they never end a stage. Both parts share the one limit on new music, and a Track that is owed a play goes first.

**What counts.** A *play* is one that aired. An *upcoming* one is in an approved log and can still air; it is taken into account, so
that the same Track is not scheduled twice for the same target, but is never a play.

* A slot is judged by the time it will air, not by the time the hour is built. A Track whose window is over by then is not preferred.
* An upcoming play after the 7 days does not meet the first-play deadline, and one after the 30 days does not count towards the target.
  A new Track is still given an earlier slot for its first play, even if all its plays are already planned for later.
* An upcoming play of a Track that is on hold does not count: it will not air. One of a Track that is merely no longer Ready to Air does, since an approved log plays it.
* What a Track played before you enrolled it does not count, neither for its target nor as new music's share of the category.
* One that was passed over, or has not aired 10 minutes after its time or after a deck took it, no longer counts. The Track is owed its play again.
* When an hour is built again, what its former log held does not count.

**Which slots.** Only slots of music categories, and there only Tracks that belong to *that* category:

| | |
|---|---|
| Primary and additional categories | count alike. A new Track may be preferred in the slots of each of its categories. It has one chance in a slot, however many it has. |
| A category that is left out | prefers nobody, whatever other categories its Tracks belong to. They can still be preferred in those others. |
| Own target or share of a category | applies to the slots of that category, also for Tracks that have it as an additional one. Plays count wherever they aired: a Track with 2 plays still has one to go in a category that aims for 3, and none in one that aims for 2. The report shows the largest of its targets. |
| A slot given to holiday music | draws from the holiday Tracks of the whole station, as before. Only those that belong to the slot's own category can be preferred as new. |
| Spoken items and imaging | never, also for music that is filed there. |

**The limits of promotion.** New music gets at most 20% of a category's slots by preference, counted over the 7 days before the slot. Above that it
is not excluded: it is drawn like any other, so its real share can be a little higher. A category with fewer than 4 slots in 7 days never has room for one at
20%; give it a larger share of its own if new music matters there. Nothing is loosened for it. Separation, holds, blocked hours and
dates hold. If a slot can only be filled by loosening separation or by a repeat, new music has no preference in it. Nor has it in the last 12 minutes of an
hour, where the length decides. Under *Category exceptions*, a category can be left out, or have its own target and share. Targets are a best
effort: where they cannot be met, the report and Category Health say so.

*Why these defaults:* in a simulation over 90 days of a station's real slots, 43% of new Tracks aired within 30 days without promotion, 82% with the
weighted preference, and 95% with targeted exposure, at less than 5% of all music slots. About half then had their 3 plays. With a largest share of
10% it was one in six, with 30% seven in ten, and 40% gained little more. 20% is the cautious choice; raise it where new music matters more.

## Library

The list shows each Track's weight (*Wt*), sorts by it, and filters by one or more weights. The filter also applies to the .csv export and to
*Select all Tracks matching this filter*. **Set weight…** changes the ticked Tracks after a preview. More than 100 at once need a tick to confirm.
Only the weight changes.

It also shows the day each Track came into the Library (*Added*). A click on the heading puts the newest first, a second click the oldest. **Added from … to …** keeps
the Tracks of those days, both included, in station time; one of the two is enough. It works together with the other filters, and applies
to the export, to *Select all Tracks matching this filter* and to *Auto-fill Related Artists* as well. So "everything that came in last week with weight 2" can be
chosen and given another weight in one go. The .csv export has the same columns as before. This is the day of the import, not the day on which the Track became new music.

## Reports

**New Music Performance** lists each new Track: when it was added and became new, its first play or when that is due, plays in the target period, upcoming
plays in approved logs and how many of them are in time, days left, weight, the factors that count for it now, and what stands in its way. *Preferred now in*
names the categories in which a slot would prefer it at this moment, answered by the scheduler itself. *Targeted now in* (since r0199) names those in which it is
next in line for a targeted slot; the .csv export has both kinds under *Preferred now in*. If neither line is there, nothing prefers the Track: promotion is off,
the target is reached, a copy is preferred in its place, or the category's share is used up. The .csv export has the same. States:

| State | Meaning |
|---|---|
| Awaiting its debut | may be promoted, has not aired |
| Behind its target / On schedule | has aired, fewer / at least as many times as the days that have passed call for |
| Target reached | aired as often as meant to |
| Window over | the time passed before that, or an operator ended it |
| Cannot be promoted | not Ready to Air, on hold, without a category, or in a category that takes no part |

With Hybrid, *Window over* means that the promotion has ended for good, whatever the Track reached, and instead of *Target reached* there is:

| State | Meaning |
|---|---|
| Targeted exposure: behind its target / on schedule | as above |
| Target reached, weighted preference continues | no more targeted plays; preferred in draws until its window ends |
| Target period over, weighted preference continues | the same, without having reached the target |

**Category Health** compares what a category can do with what the schedule asks of it: Tracks that may play, different Tracks and artists, how
long one pass takes, how many artists separation rules out at a time (estimated), plays by weight against theory, and what new music still needs.
Categories with a problem come first, such as one that a rotation names and that has nothing to play. *Aired* is measured; *theory* assumes
that every Track is free to play.

**Hour log selection needs attention** in Monitoring names the slots that stayed empty and the landings that missed: see `HOUR_LOG_WARNINGS.md`.

Whether a Track is new and whether that helped it are kept apart: the data of a log preview (`selection`, not shown on the page) has `new_music` and `preference` for each
Track, *Coming Up* shows the preference as an icon (`QUEUE_SWAP.md`), and the service log counts for each built hour the slots won by targeted exposure, by the weighted preference, and by new music without any.

## Holidays

A slot that the holiday share gives to holiday music is filled from the ordinary pool if no holiday Track may play there; before r0198
it stayed empty. A category that holds only holiday Tracks keeps them during its holiday.

## For developers

`library/services/rotation_policy.py` holds the formula, once in Python and once in SQL; a test compares them on real rows. `load()` runs once for
each log build, so a change of the settings cannot fall within one. A factor that reached the database without the checks of Django Admin and is zero, negative or not a
number counts as its default. `new_music.py` writes the windows and counts plays (`exposure`); the scheduler, `new_music_report.py` and
`category_health.py` all use that count. Tracks that share a promotion have the same `NewMusicTrack.entitlement`. The moment of installation (`RotationPolicy.baseline_at`) is set after the migration and is part of a database backup; an older
backup that is restored gets its own at its migration, so its Library is not new either.
