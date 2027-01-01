"""Shared /library/ search-and-filter queryset logic. Used by
api_track_list (the normal library page), the related-artists autofill
endpoint (api_track_autofill_related_artists), and the
autofill_related_artists management command -- all three need to agree
on exactly which tracks a given search/category/ready2air combination
matches, so the autofill action's "process everything currently
matching the filter" promise is actually true regardless of which of
the three ever calls this.

Deliberately takes plain values (not a Django request) so the
management command's --query/--category/--ready2air flags can drive
the identical filter without constructing a fake request."""
import re
from datetime import date, datetime, time, timedelta

from django.db.models import Q
from django.utils import timezone


def parse_weights(raw):
    """The rotation weights a filter names, as ``"0,3"``: a sorted list, or None for no filter. ValueError for anything else."""
    if raw in (None, ""):
        return None
    if not re.fullmatch(r"[0-5](,[0-5])*", str(raw)):
        raise ValueError("weight must list weights from 0 to 5")
    return sorted({int(part) for part in str(raw).split(",")})


def parse_added(first, last):
    """The days a filter names, both included, as ``YYYY-MM-DD``: ``(date or None, date or None)``, or None for no filter. ValueError
    for anything else, so that a wrong day never means every Track."""
    def day(raw):
        if raw in (None, ""):
            return None
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", str(raw)):
            raise ValueError("a date must be YYYY-MM-DD")
        found = date.fromisoformat(str(raw))
        if not 1900 <= found.year <= 2999:
            raise ValueError("a date must be between 1900 and 2999")
        return found
    days = day(first), day(last)
    if all(days) and days[0] > days[1]:
        raise ValueError("the first day must not be after the last")
    return days if any(days) else None


def added_label(days):
    """``added from … to …`` for the description of a filter; "" for none."""
    return " ".join(["added", *(f"{word} {day}" for word, day in zip(("from", "to"), days) if day)]) if days else ""


def _midnight(day):
    """In the station's time zone, which is active for every request (StationTimeActivateMiddleware)."""
    return datetime.combine(day, time.min, timezone.get_current_timezone())


def filter_tracks(qs, q="", category_id=None, ready2air=None, weights=None, added=None):
    """Apply the standard library search/category/ready2air filter to
    `qs` (a Track queryset) and return the filtered queryset.
    Sorting/pagination stay the caller's responsibility -- this is
    filtering only.

    q: multi-term search using the existing "+"-joins-required-terms
       semantics (e.g. "Pink Floyd + Money" requires both "Pink Floyd"
       and "Money" to each match somewhere). For each term, matches
       title, primary artist, album, OR related_artists -- every
       required term must match at least one of those fields (not
       necessarily the same one).
    category_id: matches EITHER the track's primary category or one of
       its additional_categories (secondary rotation membership) --
       same as the existing /library/ behavior.
    ready2air: True/False to filter, or None for no filter on this
       field.
    weights: stored rotation weights to keep (see parse_weights), or None
       for no filter.
    added: the first and last day of station time on which the Track came
       into the Library (see parse_added), or None for no filter."""
    if q:
        terms = [t.strip() for t in q.split("+") if t.strip()]
        for term in terms:
            qs = qs.filter(
                Q(title__icontains=term)
                | Q(artist__name__icontains=term)
                | Q(album__title__icontains=term)
                | Q(related_artists__icontains=term)
            )

    if category_id:
        qs = qs.filter(Q(category_id=category_id) | Q(additional_categories=category_id)).distinct()

    if ready2air is not None:
        qs = qs.filter(ready2air=ready2air)

    if weights is not None:
        qs = qs.filter(rotation_weight__in=weights)

    if added is not None:
        first, last = added
        if first:
            qs = qs.filter(created_at__gte=_midnight(first))
        if last:
            qs = qs.filter(created_at__lt=_midnight(last + timedelta(days=1)))

    return qs


def count_distinct_artists(qs):
    """Number of distinct Artist records represented by the Tracks in `qs`.

    `qs` must be the queryset ALREADY narrowed by filter_tracks(), so this
    count and the Track count (the paginator's count over the very same
    queryset) can never disagree about which Tracks match. It counts across
    every matching Track -- never just one page.

    Null Artist references are excluded (Track.artist is currently NOT NULL,
    so this is a guard, not a behaviour change: a Track without an Artist
    contributes no Artist, matching the "" the page already shows for it).

    One SELECT COUNT(*) over SELECT DISTINCT artist_id: no join (select_related
    and any caller ordering are discarded; the category filter's own join
    duplicates collapse under DISTINCT), nothing materialised in Python.
    """
    return (
        qs.order_by()
        .filter(artist__isnull=False)
        .values("artist_id")
        .distinct()
        .count()
    )
