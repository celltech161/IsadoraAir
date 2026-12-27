"""Media Upload History (docs/MEDIA_UPLOAD_HISTORY.md): what operators imported, what came of each file, and what is known
about it since. The only writer of ``UploadSession`` and ``UploadItem``.

It decides nothing and changes no Track, file, analysis, check, hold or decision. Ingestion records what happened to each
file. The background analyzer qualifies the Tracks: it keeps a compact summary of the condition that
``media_review.condition`` gives, and looks for a hidden track in the envelope it has just written. Reports read those
summaries and the database; they open no audio and no waveform file."""
from __future__ import annotations

import logging
import os
import uuid
from dataclasses import asdict
from datetime import timedelta

from django.core.files.uploadedfile import UploadedFile
from django.db import connection, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Greatest
from django.http.multipartparser import MultiPartParser
from django.utils import timezone

from library.models import (MediaPlaybackIncident, MediaRemediation, Track, TrackAnalysisJob, UploadConfig, UploadItem,
                            UploadSession)
from library.services import (audio_identity, hidden_track_detection, integrity_checks, media_integrity, media_review)

log = logging.getLogger(__name__)
R, A, C, H = UploadItem.Result, UploadItem.Analysis, UploadItem.Condition, UploadItem.Hidden

#: Files one session may name, and so the most one report upload can create before it has sent anything.
MAX_FILES = 5000
#: An unfinished upload from which nothing has arrived for this long is shown as interrupted.
IDLE = timedelta(minutes=60)
#: Tracks qualified in one pass of the worker.
PASS_LIMIT = 500
#: Hidden gaps kept per file, strongest first.
SPANS = 3
#: The longest a new file's frame headers are read for.
SCREEN_SECONDS = 120
#: Tries at writing one Track's result into the report, and the wait after each one that fails.
QUALIFY_ATTEMPTS = 5
RETRY_AFTER = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15), timedelta(minutes=60))
#: The finding of a file whose result never could be written.
NOT_RECORDED = "not_recorded"
NOT_RECORDED_SUMMARY = ("The result could not be recorded in this report. See the Track's current condition in Track "
                        "Detail; analyzing it again there also retries this report.")
#: Earlier imports of the same content looked through for one whose file still holds it.
SAME_CONTENT_LOOKS = 20


class Refused(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _cut(value, field, model=UploadItem) -> str:
    return str(value or "").replace("\x00", "")[:model._meta.get_field(field).max_length]


# --------------------------------------------------------------- ingestion

def user_name(user) -> str:
    return (user.get_full_name() or user.get_username()) if user is not None and user.is_authenticated else ""


def register(user, files, *, source=UploadSession.Source.BROWSER, key=None, cd_rip_job_id=None) -> UploadSession:
    """A session and one pending entry per file, ``(name, size or None)``, before any of them is sent. The same ``key``
    again is the same session, so a repeated request creates nothing."""
    files = list(files)
    if len(files) > MAX_FILES:
        raise Refused(f"One upload can list at most {MAX_FILES} files.")
    user = user if user is not None and user.is_authenticated else None
    now = timezone.now()
    with transaction.atomic():
        session, created = UploadSession.objects.get_or_create(key=key or uuid.uuid4(), defaults={
            "source": source, "uploaded_by": user, "uploaded_by_name": _cut(user_name(user), "uploaded_by_name",
                                                                             UploadSession),
            "created_at": now, "last_activity_at": now, "selected_count": len(files), "cd_rip_job_id": cd_rip_job_id})
        if not created:
            if session.source != source or session.uploaded_by_id != getattr(user, "pk", None):
                raise Refused("That upload belongs to someone else.", 403)
            return session
        UploadItem.objects.bulk_create(
            [UploadItem(session=session, position=position, created_at=now, size_bytes=size,
                        original_filename=_cut(name, "original_filename")) for position, (name, size) in enumerate(files)],
            batch_size=500)
    return session


def session_of(key, user) -> UploadSession:
    """The session a browser names, if it is this user's."""
    try:
        key = uuid.UUID(str(key))
    except ValueError:
        raise Refused("Unknown upload.", 404)
    session = UploadSession.objects.filter(key=key, source=UploadSession.Source.BROWSER).first()
    if session is None:
        raise Refused("Unknown upload.", 404)
    if session.uploaded_by_id != user.pk:
        raise Refused("That upload belongs to someone else.", 403)
    return session


def activity(session) -> None:
    """A request of the upload has arrived: it is not finished, whatever was said before."""
    UploadSession.objects.filter(pk=session.pk).update(last_activity_at=timezone.now(), closed_at=None, note="")


def _arrives_as(listed) -> set:
    """The names under which the file a browser listed as ``listed`` can reach the server. A browser writes a quote or a
    line break in a file name as %22, %0D or %0A, and Django keeps only what follows a slash or backslash, undoes HTML
    character references, drops unprintable characters and shortens a very long name."""
    names = {listed}
    for sent in (listed, listed.replace("\r", "%0D").replace("\n", "%0A").replace('"', "%22")):
        if safe := MultiPartParser.sanitize_file_name(None, sent):
            names.add(UploadedFile(name=safe).name)
    return names


def lock_item(session, position, name) -> UploadItem:
    """Inside the caller's transaction, which then does the whole file: a repeat of the same request waits for it and
    then finds the answer."""
    item = UploadItem.objects.select_for_update().filter(session=session, position=position).first()
    if item is None or _cut(name, "original_filename") not in _arrives_as(item.original_filename):
        raise Refused("The file does not match the list this upload was started with.", 409)
    return item


def imported(item, track, *, sha256="", size=None, duplicate_of=None, duplicate_source=None) -> None:
    now = timezone.now()
    item.result, item.message, item.imported_at = R.IMPORTED, "", now
    item.track_id = track.pk
    item.sha256, item.duplicate_of, item.duplicate_source = sha256, duplicate_of, duplicate_source
    item.imported_source = audio_identity.stat_source(track.filepath)
    if size is not None:
        item.size_bytes = size
    item.title = _cut(track.title, "title")
    item.artist_name = _cut(track.artist.name if track.artist_id else "", "artist_name")
    item.album_title = _cut(track.album.title if track.album_id else "", "album_title")
    item.genre_name = _cut(track.genre.name if track.genre_id else "", "genre_name")
    item.year = track.year if track.year and 0 < track.year < 32768 else None
    item.category_code = _cut(track.category.code if track.category_id else "", "category_code")
    item.format = _cut(track.format, "format")
    item.duration_seconds = track.duration_seconds
    item.analysis, item.hidden_state = A.PENDING, H.PENDING
    item.save()


def not_imported(item, result, message) -> None:
    item.result, item.message = result, _cut(message, "message")
    item.save(update_fields=["result", "message"])


def fail_unsent(session, positions, result, message) -> None:
    """The entries of a request that was refused as a whole. What another request has imported stays."""
    UploadItem.objects.filter(session=session, position__in=positions).exclude(result=R.IMPORTED).update(
        result=result, message=_cut(message, "message"))


def settle(session) -> None:
    now = timezone.now()
    with transaction.atomic():
        row = UploadSession.objects.select_for_update().filter(pk=session.pk).first()
        if row is not None and not row.items.filter(result=R.PENDING).exists():
            UploadSession.objects.filter(pk=row.pk).update(closed_at=now, last_activity_at=now)


def give_up(session, reason) -> int:
    """The upload stopped: what was not received is recorded as such. A file whose request is still being worked on is
    locked, so this waits for it and leaves its answer."""
    reason = _cut(reason, "note", UploadSession) or "The upload stopped before this file was sent."
    now = timezone.now()
    with transaction.atomic():
        count = UploadItem.objects.filter(session=session, result=R.PENDING).update(
            result=R.NOT_RECEIVED, message=_cut(reason, "message"))
        UploadSession.objects.filter(pk=session.pk).update(closed_at=now, last_activity_at=now,
                                                           note=reason if count else "")
    return count


def existing_copy(sha256, exclude_item=None):
    """``(track_id, witness)`` of an earlier import with exactly this content whose Track is still there, or two Nones.
    The witness is of that Track's file when it is still the very file that was imported then, so that it holds the content
    now. Without one the match is only a matter of record: the file was replaced, repaired or converted since. Nothing is
    read."""
    if not sha256:
        return None, None
    rows = UploadItem.objects.filter(sha256=sha256, result=R.IMPORTED, track__filepath__isnull=False)
    if exclude_item is not None:
        rows = rows.exclude(pk=exclude_item.pk)
    of_record = None
    for track_id, imported_as, path in rows.order_by("pk").values_list(
            "track_id", "imported_source", "track__filepath")[:SAME_CONTENT_LOOKS]:
        of_record = of_record or track_id
        witness = audio_identity.stat_source(path)
        if audio_identity.same_content_witness(imported_as, witness):
            return track_id, witness
    return of_record, None


# --------------------------------------------------------------- CD rips and the import command

def _never_breaks(record):
    """An import that works is not failed because its history could not be written."""
    def wrapper(*args, **kwargs):
        try:
            return record(*args, **kwargs)
        except Exception as exc:
            log.warning("upload history: not recorded: %s: %s", type(exc).__name__, exc)
            return None
    return wrapper


def _append(session, name) -> UploadItem:
    position = session.items.count()
    item = UploadItem.objects.create(session=session, position=position, created_at=timezone.now(),
                                     original_filename=_cut(name, "original_filename"))
    UploadSession.objects.filter(pk=session.pk).update(selected_count=position + 1, last_activity_at=timezone.now())
    return item


def _size(path):
    try:
        return os.stat(path).st_size
    except OSError:
        return None


def _cd_label(number) -> str:
    return f"CD track {number:02d}"


@_never_breaks
def cd_rip_started(job, user) -> None:
    """The tracks the operator asked for, listed before the disc is read."""
    tracks = sorted((job.album_meta or {}).get("tracks", []), key=lambda t: int(t.get("position") or 0))
    register(user, [(f"{_cd_label(int(t.get('position') or 0))}: {t.get('title') or ''}", None) for t in tracks],
             source=UploadSession.Source.CD_RIP, cd_rip_job_id=job.pk)


@_never_breaks
def cd_rip_track(job_id, number, track) -> None:
    session = UploadSession.objects.filter(cd_rip_job_id=job_id).first()
    if session is None:
        return
    with transaction.atomic():
        item = session.items.filter(original_filename__startswith=_cd_label(number), result=R.PENDING).first() \
            or _append(session, _cd_label(number))
        imported(item, track, size=_size(track.filepath))
    activity(session)


@_never_breaks
def cd_rip_ended(job_id, reason="") -> None:
    session = UploadSession.objects.filter(cd_rip_job_id=job_id).first()
    if session is None:
        return
    give_up(session, reason or "The rip ended without this track.")


class CommandImport:
    """One run of ``import_songs``. The session is made when there is first something new to record, so that a run over
    files that are all in the Library already leaves no entry."""

    def __init__(self):
        self.session = None

    def _item(self, path) -> UploadItem:
        if self.session is None:
            now = timezone.now()
            self.session = UploadSession.objects.create(source=UploadSession.Source.COMMAND, created_at=now,
                                                        last_activity_at=now)
        return _append(self.session, os.path.basename(str(path)))

    @_never_breaks
    def imported(self, path, track) -> None:
        imported(self._item(path), track, size=_size(path))

    @_never_breaks
    def rejected(self, path, reason) -> None:
        item = self._item(path)
        item.size_bytes = _size(path)
        item.result, item.message = R.REJECTED, _cut(reason, "message")
        item.save(update_fields=["size_bytes", "result", "message"])

    @_never_breaks
    def finish(self) -> None:
        if self.session is not None:
            settle(self.session)


# --------------------------------------------------------------- qualification (background analyzer)

_CHANGES = [f"track__{row}__{stamp}" for row, stamps in (
    ("analysis_job", ("requested_at", "started_at", "finished_at")),
    ("integrity_check", ("requested_at", "finished_at")),
    ("playback_check", ("requested_at", "finished_at"))) for stamp in stamps]


def stale():
    """Imported files whose Track has had something happen to it since they were last looked at. Database only."""
    since = OuterRef("checked_at")
    happened = (Q(checked_at__isnull=True) | Q(changed__gt=F("checked_at"))
                | Exists(MediaPlaybackIncident.objects.filter(track_id=OuterRef("track_id"), detected_at__gt=since))
                | Exists(MediaRemediation.objects.filter(track_id=OuterRef("track_id"), finished_at__gt=since)))
    # A try that failed waits for its time, whatever has happened meanwhile.
    due = Q(retry_at__lte=timezone.now()) | (Q(retry_at__isnull=True) & happened)
    return (UploadItem.objects.filter(result=R.IMPORTED)
            .filter(Exists(Track.objects.filter(pk=OuterRef("track_id"))))
            .annotate(changed=Greatest(*_CHANGES))
            .filter(due))


def reconcile(limit=PASS_LIMIT) -> int:
    """Qualify what is out of date, oldest upload first. One failure never stops the rest or the worker."""
    ids = []
    for track_id in stale().order_by("pk").values_list("track_id", flat=True).iterator(chunk_size=500):
        if track_id not in ids:
            ids.append(track_id)
            if len(ids) >= limit:
                break
    for track_id in ids:
        qualify_safely(track_id)
    return len(ids)


def reconcile_safely() -> None:
    try:
        reconcile()
    except Exception as exc:                             # a report's bookkeeping never stops analysis
        if not connection.is_usable():
            raise
        log.warning("upload history: reconciliation failed: %s: %s", type(exc).__name__, exc)


def qualify_safely(track_id, payload=None) -> None:
    try:
        qualify(track_id, payload)
    except Exception as exc:
        if not connection.is_usable():
            raise                                        # the worker's lock went with the connection
        log.warning("upload history: Track %s not qualified: %s: %s", track_id, type(exc).__name__, exc)
        try:
            _put_off(track_id)
        except Exception as again:                       # a report's bookkeeping never stops analysis
            if not connection.is_usable():
                raise
            log.warning("upload history: Track %s: failure not noted: %s: %s", track_id, type(again).__name__, again)


def _put_off(track_id) -> None:
    """A qualification that failed is tried again later. After ``QUALIFY_ATTEMPTS`` it is recorded as not made, so that
    no report says Analyzing for ever; whatever next happens to the Track starts a new round. Only report rows are
    written: analysis, checks and decisions stay as they are."""
    now = timezone.now()
    state = TrackAnalysisJob.objects.filter(track_id=track_id).values_list("state", flat=True).first()
    for item in UploadItem.objects.filter(track_id=track_id, result=R.IMPORTED):
        attempts = 1 if item.qualify_attempts >= QUALIFY_ATTEMPTS else item.qualify_attempts + 1
        values = {"qualify_attempts": attempts, "checked_at": now, "retry_at": None}
        if attempts < QUALIFY_ATTEMPTS:
            values["retry_at"] = now + RETRY_AFTER[attempts - 1]
        else:
            values.update(condition=C.UNKNOWN, summary=NOT_RECORDED_SUMMARY, codes=[NOT_RECORDED],
                          hidden_state=H.UNAVAILABLE, hidden={},
                          analysis={"completed": A.COMPLETE, "failed": A.FAILED}.get(state, item.analysis))
        UploadItem.objects.filter(pk=item.pk, result=R.IMPORTED).update(**values)


def _screen(track) -> bool:
    """A file that ends early can decode without an error, so a verified import is not yet known to be whole. Its frame
    headers say so at the price of reading it once; nothing is decoded. A file they speak against, or that could not be
    read, gets the ordinary integrity check, whose answer is the one shown everywhere."""
    source = audio_identity.stat_source(track.filepath)
    report = media_integrity.missing_audio(track.filepath, timeout=SCREEN_SECONDS)
    found = sorted(report.codes & media_integrity.AUDIO_FINDINGS)
    if report.status == media_integrity.INSPECTED and not found:
        return False
    integrity_checks.request_for_import(track.pk, {"codes": found, "source": source})
    return True


def _hidden(item, witness, envelope, enabled):
    """(state, record). Advisory: it names a quiet gap and where audio resumes, and changes nothing."""
    loaded = envelope.loaded
    source = (loaded.payload.get("source") if loaded is not None else None)
    if witness is None or not source or not audio_identity.same_witness(source, witness) or not envelope.verdict.displayable:
        return H.UNAVAILABLE, {}
    settings = hidden_track_detection.DetectionSettings()
    record = {"version": hidden_track_detection.DETECTOR_VERSION, "settings": asdict(settings), "source": source,
              "analysis": loaded.payload.get("analysis"), "verified": envelope.verified}
    if item.hidden_state in (H.NONE, H.FOUND) and all(item.hidden.get(name) == value for name, value in record.items()):
        return item.hidden_state, item.hidden            # the same audio, envelope and detector: the same answer
    if not enabled:
        return H.DISABLED, {}
    try:
        candidates, corrected = hidden_track_detection.scan_envelope(loaded, envelope.verdict, settings)
    except Exception as exc:
        log.warning("upload history: hidden track detection failed for Track %s: %s", item.track_id, exc)
        return H.FAILED, record
    record["mono_corrected"] = bool(corrected)
    record["spans"] = [{
        "gap_start": round(c.silence_start, 2), "gap_seconds": round(c.silence_duration, 2),
        "resumed_at": round(c.resumed_start, 2), "resumed_seconds": round(c.resumed_duration, 2),
        "strength": c.strength} for c in candidates[:SPANS]]
    return (H.FOUND if candidates else H.NONE), record


def _codes(found, witness, summary) -> list:
    codes = [finding["code"] for finding in found if not finding["outdated"]]
    if witness is not None and witness["size"] == 0:
        codes.append("empty")
    if "flac_mismatch" in codes and summary == media_review._SAID["flac_short"][1]:
        codes.append("flac_short")
    return list(dict.fromkeys(codes))


def qualify(track_id, payload=None) -> None:
    """Bring the entries of one Track up to date."""
    checked = timezone.now()                             # before reading: what changes meanwhile is looked at again
    items = list(UploadItem.objects.filter(track_id=track_id, result=R.IMPORTED))
    track = media_review._load(track_id) if items else None
    if track is None:
        return
    witness = audio_identity.stat_source(track.filepath)
    job = getattr(track, "analysis_job", None)
    if job is None:
        analysis = A.COMPLETE if track.next_start_seconds is not None else A.PENDING
    else:
        analysis = {"completed": A.COMPLETE, "failed": A.FAILED}.get(job.state, A.PENDING)
    if analysis == A.COMPLETE and getattr(track, "integrity_check", None) is None \
            and any(item.qualified_at is None for item in items) and _screen(track):
        track = media_review._load(track_id)
        job = getattr(track, "analysis_job", None)
    envelope = hidden_track_detection.envelope_of(track, payload) if analysis != A.PENDING else None
    if envelope is None:
        status, summary, codes = C.ANALYZING, "", []
    else:
        found = media_review.findings(track, witness, waveform=envelope.verdict)
        said = media_review.condition(track, witness, found=found, waveform=envelope.verdict)
        status, summary = said["status"], said["summary"]
        codes = _codes(found, witness, summary)
    enabled = UploadConfig.load().hidden_track_detection
    for item in items:
        values = {"analysis": analysis, "condition": status, "summary": _cut(summary, "summary"), "codes": codes,
                  "analysis_outcome": _cut((job.result or {}).get("outcome") if job else "", "analysis_outcome"),
                  "checked_at": checked, "qualify_attempts": 0, "retry_at": None}
        if analysis != A.PENDING:
            values["hidden_state"], values["hidden"] = _hidden(item, witness, envelope, enabled)
        elif item.hidden_state not in (H.NONE, H.FOUND):
            values["hidden_state"] = H.PENDING
        if item.qualified_at is None and status != C.ANALYZING:
            values.update(qualified_at=checked, original_condition=status, original_codes=codes,
                          original_summary=values["summary"], original_hidden_state=values["hidden_state"])
        UploadItem.objects.filter(pk=item.pk, result=R.IMPORTED).update(**values)


# --------------------------------------------------------------- report history

def unqualified():
    """Imported files whose Track still exists and whose qualification is not finished."""
    return UploadItem.objects.filter(Q(condition="") | Q(condition=C.ANALYZING), result=R.IMPORTED).filter(
        Exists(Track.objects.filter(pk=OuterRef("track_id"))))

def state_of(session, counts, now=None) -> str:
    """One word for a session, from its row and counts. Read only."""
    if counts["pending"]:
        return "interrupted" if session.closed_at or (now or timezone.now()) - session.last_activity_at > IDLE \
            else "uploading"
    if counts["analyzing"]:
        return "qualifying"
    return "incomplete" if counts["not_received"] else "complete"


def delete_sessions(ids) -> dict:
    """Remove report history, and nothing else: no Track, file, play record, decision, hold or analysis job. A session
    that is still arriving or still being qualified is left: work is still being recorded in it."""
    now = timezone.now()
    deleted, refused = [], []
    for pk in ids:
        with transaction.atomic():
            session = UploadSession.objects.select_for_update().filter(pk=pk).first()
            if session is None:
                continue
            arriving = session.closed_at is None and now - session.last_activity_at <= IDLE \
                and session.items.filter(result=R.PENDING).exists()
            if arriving or unqualified().filter(session_id=pk).exists():
                refused.append(pk)
                continue
            UploadSession.objects.filter(pk=pk).delete()
            deleted.append(pk)
    return {"deleted": deleted, "refused": refused}
