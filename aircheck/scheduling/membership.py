"""Attribute a physical file to programs for History and Library metadata.

The recorder's reported sample span intersects nominal bounds for Follow Clock and observed air for
Follow Program. A root may have several legs. A small intersection is program material when positive
coverage reaches it. A neighboring handle explains incidental material only when the relevant
associations and handle boundary support that conclusion. Inconclusive placement remains visible in History.
"""
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from django.utils.dateparse import parse_datetime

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


@dataclass(frozen=True)
class Association:
    occurrence: object
    coverage: object
    opens: bool

    @property
    def bounds(self):
        o = self.occurrence
        if o.mode == "clock":
            return o.nominal_start, o.nominal_end
        if (o.evidence or {}).get("end_reason") == "end_not_observed":
            confirmed = (o.evidence or {}).get("confirmed_air_end")
            return o.actual_start, parse_datetime(confirmed) if confirmed else None
        return o.actual_start, o.actual_end

    @property
    def inferred_end(self):
        return self.occurrence.mode == "program" and self.occurrence.evidence.get("end_reason") == "end_not_observed"

    def authorized(self, start, end):
        cov = self.coverage
        if cov is None:
            return self.opens                       # legacy root explicitly names its scheduler opener
        if cov.ended_at is not None and cov.ended_at <= start:
            return False
        # Opening can use the ring from before admission. The coordinator can also
        # associate an already-aired occurrence specifically because this root captured it.
        return (self.opens or cov.role == "opened" or cov.begun_at < end
                or cov.requested.get("association") == "within_open_recording")


def _neighbor_handle(span, start, end, association, neighbors):
    from aircheck.scheduling.coordinator import TOLERANCE

    first, last = span
    coverage = association.coverage
    if coverage is None:
        return False
    for neighbor in neighbors:
        if neighbor is association or neighbor.inferred_end:
            continue
        before, after = neighbor.bounds
        if before is None or after is None or max(before, first) >= min(after, last):
            continue
        if not neighbor.authorized(max(first, before), min(last, after)):
            continue
        occurrence = neighbor.occurrence
        if (coverage.begun_at >= last and first < start < last and end > last
                and abs(start - after) <= TOLERANCE and occurrence.post_roll > 0
                and last <= after + timedelta(seconds=occurrence.post_roll) + TOLERANCE):
            return True
        if (coverage.ended_at is not None and coverage.ended_at <= first and start < first < end < last
                and abs(before - end) <= TOLERANCE and occurrence.pre_roll > 0
                and first >= before - timedelta(seconds=occurrence.pre_roll) - TOLERANCE):
            return True
    return False


def _decide(span, association, neighbors):
    from aircheck.models import RecordingOccurrence
    from aircheck.scheduling.coordinator import TOLERANCE

    occurrence = association.occurrence
    start, end = association.bounds
    if span is None or start is None:
        return Membership(occurrence, UNKNOWN)
    first, last = span
    if start >= last:
        return Membership(occurrence, ABSENT)
    if association.inferred_end:
        # The grace cut is an encoder decision. Air is established at the actual start and through
        # the last positively observed contribution, never by the grace time itself.
        proven = (first <= start or (end is not None and first < end))
        if proven and association.authorized(max(first, start), min(last, end) if end and end > start else last):
            return Membership(occurrence, MEMBER, "unknown")
        return Membership(occurrence, UNKNOWN)
    if end is not None and end <= first:
        return Membership(occurrence, ABSENT)
    if not association.authorized(max(first, start), min(last, end) if end is not None else last):
        if end is not None and _neighbor_handle(span, start, end, association, neighbors):
            return Membership(occurrence, INCIDENTAL)
        return Membership(occurrence, UNKNOWN)
    if end is None:
        still_airing = occurrence.state in RecordingOccurrence.ACTIVE_STATES
        return Membership(occurrence, MEMBER, "partial" if not still_airing and first > start + TOLERANCE
                          else "unknown")
    full = first <= start + TOLERANCE and last >= end - TOLERANCE
    return Membership(occurrence, MEMBER, "full" if full else "partial")


def ordered_associations(recording):
    """The recording's opener first, then its other associations in the order they joined."""
    from aircheck.manual.protocol import SCHEDULER_PREFIX
    from aircheck.models import RecordingCoverage, RecordingOccurrence

    owner = None
    if recording.authority.startswith(SCHEDULER_PREFIX):
        try:
            owner = UUID(recording.authority[len(SCHEDULER_PREFIX):])
        except ValueError:
            pass
    associations = [
        Association(cov.occurrence, cov, cov.occurrence_id == owner)
        for cov in RecordingCoverage.objects.filter(recording=recording).select_related("occurrence").order_by(
            "begun_at", "id")
    ]
    if owner is not None and not any(a.opens for a in associations):
        opener = RecordingOccurrence.objects.filter(pk=owner).first()
        if opener:
            associations.insert(0, Association(opener, None, True))
    return sorted(associations, key=lambda a: not a.opens)


def memberships(leg, associations=None):
    """Every associated occurrence's membership for this leg, in recording order."""
    associations = ordered_associations(leg.recording) if associations is None else associations
    span = leg_span(leg)
    return [_decide(span, association, associations) for association in associations]
