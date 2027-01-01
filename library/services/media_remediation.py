"""Repair or replace the audio file of an existing Track, step by step and only when an operator says so (docs/MEDIA_REPAIR.md).

    prepare a private candidate -> verify it -> an operator looks and listens -> apply -> the original is kept

The web pages only record requests; the background analysis worker does the work, one operation at a time, between its other
jobs. ``MediaRemediation`` is the record, so an operation survives leaving the page, a restart and a power loss.

* A repair is ``media_repair``'s: lossless, for FLAC, and proven sample by sample. Nothing else is ever offered as one.
* A replacement is a file an operator uploads, in the same format, so that the Track's path stays as it is.
* Applying uses the journal, fence and recovery of guarded publication (``media_publication.swap_audio``). Registration
  changes the audio only: never title, artist, category, schedule, history, Ready to Air or a hold.
* The replaced file is kept for at least ``RETENTION``, and until an operator deletes it.

Nothing here starts by itself, decides that a file is good enough, or ends a hold."""
from __future__ import annotations

import errno
import hashlib
import logging
import os
import shutil
import stat
import time
import uuid
from datetime import timedelta
from pathlib import Path

from django.db import connection, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from library.models import AnalysisConfig, MediaRemediation, MediaReview, Track, UploadConfig
from library.services import audio_identity, isrc, library_audit, media_integrity, media_publication as publication, media_repair

log = logging.getLogger(__name__)
S, K = MediaRemediation.State, MediaRemediation.Kind

RETENTION = timedelta(days=90)
#: Free space that must remain beyond the copies an operation makes.
RESERVE_BYTES = 1 << 30
MAX_ATTEMPTS = 2                                         # an interrupted preparation is started once more
#: A folder without a record: an upload that is still arriving, or one that broke off.
ORPHAN_SECONDS = 3600
_KINDS = {".flac": "flac", ".mp3": "mpeg", ".mp2": "mpeg", ".m4a": "mp4", ".alac": "mp4"}


class Refused(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class _Failed(Exception):
    """This candidate cannot be used; ``report`` is what is known about it."""

    def __init__(self, message, report=None):
        super().__init__(message)
        self.report = report or {}


# ------------------------------------------------------------------ private files

def _private(*names) -> Path:
    """A private folder; each part of its path is durable, also one an interrupted process had only just made."""
    folder = publication._control()
    for name in names:
        folder = folder / name
        folder.mkdir(mode=0o700, exist_ok=True)
        publication._fsync_dir(folder.parent)
    return folder


def _durable(candidate) -> None:
    """Contents and name on the disk, before a record in the database says that the file is there."""
    publication._fsync(candidate)
    publication._fsync_dir(candidate.parent)


def folder_of(op) -> Path:
    return publication._root() / publication.CONTROL_DIRNAME / "remediation" / op.folder


def candidate_of(op) -> Path | None:
    return folder_of(op) / op.candidate if op.candidate else None


def original_of(op) -> Path | None:
    return publication._root() / publication.CONTROL_DIRNAME / "originals" / op.folder / op.original_name if op.original_name else None


def _open_original(op) -> int:
    """The kept original itself: no part of the way to it below the control folder may be a symbolic link."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    folder = os.open(publication._root() / publication.CONTROL_DIRNAME, flags | os.O_DIRECTORY)
    try:
        for name in ("originals", op.folder):
            inner = os.open(name, flags | os.O_DIRECTORY, dir_fd=folder)
            os.close(folder)
            folder = inner
        return os.open(op.original_name, flags | os.O_NONBLOCK, dir_fd=folder)
    finally:
        os.close(folder)


def original_present(op) -> bool:
    """Whether a file of the recorded size is there. Cheap, for lists; its content is verified when it is put back."""
    try:
        fd = _open_original(op)
    except OSError:
        return False
    try:
        found = os.fstat(fd)
        return stat.S_ISREG(found.st_mode) and found.st_size == op.original_size
    finally:
        os.close(fd)


UNVERIFIED = ("The kept original could not be verified: it is not the file that was put away. It was not used, and nothing was "
              "changed.")


def _copy_original(op, target) -> None:
    """Copy the kept original, and prove that the bytes that were written are the recorded ones: they are counted and hashed
    on their way, so it does not matter what happens to the source meanwhile."""
    try:
        fd = _open_original(op)
    except FileNotFoundError as exc:
        raise Refused("This original is no longer kept.", 404) from exc
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):    # a link in place of the file or of a folder
            raise Refused(UNVERIFIED) from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(UNVERIFIED)
        digest, size = hashlib.sha256(), 0
        with open(target, "xb") as out:
            while size <= op.original_size and (block := os.read(fd, 1 << 20)):
                digest.update(block)
                size += len(block)
                out.write(block)
            out.flush()
            os.fsync(out.fileno())
        if not op.original_sha256 or (size, digest.hexdigest()) != (op.original_size, op.original_sha256):
            raise Refused(UNVERIFIED)
    finally:
        os.close(fd)


def _discard_folder(op) -> None:
    shutil.rmtree(folder_of(op), ignore_errors=True)


def _room(size) -> None:
    if shutil.disk_usage(publication._control()).free < 2 * size + RESERVE_BYTES:
        raise Refused("There is not enough free space for this on the Library's disk. Nothing was changed.", 507)


# ------------------------------------------------------------------ what is possible

def why_not(track) -> str:
    """Why this Track's file cannot be repaired or replaced here; empty if it can."""
    from library.services import media_review
    managed = media_review.owner(track)
    if managed:
        return f"This audio is managed by another part of the system ({managed})."
    try:
        dest = publication._destination(track.filepath)
    except publication.PublicationFailed as exc:
        return f"This file cannot be replaced here: {exc}."
    return "" if str(dest) == track.filepath else "This file cannot be replaced here: its path leads through a link."


def loaded(track) -> str:
    """Why the Track may be on air or on a deck now; empty if it is known not to be. A place in a later hour does not count:
    the engine reads the Track again when it loads it."""
    from library.services import library_duplicate_resolution as engine_view
    engine, problem = engine_view._engine_state()
    if engine is None:
        return f"it cannot be confirmed that no deck has the Track loaded: {problem}"
    return "; ".join(engine_view._on_air(track, timezone.now(), {**engine, "queue": []}))


def _open(track_id):
    return MediaRemediation.objects.filter(track_id=track_id, state__in=MediaRemediation.OPEN).first()


def repair_offer(track, witness) -> str:
    """The lossless operation the last inspection of exactly this file found possible, or an empty string."""
    check = getattr(track, "integrity_check", None)
    if check is None or check.state != "done" or not check.report.get("repairable") \
            or not audio_identity.same_witness(check.source, witness):
        return ""
    return check.report.get("repair") or "repair"        # checked by an earlier release, which did not say which


_OFFER = {media_repair.UNWRAP_FLAC: "Foreign metadata around the FLAC audio can be removed. The audio stays bit for bit the same.",
          media_repair.REPLACE_ARTWORK: "Damaged cover artwork can be rewritten. The audio stays bit for bit the same.",
          "repair": "A lossless repair is possible. The audio stays bit for bit the same."}


# ------------------------------------------------------------------ requests of an operator

def _begin(track_id, user, **values) -> MediaRemediation:
    with transaction.atomic():
        track = Track.objects.select_for_update(of=("self",)).select_related("artist").filter(pk=track_id).first()
        if track is None:
            raise Refused("The Track no longer exists.", 404)
        reason = why_not(track)
        if reason:
            raise Refused(reason)
        if _open(track_id) is not None:
            raise Refused("A repair or replacement of this Track is already in progress.")
        # Under the lock that ``delete_original`` takes: either the deletion finds this operation, or this finds the deletion.
        if values.get("from_original") and not MediaRemediation.objects.select_for_update(of=("self",)).filter(
                pk=values["from_original"], original_deleted_at__isnull=True).exists():
            raise Refused("This original is no longer kept.", 404)
        op = MediaRemediation.objects.create(
            track_id=track_id, track_label=f"{track.artist.name} – {track.title}"[:300], created_at=timezone.now(),
            requested_by=user, requested_by_name=user.get_username()[:150], original_path=track.filepath,
            **{"folder": uuid.uuid4().hex, **values})
        _audit(op, "requested", user)
    _wake()
    return op


def request_repair(track_id, user) -> MediaRemediation:
    track = Track.objects.select_related("integrity_check").filter(pk=track_id).first()
    if track is None:
        raise Refused("The Track no longer exists.", 404)
    witness = audio_identity.stat_source(track.filepath)
    if not repair_offer(track, witness):
        raise Refused("No lossless repair is known for the file as it is now. Verify it first.")
    _room(witness["size"])
    return _begin(track_id, user, kind=K.REPAIR)


def request_replacement(track_id, user, upload) -> MediaRemediation:
    """``upload``: Django's uploaded file. It is only stored here; the worker looks at it."""
    track = Track.objects.select_related("artist").filter(pk=track_id).first()
    if track is None:
        raise Refused("The Track no longer exists.", 404)
    reason = why_not(track)
    if reason:
        raise Refused(reason)
    if _open(track_id) is not None:
        raise Refused("A repair or replacement of this Track is already in progress.")
    wanted, given = Path(track.filepath).suffix.lower(), Path(str(upload.name)).suffix.lower()
    if given != wanted:
        raise Refused(f"The replacement must be in the same format as the Track's file ({wanted}), not {given or 'without a type'}.", 415)
    limit = UploadConfig.load().max_batch_size_mb
    if upload.size > limit * 1024 * 1024:
        raise Refused(f"The file is larger than the {limit} MB limit (Upload Configuration in Django Admin).", 413)
    if not upload.size:
        raise Refused("The file is empty.", 400)
    _room(upload.size)
    name = uuid.uuid4().hex
    folder = _private("remediation", name)
    try:
        with open(folder / f"candidate{wanted}", "xb") as out:
            for chunk in upload.chunks():
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        publication._fsync_dir(folder)
        return _begin(track_id, user, kind=K.REPLACE, folder=name, candidate=f"candidate{wanted}",
                      candidate_size=upload.size, upload_name=Path(str(upload.name)).name[:255])
    except BaseException as exc:
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(exc, OSError):
            raise Refused(f"The file could not be stored: {exc.strerror or type(exc).__name__}. Nothing was changed.", 507) from exc
        raise


def request_original(track_id, user, operation_id) -> MediaRemediation:
    """A kept original of this Track as the candidate: how a wrong replacement is undone. Only the recorded file itself."""
    earlier = MediaRemediation.objects.filter(pk=operation_id, track_id=track_id, original_deleted_at__isnull=True).first()
    source, track = earlier and original_of(earlier), Track.objects.filter(pk=track_id).first()
    if track is None or source is None:
        raise Refused("This original is no longer kept.", 404)
    if source.suffix.lower() != Path(track.filepath).suffix.lower():
        raise Refused("The kept original has another format than the Track's file now.")
    _room(earlier.original_size)
    name, target = uuid.uuid4().hex, f"candidate{source.suffix.lower()}"
    folder = _private("remediation", name)
    try:
        _copy_original(earlier, folder / target)
        publication._fsync_dir(folder)
        return _begin(track_id, user, kind=K.REPLACE, folder=name, candidate=target, candidate_size=earlier.original_size,
                      upload_name=earlier.original_name, from_original=earlier.pk)
    except BaseException as exc:
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(exc, Refused) and str(exc) == UNVERIFIED:
            _audit(earlier, "original_unverified", user)
        if isinstance(exc, OSError):
            raise Refused(f"The original could not be read: {exc.strerror or type(exc).__name__}. Nothing was changed.", 507) from exc
        raise


def _token(op, review, witness) -> str:
    """Names what an operator approves: this candidate, for this file, beside this review decision."""
    from library.services import media_review
    return hashlib.sha256(f"{op.pk}|{op.state}|{op.candidate_size}|{review.pk if review else 0}|"
                          f"{media_review.revision_token(witness)}".encode()).hexdigest()[:32]


def approve(track_id, operation_id, *, user, token, split=None) -> None:
    from library.services import media_review
    with transaction.atomic():
        track = Track.objects.select_for_update(of=("self",)).filter(pk=track_id).first()
        op = MediaRemediation.objects.select_for_update(of=("self",)).filter(pk=operation_id, track_id=track_id).first()
        if track is None or op is None:
            raise Refused("The Track or this operation no longer exists.", 404)
        witness, review = audio_identity.stat_source(track.filepath), media_review.current(track_id)
        if op.state != S.READY or _token(op, review, witness) != token:
            raise Refused("The Track's file, its review or this operation changed since the page showed them. Nothing was "
                          "applied. Look at the current state and decide again.")
        if op.kind == K.REPAIR and not audio_identity.same_witness(op.live, witness):
            raise Refused("The Track's file changed since this repair was prepared, so it cannot be applied. Cancel it and "
                          "verify the file again.")
        if Path(track.filepath).suffix.lower() != Path(op.candidate).suffix.lower():
            raise Refused("The Track's file has another format now. Cancel this replacement.")
        reason = why_not(track)
        if reason:
            raise Refused(reason)
        busy = loaded(track)
        if busy:
            raise Refused(f"Not applied: {busy}. Nothing was changed; try again when the Track is not in use.")
        report = op.report
        if op.kind == K.SPLIT:
            from library.services import track_split
            report = track_split.approval(track, op, split)
        MediaRemediation.objects.filter(pk=op.pk).update(
            report=report, state=S.APPROVED, detail="", live=witness, original_path=track.filepath, approved_at=timezone.now(),
            approved_by=user, approved_by_name=user.get_username()[:150], review_id=review.pk if review else None)
        _audit(op, "approved", user)
    _wake()


def cancel(track_id, operation_id, *, user) -> None:
    with transaction.atomic():
        op = MediaRemediation.objects.select_for_update(of=("self",)).filter(pk=operation_id, track_id=track_id).first()
        if op is None:
            raise Refused("This operation no longer exists.", 404)
        if op.state not in (S.PENDING, S.PREPARING, S.READY, S.APPROVED):
            raise Refused("It is being applied or already finished, so it can no longer be cancelled.")
        before = op.state
        MediaRemediation.objects.filter(pk=op.pk).update(state=S.CANCELLED, finished_at=timezone.now(), detail="")
        _audit(op, "cancelled", user)
    if before != S.PREPARING:                            # else the worker, which is still reading it, removes it
        _discard_folder(op)


def delete_original(operation_id, *, user) -> int:
    """Delete one kept original after its retention time; returns its size. The record of the operation stays."""
    with transaction.atomic():
        op = MediaRemediation.objects.select_for_update(of=("self",)).filter(pk=operation_id).first()
        if op is None or not op.original_name or op.original_deleted_at is not None:
            raise Refused("No original is kept for this operation.", 404)
        if op.retain_until is None or op.retain_until > timezone.now():
            raise Refused(f"This original is kept at least until {timezone.localtime(op.retain_until):%Y-%m-%d}.")
        if MediaRemediation.objects.filter(from_original=op.pk, state__in=MediaRemediation.OPEN).exists():
            raise Refused("This original is being used for a replacement now.")
        path = original_of(op)
        path.unlink(missing_ok=True)
        try:
            path.parent.rmdir()
            publication._fsync_dir(path.parent.parent)
        except OSError:                                  # not empty, or gone; if the name comes back, the record still has it
            pass
        MediaRemediation.objects.filter(pk=op.pk).update(
            original_deleted_at=timezone.now(), original_deleted_by_name=user.get_username()[:150])
        _audit(op, "original_deleted", user, bytes=op.original_size, sha256=op.original_sha256)
    return op.original_size


def storage() -> dict:
    kept = MediaRemediation.objects.exclude(original_name="").filter(original_deleted_at__isnull=True)
    lost = [op.original_size for op in kept.only("folder", "original_name", "original_size") if not original_present(op)]
    waiting = MediaRemediation.objects.filter(state__in=MediaRemediation.OPEN)
    return {"originals": kept.count() - len(lost), "missing": len(lost),
            "original_bytes": (kept.aggregate(n=Sum("original_size"))["n"] or 0) - sum(lost),
            "deletable": kept.filter(retain_until__lte=timezone.now()).count(),
            "candidates": waiting.count(), "candidate_bytes": waiting.aggregate(n=Sum("candidate_size"))["n"] or 0,
            "free_bytes": shutil.disk_usage(publication._root()).free}


def _wake():
    from library.services import analysis_jobs
    analysis_jobs.wake()


def _audit(op, step, user, **detail):
    library_audit.record(
        f"media_remediation.{step}", user=user, outcome=step,
        title=f"{op.get_kind_display()} of Track {op.track_id}'s file: {step.replace('_', ' ')}"[:200],
        detail={"track_id": op.track_id, "operation": op.pk, "kind": op.kind, **detail})


# ------------------------------------------------------------------ the worker

def pending() -> bool:
    return MediaRemediation.objects.filter(state__in=(S.PENDING, S.APPROVED)).exists()


def recover() -> None:
    """Only for the holder of the analysis worker's lock: nobody is working on these any more."""
    stopped = MediaRemediation.objects.filter(state=S.PREPARING)
    stopped.filter(attempts__lt=MAX_ATTEMPTS).update(state=S.PENDING)
    stopped.update(state=S.FAILED, finished_at=timezone.now(), detail="The preparation was interrupted each time.")
    _settle_interrupted()
    _sweep()
    from library.services import track_split
    track_split.follow_through_pending()


def _settle_interrupted() -> None:
    """Applying ends in one transaction with the file's journal, so its outcome is never a guess: completed if that was
    committed, and as before if not. Until the journal is settled the operation waits, as the file itself does."""
    rows = MediaRemediation.objects.filter(state=S.APPLYING)
    if not rows.exists():
        return
    publication.recover_all(prune=False)
    for op in rows:
        if not _journaled(op):
            MediaRemediation.objects.filter(pk=op.pk, state=S.APPLYING).update(
                state=S.READY, detail="Applying it was interrupted. The Track's file is unchanged; apply it again.")


def _journaled(op) -> bool:
    """Whether a journal of one of this operation's files is still unsettled. A split publishes two."""
    paths = [op.original_path, *op.report.get("split", {}).get("destinations", {}).values()]
    return any(publication._operation(publication.key(path)) is not None for path in paths)


def _sweep() -> None:
    root = publication._root() / publication.CONTROL_DIRNAME
    for folder in (root / "remediation").glob("*"):
        state = MediaRemediation.objects.filter(folder=folder.name).values_list("state", flat=True).first()
        try:
            if state is None and time.time() - folder.stat().st_mtime > ORPHAN_SECONDS \
                    or state is not None and state not in MediaRemediation.OPEN:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            continue
    for folder in (root / "originals").glob("*"):
        try:
            state = MediaRemediation.objects.filter(folder=folder.name).values_list("state", flat=True).first()
            if state in (S.FAILED, S.CANCELLED):         # a second name from an attempt that lost its power
                shutil.rmtree(folder, ignore_errors=True)
            else:
                folder.rmdir()                           # only an empty one: nothing was replaced after all
        except OSError:
            continue


def run_next() -> bool:
    """Do one step of one operation, approved ones first. False if none waits."""
    _settle_interrupted()
    with transaction.atomic():
        waiting = MediaRemediation.objects.select_for_update(skip_locked=True, of=("self",)).order_by("id")
        op = waiting.filter(state=S.APPROVED).first() or waiting.filter(state=S.PENDING).first()
        if op is None:
            return False
        if op.state == S.APPROVED:
            op.state = S.APPLYING
        else:
            op.state, op.attempts = S.PREPARING, op.attempts + 1
        op.save(update_fields=["state", "attempts"])
    try:
        if op.kind == K.SPLIT:
            from library.services import track_split
            (track_split.apply if op.state == S.APPLYING else track_split.prepare)(op)
        else:
            (_apply if op.state == S.APPLYING else _prepare)(op)
    except Exception as exc:  # noqa: BLE001 -- one file's fault never ends the queue
        if not connection.is_usable():
            raise                                        # the worker's lock went with it; the next run recovers
        log.exception("repair or replacement %s failed", op.pk)
        if op.state == S.PREPARING:
            _finish_failed(op, f"It could not be prepared ({type(exc).__name__}).", op.report if op.kind == K.SPLIT else {})
        else:
            _wait_again(op, f"It could not be applied ({type(exc).__name__}). The Track's file is unchanged.")
    return True


def _finish_failed(op, detail, report) -> None:
    from library.services.analysis_jobs import operator_text
    if MediaRemediation.objects.filter(pk=op.pk, state__in=(S.PREPARING, S.APPLYING)).update(
            state=S.FAILED, finished_at=timezone.now(), detail=operator_text(detail)[:500], report=report):
        _audit(op, "failed", None, reason=detail[:300])
    _discard_folder(op)


def _wait_again(op, detail) -> None:
    """Back to the operator. Not if the outcome is still open: ``_settle_interrupted`` decides then."""
    from library.services.analysis_jobs import operator_text
    if not _journaled(op):
        MediaRemediation.objects.filter(pk=op.pk, state=S.APPLYING).update(state=S.READY, detail=operator_text(detail)[:500])


# ------------------------------------------------------------------ preparing

def _prepare(op) -> None:
    track = Track.objects.select_related("artist", "integrity_check").filter(pk=op.track_id).first()
    try:
        if track is None:
            raise _Failed("The Track was deleted.")
        live = audio_identity.stat_source(track.filepath)
        candidate, report = (_repaired if op.kind == K.REPAIR else _uploaded)(op, track, live)
        report.update(_played(candidate, report))
        report["candidate_sha256"] = publication._digest(candidate)       # what applying copies must be this
        _durable(candidate)
        if not audio_identity.same_witness(live, audio_identity.stat_source(track.filepath)) and op.kind == K.REPAIR:
            raise _Failed("The Track's file changed while the repair was prepared.")
    except _Failed as exc:
        _finish_failed(op, str(exc), exc.report)
        return
    size = candidate.stat().st_size
    if not MediaRemediation.objects.filter(pk=op.pk, state=S.PREPARING).update(
            state=S.READY, candidate=candidate.name, candidate_size=size, live=live, report=report, detail=""):
        _discard_folder(op)                              # cancelled meanwhile
        return
    for other in candidate.parent.iterdir():             # the upload, if its repaired copy is the candidate
        if other != candidate:
            shutil.rmtree(other, ignore_errors=True) if other.is_dir() else other.unlink(missing_ok=True)


def _length(identity) -> float:
    return round(identity["frames"] / identity["sample_rate"], 3)


def _played(candidate, report) -> dict:
    from library.services import playback_checks
    _source, outcome, detail = playback_checks.play(str(candidate))
    if outcome == playback_checks.R.REFUSED:
        raise _Failed("GStreamer, which plays audio on air, cannot play this file.", {**report, "playback": outcome})
    return {"playback": str(outcome), "playback_detail": detail}


def _unwrap_text(evidence) -> tuple[list, list]:
    foreign = evidence.get("foreign") or {}
    lost = [f"{name}: {value}" for name, value in foreign.get("unique", {}).items()]
    lost += [f"{name}: {pair['foreign']} (the FLAC's own tag says {', '.join(pair['native'])})"
             for name, pair in foreign.get("conflicting", {}).items()]
    return ["Metadata of another format (ID3, APE or Lyrics3) around the FLAC audio is removed."], [text[:200] for text in lost[:20]]


def _repaired(op, track, live):
    if live is None:
        raise _Failed("The Track's file is missing.")
    operation = repair_offer(track, live)
    if operation not in media_repair.OPERATIONS:
        operation = media_integrity.inspect(track.filepath).repair.get("operation")
    folder = _private("remediation", op.folder)
    for leftover in folder.iterdir():                    # of an interrupted attempt
        shutil.rmtree(leftover) if leftover.is_dir() else leftover.unlink()
    # What only the foreign tags say is shown to the operator, whose approval decides; the original is kept.
    evidence = media_repair.stage(track.filepath, folder, operation, accept_metadata_loss=True, control=True)
    if evidence["result"] != media_repair.STAGED:
        raise _Failed(f"No lossless repair is possible: {evidence.get('reason', 'unknown')}.")
    if not audio_identity.same_witness(evidence["witness"], live):
        raise _Failed("The Track's file changed while the repair was prepared.")
    candidate = folder / f"candidate{Path(track.filepath).suffix.lower()}"
    os.replace(evidence["staged"], candidate)
    if operation == media_repair.UNWRAP_FLAC:
        changes, lost = _unwrap_text(evidence)
    else:
        count = len(evidence["artwork"])
        changes, lost = [f"{count} damaged cover picture{'s' if count != 1 else ''} rewritten as PNG with the same pixels."], []
    identity = evidence["reference"]
    return candidate, {
        "operation": operation, "identity": identity, "identical": True, "changes": changes, "lost_tags": lost,
        "duration": _length(identity), "proofs": evidence["proofs"],
        "original_sha256": evidence["original_sha256"], "size": candidate.stat().st_size, "size_before": live["size"]}


def _uploaded(op, track, live):
    from library.management.commands.import_songs import parse_tags
    from library.services import integrity_checks, waveform_cache
    candidate = candidate_of(op)
    if candidate is None or audio_identity.stat_source(candidate) is None:
        raise _Failed("The uploaded file is no longer there.")
    if op.from_original and publication._digest(candidate) != MediaRemediation.objects.values_list(
            "original_sha256", flat=True).get(pk=op.from_original):
        raise _Failed(UNVERIFIED)
    report, changes = media_integrity.inspect(candidate), []
    wanted = _KINDS.get(candidate.suffix)
    if report.status == media_integrity.INSPECTED and wanted and report.kind != wanted:
        raise _Failed(f"The content of this file is not {candidate.suffix[1:].upper()} audio.")
    if report.repair.get("eligible") and not report.strict.get("verified"):
        # The same proven repair a Library file gets, on the private copy: many purchased FLAC files carry an ID3 tag.
        evidence = media_repair.stage(candidate, folder_of(op), report.repair["operation"], accept_metadata_loss=True, control=True)
        if evidence["result"] == media_repair.STAGED:
            candidate = folder_of(op) / f"repaired{candidate.suffix}"     # beside it: an interrupted attempt starts from the upload
            os.replace(evidence["staged"], candidate)
            shutil.rmtree(Path(evidence["staged"]).parent, ignore_errors=True)
            report = media_integrity.inspect(candidate)
            changes = ["The uploaded file had a repairable fault around its audio, which was removed. Its audio is unchanged."]
    kept = integrity_checks._kept(report)
    problem, answers, notes = integrity_checks.describe(kept)
    tags, info = parse_tags(candidate)
    out = {"changes": changes, "problem": problem, "answers": answers, "notes": notes, "completeness": kept["completeness"],
           "size": candidate.stat().st_size, "size_before": live["size"] if live else None,
           "tags": {name: str(tags.get(name) or "").replace("\0", "")[:200] for name in ("title", "artist")}}
    if report.status != media_integrity.INSPECTED:
        raise _Failed(problem, out)
    if not report.strict.get("verified") or report.method != media_integrity.STRICT_FILE:
        raise _Failed("This file does not decode without errors, so it cannot replace the Track's file. Find a clean copy.", out)
    if report.completeness == media_integrity.INCOMPLETE:
        raise _Failed("This file is damaged or cut short itself, so it cannot replace the Track's file.", out)
    identity = report.identity
    known = waveform_cache.validate(track)
    earlier = known.payload["audio_identity"] if known.measurable else None
    out.update(identity=identity, duration=_length(identity), identical=_same_sound(earlier, identity) if earlier else None,
               sample_rate=info.get("sample_rate"), channels=info.get("channels"), bit_depth=info.get("bit_depth"))
    out["differences"] = _differences(track, out)
    out["notes"] = [*notes, *_isrc_note(track, tags.get("isrc") or "", out["identical"])]
    return candidate, out


def _isrc_note(track, found, identical) -> list:
    """For the operator who approves the file. A replacement keeps the Track's details, its ISRC too, and that is only right for the
    same recording."""
    if not track.isrc or identical:
        return []
    if found and found != isrc.normalize(track.isrc):
        return [f"The file says ISRC {found}, the Track has {track.isrc}. They may be different recordings. The Track keeps its own; "
                f"correct it after the replacement if it is wrong."]
    return [] if found else [f"The Track keeps its ISRC {track.isrc}. Correct it after the replacement if this is another recording."]


#: How the same sound was named while it could only be verified inside its file.
_RANGED = (audio_identity.RANGE_PREFIX, audio_identity.CUT_PREFIX)


def _same_sound(a, b) -> bool:
    """Equal samples, whether the audio was identified in the whole file or only inside it."""
    return bool(a and b) and all(a[name] == b[name] for name in ("sha256", "sample_rate", "frames"))


def _differences(track, found) -> list:
    out = []
    before, after = track.duration_seconds, found["duration"]
    if before is None or abs(before - after) >= 0.5:
        out.append({"label": "Duration", "before": before, "after": after, "unit": "s",
                    "material": before is None or abs(before - after) > max(2.0, 0.01 * before)})
    for name, label, unit in (("sample_rate", "Sample rate", "Hz"), ("channels", "Channels", ""), ("bit_depth", "Bit depth", "bit")):
        if found[name] and getattr(track, name) != found[name]:
            out.append({"label": label, "before": getattr(track, name), "after": found[name], "unit": unit,
                        "material": name == "channels" and getattr(track, name) is not None})
    return out


# ------------------------------------------------------------------ applying

class _Swap:
    """What ``media_publication.swap_audio`` asks for."""

    def __init__(self, op, track):
        self.op, self.operation, self.tags = op, op.pk, "unchanged"
        self.original = _private("originals", op.folder) / Path(track.filepath).name
        self.identical = self.accepted = None
        self.spoiled = False                             # the candidate is not the verified one, so there is nothing to retry

    def edit(self, staged):
        """A replacement gets the Track's own metadata into its tags; the Track never gets the file's. A repair keeps every
        tag of the original file. First of all, ``staged`` must be a copy of exactly what was verified."""
        if publication._digest(staged) != self.op.report.get("candidate_sha256"):
            self.spoiled = True
            raise publication.PublicationFailed("changed", "the prepared file is not the one that was verified")
        if self.op.kind == K.REPAIR:
            return
        from library.services import tag_edits
        track = Track.objects.select_related("artist", "album", "genre").get(pk=self.op.track_id)
        kept = staged.with_name("." + staged.name)
        shutil.copy2(staged, kept)
        try:
            written, skipped = tag_edits.write_tags(staged, {
                "title": track.title, "artist": track.artist.name, "album": track.album.title if track.album_id else "",
                "genre": track.genre.name if track.genre_id else "", "year": track.year, "composer": track.composer,
                "publisher": track.publisher, "comments": track.comments})
            self.tags = "written" if written and not skipped else "partly" if written else "unchanged"
        except Exception:  # noqa: BLE001 -- the audio matters; tags are a courtesy to other programs
            os.replace(kept, staged)
            self.tags = "refused"
        kept.unlink(missing_ok=True)

    def authorize(self, prepared):
        """Under the locks of the file and the Track: everything the approval was based on, once more."""
        from library.services import media_review, waveform_cache

        def refuse(why):
            raise publication.PublicationFailed("changed", why, path=prepared.dest)
        op = MediaRemediation.objects.select_for_update(of=("self",)).filter(pk=self.op.pk).first()
        track = Track.objects.select_related("artist", "category").filter(pk=self.op.track_id).first()
        if op is None or op.state != S.APPLYING:
            refuse("the operation is no longer approved")
        if track is None or track.filepath != str(prepared.dest) or prepared.prior_track_id != track.pk:
            refuse("the Track was moved or deleted")
        if not publication._unchanged(op.live, prepared.prior):
            refuse("the Track's file changed since it was approved")
        review = media_review.current(track.pk)
        if (review.pk if review else None) != op.review_id:
            refuse("the media review changed since it was approved")
        managed = media_review.owner(track)
        if managed:
            refuse(f"the audio is managed by another part of the system now ({managed})")
        busy = loaded(track)
        if busy:
            refuse(busy)
        if not audio_identity.same_audio(op.report.get("identity"), prepared.identity):
            refuse("the prepared file does not hold the audio that was verified")
        if op.kind == K.REPAIR:
            self.identical = True
        else:
            known = waveform_cache.validate(track)
            self.identical = known.measurable and _same_sound(known.payload["audio_identity"], prepared.identity)
        self.accepted = review if review is not None and review.decision == MediaReview.Decision.ACCEPTED \
            and media_review.still_applies(review, track, prepared.prior) else None

    def register(self, prepared):
        """In place of ``sync_track_file``: the audio, what is measured from it, and nothing else about the Track."""
        from library.management.commands import analyze_tracks
        from library.management.commands.import_songs import parse_tags
        from library.services import analysis_jobs, cue_markers, cue_out, waveform_cache
        from library.services.analysis_worker import _Worker
        op, now = self.op, timezone.now()
        track = Track.objects.select_related("artist", "category").get(pk=op.track_id)
        length, revision = prepared.times[-1], audio_identity.revision(prepared.identity)
        info = parse_tags(prepared.dest)[1]
        values = {name: info.get(name) for name in ("sample_rate", "channels", "bit_depth")}
        if not self.identical or track.duration_seconds is None or waveform_cache._duration_mismatch(track.duration_seconds, length):
            values["duration_seconds"] = length
        Track.objects.filter(pk=track.pk).update(updated_at=now, **values)
        # The same audio keeps every cue point, set or not, also those from before the marker records. Only a Track without
        # any gets its first ones. What counts as one, also at 0 seconds, is the marker authority's rule.
        row = {name: getattr(track, name) for name in (*cue_markers.PROTECTED_COLUMNS, "waveform_path")}
        keep = self.identical and bool(track.cue_marker_state or any(cue_markers.meaningful(name, row) for name in cue_markers.MARKERS))
        if self.identical:
            cue_markers.rename_audio(track.pk, {prefix + revision for prefix in _RANGED}, revision)
        settings = AnalysisConfig.load()
        analysis = analysis_jobs.analysis_values(settings, track.category)
        outcome = analyze_tracks.analyze_one_track(
            (track.pk, track.filepath, track.filename, length, track.title, track.artist.name, track.related_artists),
            analysis, analyze_tracks.get_waveforms_dir(), True, media_replaced=not self.identical, update_track_metadata=False,
            prepared=prepared, cue_out_settings=cue_out.settings_for(track.category, settings), keep_markers=keep)
        if not outcome:
            raise publication.PublicationFailed(
                "analysis", f"its cue points or waveform could not be saved: {outcome.waveform_error or outcome.reason}", path=prepared.dest)
        if self.accepted is not None and self.identical:
            names = {"verified_source": outcome.source}
            if self.accepted.audio_revision in {prefix + revision for prefix in _RANGED}:
                names["audio_revision"] = revision
            MediaReview.objects.filter(pk=self.accepted.pk, current=True).update(**names)
        after = Track.objects.get(pk=track.pk)
        config = {**analysis_jobs.configuration(analysis, track.category, settings), "backend": prepared.backend}
        analysis_jobs.finish_published(after, source=outcome.source, config=config,
                                       result=_Worker.result(after, outcome, outcome.markers, ""))
        kept = prepared.prior is not None
        if kept and not audio_identity.same_content_witness(audio_identity.stat_source(self.original), prepared.prior):
            raise publication.PublicationFailed("storage", "the original could not be kept", path=prepared.dest)
        row = {name: getattr(after, name) for name in (*cue_markers.MARKERS, "cue_marker_state", "waveform_path")}
        attention = [] if self.identical else [
            name for name in cue_markers.MARKERS if row[name] is not None
            and (cue_markers.protection_of(name, row) == cue_markers.REVIEW
                 or ((after.cue_marker_state or {}).get(name) or {}).get("audio_changed_at") and row[name])]
        MediaRemediation.objects.filter(pk=op.pk).update(
            state=S.COMPLETED, finished_at=now, detail="",
            result={"identical": self.identical, "tags": self.tags, "attention": attention, "duration": length,
                    "changed": sorted(outcome.markers.changed) if outcome.markers else [], "new_sha256": publication._digest(prepared.dest)},
            **({"original_name": self.original.name, "original_sha256": prepared.prior_digest,
                "original_size": prepared.prior["size"], "retain_until": now + RETENTION} if kept else {}))
        _audit(op, "completed", op.approved_by, identical_audio=self.identical, original_kept=kept,
               cue_points_to_check=attention)
        return after, False


def _apply(op) -> None:
    track = Track.objects.filter(pk=op.track_id).first()
    candidate = candidate_of(op)
    if track is None or candidate is None or not candidate.is_file():
        _finish_failed(op, "The Track was deleted." if track is None else "The prepared file is no longer there.", op.report)
        return
    swap = _Swap(op, track)
    swap.original.unlink(missing_ok=True)                # a second name left by an attempt that never reached its journal
    try:
        publication.swap_audio(candidate, track.filepath, swap, program=f"{op.get_kind_display()} of Track {track.pk}")
    except publication.PublicationFailed as exc:
        if exc.last_good == "uncertain":
            MediaRemediation.objects.filter(pk=op.pk, state=S.APPLYING).update(
                detail="The outcome is being established. The Track is not loaded for air until then.")
        elif swap.spoiled:
            _finish_failed(op, "The prepared file is not the one that was verified. The Track's file is unchanged.", op.report)
        else:
            _wait_again(op, f"Not applied: {exc}. The Track's file is unchanged.")
    finally:
        try:
            swap.original.parent.rmdir()                 # empty unless an original is kept
        except OSError:
            pass
    if MediaRemediation.objects.filter(pk=op.pk, state=S.COMPLETED).exists():
        _discard_folder(op)
        _verify_again(op)


def _verify_again(op) -> None:
    """New answers of the integrity and playback checks, about the file as it is now. Those shown so far are about the earlier one."""
    from library.services import media_review
    if op.approved_by is None:
        return
    try:
        media_review.verify(op.track_id, op.approved_by)
    except Exception:  # noqa: BLE001 -- the operation is complete; the operator can click the status
        log.exception("no verification requested after operation %s", op.pk)


# ------------------------------------------------------------------ what an operator sees

_SHOWN = ("changes", "lost_tags", "problem", "answers", "notes", "size", "size_before", "duration", "identical",
          "differences", "tags", "playback", "playback_detail")
_PROOF = "Decoded sample by sample: the audio before and after is identical."


def _shown(op, review, witness, refreshing=False) -> dict:
    stage = "Refreshing analysis" if op.state == S.COMPLETED and refreshing else op.get_state_display()
    return {
        "id": op.pk, "kind": op.kind, "kind_label": op.get_kind_display(), "state": op.state, "stage": stage,
        "by": op.requested_by_name, "at": op.created_at.isoformat(), "name": op.upload_name, "from_original": bool(op.from_original),
        "detail": op.detail, "report": {name: op.report[name] for name in _SHOWN if name in op.report},
        "proof": _PROOF if op.kind == K.REPAIR and op.report.get("identity") else "",
        "token": _token(op, review, witness) if op.state == S.READY else "",
        "audio": f"/api/tracks/{op.track_id}/remediation/{op.pk}/audio/" if op.state == S.READY and op.kind != K.SPLIT else "",
        "can_cancel": op.state in (S.PENDING, S.PREPARING, S.READY, S.APPROVED), "approved_by": op.approved_by_name,
        "finished_at": op.finished_at.isoformat() if op.finished_at else None, "result": op.result,
    }


def describe(track, witness, review, *, refreshing=False) -> dict:
    """For the review panel: what can be done, what is in progress, and the originals kept."""
    rows = list(MediaRemediation.objects.filter(track_id=track.pk).select_related("approved_by")[:1])
    last, reason = rows[0] if rows else None, why_not(track)
    busy = last is not None and last.state in MediaRemediation.OPEN
    offer = repair_offer(track, witness) if not reason and not busy else ""
    kept = MediaRemediation.objects.filter(Q(track_id=track.pk), ~Q(original_name=""), original_deleted_at__isnull=True)[:5]
    return {
        "operation": _shown(last, review, witness, refreshing) if last else None, "busy": busy,
        "can_repair": bool(offer), "repair_text": _OFFER.get(offer, ""), "can_replace": not reason and not busy, "cannot": reason,
        "extension": Path(track.filepath).suffix.lower(), "max_mb": UploadConfig.load().max_batch_size_mb,
        # The editor itself says what else a split needs (a verified waveform, nothing that stands in the way).
        "can_split": not reason and not busy and track.format == "flac",
        "originals": [{"operation": op.pk, "at": op.finished_at.isoformat(), "size": op.original_size,
                       "retain_until": op.retain_until.isoformat(), "missing": not original_present(op)} for op in kept],
    }
