"""Which recent recording issues are current, and acknowledging a settled one (roadmap 2.1, r0163).

Web side only, and imported only inside web functions: the recorder keeps running the previous release after an
update and must never need this module or its table. Nothing here writes to a recording, its file, its
publication or its Library registration.

Two rules run through every function below.

* Nothing is cleared on stored evidence alone. An acknowledgment, or a completed deletion, takes an issue out of
  the current list only while the evidence it rests on is true *now*: the recording is settled, its folder is the
  recorded storage (checked against the recorder's own publication binding), and, for a deletion, the original
  file is absent from that folder.
* An acknowledgment names one exact state of one recording. Its key is a digest of the full issue evidence (the
  attempt count, error, result and publication included), the row's PostgreSQL version and the database's
  identity; it is honoured only within a bounded distance of the transaction clock it was made at. A changed
  issue, a new attempt with the same words, a restored or recreated database, or a reused row version does not
  inherit it. Invalidation is conservative: the worst outcome is an issue the operator must acknowledge again."""
import hashlib
import json
import os
import stat

from django.db import connection
from django.db.models.expressions import RawSQL

from aircheck.manual.authority import write_authority
from aircheck.models import ManualRecordingIssueAcknowledgement as Acknowledgement
from aircheck.models import ManualRecordingLeg

# Leg states in which the recorder has no further finalization of its own to do.
SETTLED_STATES = ("published", "quarantined", "missing")
# The recorder's private directory, a child of the destination, whose inode its storage binding records.
PRIVATE_DIRECTORY = ".manual-aircheck-publish-v1"
# A 32-bit row version repeats only after that many transactions; an acknowledgment older than half of that is
# no longer trusted to name the row it was made on.
XID_WINDOW = 2 ** 31


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


# --- identity ---------------------------------------------------------------------------------------------

def _with_revision(queryset):
    table = ManualRecordingLeg._meta.db_table
    return queryset.annotate(revision=RawSQL(f'"{table}".xmin::text::bigint', []))


def _legs(ids):
    return {str(leg.pk): leg for leg in _with_revision(
        ManualRecordingLeg.objects.filter(pk__in=list(ids)).select_related("recording"))}


def problem_of(leg) -> str:
    return leg.problem or str((leg.result or {}).get("error") or "")


def database_state():
    """(this database's identity, the next transaction number) -- read without assigning a transaction id.

    The identity is the database's own OID, new for a database that was dropped and recreated (a logical
    restore); the transaction number only increases within one cluster's history."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT (SELECT oid::bigint FROM pg_database WHERE datname = current_database()), "
                       "pg_snapshot_xmax(pg_current_snapshot())::text::bigint")
        return cursor.fetchone()


def evidence(leg) -> list:
    """Everything that makes this the issue it is."""
    return [str(leg.pk), str(leg.recording_id), leg.ordinal, leg.attempts, leg.state, leg.library_state,
            str(leg.library_track_id), leg.recovered, str(leg.claim), leg.due.isoformat() if leg.due else None,
            leg.problem, leg.result, leg.publication]


def revision_of(leg, database) -> str:
    """The exact state the page shows and a POST must echo."""
    raw = json.dumps([database[0], int(leg.revision), evidence(leg)], sort_keys=True, separators=(",", ":"),
                     default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _fresh(row, database) -> bool:
    return 0 <= database[1] - row.database_xid < XID_WINDOW


# --- storage ----------------------------------------------------------------------------------------------

def storage_confirmed(leg, memo=None) -> bool:
    """The destination is the storage the recorder bound for this recording.

    The recorder persists ``{"path", "mount", "root_inode"}``: the validated output directory, the mount source
    it must be on, and the inode of its private child directory (``PRIVATE_DIRECTORY``), which is the
    publication scope. This re-checks the same facts read only: the folder and its private child are real
    directories on one mount and device, the child's inode is the recorded one and it is private, and the mount
    is the recorded source. A field that was not recorded, or a check that cannot be made, is not confirmation."""
    destination = (leg.recording.applied or {}).get("destination")
    if not isinstance(destination, dict):
        return False
    path, mount, inode = destination.get("path"), destination.get("mount"), destination.get("root_inode")
    if not (isinstance(path, str) and os.path.isabs(path) and isinstance(mount, str) and mount
            and isinstance(inode, int) and not isinstance(inode, bool)):
        return False
    key = (path, mount, inode)
    if memo is not None and key in memo:
        return memo[key]
    result = _scope_matches(path, mount, inode)
    if memo is not None:
        memo[key] = result
    return result


def _scope_matches(path, mount, inode) -> bool:
    from aircheck.manual import storage

    output = child = None
    try:
        output = storage._directory_fd(path)
        child = storage._directory_fd(PRIVATE_DIRECTORY, parent=output)
        located, private = storage._identity(output), storage._identity(child)
        info = os.fstat(child)
        return bool(located[:2] == private[:2] and private[2] == inode and stat.S_ISDIR(info.st_mode)
                    and not info.st_mode & 0o077
                    and storage.mount_agrees(mount, storage._mount_source(located[0]), located[1]))
    except (OSError, ValueError, StopIteration, IndexError):
        return False
    finally:
        for fd in (child, output):
            if fd is not None:
                os.close(fd)


def original_absent(leg, memo=None):
    """True when the published file is absent from the confirmed storage, False when something is there, and
    None when that cannot be told (unconfirmed storage, or a filesystem error)."""
    from aircheck.scheduling.views import leg_path

    path = leg_path(leg)
    if path is None or not storage_confirmed(leg, memo):
        return None
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return None
    return False


def deletion_completed(leg, memo=None) -> bool:
    """An operator deletion that provably finished: its marker says so with no uncertain unlink, and the original
    file is absent from the confirmed storage now. A marker alone is not enough."""
    from aircheck.scheduling import files

    deletion = (leg.publication or {}).get("deletion") or {}
    return bool(deletion.get("file") in files.FINISHED and not deletion.get("original_unlink_uncertain")
                and original_absent(leg, memo) is True)


def current_availability(leg, memo=None) -> str:
    """The recorder-facing availability, corrected so that nothing reads "deleted" or "missing" without the
    evidence for it: "unconfirmed" where a deletion is claimed but not shown, "unknown" where the folder is not
    the recorded storage."""
    from aircheck.scheduling.views import file_availability

    availability = file_availability(leg)
    if availability == "deleted":
        return "deleted" if deletion_completed(leg, memo) else "unconfirmed"
    if availability == "missing" and not storage_confirmed(leg, memo):
        return "unknown"
    return availability


# --- settlement and acknowledgment ------------------------------------------------------------------------

def refusal(leg, memo=None) -> str:
    """Why this leg's issue may not be acknowledged (or stay acknowledged), or "" when it is settled history."""
    from aircheck.scheduling import files

    if not problem_of(leg):
        return "No issue is recorded for this file."
    if leg.recording.open:
        return "This recording is still open."
    if leg.claim is not None or leg.due is not None or leg.library_state == "pending":
        return "The recorder still has work queued for this file."
    if leg.state not in SETTLED_STATES:
        return "The recorder has not finished this file."
    if leg.library_state == "review":
        return "This file is waiting for your review in Recordings."
    deletion = (leg.publication or {}).get("deletion") or {}
    if deletion and files.resumable(deletion):
        return "Deleting this file has not finished."
    if not storage_confirmed(leg, memo):
        return "The recording folder is not available, so this cannot be treated as past."
    if deletion and not deletion_completed(leg, memo):
        return "Whether this file was deleted cannot be confirmed."
    if leg.state == "published" and current_availability(leg, memo) == "unknown":
        return "The file's state cannot be determined."
    return ""


def _current(legs, memo=None):
    """{leg id: the acknowledgment that still applies to the leg exactly as it is now}. Applies only while the
    evidence it rests on holds: same issue, same database, inside the transaction window, still settled on the
    recorded storage."""
    legs = {str(leg.pk): leg for leg in legs}
    if not legs:
        return {}
    rows = list(Acknowledgement.objects.filter(leg_id__in=list(legs)))
    if not rows:
        return {}
    database = database_state()
    memo = {} if memo is None else memo
    found = {}
    for row in rows:
        leg = legs[str(row.leg_id)]
        if (row.revision == revision_of(leg, database) and _fresh(row, database) and not refusal(leg, memo)):
            found[str(leg.pk)] = {"by": row.acknowledged_by_name, "at": row.acknowledged_at.isoformat()}
    return found


def current_for(leg_ids, memo=None):
    return _current(_legs(leg_ids).values(), memo)


def issues(recent_ids):
    """The recorder's recent legs that carry an issue, newest first, as they are in the database now. A
    completed operator deletion is history, not a current issue, and is left out; an acknowledged issue is
    listed as such only while it is still settled history."""
    legs = _legs(recent_ids)
    memo = {}
    acknowledged = _current(legs.values(), memo)
    database = database_state()
    found = []
    for key in recent_ids:
        leg = legs.get(str(key))
        if leg is None or not problem_of(leg) or deletion_completed(leg, memo):
            continue
        ack = acknowledged.get(str(leg.pk))
        why_not = "" if ack else refusal(leg, memo)
        found.append({"leg": str(leg.pk), "revision": revision_of(leg, database), "problem": problem_of(leg),
                      "name": (leg.publication or {}).get("name"), "started": leg.started_at.isoformat(),
                      "acknowledged": ack, "acknowledgeable": not ack and not why_not, "why_not": why_not})
    return found


def publication_state(leg_id):
    """What the last publication's file is now: availability, and whether any issue on it is cleared."""
    leg = _legs([leg_id]).get(str(leg_id))
    if leg is None:
        return {}
    memo = {}
    completed = deletion_completed(leg, memo)
    acknowledged = str(leg.pk) in _current([leg], memo)
    return {"availability": current_availability(leg, memo), "deletion_completed": completed,
            "acknowledged": acknowledged, "issue_cleared": completed or acknowledged}


def acknowledge(leg_id, revision, user):
    """Acknowledge exactly the issue the page showed. Returns the acknowledgment; repeating it is harmless."""
    with write_authority(durable=False):
        leg = (_with_revision(ManualRecordingLeg.objects.select_for_update(of=("self",))
                              .select_related("recording")).filter(pk=leg_id).first())
        if leg is None:
            raise Refused(404, "No such recording.")
        database = database_state()
        if revision != revision_of(leg, database):
            raise Refused(409, "This recording changed since the page was loaded. Refresh and try again.")
        reason = refusal(leg)
        if reason:
            raise Refused(409, reason)
        values = {"state": leg.state, "library_state": leg.library_state, "attempts": leg.attempts,
                  "problem": problem_of(leg), "database_xid": database[1], "acknowledged_by": user,
                  "acknowledged_by_name": user.get_username()}
        row, created = Acknowledgement.objects.get_or_create(leg_id=leg.pk, revision=revision, defaults=values)
        if not created and not _fresh(row, database):
            # An old row under the same key is not this operator's decision: it is rebound, not inherited.
            from django.utils import timezone

            for name, value in values.items():
                setattr(row, name, value)
            row.acknowledged_at = timezone.now()
            row.save()
    return row
