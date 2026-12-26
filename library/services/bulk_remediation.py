"""Holding or deleting many damaged Tracks at once (docs/MEDIA_UPLOAD_HISTORY.md), from Media Review and from Media Upload
History.

It adds no authority of its own. A hold is ``media_review.decide``; a deletion is ``track_deletion.delete_track`` behind
the safeguards of duplicate resolution. It only ever acts on a Track whose condition is **Damaged** at the moment it acts:
Needs Review and Unknown are not damage, and a Track an operator accepted as-is is left to that operator.

Nothing is automatic. A preview says, for each selected Track, whether it may be acted on and why not, and signs what it
saw. The action takes only those signatures, for a bounded number of Tracks, and looks again: a file repaired or replaced,
a new finding or decision, or a Track that has meanwhile been scheduled or loaded is refused."""
from __future__ import annotations

import logging
import os

from django.core import signing
from django.db import OperationalError, connection, transaction
from django.db.models.deletion import ProtectedError

from library.models import FXCart, MediaRemediation, Track
from library.services import library_audit, media_review
from library.services.library_duplicate_resolution import (CLEANUP_LOCK_TIMEOUT_SECONDS, _LockBudget, _references,
                                                           deletion_blockers)
from library.services.track_deletion import delete_track

log = logging.getLogger(__name__)

HOLD, DELETE = "hold", "delete"
ACTIONS = (HOLD, DELETE)
#: Tracks one selection, one preview request and one action request may name.
SELECTION_MAX, PREVIEW_MAX, APPLY_MAX = 2000, 25, 10
SALT = "library.bulk-remediation"
TOKEN_SECONDS = 3600


class Refused(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _checked_action(action):
    if action not in ACTIONS:
        raise Refused("Unknown action.")
    return action


def _storage_problem(path) -> str:
    """A missing file is damage only if the storage it belongs on is there: with a drive not mounted, every file is
    missing, and nothing may be deleted on that evidence."""
    from library.services.library_reconciliation import library_root
    for folder, what in ((str(library_root()), "the Library folder"), (os.path.dirname(path or ""), "the file's folder")):
        try:
            with os.scandir(folder) as entries:
                if next(entries, None) is None:
                    return f"{what} is empty, so the storage may not be mounted"
        except OSError:
            return f"{what} cannot be read, so the storage may be unavailable"
    return ""


def assess(track_id, action) -> dict:
    """Whether ``action`` may be applied to one Track now, and if not, everything that stands in the way. For a deletion
    the caller of ``apply`` holds the Track's row lock."""
    data = media_review.describe(track_id)
    if data is None:
        return {"track_id": track_id, "title": "", "artist": "", "condition": "", "summary": "", "state": "",
                "eligible": False, "reasons": ["The Track no longer exists."], "review_token": ""}
    condition, state = data["condition"], data["state"]
    reasons = []
    if condition["status"] != media_review.DAMAGED:
        reasons.append(f"it is not confirmed damaged: its condition is {condition['label']}")
    if state == media_review.D.ACCEPTED:
        reasons.append("an operator accepted it as-is; decide that on its Track Detail page")
    if data["managed_by"]:
        reasons.append(f"its audio is managed elsewhere ({data['managed_by']})")
    if MediaRemediation.objects.filter(track_id=track_id, state__in=MediaRemediation.OPEN).exists():
        reasons.append("a repair or replacement of it is in progress")
    path = Track.objects.filter(pk=track_id).values_list("filepath", flat=True).first()
    if action == HOLD:
        if state == media_review.D.HELD and not data["ready2air"]:
            reasons.append("it is already held")
    else:
        references = _references(track_id)
        for kind, label in (("playlists", "playlist"), ("rotations", "fixed rotation slot in")):
            if references[kind]:
                reasons.append(f"it is in the {label} {', '.join(repr(name) for name in references[kind])}")
        track = Track.objects.select_related("artist", "category").filter(pk=track_id).first()
        if track is not None:
            reasons.extend(deletion_blockers(track))
        if FXCart.objects.filter(filepath=path).exists():
            reasons.append("a sound effects cart plays this file")
        if not data["file_present"] and (problem := _storage_problem(path)):
            reasons.append(problem)
    return {"track_id": track_id, "title": data["title"], "artist": data["artist"], "condition": condition["status"],
            "condition_label": condition["label"], "summary": condition["summary"], "state": state,
            "eligible": not reasons, "reasons": reasons, "review_token": data["token"], "path": path}


def preview(action, track_ids, user) -> list:
    """One row per Track, in the order asked. Changes nothing."""
    _checked_action(action)
    if len(track_ids) > PREVIEW_MAX:
        raise Refused(f"Preview at most {PREVIEW_MAX} Tracks in one request.")
    rows = []
    for track_id in track_ids:
        row = assess(track_id, action)
        token, path = row.pop("review_token"), row.pop("path", None)
        row["token"] = signing.dumps([action, user.pk, track_id, token, path], salt=SALT, compress=True) \
            if row["eligible"] else ""
        rows.append(row)
    return rows


def _outcome(track_id, outcome, message="", **extra) -> dict:
    return {"track_id": track_id, "outcome": outcome, "message": message, **extra}


def apply(action, tokens, user, *, need="replace", reason="") -> list:
    """Act on what ``preview`` signed for this operator. Each Track is its own transaction: one refusal or failure neither
    undoes nor stops another. Outcomes: ``done``, ``blocked`` (nothing changed) and ``failed``."""
    _checked_action(action)
    if len(tokens) > APPLY_MAX:
        raise Refused(f"Act on at most {APPLY_MAX} Tracks in one request.")
    if not isinstance(reason, str) or len(reason) > media_review.REASON_MAX_CHARS:
        raise Refused(f"The reason is limited to {media_review.REASON_MAX_CHARS} characters.")
    if action == HOLD and need not in media_review.NEED.values:
        raise Refused("Choose whether the files need repair or replacement.")
    signed = []
    for token in tokens:
        try:
            what, operator, track_id, seen, path = signing.loads(token, salt=SALT, max_age=TOKEN_SECONDS)
        except (signing.BadSignature, TypeError, ValueError):
            raise Refused("The preview has expired or is not valid. Preview the selection again.", 409)
        if what != action or operator != user.pk:
            raise Refused("The preview was made for another action or operator.", 409)
        signed.append((track_id, seen, path))
    results = []
    for track_id, seen, path in signed:
        try:
            run = _hold if action == HOLD else _delete
            results.append(run(track_id, seen, path, user, need, reason))
        except OperationalError:
            if not connection.is_usable():
                raise
            results.append(_outcome(track_id, "blocked", "The Track is in use by another operation. Try again."))
        except Exception as exc:
            log.exception("bulk %s of Track %s failed", action, track_id)
            results.append(_outcome(track_id, "failed", f"{type(exc).__name__}. Nothing is known to have changed."))
    return results


CHANGED = "The file, its findings or its review changed since the preview."


def _hold(track_id, seen, path, user, need, reason) -> dict:
    row = assess(track_id, HOLD)
    if not row["eligible"]:
        return _outcome(track_id, "blocked", "; ".join(row["reasons"]))
    if row["review_token"] != seen or row["path"] != path:
        return _outcome(track_id, "blocked", CHANGED)
    try:
        media_review.decide(track_id, "hold", user=user, token=seen, reason=reason, need=need)
    except media_review.Refused as exc:
        return _outcome(track_id, "blocked", str(exc))
    return _outcome(track_id, "done", "Held.")


def _delete(track_id, seen, path, user, need, reason) -> dict:
    # The budget covers what can wait for a lock: the row and the deletion.  Not the reads in between, one of which streams
    # from a server-side cursor that the wrapper's extra statement cannot share.
    budget = _LockBudget(CLEANUP_LOCK_TIMEOUT_SECONDS)
    with transaction.atomic():
        with connection.execute_wrapper(budget):
            track = Track.objects.select_for_update().filter(pk=track_id).first()
        if track is None:
            return _outcome(track_id, "blocked", "The Track no longer exists.")
        row = assess(track_id, DELETE)               # again, under the lock
        if not row["eligible"]:
            return _outcome(track_id, "blocked", "; ".join(row["reasons"]))
        if row["review_token"] != seen or row["path"] != path or track.filepath != path:
            return _outcome(track_id, "blocked", CHANGED)
        try:
            with connection.execute_wrapper(budget):
                cleanup = delete_track(track, remove_source=True, cleanup_lock_timeout=CLEANUP_LOCK_TIMEOUT_SECONDS)
        except ProtectedError:
            return _outcome(track_id, "blocked", "Something else still refers to it.")
        library_audit.record("bulk_damaged_delete", user=user, level="warning",
                             title=f"Damaged Track {track_id} deleted: {row['artist']} - {row['title']}", outcome="deleted",
                             detail={"track_id": track_id, "title": row["title"], "artist": row["artist"],
                                     "finding": row["summary"]})
    # The source file is removed after the commit, so only now is it known what became of it.
    said = {"removed": "Track and audio file deleted.", "missing": "Track deleted; its audio file was already gone.",
            "failed": "Track deleted, but its audio file could not be removed.", "pending": "Track deleted."}
    return _outcome(track_id, "done", said.get(cleanup.status, "Track deleted; its audio file was kept (see Library "
                                                                "Reconciliation)."), cleanup=cleanup.status)


def select(selection) -> dict:
    """The Track ids a selection names: ticked ones, or explicitly everything that matches the filters of one of the two
    lists, as it is at this moment."""
    from library.services import upload_report

    if not isinstance(selection, dict):
        raise Refused("Nothing is selected.")
    if "ids" in selection:
        values = selection["ids"]
        if not isinstance(values, list) or not all(type(value) is int and value > 0 for value in values):
            raise Refused("Invalid selection.")
        ids = list(dict.fromkeys(values))
    elif "upload_filters" in selection:
        filters = upload_report.clean(selection["upload_filters"] or {})
        try:
            rows = upload_report.filtered(filters).filter(result="imported", track__filepath__isnull=False)
            ids = list(dict.fromkeys(rows.order_by("pk").values_list("track_id", flat=True)[:SELECTION_MAX * 2]))
        except upload_report.Refused as exc:
            raise Refused(str(exc))
    elif "review_filters" in selection:
        given = selection["review_filters"] or {}
        state = given.get("state") or media_review.NEEDS_REVIEW
        finding = given.get("finding") or ""
        category = str(given.get("category") or "")
        listed = {*media_review.FINDINGS, "not_inspected", media_review.CONFIRMED} - {"flac_mismatch", "range"}
        if state not in media_review.STATES or finding and finding not in listed or category and not category.isdecimal():
            raise Refused("Unknown filter")
        rows = media_review.matching(state=state, finding=finding, category=int(category) if category else None,
                                     ready=given.get("ready") if given.get("ready") in ("yes", "no") else "",
                                     format=str(given.get("format") or ""), q=str(given.get("q") or "").strip()[:100])
        ids = list(rows.order_by("pk").values_list("pk", flat=True)[:SELECTION_MAX + 1])
    else:
        raise Refused("Nothing is selected.")
    if len(ids) > SELECTION_MAX:
        raise Refused(f"More than {SELECTION_MAX} Tracks match. Narrow the filters and do it in parts.")
    return {"ids": ids, "total": len(ids)}
