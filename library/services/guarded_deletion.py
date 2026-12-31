"""Deleting a Track because an operator asked: the one set of checks and the one locked transaction for it.

Used by the Library's Delete, Track Detail's Delete Track, the damaged-track bulk delete, Django Admin and
``find_orphaned_tracks``. It adds no rule of its own:
the protections are duplicate resolution's (``deletion_blockers``, playlist and rotation references, the lock budget) and the
deletion and file cleanup are ``track_deletion.delete_track``.
"""
from __future__ import annotations

from django.core import signing
from django.db import OperationalError, connection, transaction
from django.db.models.deletion import ProtectedError

from library.models import FXCart, MediaRemediation, Track
from library.services import audio_identity, media_review
from library.services.library_duplicate_resolution import (CLEANUP_LOCK_TIMEOUT_SECONDS, _LockBudget, _references,
                                                           deletion_blockers)
from library.services.track_deletion import delete_track

#: Tracks one Library deletion may name.
SELECTION_MAX = 2000
SALT = "library.track-delete"
TOKEN_SECONDS = 3600
CHANGED = "its file changed since you were shown it; look again before deleting"
BUSY = "it is in use by another operation; try again"


class Refused(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def revision(track) -> str:
    """Names exactly the file a Track has now; empty when there is none. The same token Track Detail plays audio under."""
    return media_review.revision_token(audio_identity.stat_source(track.filepath)) if track.filepath else ""


def repair_reason(track_id) -> str:
    if MediaRemediation.objects.filter(track_id=track_id, state__in=MediaRemediation.OPEN).exists():
        return "a repair or replacement of it is in progress"
    return ""


def blockers(track, *, ownership=True) -> list:
    """Everything that uses ``track`` and so keeps it from being deleted now. Decides only for a caller holding its row
    lock (see ``delete``); without one it is a preview.

    ``ownership=False`` is for an operator deleting a Track on purpose: spoken projections and Active Messages publications
    expect that and account for it (docs/SPOKEN_CONTENT.md, docs/ACTIVE_MESSAGES.md), so only what is *using* the Track
    counts."""
    reasons = []
    references = _references(track.pk)
    for kind, label in (("playlists", "playlist"), ("rotations", "fixed rotation slot in")):
        if references[kind]:
            reasons.append(f"it is in the {label} {', '.join(repr(name) for name in references[kind])}")
    reasons.extend(deletion_blockers(track, ownership=ownership))
    if track.filepath and FXCart.objects.filter(filepath=track.filepath).exists():
        reasons.append("a sound effects cart plays this file")
    return reasons


def delete(track_id, *, check, deleted=None, user=None, on_done=None, remove_source=True):
    """One transaction: lock the row, ask ``check(track)`` what stands in the way, and delete only if nothing does.

    Returns ``(cleanup, reasons)``: ``cleanup`` is None when nothing was deleted, and is final (the file has been dealt
    with) once this has returned outside any other transaction; inside one, ``on_done(cleanup)`` is told when it is.
    ``deleted(track_id)`` runs inside the transaction."""
    # The budget covers what can wait for a lock: the row and the deletion. Not the checks in between, one of which streams
    # from a server-side cursor that the wrapper's extra statement cannot share.
    budget = _LockBudget(CLEANUP_LOCK_TIMEOUT_SECONDS)
    try:
        with transaction.atomic():
            with connection.execute_wrapper(budget):
                track = Track.objects.select_for_update().filter(pk=track_id).first()
            if track is None:
                return None, ["the Track no longer exists"]
            if reasons := check(track):
                return None, list(reasons)
            with connection.execute_wrapper(budget):
                cleanup = delete_track(track, remove_source=remove_source, cleanup_lock_timeout=CLEANUP_LOCK_TIMEOUT_SECONDS,
                                       requested_by=getattr(user, "username", ""), on_done=on_done)
            if deleted is not None:
                deleted(track_id)
    except ProtectedError:
        return None, ["something else still refers to it"]
    except OperationalError:
        if not connection.is_usable():
            raise
        return None, [BUSY]
    return cleanup, []


def operator_check(seen=None):
    """``check`` for an operator's deletion from the Library. ``seen``: the revision the operator was shown."""
    def check(track):
        reasons = [reason for reason in (repair_reason(track.pk),) if reason]
        if seen is not None and revision(track) != seen:
            reasons.append(CHANGED)
        return reasons + blockers(track, ownership=False)
    return check


def preview(ids, user) -> dict:
    """What deleting these Tracks would do, and a signature of what was seen for those that can be deleted. Changes
    nothing."""
    if not isinstance(ids, list) or not all(type(value) is int and value > 0 for value in ids):
        raise Refused("Invalid selection.")
    ids = list(dict.fromkeys(ids))
    if len(ids) > SELECTION_MAX:
        raise Refused(f"Delete at most {SELECTION_MAX} Tracks at a time.")
    found = Track.objects.select_related("artist").in_bulk(ids)
    rows, seen = [], []
    for track_id in ids:
        track = found.get(track_id)
        if track is None:
            rows.append({"id": track_id, "title": "", "artist": "", "reasons": ["the Track no longer exists"]})
            continue
        shown = revision(track)
        reasons = operator_check()(track)
        rows.append({"id": track_id, "title": track.title, "artist": track.artist.name if track.artist_id else "",
                     "reasons": reasons})
        if not reasons:
            seen.append([track_id, shown])
    return {"rows": rows, "token": signing.dumps([user.pk, seen], salt=SALT, compress=True) if seen else ""}


def signed(token, user) -> list:
    """``[[track id, revision], ...]`` as ``preview`` signed it for this operator."""
    try:
        operator, seen = signing.loads(token, salt=SALT, max_age=TOKEN_SECONDS)
    except (signing.BadSignature, TypeError, ValueError):
        raise Refused("The preview has expired or is not valid. Select the Tracks and delete again.", 409)
    if operator != user.pk:
        raise Refused("The preview was made for another operator.", 409)
    return seen
