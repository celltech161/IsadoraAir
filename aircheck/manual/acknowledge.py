"""Which recent recording issues are current, and acknowledging a settled one (roadmap 2.1, r0163).

Web side only, and imported only inside web functions: the recorder keeps running the previous release after an
update and must never need this module or its table. Nothing here writes to a recording, its file, its
publication or its Library registration."""
import os
import stat

from django.db.models.expressions import RawSQL

from aircheck.manual.authority import write_authority
from aircheck.models import ManualRecordingIssueAcknowledgement as Acknowledgement
from aircheck.models import ManualRecordingLeg

# Leg states in which the recorder has no further finalization of its own to do.
SETTLED_STATES = ("published", "quarantined", "missing")


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def _with_revision(queryset):
    table = ManualRecordingLeg._meta.db_table
    return queryset.annotate(revision=RawSQL(f'"{table}".xmin::text::bigint', []))


def _legs(ids):
    return {str(leg.pk): leg for leg in _with_revision(
        ManualRecordingLeg.objects.filter(pk__in=list(ids)).select_related("recording"))}


def problem_of(leg) -> str:
    return leg.problem or str((leg.result or {}).get("error") or "")


def _current(legs):
    """{leg id: the acknowledgment of the leg exactly as it is now}."""
    legs = {str(leg.pk): leg for leg in legs}
    found = {}
    for row in Acknowledgement.objects.filter(leg_id__in=list(legs)):
        leg = legs[str(row.leg_id)]
        if (row.revision, row.state, row.library_state, row.problem) == (
                leg.revision, leg.state, leg.library_state, problem_of(leg)):
            found[str(leg.pk)] = {"by": row.acknowledged_by_name, "at": row.acknowledged_at.isoformat()}
    return found


def current_for(leg_ids):
    return _current(_legs(leg_ids).values())


def storage_confirmed(leg) -> bool:
    """The recording folder is the one recorded in. Without this, an unmounted or replaced folder would make
    every file look gone."""
    destination = (leg.recording.applied or {}).get("destination") or {}
    path, inode = destination.get("path"), destination.get("root_inode")
    if not path or not os.path.isabs(path):
        return False
    try:
        info = os.stat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and inode in (None, info.st_ino)


def deletion_completed(leg) -> bool:
    """An operator deletion that provably finished: its marker says the file is gone, and it is."""
    from aircheck.scheduling import files
    from aircheck.scheduling.views import file_availability

    deletion = (leg.publication or {}).get("deletion") or {}
    return (deletion.get("file") in files.FINISHED and not deletion.get("original_unlink_uncertain")
            and storage_confirmed(leg) and file_availability(leg) == "deleted")


def refusal(leg) -> str:
    """Why this leg's issue may not be acknowledged, or "" when it is settled history."""
    from aircheck.scheduling import files
    from aircheck.scheduling.views import file_availability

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
    if not storage_confirmed(leg):
        return "The recording folder is not available, so this cannot be treated as past."
    if leg.state == "published" and file_availability(leg) == "unknown":
        return "The file's state cannot be determined."
    return ""


def issues(recent_ids):
    """The recorder's recent legs that carry an issue, newest first, as they are in the database now. A
    completed operator deletion is history, not a current issue, and is left out."""
    legs = _legs(recent_ids)
    acknowledged = _current(legs.values())
    found = []
    for key in recent_ids:
        leg = legs.get(str(key))
        if leg is None or not problem_of(leg) or deletion_completed(leg):
            continue
        ack = acknowledged.get(str(leg.pk))
        why_not = "" if ack else refusal(leg)
        found.append({"leg": str(leg.pk), "revision": str(leg.revision), "problem": problem_of(leg),
                      "name": (leg.publication or {}).get("name"), "started": leg.started_at.isoformat(),
                      "acknowledged": ack, "acknowledgeable": not ack and not why_not, "why_not": why_not})
    return found


def publication_state(leg_id):
    """What the last publication's file is now: availability, and whether any issue on it is cleared."""
    from aircheck.scheduling.views import file_availability

    leg = _legs([leg_id]).get(str(leg_id))
    if leg is None:
        return {}
    availability = file_availability(leg)
    if availability in ("missing", "deleted") and not storage_confirmed(leg):
        availability = "unknown"
    completed = deletion_completed(leg)
    acknowledged = str(leg.pk) in _current([leg])
    return {"availability": availability, "deletion_completed": completed, "acknowledged": acknowledged,
            "issue_cleared": completed or acknowledged}


def acknowledge(leg_id, revision, user):
    """Acknowledge exactly the issue the page showed. Returns the acknowledgment; repeating it is harmless."""
    with write_authority(durable=False):
        leg = (_with_revision(ManualRecordingLeg.objects.select_for_update(of=("self",))
                              .select_related("recording")).filter(pk=leg_id).first())
        if leg is None:
            raise Refused(404, "No such recording.")
        if str(leg.revision) != str(revision):
            raise Refused(409, "This recording changed since the page was loaded. Refresh and try again.")
        reason = refusal(leg)
        if reason:
            raise Refused(409, reason)
        row, _created = Acknowledgement.objects.get_or_create(
            leg_id=leg.pk, revision=leg.revision, defaults={
                "state": leg.state, "library_state": leg.library_state, "attempts": leg.attempts,
                "problem": problem_of(leg), "acknowledged_by": user,
                "acknowledged_by_name": user.get_username()})
    return row
