"""Which programs one physical recording file holds (2.1-B Release D corrections, D4.1).

One decision, used everywhere a file is attributed to programs: the Library artist and title, where Recording
History lists the file, the programs its row names and the Delete confirmation.

An occurrence is associated with a whole recording root (coverage rows), but a root can have several files
(continuations, duration rollovers, recoveries). A file *holds* a program only when its own recorded span --
the first and end sample the recorder reported for that leg -- overlaps the program's actual air. Handles are
not membership: a later program's pre-roll captured at the end of an earlier file, or an earlier program's
post-roll at the start of a later one, lies outside that program's actual air and does not count.

* ``member``: the spans overlap. ``extent`` is ``full`` when the file holds the program's whole air (within
  the scheduler's TOLERANCE), else ``partial`` (or ``unknown`` while its end is not known).
* ``incidental``: the file holds only a sliver of the program's air at one of its own edges -- no longer than
  the recording's handles (plus TOLERANCE) -- while the program's air continues beyond the file on that side.
  That is neighboring audio a handle (or a cut) caught, not the program: like ``absent`` it is never claimed
  for this file, but the file is not said to be disjoint from it either.
* ``absent``: both spans are known and do not overlap. The program is never claimed for this file.
* ``unknown``: the file's span or the program's air is not known. The file stays reachable under its
  recording, marked unknown; no title claims the program for it.

The occurrence coverage calculation (Release B F1) is not changed here.
"""
from dataclasses import dataclass

MEMBER, INCIDENTAL, ABSENT, UNKNOWN = "member", "incidental", "absent", "unknown"
NOT_HELD = (INCIDENTAL, ABSENT)


@dataclass(frozen=True)
class Membership:
    occurrence: object
    status: str
    extent: str | None = None


def leg_span(leg):
    """(first, end) of the leg's recorded samples, or None when the recorder did not report both."""
    from aircheck.scheduling.coordinator import from_ns

    result = getattr(leg, "result", None) or {}
    first, end = from_ns(result.get("first_sample_utc_ns")), from_ns(result.get("end_sample_utc_ns"))
    if first is None or end is None or end <= first:
        return None
    return first, end


def handle_margin(occurrences):
    """The longest stretch of neighboring audio a handle can add at a file's edge: the recording's largest
    pre- or post-roll, plus TOLERANCE."""
    from datetime import timedelta

    from aircheck.scheduling.coordinator import TOLERANCE

    rolls = [max(o.pre_roll or 0, o.post_roll or 0) for o in occurrences]
    return TOLERANCE + timedelta(seconds=max(rolls, default=0))


def decide(leg, occurrence, *, span=None, margin=None):
    from aircheck.models import RecordingOccurrence
    from aircheck.scheduling.coordinator import TOLERANCE

    span = leg_span(leg) if span is None else span
    margin = handle_margin([occurrence]) if margin is None else margin
    start, end = occurrence.actual_start, occurrence.actual_end
    if span is None or start is None:
        return Membership(occurrence, UNKNOWN)
    first, last = span
    if start >= last or (end is not None and end <= first):
        return Membership(occurrence, ABSENT)
    # A sliver at the file's closing edge of a program that goes on after it, or at its opening edge of one
    # that began before it: handle (or cut) audio, not this program's recording.
    if start > first and last - start <= margin and (end is None or end > last):
        return Membership(occurrence, INCIDENTAL)
    if end is not None and end < last and end - first <= margin and start < first:
        return Membership(occurrence, INCIDENTAL)
    if end is None:
        still_airing = occurrence.state in RecordingOccurrence.ACTIVE_STATES
        return Membership(occurrence, MEMBER, "partial" if not still_airing and first > start + TOLERANCE
                          else "unknown")
    full = first <= start + TOLERANCE and last >= end - TOLERANCE
    return Membership(occurrence, MEMBER, "full" if full else "partial")


def ordered_occurrences(recording):
    """The recording's occurrences: the one that opened it first, then in the order they joined."""
    from aircheck.manual.protocol import SCHEDULER_PREFIX
    from aircheck.models import RecordingCoverage, RecordingOccurrence

    from uuid import UUID

    opener = None
    if recording.authority.startswith(SCHEDULER_PREFIX):
        try:
            opener = RecordingOccurrence.objects.filter(pk=UUID(recording.authority[len(SCHEDULER_PREFIX):])).first()
        except ValueError:
            opener = None                        # not an occurrence id: no opener, only the coverage rows
    joined = []
    for cov in RecordingCoverage.objects.filter(recording=recording).select_related("occurrence").order_by(
            "begun_at", "id"):
        if cov.occurrence not in joined:
            joined.append(cov.occurrence)
    return ([opener] if opener else []) + [o for o in joined if opener is None or o.pk != opener.pk]


def memberships(leg, occurrences=None):
    """Every associated occurrence's membership for this leg, in recording order."""
    occurrences = ordered_occurrences(leg.recording) if occurrences is None else occurrences
    span, margin = leg_span(leg), handle_margin(occurrences)
    return [decide(leg, occurrence, span=span, margin=margin) for occurrence in occurrences]
