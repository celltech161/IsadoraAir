"""Delete audio files that no Track has (docs/LIBRARY_RECONCILIATION.md), and decide about what is left of deleted Tracks.

``preview`` names the selected files of the latest scan and says which can be deleted, with a signed token for exactly these files as the
scan saw them (this operator, one hour). ``apply`` checks everything again for each file and removes it as the file of a deleted Track is
removed (``track_deletion.remove_unregistered_source``): under the path's registration lock, only this very file, only if no Track has it."""
import os
import stat

from django.core import signing
from django.db import DatabaseError, transaction

from library.models import FXCart
from library.services import library_audit, library_reconciliation as reconciliation, source_paths, track_deletion
from library.services.library_registration import Refused, _check, _root

TOKEN_SALT = "library.reconciliation.delete-unregistered.v1"
TOKEN_MAX_AGE_SECONDS = 60 * 60
MAX_SELECTIONS = 50
#: The page shows this many of what is left of deleted Tracks. Those that need a decision come first, and the next ones move up.
SHOWN = 200


def _deletable(path, witness, root, path_owner) -> None:
    _check(path, witness, root, path_owner)              # as before registering it: this very file, nobody's, not arriving
    if witness[5] != 1:
        raise Refused("The file has more than one name on the disk, so another program may use it.")
    if FXCart.objects.filter(filepath=path).exists():
        raise Refused("A sound effects cart plays this file.")


def notes(findings) -> dict:
    """``{finding id: what is known}`` for the unregistered files that are left of deleted Tracks."""
    paths = [f["file"]["path"] for f in findings if f["type"] == "unregistered" and f.get("file")]
    known = {row.filepath: row for row, exact in track_deletion.open_notes(filepath__in=paths) if exact} if paths else {}
    return {f["id"]: described(known[f["file"]["path"]]) for f in findings
            if f["type"] == "unregistered" and f.get("file") and f["file"]["path"] in known}


def described(row) -> dict:
    waiting = row.state == row.State.PENDING
    result = track_deletion.SourceCleanup(None, row.outcome or "pending", row.error)
    why = track_deletion.REASONS.get(result.status) or (f"it could not be removed ({row.error})" if row.error else "")
    gone = row.outcome in track_deletion.FINISHED        # listed for its waveform
    if gone:
        why = "its audio file is gone, but its waveform could not be removed"
    elif not why:
        why = "the request ended before the file was removed"
    return {"id": row.pk, "track_id": row.deleted_track_id, "title": row.title, "artist": row.artist,
            "at": row.created_at.isoformat(), "by": row.requested_by_name, "waiting": waiting, "file": not gone, "reason": why, "attempts": row.attempts}


def left(**only) -> list:
    """What is left of deleted Tracks, at most ``SHOWN``. ``retry``: trying again can help; it can only remove the file that was meant."""
    return [{**described(row), "rel": library_audit.library_relative(row.filepath), "exact": exact,
             "retry": (exact or row.outcome in track_deletion.FINISHED) and row.state == row.State.ATTENTION
             and row.outcome not in ("retained_invalid_path",)}
            for row, exact in track_deletion.open_notes(limit=SHOWN, **only)]


def left_total(shown) -> int:
    """How many there are, if the page does not show them all."""
    return len(shown) if len(shown) < SHOWN else track_deletion.open_count()


def preview(report, finding_ids, *, user) -> dict:
    ids = list(dict.fromkeys(finding_ids)) if isinstance(finding_ids, list) and all(isinstance(i, str) for i in finding_ids) else []
    if not ids:
        raise Refused("Select at least one file.", 400)
    if len(ids) > MAX_SELECTIONS:
        raise Refused(f"At most {MAX_SELECTIONS} files at a time.", 400)
    found = {f["id"]: f for f in report["findings"] if f["type"] == "unregistered"}
    if unknown := [i for i in ids if i not in found]:
        raise Refused(f"{len(unknown)} of the selected files are not in this scan's list of unregistered files.", 400)
    root, (path_owner, _), files, signed = _root(), reconciliation._protection_predicates(), [], []
    known = notes([found[i] for i in ids])
    for finding_id in ids:
        file = found[finding_id]["file"]
        row = {"finding": finding_id, "rel": file["rel"], "size": file["size"], "deleted_track": known.get(finding_id),
               "relink": bool(found[finding_id].get("relink_candidate"))}
        try:
            if not file.get("witness"):
                raise Refused("This scan is from an earlier release. Run Reconciliation again.")
            _deletable(file["path"], file["witness"], root, path_owner)
            signed.append([finding_id, file["path"], file["witness"]])
        except Refused as exc:
            row["error"] = str(exc)
        files.append(row)
    return {"files": files, "max": MAX_SELECTIONS, "token": signing.dumps(
        {"u": user.pk, "scan": report["scan_id"], "files": signed}, salt=TOKEN_SALT, compress=True) if signed else None}


def _delete(path, witness, *, root, path_owner, user):
    """One file, in its own transaction. The result is final when this returns (outside any other transaction)."""
    with transaction.atomic():
        source_paths.acquire(path, transaction.get_connection().alias, timeout_ms=source_paths.CLEANUP_LOCK_TIMEOUT_MS)
        _deletable(path, witness, root, path_owner)
        return track_deletion.remove_unregistered_source(path, expected=(*witness[:5], stat.S_IFREG), requested_by=user.username)


def apply(token, confirm, *, user) -> dict:
    try:
        plan = signing.loads(token, salt=TOKEN_SALT, max_age=TOKEN_MAX_AGE_SECONDS)
    except signing.SignatureExpired:
        raise Refused("This preview is more than an hour old. Open it again.") from None
    except (signing.BadSignature, TypeError, AttributeError):
        raise Refused("This request does not belong to a preview.", 400) from None
    if plan["u"] != user.pk:
        raise Refused("This preview belongs to someone else.", 403)
    if confirm is not True:
        raise Refused("Confirm the permanent deletion first.", 400)
    report = reconciliation.load_report()
    if report is None or report["scan_id"] != plan["scan"]:
        raise Refused("A newer scan replaced the one this preview was made from. Open it again.")
    root, (path_owner, _), results = _root(), reconciliation._protection_predicates(), []
    for finding, path, witness in plan["files"]:
        row = {"finding": finding, "rel": os.path.relpath(path, root)}
        try:
            done = _delete(path, witness, root=root, path_owner=path_owner, user=user)
            row.update(outcome=done.outcome, message=done.message)
        except Refused as exc:
            row.update(outcome="blocked", message=f"Not deleted. {exc}")
        except (OSError, DatabaseError) as exc:
            row.update(outcome="blocked", message=f"Not deleted. {exc}" if isinstance(exc, source_paths.PathFenced) else
                       f"Not deleted: it could not be checked now ({type(exc).__name__}). Try again.")
        results.append(row)
    gone = [row for row in results if row["outcome"] in (track_deletion.DELETED, track_deletion.MISSING)]
    library_audit.record(
        "reconciliation.delete_unregistered", user=user, outcome="deleted" if gone else "refused", level="warning",
        title=f"{len(gone)} of {len(results)} unregistered file(s) deleted from the disk",
        detail={"scan_id": plan["scan"], "files": [{"file": row["rel"], "outcome": row["outcome"]} for row in results]})
    return {"results": results, "deleted": len(gone)}


def decide(note_id, action, *, user) -> None:
    """Keep the file of a deleted Track, or try again to remove it."""
    if type(note_id) is not int or action not in ("keep", "retry"):
        raise Refused("Unknown action.", 400)
    known = {row["id"]: row for row in left(pk=note_id)}
    if note_id not in known or action == "retry" and known[note_id]["file"] and not known[note_id]["exact"]:
        raise Refused("This file has been dealt with, or it is not the same file any more. Reload the page.")
    if not track_deletion.decide(note_id, keep=action == "keep", by=user.username):
        raise Refused("This file has been dealt with already. Reload the page.")
    row = known[note_id]
    library_audit.record(f"track_cleanup.{action}", user=user, outcome="kept" if action == "keep" else "requested",
                         title=f"The audio file of deleted Track {row['track_id'] or ''}: {'kept' if action == 'keep' else 'try again'}",
                         detail={"file": row["rel"], "track_id": row["track_id"]})
