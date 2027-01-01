# "Hour log selection needs attention"

Monitoring shows this event when an hour was built with a slot that stayed empty, or with a landing that missed its boundary by more than the
fit tolerance. When it appears has not changed in r0199; what it says has.

Under the title stands the hour and what happened. Open the event for the rest:

| | |
|---|---|
| Empty slot | rotation, slot number, the time it was due, category, and why: no Tracks, none Ready to Air, all on hold, all blocked at this hour, or none that fits what was left. For a holiday slot, which holiday it looked for first |
| Landing | which rotation, up to which slot, the boundary, how many seconds early or late, the tolerance, and what the following items or filler made of it |
| Left out | a fixed slot whose Track is on hold |
| Separation | how many picks needed shorter separation times, none, or a repeat. This alone is no warning; small categories do it every hour |
| Technical details | the counts of Tracks after each rule, the schedule profile, segments and target lengths |

A landing that ended early and was filled afterwards still warns. The line then ends with the final error, so you can see that the hour itself is fine.

Everything is stored with the event when the hour is built, so renaming or changing a rotation later does not change it. Only the links lead to
what is there now; you see those you may open. At most 12 slots are listed, with the number of the others. Events of earlier releases show what
they have.

**Deliberately empty slots.** The configuration has no "optional" mark for a slot or category, so the event never says that an empty one is
intended. If a slot is not meant to play, remove it from the rotation or file a Track.

The code: `log_builder.SelectionDiagnostics` collects, `selection_warnings.describe` words it. The audio engine builds most hours, so it has to be
restarted to record the new details; Gunicorn shows them.
