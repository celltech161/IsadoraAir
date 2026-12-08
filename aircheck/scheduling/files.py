"""Recording History file identity and durable deletion (2.1-B Release D corrections, D5.1-D5.4).

Every file action is bound to the recording's durable publication identity -- the ``inode``, ``bytes`` and
``sha256`` the recorder verified when it published the file -- never to whatever is now at the pathname.

* **Verification** (``open_verified``). The file is opened without following a final symlink, its inode and
  size are compared with the publication, and its content is hashed against the publication's digest from
  that open descriptor, which is then the one served or inspected. A write during hashing changes the
  file's mtime/ctime and is refused. The result is the file's *witness*: device, inode, size, mtime, ctime
  and type (``library.services.track_deletion.source_witness``). Hashing is bounded
  (``VERIFY_SECONDS``) and takes no database lock; a process-local cache keyed by the witness and the digest
  avoids re-hashing an unchanged long recording on every request (any write changes the ctime, so a cached
  entry never vouches for different bytes).
* **Deletion** is two durable phases. Phase 1, holding the recorder's write authority and the leg's row
  lock, re-reads everything, compares the file with the witness verified moments earlier, locks the linked
  Track, applies the Library's playout and subsystem protections under that lock
  (``library_duplicate_resolution.deletion_blockers``) and deletes the Track in the same transaction,
  writing the leg's deletion marker with the witness and an operation id. Phase 2 removes the source: each
  step holds the path's registration lock and the leg's row lock, compares the file with the marker's
  witness (``track_deletion.locked_source_removal``), records ``unlink_authorized`` before the unlink and
  the result in the transaction that unlinks. An interruption anywhere leaves a marker a retry finishes
  against the original witness; a retry never removes a different file.

Marker (``publication["deletion"]``): ``op``, ``at``, ``by``, ``library_track_id``, ``track_deleted``,
``witness``, ``sha256``, ``file`` (``pending`` | ``unlinking`` | ``removed`` | ``absent`` | ``retained`` |
``failed``), ``cleanup`` (the detailed decision), ``unlink_authorized``, ``completed_at``. A marker means
the operator deleted the recording: nothing registers it again (History, Admin, the recorder's worker),
even if its original file reappears at the pathname.
"""
import hashlib
import logging
import os
import stat
import threading
import time
import uuid
from collections import OrderedDict

from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.db.models import Q
from django.utils import timezone

from aircheck.manual.finalize import stat_key

log = logging.getLogger(__name__)

#: Longest a request spends hashing one publication before it refuses (the file is not served or deleted).
VERIFY_SECONDS = 15
_BLOCK = 1 << 20
_CACHE_SIZE = 64
_cache = OrderedDict()
_cache_lock = threading.Lock()

IN_PROGRESS = ("pending", "unlinking")
#: Cleanup decisions a later attempt may change; the rest are final refusals.
RETRYABLE = frozenset({"retained_busy", "retained_recent", "retained_unverified", "failed"})
FINISHED = ("removed", "absent")


class Unavailable(Exception):
    """The publication cannot be used; ``availability`` is file_availability's vocabulary."""

    def __init__(self, availability, message):
        super().__init__(message)
        self.availability, self.message = availability, message


MESSAGES = {
    "missing": "The file is no longer available.",
    "replaced": "A different file now has this name; nothing was changed.",
    "deleted": "This file was deleted.",
    "busy": "The file could not be verified in time. Try again.",
    "unknown": "The file's identity could not be verified; nothing was changed.",
}


def _refuse(availability):
    raise Unavailable(availability, MESSAGES[availability])


def publication_path(leg):
    from aircheck.scheduling.views import leg_path

    return leg_path(leg)


def identity(leg):
    """(path, inode, bytes, sha256) of a published leg, or Unavailable."""
    publication = leg.publication or {}
    if leg.state != "published":
        _refuse("unknown")
    if publication.get("deletion"):
        _refuse("deleted")
    path = publication_path(leg)
    inode, size, digest = publication.get("inode"), publication.get("bytes"), publication.get("sha256")
    if (path is None or type(inode) is not int or type(size) is not int or not isinstance(digest, str)
            or len(digest) != 64):
        _refuse("unknown")
    return path, inode, size, digest


def _digest(fd, size, deadline):
    sha = hashlib.sha256()
    remaining = size
    offset = 0
    while remaining > 0:
        block = os.pread(fd, min(_BLOCK, remaining), offset)
        if not block:
            break
        sha.update(block)
        offset += len(block)
        remaining -= len(block)
        if time.monotonic() > deadline:
            return None
    if os.pread(fd, 1, offset):
        return ""                                   # longer than its size: not the publication
    return sha.hexdigest()


def _remember(key):
    with _cache_lock:
        _cache[key] = True
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)


def _known(key):
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return True
    return False


def open_verified(leg, *, seconds=None):
    """(fd, witness) of the leg's publication, verified against its durable identity; the caller closes fd.

    Raises Unavailable: ``deleted`` (intentionally deleted), ``missing``, ``replaced`` (another entry, an
    in-place rewrite, or content that is not the publication's), ``busy`` (verification exceeded its bound)
    or ``unknown``."""
    path, inode, size, digest = identity(leg)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        _refuse("missing")
    except OSError as exc:
        import errno

        _refuse("replaced" if exc.errno == errno.ELOOP else "unknown")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_ino != inode or info.st_size != size:
            _refuse("replaced")
        witness = stat_key(info)
        key = witness + (digest,)
        if not _known(key):
            found = _digest(fd, size, time.monotonic() + (VERIFY_SECONDS if seconds is None else seconds))
            if found is None:
                _refuse("busy")
            if found != digest or stat_key(os.fstat(fd)) != witness:
                _refuse("replaced")
            _remember(key)
        elif stat_key(os.fstat(fd)) != witness:
            _refuse("replaced")
        return fd, list(witness)
    except BaseException:
        os.close(fd)
        raise


def record_verification(snapshot, witness):
    """Remember one explicitly verified publication for all History workers."""
    from aircheck.manual.authority import write_authority
    from aircheck.models import ManualRecordingLeg
    from aircheck.scheduling.views import _locked_leg
    from library.services.track_deletion import source_witness

    with write_authority(durable=False):
        leg = _locked_leg(snapshot.pk)
        try:
            path = identity(leg)[0]
            unchanged = identity(snapshot) == identity(leg) and source_witness(path) == tuple(witness)
        except (Unavailable, OSError):
            unchanged = False
        if not unchanged or leg.claim is not None:
            raise Refused(409, "The publication changed or is still being finalized. Refresh and try again.")
        if (leg.publication or {}).get("file_witness") != witness:
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication=dict(leg.publication, file_witness=witness))


# --------------------------------------------------------------------------- recovered-file review (D5.4)
def reviewed(leg):
    """True when an operator reviewed exactly this recovered publication (a non-recovered one needs none)."""
    if not leg.recovered:
        return True
    publication = leg.publication or {}
    review = publication.get("review") or {}
    return bool(publication.get("sha256")) and (review.get("sha256"), review.get("inode"), review.get("name")) == (
        publication.get("sha256"), publication.get("inode"), publication.get("name"))


def review_record(leg, by):
    publication = leg.publication or {}
    return {"at": timezone.now().isoformat(), "by": by, "sha256": publication.get("sha256"),
            "inode": publication.get("inode"), "name": publication.get("name")}


# --------------------------------------------------------------------------- deletion (D5.1-D5.3)
class Refused(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


def resumable(marker):
    return bool(marker) and (marker.get("file") in IN_PROGRESS or marker.get("file") == "failed" or (
        marker.get("file") == "retained" and marker.get("cleanup") in RETRYABLE))


def _protected_reason(exc):
    from library.models import PlaylistItem, RotationSlot

    rotations, playlists, other = set(), set(), {}
    for item in exc.protected_objects:
        if isinstance(item, RotationSlot):
            if item.rotation_id:
                rotations.add(item.rotation.name)
        elif isinstance(item, PlaylistItem):
            if item.playlist_id:
                playlists.add(item.playlist.name)
        else:
            other[type(item).__name__] = other.get(type(item).__name__, 0) + 1
    parts = []
    for kind, names in (("rotation", rotations), ("playlist", playlists)):
        if names:
            parts.append((kind if len(names) == 1 else kind + "s") + " " + ", ".join(f"'{n}'" for n in sorted(names)))
    parts.extend(f"{count} {kind}" for kind, count in other.items())
    return f"still referenced by {', '.join(parts)} -- remove from those first"


def _nowait(query, *, first=False):
    try:
        locked = query.select_for_update(nowait=True, of=("self",))
        return locked.first() if first else list(locked)
    except OperationalError as exc:
        cause = exc.__cause__
        if (getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)) != "55P03":
            raise
        raise Refused(409, "Playout or another Library operation is using this entry. Try again.") from exc


def _lock_playout_references(track):
    from library.models import LogItem
    from library.services.library_duplicate_resolution import CLAIM_WINDOW

    rows = LogItem.objects.filter(track_id=track.pk).order_by("pk")
    _nowait(rows.values_list("pk", flat=True))
    recent = timezone.now() - CLAIM_WINDOW
    if rows.filter(Q(playback_claimed_at__gte=recent) | Q(playback_reclaimed_at__gte=recent)).exists():
        raise Refused(409, "Playout has recently claimed this Library entry. Try again later.")


def begin(pk, body, user):
    """Phase 1. Returns the operation id; raises Refused."""
    from django.db.models.deletion import ProtectedError

    from aircheck.manual.authority import write_authority
    from aircheck.models import ManualRecordingLeg
    from aircheck.scheduling.views import _check_settled, _locked_leg
    from library.models import Track
    from library.services.library_duplicate_resolution import deletion_blockers
    from library.services.track_deletion import delete_track, source_witness

    # Verified before any lock: hashing a long recording never holds the recorder's authority.
    try:
        snapshot = ManualRecordingLeg.objects.select_related("recording").get(pk=pk)
    except (ManualRecordingLeg.DoesNotExist, ValidationError, ValueError, TypeError):
        raise Refused(404, "No such recorded file.")
    _check_settled(snapshot, body, will_verify=True)
    try:
        fd, witness = open_verified(snapshot)
    except Unavailable as problem:
        raise Refused(503 if problem.availability == "busy" else 409, problem.message,
                      availability=problem.availability)
    try:
        shared = os.fstat(fd).st_nlink != 1
    finally:
        os.close(fd)
    if shared:
        raise Refused(409, "This recording's file has another name (a shared physical file); nothing was deleted. "
                           "Resolve it in the Library first.", file="retained", cleanup="retained_shared")
    path = publication_path(snapshot)
    op = str(uuid.uuid4())
    with write_authority(durable=False):
        leg = _locked_leg(pk)
        _check_settled(leg, body, will_verify=True)
        publication = dict(leg.publication or {})
        if (publication.get("sha256"), publication.get("inode"), publication.get("bytes"), publication_path(leg)) != (
                snapshot.publication.get("sha256"), snapshot.publication.get("inode"),
                snapshot.publication.get("bytes"), path):
            raise Refused(409, "This file changed since the page was loaded. Refresh and try again.")
        if not publication.get("cleanup_complete"):
            raise Refused(409, "The recorder is still finalizing this file.")
        if leg.library_state == "pending":
            raise Refused(409, "Library registration is in progress. Try again when it finishes.")
        try:
            current = source_witness(path)
        except OSError:
            current = "unavailable"
        if current is None or list(current) != witness:
            raise Refused(409, "The file changed while it was being checked; nothing was changed. Try again.")
        track = None
        if leg.library_track_id:
            track = _nowait(Track.objects.filter(pk=leg.library_track_id), first=True)
        # The page names the Library entry it showed; a different (or newly created) one is never deleted.
        if (body.get("library_track") or None) != (track.pk if track is not None else None):
            raise Refused(409, "The Library entry changed since the page was loaded. Refresh and try again.")
        if track is not None and track.filepath != path:
            raise Refused(409, "The linked Library entry points at a different file. "
                               "Nothing was deleted; resolve it in the Library first.")
        other = Track.objects.filter(filepath=path).exclude(pk=track.pk if track is not None else None).first()
        if other is not None:
            raise Refused(409, f"Library entry #{other.pk}, which is not this recording's, uses this file; "
                               "nothing was deleted.", file="retained", cleanup="retained_live_owner")
        track_id = track.pk if track is not None else None      # Django clears pk on delete
        if track is not None:
            blockers = deletion_blockers(track)
            if blockers:
                raise Refused(409, "Not deleted. The Library entry is protected: " + "; ".join(blockers) + ".",
                              blockers=blockers)
            # The Track lock excludes new references. Lock and recheck existing references after the
            # preliminary checks so deletion cannot race the engine's claim on one of those rows.
            _lock_playout_references(track)
            try:
                delete_track(track, remove_source=False)
            except ProtectedError as exc:
                raise Refused(409, f"Not deleted: the Library entry is {_protected_reason(exc)}.")
        publication["deletion"] = {
            "op": op, "at": timezone.now().isoformat(), "by": user.get_username(),
            "library_track_id": track_id, "track_deleted": track_id is not None,
            "witness": witness, "sha256": publication.get("sha256"), "file": "pending", "cleanup": "pending",
            "unlink_authorized": False}
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication=publication)
    return op


def _final(marker, decision):
    """The marker after a terminal cleanup decision, or None when the operation changed nothing at all."""
    if decision in ("removed", "missing"):
        file = "removed" if decision == "removed" or marker.get("unlink_authorized") else "absent"
        detail = decision if decision == "removed" else (
            "removed_unconfirmed" if marker.get("unlink_authorized") else "source_absent")
    elif decision == "failed":
        file, detail = "failed", "failed"
    else:
        file, detail = "retained", decision
    if file in ("retained", "failed") and not (marker.get("track_deleted") or marker.get("unlink_authorized")):
        return None
    updated = dict(marker, file=file, cleanup=detail, completed_at=timezone.now().isoformat())
    if marker.get("unlink_authorized") and decision != "removed":
        updated["original_unlink_uncertain"] = True
    else:
        updated.pop("original_unlink_uncertain", None)
    return updated


def _step(pk, op, perform):
    """One locked cleanup step. Returns (marker after the step, decision)."""
    from aircheck.manual.authority import write_authority
    from aircheck.models import ManualRecordingLeg
    from aircheck.scheduling.views import _locked_leg
    from library.services import source_paths, track_deletion

    leg = ManualRecordingLeg.objects.select_related("recording").get(pk=pk)
    marker = (leg.publication or {}).get("deletion") or {}
    path = publication_path(leg)
    if marker.get("op") != op or not resumable(marker) or path is None:
        return marker, None
    with transaction.atomic():
        source_paths.acquire(path, "default", timeout_ms=source_paths.CLEANUP_LOCK_TIMEOUT_MS)
        with write_authority(durable=False):
            leg = _locked_leg(pk)
            publication = dict(leg.publication or {})
            marker = dict(publication.get("deletion") or {})
            if marker.get("op") != op or not resumable(marker):
                return marker, None
            unlink = perform and marker.get("unlink_authorized")
            decision = track_deletion.locked_source_removal(path, marker.get("witness"), perform=unlink)
            if decision == "eligible":
                marker.update(file="unlinking", cleanup="unlink_authorized", unlink_authorized=True,
                              attempt_at=timezone.now().isoformat())
                updated = marker
            else:
                updated = _final(marker, decision)
            if updated is None:
                publication.pop("deletion", None)
            else:
                publication["deletion"] = updated
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication=publication)
            return (updated if updated is not None else dict(marker, file="retained", cleanup=decision,
                                                             cleared=True)), decision


def finish(pk, op):
    """Phase 2: remove the source bound to the marker's witness. Returns the marker (or a cleared view)."""
    from aircheck.manual.authority import write_authority
    from aircheck.models import ManualRecordingLeg
    from aircheck.scheduling.views import _locked_leg

    marker, decision = None, None
    for perform in (False, True):
        try:
            marker, decision = _step(pk, op, perform)
        except OperationalError:
            # A lock was busy (a registration or cleanup of the path in flight): keep the file, record why.
            # Once an unlink was authorized the marker stays in progress: only a retry may conclude it.
            with write_authority(durable=False):
                leg = _locked_leg(pk)
                publication = dict(leg.publication or {})
                current = dict(publication.get("deletion") or {})
                if current.get("op") != op or not resumable(current) or current.get("unlink_authorized"):
                    return dict(current, busy=True)
                updated = _final(current, "retained_busy")
                if updated is None:
                    publication.pop("deletion", None)
                else:
                    publication["deletion"] = updated
                ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication=publication)
                return updated or dict(current, file="retained", cleanup="retained_busy", cleared=True)
        if decision != "eligible":
            return marker
    return marker
