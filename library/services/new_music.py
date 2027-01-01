"""Which Tracks are new music, since when, and what they have had (roadmap 2.8-A; docs/ROTATION_WEIGHTS.md).

The window of a Track begins when it is Ready to Air for the first time, and is written down once, in ``NewMusicTrack``. Nothing
that happens to the Track afterwards starts it again: not taking it off the air and back, new metadata, a new analysis, or a
repaired or replaced file.

A recording has one **entitlement**: one window, one count of plays, and one Track at a time that is preferred. Every other Track of
the same artist and title joins it, whether the first one is still there, was deleted, or is approved at the same moment; and so
do the Tracks that a split or a conversion makes from it. What a Track had before it was deleted stays with the entitlement.

Tracks that were in the Library when this was installed are not new music, whenever they are approved. An operator can make any
Track new on purpose (``enroll``) or end its window early (``end``)."""
import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import connection, transaction
from django.db.models import Count, Exists, F, Min, OuterRef, Q
from django.db.models.functions import Lower, Trim
from django.utils import timezone

from library.models import LogItem, NewMusicTrack, PlayEvent, RotationPolicy, Track

log = logging.getLogger(__name__)
BATCH = 500
#: The most Tracks an operator can enroll at once.
MAX_ENROLL = 500
#: An hour can run late: an occurrence counts as upcoming until this long after its time, or after a deck took it.
LATE_MINUTES = 10
#: Whoever decides which entitlement a Track gets holds this lock until it is committed, so two copies cannot each get one.
LOCK = 0x6E65776D
#: Seconds that an approval or a log build waits for it; the next log build tries again.
PATIENCE = 10
Origin = NewMusicTrack.Origin


class Refused(Exception):
    """The reason, for the operator."""


def identity(artist, title) -> str:
    """The same for the same recording name, whatever its case and spacing."""
    return hashlib.sha256("\n".join(" ".join((text or "").split()).casefold() for text in (artist, title)).encode()).hexdigest()


# --------------------------------------------------------------------------- what new music has had

@dataclass
class Exposure:
    """What one entitlement has had: the scheduler and the reports both count with this."""
    started_at: object
    ended_at: object = None
    first_play: object = None
    spins: int = 0                                      # within the target period
    plays: int = 0                                      # in all since it became new
    upcoming: list = field(default_factory=list)        # times in approved logs that can still air

    def add(self, first, spins, plays):
        if plays:
            self.first_play = min(filter(None, (self.first_play, first)))
            self.spins, self.plays = self.spins + spins, self.plays + plays


def records(since, **only) -> list:
    """The records of new music that began after ``since``, also of deleted Tracks; enrolled ones first, then the oldest."""
    rows = list(NewMusicTrack.objects.filter(started_at__gt=since, **only).exclude(origin=Origin.KNOWN).order_by("pk").values(
        "track_id", "entitlement", "started_at", "ended_at", "origin", "earlier_plays"))
    return sorted(rows, key=lambda row: row["origin"] != Origin.ENROLLED)


def exposure(rows, now, target_days, building=None) -> dict:
    """``{entitlement: Exposure}`` for these records. Plays come from the play records only."""
    found, of = {}, {}
    for row in rows:
        mine = found.setdefault(row["entitlement"], Exposure(row["started_at"], row["ended_at"]))
        last = row["started_at"] + timedelta(days=target_days)
        mine.add(min(row["earlier_plays"], default=None), sum(when <= last for when in row["earlier_plays"]), len(row["earlier_plays"]))
        if row["track_id"] is not None:
            of[row["track_id"]] = mine
    began = F("track__new_music__started_at")
    for track, first, spins, plays in (
            PlayEvent.objects.filter(track_id__in=list(of), started_at__gte=began, started_at__lte=now).order_by().values_list("track_id")
            .annotate(first=Min("started_at"), within=Count("pk", filter=Q(started_at__lte=began + timedelta(days=target_days))),
                      every=Count("pk"))):
        of[track].add(first, spins, plays)
    for track, when in _coming(now, building).filter(track_id__in=list(of)).order_by().values_list("track_id", "scheduled_time"):
        of[track].upcoming.append(when)
    return found


def approved(building=None):
    """The items of approved logs, without the log that is being replaced."""
    items = LogItem.objects.filter(playlist_log__status="approved")
    return items if building is None else items.exclude(playlist_log__date=building[0], playlist_log__hour=building[1])


def loadable(items):
    """Without the items that the engine will refuse, because their Track is on hold. It asks when a deck takes the item, so one that
    was taken before the hold, or has aired, stays. Ready to Air is not asked: an approved item airs without it."""
    from library.services import media_holds
    return items.filter(Q(played_at__isnull=False) | Q(playback_claimed_at__isnull=False)
                        | ~Exists(media_holds.current(items.db).filter(track_id=OuterRef("track_id"))))


def _coming(now, building):
    """What can still air: not aired, not missed, not on hold, not passed over by something later in its log, not given up by a deck."""
    later = LogItem.objects.filter(playlist_log_id=OuterRef("playlist_log_id"), position__gt=OuterRef("position"), played_at__isnull=False)
    since = now - timedelta(minutes=LATE_MINUTES)
    return loadable(approved(building)).filter(played_at__isnull=True, scheduled_time__gte=since).filter(
        Q(playback_claimed_at__isnull=True) | Q(playback_claimed_at__gte=since)).exclude(Exists(later))


def categories(track_ids) -> dict:
    """``{Track id: its categories}``, the primary one first. All count alike, as for the scheduler."""
    ids, found = list(track_ids), {}
    for track, category in Track.objects.filter(pk__in=ids, category__isnull=False).values_list("pk", "category_id"):
        found[track] = [category]
    for track, category in (Track.additional_categories.through.objects.filter(track_id__in=ids).order_by("category_id")
                            .values_list("track_id", "category_id")):
        if category not in found.setdefault(track, []):
            found[track].append(category)
    return found


def usable(track_ids) -> set:
    """Those that may be on the air at all: Ready to Air, and not on hold."""
    from library.services import media_holds
    return set(media_holds.without_held(Track.objects.filter(pk__in=list(track_ids), ready2air=True)).values_list("pk", flat=True))


# --------------------------------------------------------------------------- the first approval

def ready(track_ids) -> None:
    """These Tracks were just switched to Ready to Air: once that is committed, begin the window of each that never was. An error
    does not touch the approval; ``sweep`` finds the Track again before the next log is built."""
    ids = list(track_ids)
    if ids:
        transaction.on_commit(lambda: _quietly(lambda: register(ids, patience=PATIENCE)), robust=True)


def sweep() -> int:
    """Begin the window of every approved Track without a record: whatever wrote Ready to Air directly to the database."""
    return register(None, patience=PATIENCE)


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


def _lock(seconds=None):
    """``seconds``: give up after so long, with an error. A log build must not wait for somebody else without end."""
    with connection.cursor() as cursor:
        if seconds:
            cursor.execute("SELECT set_config('lock_timeout', %s, true)", [f"{seconds}s"])
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK])
        if seconds:
            cursor.execute("SET LOCAL lock_timeout TO DEFAULT")


def register(ids, now=None, patience=None) -> int:
    """Begin the windows of these approved Tracks (None: of all) that have no record. One that somebody else has locked is left
    for the next log build: waiting for it while holding the lock could block a split or a conversion for good."""
    now, done = now or timezone.now(), 0
    if not _waiting(ids).exists():
        return 0
    with transaction.atomic():
        _lock(patience)
        while rows := list(_waiting(ids).select_for_update(skip_locked=True, no_key=True, of=("self",)).order_by("pk")
                           .values("pk", "title", "artist__name")[:BATCH]):
            done += len(NewMusicTrack.objects.bulk_create(_records(rows, now), ignore_conflicts=True))
            if len(rows) < BATCH:
                break
    return done


def _earlier(wanted, titles) -> dict:
    """``{identity: record}`` of the recordings that are known by name: from when they became new, from their deletion, or from
    their Track as it is called now. Of several, the one that is or was new, and the latest."""
    found = {}
    records = [(record, record.identities) for record in NewMusicTrack.objects.filter(identities__overlap=list(wanted))]
    records += [(record, [identity(record.track.artist.name, record.track.title)]) for record in
                NewMusicTrack.objects.select_related("track__artist").annotate(low=Lower(Trim("track__title"))).filter(low__in=titles)]
    for record, names in sorted(records, key=lambda pair: (pair[0].origin != Origin.KNOWN, pair[0].started_at, pair[0].pk)):
        found.update(dict.fromkeys(wanted.intersection(names), record))
    return found


def _records(rows, now) -> list:
    """A record for each Track; one that the station already knew under the same artist and title is not new again."""
    names = {row["pk"]: identity(row["artist__name"], row["title"]) for row in rows}
    titles = {(row["title"] or "").strip().lower() for row in rows}
    ids, earlier = set(names), _earlier(set(names.values()), titles)
    # A Track of the same name without a record was here before the installation, or is not approved yet.
    since = RotationPolicy.objects.values_list("baseline_at", flat=True).get(pk=1)
    known = {identity(artist, title) for artist, title in
             Track.objects.annotate(low=Lower(Trim("title"))).filter(low__in=titles, created_at__lt=since)
             .values_list("artist__name", "title")}
    known |= {identity(artist, title) for artist, title, track_id in
              PlayEvent.objects.annotate(low=Lower(Trim("track_title"))).filter(low__in=titles)
              .order_by().values_list("track_artist", "track_title", "track_id").distinct() if track_id not in ids}
    records = []
    for row in rows:
        name = names[row["pk"]]
        record = NewMusicTrack(track_id=row["pk"], identities=[name], title=row["title"], artist=row["artist__name"] or "",
                               started_at=now, origin=Origin.APPROVED)
        if (before := earlier.get(name)) is not None:
            _join(record, before)
        elif name in known:
            record.origin = Origin.KNOWN
        earlier.setdefault(name, record)
        records.append(record)
    return records


def _join(record, other) -> None:
    record.entitlement, record.started_at, record.ended_at = other.entitlement, other.started_at, other.ended_at
    record.origin = Origin.KNOWN if other.origin == Origin.KNOWN else Origin.CONTINUED


def follow(original_id, new_ids) -> None:
    """New Tracks made from an existing one (a split, a conversion) share its entitlement: a split does not make two of it. Call it
    while the original is still as approved as it was."""
    _lock()
    register([original_id])
    record = NewMusicTrack.objects.filter(track_id=original_id).first()
    if record is None:
        original = Track.objects.filter(pk=original_id).values("created_at", "ready2air").first()
        since = RotationPolicy.objects.filter(pk=1).values_list("baseline_at", flat=True).first()
        if original and since and original["created_at"] >= since and not original["ready2air"]:
            return                                        # never approved, so there is nothing to share yet
        record = NewMusicTrack(started_at=timezone.now(), origin=Origin.KNOWN)
    for track in Track.objects.select_related("artist").filter(pk__in=[pk for pk in new_ids if pk != original_id]):
        made = NewMusicTrack(track=track, identities=[identity(track.artist.name, track.title)], title=track.title, artist=track.artist.name)
        _join(made, record)
        NewMusicTrack.objects.filter(track=track).delete()
        made.save()


def remember(sender, instance, **kwargs) -> None:
    """Before a Track is deleted: its plays lose their Track then, so they are written into its record, with its present name."""
    record = NewMusicTrack.objects.select_for_update().filter(track_id=instance.pk).first()
    if record is not None:
        name = Track.objects.filter(pk=instance.pk).values_list("artist__name", "title").first()
        if name and (now_called := identity(*name)) not in record.identities:
            record.identities = [*record.identities, now_called]
        record.earlier_plays = [*record.earlier_plays, *_plays(record)]
        record.save(update_fields=["identities", "earlier_plays"])


def _plays(record) -> list:
    if record.origin == Origin.KNOWN or record.track_id is None:
        return []
    return list(PlayEvent.objects.filter(track_id=record.track_id, started_at__gte=record.started_at).order_by("started_at")
                .values_list("started_at", flat=True))


# --------------------------------------------------------------------------- an operator's decision

def _chosen(track_ids):
    ids = {pk for pk in track_ids or () if isinstance(pk, int) and not isinstance(pk, bool)}
    if not ids:
        raise Refused("No Tracks are selected.")
    if len(ids) > MAX_ENROLL:
        raise Refused(f"{len(ids)} Tracks are selected; at most {MAX_ENROLL} can be changed at once.")
    return ids


def enroll(track_ids, *, user, now=None) -> dict:
    """Begin a window now for existing Tracks, one for each recording. One that is not approved is left out: its own first approval
    begins it. Copies of an enrolled Track that are still new go with it, so that it is not promoted twice; what it had until now stays
    with the other parts of a split."""
    now, ids = now or timezone.now(), _chosen(track_ids)
    with transaction.atomic():
        # The Tracks before the lock, like a split, which has its Track when it comes to ``follow``.
        tracks = list(Track.objects.select_related("artist").select_for_update(no_key=True, of=("self",))
                      .filter(pk__in=ids, ready2air=True).order_by("pk"))
        _lock()
        names = {track.pk: identity(track.artist.name, track.title) for track in tracks}
        given = {name: uuid.uuid4() for name in names.values()}
        copies = {record.pk: (record, name) for name, record in (
            (name, record) for record in NewMusicTrack.objects.filter(identities__overlap=list(given), track__isnull=False, ended_at__isnull=True)
            .exclude(origin=Origin.KNOWN).exclude(track_id__in=names) for name in record.identities if name in given)}
        leaving = [*NewMusicTrack.objects.filter(track_id__in=names), *(record for record, _ in copies.values())]
        for record in leaving:
            _leave(record, [other.pk for other in leaving])
        for track in tracks:
            NewMusicTrack.objects.update_or_create(track=track, defaults={
                "identities": [names[track.pk]], "title": track.title, "artist": track.artist.name, "entitlement": given[names[track.pk]],
                "started_at": now, "ended_at": None, "origin": Origin.ENROLLED, "earlier_plays": [],
                "changed_by_name": user.get_username()})
        for record, name in copies.values():
            NewMusicTrack.objects.filter(pk=record.pk).update(entitlement=given[name], started_at=now, origin=Origin.CONTINUED, earlier_plays=[])
        _audit("enrolled", [track.pk for track in tracks], user)
    return {"changed": len(tracks), "skipped": len(ids) - len(tracks)}


def _leave(record, leaving) -> None:
    """The plays of a Track that gets another entitlement stay with those it shared this one with."""
    heir = NewMusicTrack.objects.select_for_update().filter(entitlement=record.entitlement).exclude(pk__in=leaving).order_by("pk").first()
    if heir is not None and (plays := [*record.earlier_plays, *_plays(record)]):
        NewMusicTrack.objects.filter(pk=heir.pk).update(earlier_plays=[*heir.earlier_plays, *plays])


def end(track_ids, *, user, now=None) -> dict:
    """End the promotion of these Tracks now, with that of their copies and parts. They stay in normal rotation."""
    now, ids = now or timezone.now(), _chosen(track_ids)
    with transaction.atomic():
        _lock()
        rows = NewMusicTrack.objects.filter(ended_at__isnull=True).exclude(origin=Origin.KNOWN)
        chosen = dict(rows.filter(track_id__in=ids).values_list("track_id", "entitlement"))
        rows.filter(entitlement__in=set(chosen.values())).update(ended_at=now, changed_by_name=user.get_username())
        _audit("ended", sorted(chosen), user)
    return {"changed": len(chosen), "skipped": len(ids) - len(chosen)}


def _audit(action, ids, user):
    from monitoring.models import emit_event
    if ids:
        transaction.on_commit(lambda: emit_event(
            category="library", level="info", title=f"New-music promotion {action} by an operator",
            detail={"action": action, "count": len(ids), "track_ids": ids[:100], "user": user.get_username()}))
