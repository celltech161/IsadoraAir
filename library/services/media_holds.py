"""Whether an operator holds a Track (docs/MEDIA_REVIEW.md, "What a hold does"): the only place that decides it.

A hold is the Track's current ``MediaReview`` with the decision ``held``. Only an operator opens or ends one. It keeps the
Track from being chosen, inserted or loaded, and Ready to Air from being switched on; it never reaches a deck that has
already loaded the Track. The binding check is the engine's, in the transaction in which it claims an occurrence for a deck
(``PlaybackEngine._claim_playback_occurrence``). Every other use only avoids choosing what would be refused there.

Technical findings play no part here."""
from __future__ import annotations

from django.db.models import Exists, OuterRef

#: The engine's reason for passing over an occurrence. ``hour_refill_causality.skip_reason_code`` knows it.
REASON = "the Track is on hold for repair or replacement"
#: What an operator is told who wants to put such a Track on air.
REFUSAL = "This Track is on hold for repair or replacement. Release the hold in Media review first."


def current(using=None):
    from library.models import MediaReview

    return MediaReview.objects.using(using).filter(current=True, decision=MediaReview.Decision.HELD)


def held_among(track_ids, using=None) -> set:
    """Those of these Tracks that are held now. One indexed query; none if there is nothing to ask."""
    ids = {pk for pk in track_ids if pk is not None}
    return set(current(using).filter(track_id__in=ids).values_list("track_id", flat=True)) if ids else set()


def is_held(track_id, using=None) -> bool:
    return bool(held_among([track_id], using))


def is_held_file(path) -> bool:
    """For audio that is played by its path (sound effects carts)."""
    return bool(path) and current().filter(track__filepath=str(path)).exists()


def without_held(tracks):
    """A Track queryset without the held ones."""
    return tracks.filter(~Exists(current(tracks.db).filter(track_id=OuterRef("pk"))))


def with_marks(items):
    """A LogItem queryset whose rows carry ``media_hold``: whether their Track is held. No query of its own."""
    return items.annotate(media_hold=Exists(current(items.db).filter(track_id=OuterRef("track_id"))))


def keep_unapproved(track_id, using=None) -> bool:
    """After a write that may have switched Ready to Air on, in the same transaction: a held Track stays off, whoever wrote
    it. The write has the Track's row lock, which a decision takes too, so either sees the other. True if it was held."""
    from library.models import Track

    if not is_held(track_id, using):
        return False
    Track._base_manager.using(using).filter(pk=track_id).update(ready2air=False)
    return True


def lock_for_approval(tracks) -> tuple[set, set]:
    """Before a write to a set of Tracks that may switch Ready to Air on, in the same transaction: lock exactly those rows, in
    the order of their keys, then read which of them are held. ``(ids, held)``. A decision takes the same lock, so none about
    these Tracks can be made until the write is committed, and one that was just being made is seen. No other Track is
    locked or read."""
    from library.models import Track

    rows = Track._base_manager.using(tracks.db).filter(pk__in=tracks.order_by().values("pk"))
    ids = set(rows.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))
    return ids, set(current(tracks.db).filter(track_id__in=ids).values_list("track_id", flat=True)) if ids else set()
