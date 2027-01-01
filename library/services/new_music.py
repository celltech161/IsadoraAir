"""Which Tracks are new music, and since when (roadmap 2.8-A; docs/ROTATION_WEIGHTS.md).

The window of a Track begins when it is Ready to Air for the first time, and is written down once, in ``NewMusicTrack``. Nothing
that happens to the Track afterwards starts it again: not taking it off the air and back, new metadata, a new analysis, or a
repaired or replaced file. The same recording imported again continues the window of the one before, also of a deleted one.

Tracks that were in the Library when this was installed are not new music, whenever they are approved. An operator can make any
Track new on purpose (``enroll``) or end its window early (``end``)."""
import hashlib
import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef
from django.db.models.functions import Lower, Trim
from django.utils import timezone

from library.models import NewMusicTrack, PlayEvent, RotationPolicy, Track

log = logging.getLogger(__name__)
BATCH = 500
#: The most Tracks an operator can enroll at once.
MAX_ENROLL = 500
Origin = NewMusicTrack.Origin


class Refused(Exception):
    """The reason, for the operator."""


def identity(artist, title) -> str:
    """The same for the same recording name, whatever its case and spacing."""
    return hashlib.sha256("\n".join(" ".join((text or "").split()).casefold() for text in (artist, title)).encode()).hexdigest()


def active(now, window_days):
    """The records of the Tracks within their window."""
    return NewMusicTrack.objects.filter(track__isnull=False, ended_at__isnull=True, started_at__gt=now - timedelta(days=window_days)
                                        ).exclude(origin=Origin.KNOWN)


def spins(track_ids, now) -> dict:
    """``{Track id: times it has aired since its window began}``, from the play records."""
    return dict(PlayEvent.objects.filter(track_id__in=list(track_ids), started_at__lte=now,
                                         started_at__gte=F("track__new_music__started_at"))
                .order_by().values_list("track_id").annotate(n=Count("pk")))


# --------------------------------------------------------------------------- the first approval

def ready(track_ids) -> None:
    """These Tracks were just switched to Ready to Air: once that is committed, begin the window of each that never was. An error
    does not touch the approval; ``sweep`` finds the Track again before the next log is built."""
    ids = list(track_ids)
    if ids:
        transaction.on_commit(lambda: _quietly(lambda: register(ids)), robust=True)


def sweep() -> int:
    """Begin the window of every approved Track without a record: whatever wrote Ready to Air directly to the database."""
    return register(None)


def sweep_quietly() -> int:
    return _quietly(sweep)


def _quietly(run):
    try:
        with transaction.atomic():
            return run()
    except Exception:
        log.exception("new music: the first approval was not recorded; the next log build tries again")
        return 0


def _waiting(ids):
    since = RotationPolicy.objects.filter(pk=1).values_list("baseline_at", flat=True).first()
    if since is None:
        return Track.objects.none()
    rows = Track.objects.filter(ready2air=True, created_at__gte=since).filter(
        ~Exists(NewMusicTrack.objects.filter(track_id=OuterRef("pk"))))
    return rows if ids is None else rows.filter(pk__in=ids)


def register(ids, now=None) -> int:
    now, done = now or timezone.now(), 0
    while rows := list(_waiting(ids).order_by("pk").values("pk", "title", "artist__name")[:BATCH]):
        made = NewMusicTrack.objects.bulk_create(_records(rows, now), ignore_conflicts=True)
        done += len(made)
        if len(rows) < BATCH:
            break
    return done


def _records(rows, now) -> list:
    """A record for each Track; one that the station already knew under the same artist and title is not new again."""
    names = {row["pk"]: identity(row["artist__name"], row["title"]) for row in rows}
    earlier = {}
    for record in NewMusicTrack.objects.filter(identity__in=set(names.values())).order_by("started_at", "pk"):
        earlier.setdefault(record.identity, record)
    titles = {(row["title"] or "").strip().lower() for row in rows}
    ids = set(names)
    # A Track of the same name without a record was here before the installation, or is not approved yet.
    since = RotationPolicy.objects.values_list("baseline_at", flat=True).get(pk=1)
    known = {identity(artist, title) for artist, title in
             Track.objects.annotate(low=Lower(Trim("title"))).filter(low__in=titles, created_at__lt=since)
             .values_list("artist__name", "title")}
    aired = {}
    for artist, title, track_id, when in (PlayEvent.objects.annotate(low=Lower(Trim("track_title"))).filter(low__in=titles)
                                          .values_list("track_artist", "track_title", "track_id", "started_at")):
        if track_id not in ids:
            aired.setdefault(identity(artist, title), []).append(when)
    records, here = [], {}
    for row in rows:
        name = names[row["pk"]]
        before = earlier.get(name) or here.get(name)
        record = NewMusicTrack(track_id=row["pk"], identity=name, title=row["title"], artist=row["artist__name"] or "",
                               started_at=now, origin=Origin.APPROVED)
        if before is not None:
            record.started_at, record.ended_at = before.started_at, before.ended_at
            record.origin = Origin.KNOWN if before.origin == Origin.KNOWN else Origin.CONTINUED
            record.earlier_spins = sum(when >= before.started_at for when in aired.get(name, ()))
        elif name in known or name in aired:
            record.origin = Origin.KNOWN
        here.setdefault(name, record)
        records.append(record)
    return records


def follow(original_id, new_ids) -> None:
    """New Tracks made from an existing one (a split, a conversion) are as new as it is."""
    record = NewMusicTrack.objects.filter(track_id=original_id).first()
    original = Track.objects.filter(pk=original_id).values("created_at", "ready2air").first()
    since = RotationPolicy.objects.filter(pk=1).values_list("baseline_at", flat=True).first()
    if record is None and original and since and original["created_at"] >= since and not original["ready2air"]:
        return                                            # not approved yet itself: each begins at its own first approval
    for track in Track.objects.select_related("artist").filter(pk__in=[pk for pk in new_ids if pk != original_id]):
        NewMusicTrack.objects.update_or_create(track=track, defaults={
            "identity": identity(track.artist.name, track.title), "title": track.title, "artist": track.artist.name,
            "started_at": record.started_at if record else timezone.now(), "ended_at": record.ended_at if record else None,
            "origin": Origin.KNOWN if record is None or record.origin == Origin.KNOWN else Origin.CONTINUED, "earlier_spins": 0})


# --------------------------------------------------------------------------- an operator's decision

def _chosen(track_ids):
    ids = {pk for pk in track_ids or () if isinstance(pk, int) and not isinstance(pk, bool)}
    if not ids:
        raise Refused("No Tracks are selected.")
    if len(ids) > MAX_ENROLL:
        raise Refused(f"{len(ids)} Tracks are selected; at most {MAX_ENROLL} can be changed at once.")
    return ids


def enroll(track_ids, *, user, now=None) -> dict:
    """Begin a window now for existing Tracks. One that is not approved is left out: its own first approval begins it."""
    now, ids = now or timezone.now(), _chosen(track_ids)
    with transaction.atomic():
        tracks = list(Track.objects.select_related("artist").filter(pk__in=ids, ready2air=True).order_by("pk"))
        for track in tracks:
            NewMusicTrack.objects.update_or_create(track=track, defaults={
                "identity": identity(track.artist.name, track.title), "title": track.title, "artist": track.artist.name,
                "started_at": now, "ended_at": None, "origin": Origin.ENROLLED, "earlier_spins": 0,
                "changed_by_name": user.get_username()})
        _audit("enrolled", [track.pk for track in tracks], user)
    return {"changed": len(tracks), "skipped": len(ids) - len(tracks)}


def end(track_ids, *, user, now=None) -> dict:
    """End the window of these Tracks now. They stay in normal rotation."""
    now, ids = now or timezone.now(), _chosen(track_ids)
    with transaction.atomic():
        rows = NewMusicTrack.objects.filter(track_id__in=ids, ended_at__isnull=True).exclude(origin=Origin.KNOWN)
        changed = sorted(rows.values_list("track_id", flat=True))
        rows.update(ended_at=now, changed_by_name=user.get_username())
        _audit("ended", changed, user)
    return {"changed": len(changed), "skipped": len(ids) - len(changed)}


def _audit(action, ids, user):
    from monitoring.models import emit_event
    if ids:
        transaction.on_commit(lambda: emit_event(
            category="library", level="info", title=f"New-music promotion {action} by an operator",
            detail={"action": action, "count": len(ids), "track_ids": ids[:100], "user": user.get_username()}))
