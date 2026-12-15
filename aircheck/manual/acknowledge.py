"""What a recording's file and issue are now, and acknowledging a settled issue (roadmap 2.1, r0163).

Web side only, and imported only inside web functions: the recorder keeps running the previous release after an
update and must never need this module or its table. Nothing here writes to a recording, its file, its
publication or its Library registration, and nothing here decides what may be done to a file (that stays with
``file_availability`` and the action endpoints).

``statuses()`` is the one classification shown by Monitoring, Recording History (rows and filters alike) and the
Admin. Two rules hold in it.

**Storage.** A file is looked up only relative to an open handle on the output directory that was just checked
against the recorder's publication binding, and the path is checked again afterwards (``_look``). One look gives
one answer; a successful check is never kept to vouch for a later look-up. "Deleted" needs a finished marker, a
settled recording and that look showing the original absent. Everything else stays visible.

**Identity.** An acknowledgment, and the token a page must echo to make one, is a digest of the issue's evidence,
the running database and the exact version of the recording's row:

* *The running database*: its OID and PostgreSQL's start time. Putting back an earlier copy of the database files
  needs a restart, and a logical restore gives another database, so neither can accept a page or an
  acknowledgment from before. An ordinary restart does the same; the operator acknowledges again.
* *The row version* (``version_of``): the row's 32-bit ``xmin`` placed at its latest possible position on the
  64-bit transaction clock. Suppose a later write gave the row the same ``xmin`` and the same position P. Its
  transaction would be visible, so numbered below the clock, so P or lower. But a token is only issued, and an
  acknowledgment only made, while P is below the oldest transaction still running (``_version_settled``): that
  later writer had already finished then, and its version would have been the one shown. So the two cannot
  differ. This needs nothing to be known about the age of the row: PostgreSQL keeps a frozen row's old ``xmin``,
  and when that number comes round again P moves and the old acknowledgment lapses."""
import hashlib
import json
import os
import stat
from dataclasses import dataclass

from django.db.models.expressions import RawSQL

from aircheck.manual.authority import write_authority
from aircheck.models import ManualRecordingIssueAcknowledgement as Acknowledgement
from aircheck.models import ManualRecordingLeg

# Leg states in which the recorder has no further finalization of its own to do.
SETTLED_STATES = ("published", "quarantined", "missing")
# The recorder's private directory, a child of the destination, whose inode its storage binding records.
PRIVATE_DIRECTORY = ".manual-aircheck-publish-v1"
XID_MODULUS = 2 ** 32
FIRST_NORMAL_XID = 3


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


@dataclass(frozen=True)
class Status:
    """One recording file as it is now. ``presentation`` is file_availability's vocabulary plus "unconfirmed" (a
    deletion that is claimed but not shown) and "unconfirmed_storage" (the folder is not the recorded storage)."""
    presentation: str
    problem: str
    why_not: str                # why its issue may not be acknowledged, or stay acknowledged; "" when settled
    revision: str               # what an acknowledgment must name; "" when none can be offered just now
    acknowledged: dict | None   # {"by", "at"} of an acknowledgment that still applies


# --- identity ---------------------------------------------------------------------------------------------

def observed(queryset):
    """Legs with the row version, transaction clock and running database, all read by the one statement (and so
    the one snapshot) that reads the row. Assigns no transaction number."""
    table = ManualRecordingLeg._meta.db_table
    return queryset.select_related("recording").annotate(
        row_xid=RawSQL(f'"{table}".xmin::text::bigint', []),
        oldest_xid=RawSQL("pg_snapshot_xmin(pg_current_snapshot())::text::bigint", []),
        next_xid=RawSQL("pg_snapshot_xmax(pg_current_snapshot())::text::bigint", []),
        database=RawSQL("(SELECT oid::text FROM pg_database WHERE datname = current_database()) || ':' || "
                        "(extract(epoch FROM pg_postmaster_start_time()) * 1000000)::bigint::text", []))


def version_of(leg) -> int:
    """The highest 64-bit transaction number, below the clock, that the row's 32-bit ``xmin`` could stand for."""
    last = leg.next_xid - 1
    return last - (last - leg.row_xid) % XID_MODULUS


def _version_settled(leg) -> bool:
    """No transaction at or below that number can still write. The snapshot's oldest running transaction is
    the test because it also covers subtransactions, which pg_visible_in_snapshot() does not."""
    return leg.row_xid >= FIRST_NORMAL_XID and FIRST_NORMAL_XID <= version_of(leg) < leg.oldest_xid


def problem_of(leg) -> str:
    return leg.problem or str((leg.result or {}).get("error") or "")


def evidence(leg) -> list:
    """Everything recorded that makes this the issue it is."""
    return [str(leg.pk), str(leg.recording_id), leg.ordinal, leg.attempts, leg.state, leg.library_state,
            str(leg.library_track_id), leg.recovered, str(leg.claim), leg.due.isoformat() if leg.due else None,
            leg.problem, leg.result, leg.publication]


def _revision(leg, presentation) -> str:
    """The exact issue a page shows. It includes the state of the file, so a storage condition that arises after
    an acknowledgment is not covered by it."""
    raw = json.dumps([leg.database, version_of(leg), presentation, evidence(leg)], sort_keys=True,
                     separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


# --- storage ----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Look:
    confirmed: bool                     # the folder was the recorded storage before and after the look-up
    entry: os.stat_result | None = None  # what is there under the published name; None: nothing is


_UNCONFIRMED = _Look(False)


def _look(leg) -> _Look:
    """Look the published file up in the storage the recorder bound for this recording, read only.

    The recorder persists ``{"path", "mount", "root_inode"}``: the validated output directory, the mount source it
    must be on, and the inode of its private child directory. Both directories are opened and checked as the
    recorder's binding checks them, the file is looked up relative to the open output directory, and then the
    path must still lead to those same two directories. Anything else, or any error, confirms nothing."""
    from aircheck.manual import storage
    from aircheck.scheduling.views import leg_path

    destination = (leg.recording.applied or {}).get("destination")
    if not isinstance(destination, dict):
        return _UNCONFIRMED
    path, mount, inode = destination.get("path"), destination.get("mount"), destination.get("root_inode")
    if not (isinstance(path, str) and os.path.isabs(path) and isinstance(mount, str) and mount and type(inode) is int):
        return _UNCONFIRMED
    published = leg_path(leg)
    held = []

    def bind():
        output = storage._directory_fd(path)
        held.append(output)
        private = storage._directory_fd(PRIVATE_DIRECTORY, parent=output)
        held.append(private)
        if os.fstat(private).st_mode & 0o077:
            raise storage.StorageIdentityError("the recorder's directory is not private")
        return output, storage._identity(output), storage._identity(private)

    try:
        output, located, private = bind()
        if not (located[:2] == private[:2] and private[2] == inode
                and storage.mount_agrees(mount, storage._mount_source(located[0]), located[1])):
            return _UNCONFIRMED
        entry = None
        if published is not None:
            try:
                entry = os.stat(os.path.basename(published), dir_fd=output, follow_symlinks=False)
            except FileNotFoundError:
                pass
        # The first pair is still open, so neither identity can have been reused for another directory.
        return _Look(True, entry) if bind()[1:] == (located, private) else _UNCONFIRMED
    except (OSError, ValueError, IndexError):
        return _UNCONFIRMED
    finally:
        for fd in held:
            os.close(fd)


# --- classification ---------------------------------------------------------------------------------------

def _unsettled(leg) -> str:
    if leg.recording.open:
        return "This recording is still open."
    if leg.claim is not None or leg.due is not None or leg.library_state == "pending":
        return "The recorder still has work queued for this file."
    if leg.state not in SETTLED_STATES:
        return "The recorder has not finished this file."
    return ""


def _presentation(leg, look) -> str:
    from aircheck.scheduling import files
    from aircheck.scheduling.views import entry_availability, leg_path

    if leg.state != "published":
        return "unknown"
    deletion = (leg.publication or {}).get("deletion") or {}
    if deletion:
        if files.resumable(deletion):
            return "deleting"
        shown = (deletion.get("file") in files.FINISHED and not deletion.get("original_unlink_uncertain")
                 and leg_path(leg) is not None and look.confirmed and look.entry is None and not _unsettled(leg))
        return "deleted" if shown else "unconfirmed"
    if leg_path(leg) is None:
        return "unknown"
    if not look.confirmed:
        return "unconfirmed_storage"
    return "missing" if look.entry is None else entry_availability(leg.publication or {}, look.entry)


def _refusal(leg, look, presentation) -> str:
    """Why this leg's issue may not be acknowledged (or stay acknowledged), or "" when it is settled history."""
    if not problem_of(leg):
        return "No issue is recorded for this file."
    if reason := _unsettled(leg):
        return reason
    if leg.library_state == "review":
        return "This file is waiting for your review in Recordings."
    if presentation == "deleting":
        return "Deleting this file has not finished."
    if not look.confirmed:
        return "The recording folder is not available, so this cannot be treated as past."
    if presentation == "unconfirmed":
        return "Whether this file was deleted cannot be confirmed."
    if leg.state == "published" and presentation == "unknown":
        return "The file's state cannot be determined."
    return ""


def statuses(legs) -> dict:
    """{leg pk: Status} for legs read through ``observed()``: one look at each file, and one answer from it."""
    legs = list(legs)
    made = {(row.leg_id, row.revision): row for row in Acknowledgement.objects.filter(
        leg_id__in=[leg.pk for leg in legs if problem_of(leg)])}
    found = {}
    for leg in legs:
        look = _look(leg)
        presentation = _presentation(leg, look)
        why_not = _refusal(leg, look, presentation)
        revision = _revision(leg, presentation)
        row = None if why_not else made.get((leg.pk, revision))
        if not why_not and not row and not _version_settled(leg):
            why_not = "The database is still finishing earlier work. Try again shortly."
        found[leg.pk] = Status(
            presentation, problem_of(leg), why_not, "" if why_not else revision,
            {"by": row.acknowledged_by_name, "at": row.acknowledged_at.isoformat()} if row else None)
    return found


def statuses_of(ids) -> dict:
    """{leg id: (leg, Status)} as they are in the database now."""
    legs = {str(leg.pk): leg for leg in observed(ManualRecordingLeg.objects.filter(pk__in=list(ids)))}
    found = statuses(legs.values())
    return {key: (leg, found[leg.pk]) for key, leg in legs.items()}


def issues(recent_ids):
    """The recorder's recent legs that carry an issue, newest first. A confirmed deletion is history, not a
    current issue, and is left out; an acknowledged issue is listed as such only while that still applies."""
    found = statuses_of(recent_ids)
    listed = []
    for key in map(str, recent_ids):
        leg, status = found.get(key, (None, None))
        if leg is None or not status.problem or status.presentation == "deleted":
            continue
        listed.append({"leg": key, "revision": status.revision, "problem": status.problem,
                       "name": (leg.publication or {}).get("name"), "started": leg.started_at.isoformat(),
                       "acknowledged": status.acknowledged,
                       "acknowledgeable": not status.acknowledged and not status.why_not, "why_not": status.why_not})
    return listed


def publication_state(leg_id):
    """What the last publication's file is now, and whether any issue on it is cleared."""
    _leg, status = statuses_of([leg_id]).get(str(leg_id), (None, None))
    if status is None:
        return {}
    deleted, acknowledged = status.presentation == "deleted", status.acknowledged is not None
    return {"availability": status.presentation, "deletion_completed": deleted, "acknowledged": acknowledged,
            "issue_cleared": deleted or acknowledged}


# --- acknowledgment ---------------------------------------------------------------------------------------

def acknowledge(leg_id, revision, user):
    """Acknowledge exactly the issue the page showed. Returns the acknowledgment; repeating it is harmless."""
    with write_authority(durable=False):
        # Locked first and read by a second statement: the version and the clock then come from one snapshot
        # taken while no other transaction can change the row.
        legs = ManualRecordingLeg.objects.filter(pk=leg_id)
        if not legs.select_for_update().values_list("pk", flat=True).first():
            raise Refused(404, "No such recording.")
        leg = observed(legs).get()
        status = statuses([leg])[leg.pk]
        if status.why_not:
            raise Refused(409, status.why_not)
        if revision != status.revision:
            raise Refused(409, "This recording changed since the page was loaded. Refresh and try again.")
        # An existing row under this revision is, by the rule above, an acknowledgment of this very issue.
        row, _created = Acknowledgement.objects.get_or_create(
            leg_id=leg.pk, revision=revision,
            defaults={"state": leg.state, "library_state": leg.library_state, "attempts": leg.attempts,
                      "problem": status.problem, "acknowledged_by": user, "acknowledged_by_name": user.get_username()})
    return row
