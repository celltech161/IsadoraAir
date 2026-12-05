"""The station's programming as a sequence of program runs.

A *segment* is one programming source (a Rotation or Playlist) taking effect
at a minute of one local hour. Segments come from, in order of authority:

* ``log``        -- the hour's built PlaylistLog and its ``segment_plan``: what
  was (or will be) actually aired, independent of later schedule edits;
* ``schedule``   -- the effective ScheduleBlock transitions of the active
  profile, for hours whose log is not built yet;
* ``unverified`` -- the schedule again, for an hour whose log exists but
  predates program provenance. The schedule may have been edited since that
  log was built, so such an hour's identity is reported as unverified and is
  never used to attribute aired items.

A *run* is a maximal contiguous sequence of segments with the same source
(roadmap decision D1): a three-hour program built from one Rotation is one
run, whatever the hour boundaries. Runs are keyed by nominal start (UTC), and
they never name a log item, a title or an hour.

Local hours are walked in UTC so that DST is exact: the repeated fall-back
hour occurs twice (both instances share the one PlaylistLog for that local
hour) and the skipped spring-forward hour does not occur at all.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date as Date, datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.conf import settings

UTC = dt_timezone.utc
HOUR = timedelta(hours=1)


def station_zone():
    return ZoneInfo(settings.TIME_ZONE)


def to_utc(day, minute_of_day, zone):
    """The UTC instant of a local wall time.

    An ambiguous (fall-back) time is its first occurrence. A nonexistent
    (spring-forward) time moves to the transition, the first existing minute
    after it.
    """
    for step in range(0, 121):
        # Naive wall-clock arithmetic, then attach the zone: adding a timedelta
        # to an aware datetime would also be wall-clock arithmetic in zoneinfo.
        wall = datetime.combine(day, datetime.min.time()) + timedelta(minutes=minute_of_day + step)
        local = wall.replace(tzinfo=zone, fold=0)
        instant = local.astimezone(UTC)
        if instant.astimezone(zone).replace(tzinfo=None) == wall:
            return instant
    raise ValueError("no existing local time near the requested minute")


def local_hours(start, end, zone):
    """[(hour_start_utc, local_date, local_hour)] for every local hour overlapping [start, end)."""
    local = start.astimezone(zone)
    cursor = local.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
    hours = []
    while cursor < end:
        here = cursor.astimezone(zone)
        hours.append((cursor, here.date(), here.hour))
        cursor += HOUR
    return hours


@dataclass(frozen=True)
class Segment:
    start: datetime
    hour_start: datetime
    local_date: Date
    local_hour: int
    minute: int
    kind: str | None
    content_id: int | None
    name: str
    source: str
    log_id: int | None = None
    origin: str = ""

    @property
    def content(self):
        return (self.kind, self.content_id) if self.kind and self.content_id is not None else None


@dataclass
class Run:
    kind: str | None
    content_id: int | None
    name: str
    start: datetime
    end: datetime
    segments: list = field(default_factory=list)
    truncated: bool = False

    @property
    def content(self):
        return (self.kind, self.content_id) if self.kind and self.content_id is not None else None

    @property
    def provenance(self):
        sources = {segment.source for segment in self.segments}
        if "unverified" in sources:
            return "unverified"
        return "log" if sources == {"log"} else "schedule"

    @property
    def start_provenance(self):
        return self.segments[0].source if self.segments else "schedule"

    @property
    def key(self):
        anchor = "continuous" if self.truncated else self.start.astimezone(UTC).isoformat()
        return f"run|{self.kind}:{self.content_id}|{anchor}"


def _schedule_index(profile, dates):
    from library.models import ScheduleBlock

    weekly, dated = defaultdict(list), defaultdict(list)
    if profile is None:
        return weekly, dated
    rows = (ScheduleBlock.objects.filter(profile=profile)
            .filter(models_q_weekly_or_dates(dates)).select_related("rotation", "playlist"))
    for row in rows:
        if row.day_of_week is not None:
            weekly[(row.day_of_week, row.start_time.hour)].append(row)
        else:
            dated[(row.specific_date, row.start_time.hour)].append(row)
    return weekly, dated


def models_q_weekly_or_dates(dates):
    from django.db.models import Q

    return Q(day_of_week__isnull=False) | Q(specific_date__in=sorted(dates))


def _schedule_segments(hour_start, day, hour, index, source):
    from library.services.schedule_resolution import effective_segments

    weekly, dated = index
    result = []
    for item in effective_segments(weekly.get((day.weekday(), hour), []), dated.get((day, hour), [])):
        block = item.block
        content = block.playlist if block.playlist_id else block.rotation
        result.append(Segment(start=hour_start + timedelta(minutes=item.start_minute), hour_start=hour_start,
                              local_date=day, local_hour=hour, minute=item.start_minute,
                              kind=block.content_kind, content_id=content.pk if content else None,
                              name=content.name if content else "", source=source, origin=item.origin))
    return result


def _log_segments(hour_start, day, hour, log):
    result = []
    for entry in log.segment_plan or []:
        if not isinstance(entry, dict) or entry.get("elapsed"):
            continue
        minute = entry.get("minute")
        kind = entry.get("kind")
        if type(minute) is not int or not 0 <= minute <= 59 or kind not in ("rotation", "playlist"):
            continue
        result.append(Segment(start=hour_start + timedelta(minutes=minute), hour_start=hour_start, local_date=day,
                              local_hour=hour, minute=minute, kind=kind, content_id=entry.get("id"),
                              name=str(entry.get("name") or ""), source="log", log_id=log.pk,
                              origin=entry.get("origin", "")))
    result.sort(key=lambda s: s.minute)
    return result


def segments(start, end, *, zone=None, profile=None, use_schedule=True):
    """Every segment of the local hours overlapping [start, end), in time order."""
    from library.models import PlaylistLog, ScheduleProfileState, ScheduleProfileStateError

    zone = zone or station_zone()
    hours = local_hours(start, end, zone)
    if not hours:
        return []
    keys = {(day, hour) for _, day, hour in hours}
    dates = {day for day, _ in keys}
    logs = {(log.date, log.hour): log for log in
            PlaylistLog.objects.filter(date__in=sorted(dates)).only("id", "date", "hour", "segment_plan")
            if (log.date, log.hour) in keys}
    index = None
    result = []
    for hour_start, day, hour in hours:
        log = logs.get((day, hour))
        if log is not None and log.segment_plan is not None:
            result.extend(_log_segments(hour_start, day, hour, log))
            continue
        if not use_schedule:
            continue
        if index is None:
            if profile is None:
                try:
                    profile = ScheduleProfileState.get_active_profile()
                except ScheduleProfileStateError:
                    profile = None
            index = _schedule_index(profile, dates)
        result.extend(_schedule_segments(hour_start, day, hour, index, "unverified" if log is not None else "schedule"))
    return result


def runs(items, *, range_start=None, positions=frozenset(), zone=None):
    """Group segments into maximal same-source runs with nominal ends.

    A segment lasts until the next segment starts, provided that one begins in
    the same or the immediately following local hour (a later first
    transition is a continuation window of the program before it). An hour
    with no segments at all ends the previous run at that hour's start.
    """
    result = []
    positioned = False
    for index, segment in enumerate(items):
        following = items[index + 1] if index + 1 < len(items) else None
        hour_end = segment.hour_start + HOUR
        if following is not None and following.hour_start <= hour_end:
            end = following.start
        else:
            end = hour_end
        current = result[-1] if result else None
        day = segment.local_date
        minute = segment.local_hour * 60 + segment.minute
        selected = ((day, minute) in positions or (day.weekday(), minute) in positions)
        if selected:
            selected = segment.start == to_utc(day, minute, zone or station_zone())
        # Exact position selectors can distinguish same-source programs.
        # A position inside a segment still selects its containing run.
        explicit = selected and positioned
        if current is not None:
            previous = current.segments[-1]
            explicit |= (segment.minute != 0 and previous.hour_start == segment.hour_start)
            explicit |= (segment.origin == "date_override") != (previous.origin == "date_override")
        if (current is not None and segment.content is not None and segment.content == current.content
                and current.end == segment.start and not explicit):
            current.end = end
            current.segments.append(segment)
            positioned |= selected
            continue
        positioned = selected
        result.append(Run(kind=segment.kind, content_id=segment.content_id, name=segment.name, start=segment.start,
                          end=end, segments=[segment],
                          truncated=range_start is not None and segment.hour_start <= range_start))
    return [run for run in result if run.end > run.start]


def program_runs(start, end, *, zone=None, lookback=timedelta(hours=26)):
    """Runs overlapping [start, end), resolved with enough history to find their true starts."""
    from aircheck.models import RecordingRule

    zone = zone or station_zone()
    positions = {(day if day is not None else weekday, minute)
                 for day, weekday, minute in RecordingRule.objects.filter(
                     action="record", kind__in=("occurrence", "weekly")).values_list("date", "weekday", "start_minute")}
    first = start - lookback
    found = runs(segments(first, end, zone=zone), range_start=first, positions=positions, zone=zone)
    if found and found[0].truncated and found[0].end > start:
        # A full weekly cycle (plus DST margin) distinguishes a long program
        # from a source with no observed start. The latter has a stable key
        # independent of where discovery happened to begin.
        first = start - max(lookback, timedelta(days=8))
        found = runs(segments(first, end, zone=zone), range_start=first, positions=positions, zone=zone)
    return [run for run in found if run.end > start and run.start < end]
