"""Actual-air program boundaries from the evidence the engine already writes.

Read-only: nothing here calls or waits for the playback engine.

* **Members** of a program run are the LogItems of the run's hours whose
  build segment (PlaylistLog.segment_plan + LogItem.segment_minute) is the
  run's source and starts inside the run. A row no segment produced (live
  fill, inserts) belongs to the segment of the row before it in the same log
  -- the segment it was added to -- or, at the top of a log, the row after it.
  Logs without a segment plan contribute no members: identity is never
  inferred from the schedule for aired items.
* **Start** is the earliest ``played_at`` of an aired member: the audible
  beginning of the program's first element, which is normally its opening
  element or legal ID.
* **End** is the latest end of every element (PlayEvent, whatever its
  source) that started on air between this program's start and the next
  program's start, once none of them is still playing -- so the last song's
  fade and any overlap into the next program are kept. An interrupted element
  ends at its last confirmed checkpoint.
* If the next program is never observed, the program ends once the station
  has been idle past the nominal end (``next_program_not_observed``) or, at
  the latest, ``END_GRACE`` after the nominal end (``end_not_observed``).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from django.db.models import Max

from aircheck.scheduling.timeline import UTC, local_hours, station_zone, to_utc

END_GRACE = timedelta(minutes=30)
IDLE_AFTER_END = timedelta(seconds=20)


@dataclass
class Boundaries:
    start: object = None                 # UTC datetime of the audible beginning
    end: object = None                   # UTC datetime of the last audible material
    airing: bool = False                 # something of this program is on air now
    reason: str = ""                     # how the end was established
    first_item: int | None = None
    next_start: object = None
    not_aired: bool = False


def _hour_starts(log_date, log_hour, zone):
    """Both UTC starts of an ambiguous (fall-back) local hour, else one."""
    first = to_utc(log_date, log_hour * 60, zone)
    starts = {first}
    second = first + timedelta(hours=1)
    here = second.astimezone(zone)
    if here.date() == log_date and here.hour == log_hour:
        starts.add(second)
    return starts


def member_items(kind, content_id, start, end, *, zone=None):
    """Aired (played_at set) LogItems of one run, as (played_at, id, position) in play order."""
    from library.models import LogItem, PlaylistLog

    zone = zone or station_zone()
    hours = local_hours(start, end, zone)
    keys = {(day, hour) for _, day, hour in hours}
    logs = [log for log in PlaylistLog.objects.filter(date__in=sorted({d for d, _ in keys}),
                                                      segment_plan__isnull=False).only("id", "date", "hour",
                                                                                         "segment_plan")
            if (log.date, log.hour) in keys]
    found = []
    for log in logs:
        plan = {entry.get("minute"): entry for entry in log.segment_plan or [] if isinstance(entry, dict)}
        starts = _hour_starts(log.date, log.hour, zone)
        owners = {}
        for minute, entry in plan.items():
            if type(minute) is not int or (entry.get("kind"), entry.get("id")) != (kind, content_id):
                continue
            if any(start <= hour_start + timedelta(minutes=minute) < end for hour_start in starts):
                owners[minute] = True
        if not owners:
            continue
        rows = list(LogItem.objects.filter(playlist_log=log).order_by("position")
                    .values_list("id", "position", "segment_minute", "played_at"))
        attributed = []
        current = None
        for row in rows:
            if row[2] is not None:
                current = row[2]
            attributed.append(current)
        # Rows before the first attributed row take the first segment.
        first = next((minute for minute in attributed if minute is not None), None)
        for (item_id, position, _, played_at), minute in zip(rows, attributed):
            minute = first if minute is None else minute
            if minute in owners and played_at is not None:
                found.append((played_at, item_id, position))
    found.sort()
    return found


def _element_end(event, segments):
    if event.ended_at is not None:
        return event.ended_at, False
    if event.duration_evidence_state == "active":
        return None, True
    confirmed = segments.get(event.pk)
    if confirmed is not None:
        return confirmed, False
    if event.duration_played_seconds is not None:
        return event.started_at + timedelta(seconds=event.duration_played_seconds), False
    return event.started_at, False


def elements(after, before=None):
    """[(started_at, end or None, active)] of every element that went to air in [after, before)."""
    from library.models import PlayEvent, PlayEventSegment

    events = PlayEvent.objects.filter(started_at__gte=after)
    if before is not None:
        events = events.filter(started_at__lt=before)
    events = list(events.only("id", "started_at", "ended_at", "duration_evidence_state", "duration_played_seconds")
                  .order_by("started_at")[:2000])
    confirmed = dict(PlayEventSegment.objects.filter(play_event_id__in=[e.pk for e in events])
                     .values("play_event_id").annotate(last=Max("last_confirmed_at")).values_list("play_event_id", "last")
                     ) if events else {}
    confirmed = {key: value for key, value in confirmed.items() if value is not None}
    result = []
    for event in events:
        end, active = _element_end(event, confirmed)
        result.append((event.started_at, end, active))
    return result


def program_boundaries(occurrence, next_run, now, *, zone=None):
    """Actual-air Boundaries of a program occurrence.

    ``next_run`` is (kind, content_id, start, end) of the run that follows it
    in the timeline, or None if none is known.
    """
    zone = zone or station_zone()
    result = Boundaries()
    members = member_items(occurrence.content_kind, occurrence.content_id, occurrence.nominal_start,
                           occurrence.nominal_end, zone=zone)
    next_start = None
    if next_run is not None and next_run[0]:
        following = member_items(next_run[0], next_run[1], next_run[2], next_run[3], zone=zone)
        next_start = following[0][0] if following else None
    if not members:
        if (next_start is not None and next_start >= occurrence.nominal_start) or now > occurrence.nominal_end + END_GRACE:
            result.not_aired = True
        return result
    result.start, result.first_item = members[0][0], members[0][1]
    if next_start is not None and next_start <= result.start:
        next_start = None                      # the next program cannot have started before this one
    result.next_start = next_start
    aired = elements(result.start, next_start)
    active = [item for item in aired if item[2]]
    ends = [item[1] for item in aired if item[1] is not None]
    last_end = max(ends) if ends else result.start
    result.airing = bool(active)
    if next_start is not None:
        if not active:
            result.end, result.reason = max(last_end, result.start), "next_program_started"
        return result
    if now <= occurrence.nominal_end:
        return result
    if not active and now - last_end >= IDLE_AFTER_END:
        result.end, result.reason = last_end, "next_program_not_observed"
    elif now > occurrence.nominal_end + END_GRACE:
        result.end, result.reason, result.airing = now, "end_not_observed", False
    return result


def airing_now(occurrence, next_run, now, *, zone=None):
    """For continuation eligibility: True on air, False ended or never aired, None undecided."""
    boundaries = program_boundaries(occurrence, next_run, now, zone=zone)
    if boundaries.end is not None or boundaries.not_aired:
        return False
    if boundaries.start is None:
        return None
    return True if boundaries.airing else None
