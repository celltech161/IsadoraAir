"""Scheduled recording: the /recording/ workspace, its API and the Schedule cassette.

Authority (decision D4, no new capability):

* reading the workspace and cancelling an occurrence: ``aircheck.control``;
* creating, changing or deleting a rule: ``schedule.edit`` and
  ``aircheck.control`` together.

Site reachability is unchanged: these paths are new, so a non-staff group
reaches them only if an administrator adds them to its GroupAccess. Remote DJ
gains nothing.
"""
import hashlib
import json
import os
import stat
import uuid
from datetime import datetime, time, timedelta
from pathlib import Path

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import DatabaseError, transaction
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from aircheck.manual.finalize import stat_key
from aircheck.manual.views import operator_denial
from aircheck.models import (ManualAircheckConfig, ManualRecordingLeg, RecordingCoverage, RecordingOccurrence,
                             RecordingRule)
from aircheck.scheduling import files
from aircheck.scheduling.describe import describe_rule
from aircheck.scheduling.resolve import occurrence_id, resolve
from aircheck.scheduling.timeline import station_zone
from authz.evaluator import authorize, forbidden_response

UPCOMING_DAYS = 7
HISTORY_LIMIT = 60
# r0163: History visibility choices. A filtered view looks back over a bounded window, never the whole archive.
HISTORY_FILTERS = ("all", "available", "attention", "gone")
HISTORY_FILTER_WINDOW = 300
ATTENTION_DISPLAYS = ("failed", "missed", "partial", "interrupted")
CANCEL_CONFIRMATION = "A scheduled recording is in progress! Cancel anyway?"
LEVELS = {"occurrence": "explicit", "weekly": "explicit", "clock": "explicit", "rotation": "recurring",
          "playlist": "recurring", "date": "explicit"}


def _rule_denial(request):
    if response := operator_denial(request):
        return response
    result = authorize(request.user, "schedule.edit", bypass_cache=True)
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="schedule.edit")


def _can_edit(user):
    try:
        return bool(authorize(user, "schedule.edit", bypass_cache=True)) and bool(authorize(user, "aircheck.control", bypass_cache=True))
    except (ValueError, DatabaseError):
        return False


def _local(moment, zone):
    return moment.astimezone(zone).isoformat() if moment else None


def rule_dict(rule):
    return {"id": rule.pk, "uuid": str(rule.uuid), "kind": rule.kind, "action": rule.action, "mode": rule.mode,
            "parent": rule.parent_id, "date": rule.date.isoformat() if rule.date else None, "weekday": rule.weekday,
            "start_minute": rule.start_minute, "rotation": rule.rotation_id, "playlist": rule.playlist_id,
            "clock_start": rule.clock_start.strftime("%H:%M") if rule.clock_start else None,
            "clock_end": rule.clock_end.strftime("%H:%M") if rule.clock_end else None,
            "weekdays": rule.weekdays, "label": rule.label, "library": rule.library, "enabled": rule.enabled,
            "level": LEVELS.get(rule.kind, "explicit"), "description": describe_rule(rule),
            "created_by": rule.created_by.get_username() if rule.created_by_id else None}


def candidate_dict(candidate, zone, persisted=None):
    rule = candidate.rule
    data = {"key": candidate.key, "id": str(candidate.id), "label": candidate.label, "mode": candidate.mode,
            "content_kind": candidate.content_kind, "provenance": candidate.provenance,
            "start": _local(candidate.nominal_start, zone), "end": _local(candidate.nominal_end, zone),
            "rule": rule_dict(rule) if rule else None, "rule_ids": candidate.rule_ids,
            "excluded_by": candidate.excluded_by, "library": candidate.library, "notes": candidate.notes,
            "state": persisted.state if persisted else ("scheduled" if rule else "excluded")}
    return data


def display_state(occurrence):
    """The single label an operator sees, from the durable state and evidence."""
    outcome = occurrence.outcome or {}
    if occurrence.state in ("scheduled", "waiting", "active", "ending"):
        return {"scheduled": "upcoming", "waiting": "waiting", "active": "active", "ending": "active"}[occurrence.state]
    if occurrence.state == "completed" and outcome.get("combined"):
        return "combined"
    if occurrence.state == "partial" and (outcome.get("captured") or {}).get("gaps") and outcome.get("interruptions"):
        return "interrupted"
    return occurrence.state


# ---------------------------------------------------------------------------
# 2.1-B Release D (D5): individual recorded files.
#
# Each published leg is one physical file. Its row distinguishes what was
# recorded (the occurrence and its coverage, never rewritten here), what was
# published (the leg's publication), what is physically available now (the
# file at the publication's name, checked against its published identity) and
# what is registered in the Library (a Track whose path is that file).
# ---------------------------------------------------------------------------
DELETE_CONFIRMATION = "delete"
_NIL = uuid.UUID(int=0)


def leg_path(leg):
    """The published file's absolute path from the leg's own identity, or None. Never a supplied path."""
    destination = leg.recording.applied.get("destination") or {}
    root = destination.get("path") if isinstance(destination, dict) else None
    name = (leg.publication or {}).get("name")
    if not root or not os.path.isabs(root) or not name or "/" in name or name.startswith(".") or "\x00" in name:
        return None
    return os.path.join(root, name)


def file_availability(leg):
    """Compare the complete witness of the last successful verification without reading media bytes."""
    if leg.state != "published":
        return "unknown"
    deletion = (leg.publication or {}).get("deletion") or {}
    if deletion:
        return "deleting" if files.resumable(deletion) else "deleted"
    path = leg_path(leg)
    if path is None:
        return "unknown"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unknown"
    return entry_availability(leg.publication or {}, info)


def entry_availability(publication, info):
    """What the entry found under the published name is, against the publication's witness."""
    if not stat.S_ISREG(info.st_mode) or (publication.get("inode") not in (None, info.st_ino)) or (
            publication.get("bytes") not in (None, info.st_size)):
        return "replaced"
    if publication.get("file_witness") != list(stat_key(info)):
        return "unverified"
    return "available"


def library_status(leg, tracks):
    """The leg's Library registration as it is now, never a stale link."""
    deletion = (leg.publication or {}).get("deletion") or {}
    if leg.library_state == "registered":
        track = tracks.get(leg.library_track_id) if leg.library_track_id else None
        if track is None:
            return "deleted_with_file" if deletion.get("library_track_id") else "removed"
        return "registered" if track == leg_path(leg) else "stale"
    return leg.library_state


def registrable(leg):
    """True when the published file lies in a Library category folder registration would accept."""
    from django.conf import settings
    from library.models import Category

    path = leg_path(leg)
    if path is None:
        return False
    try:
        relative = Path(path).resolve().relative_to(Path(settings.LIBRARY_ROOT).resolve())
    except (ValueError, OSError):
        return False
    if len(relative.parts) < 2:
        return False
    category = Category.objects.filter(code=relative.parts[0]).values_list("pk", flat=True).first()
    accepted = leg.recording.applied.get("library_category_id")
    return category is not None and (accepted is None or accepted == category)


def file_dict(leg, *, tracks, facts, can_library, opens=lambda path: False, occurrence=None):
    publication = leg.publication or {}
    deletion = publication.get("deletion") or {}
    availability = file_availability(leg)
    library = library_status(leg, tracks)
    published = leg.state == "published"
    settled = published and leg.claim is None and leg.due is None and not leg.recording.open
    add = (settled and availability == "available" and not deletion and library in ("disabled", "failed", "review")
           and registrable(leg))
    delete = (settled and availability == "available" and not deletion and library != "pending"
              and library != "stale" and bool(publication.get("cleanup_complete")))
    # Open in Library: only a valid association the viewer can actually reach (GroupAccess, as the middleware).
    track_url = f"/track/{leg.library_track_id}/" if library == "registered" and availability == "available" else None
    publication_key = None
    if availability == "available":
        identity = (publication.get("sha256"), publication["file_witness"])
        publication_key = hashlib.sha256(repr(identity).encode()).hexdigest()
    if track_url and not opens(track_url):
        track_url = None
    return {"id": str(leg.pk), "name": publication.get("name"), "state": leg.state, "ordinal": leg.ordinal,
            "publication": publication_key,
            "continuation": leg.ordinal > 0, "duration_seconds": publication.get("duration_seconds"),
            "recovered": leg.recovered, "library_state": leg.library_state, "library": library,
            "library_track": leg.library_track_id if library == "registered" else None,
            "track_url": track_url,
            "availability": availability,
            # What the row says and the History views select by; ``availability`` is what the actions go by.
            "presentation": facts.get("presentation"),
            "deleted": {k: deletion.get(k) for k in ("at", "by", "file", "cleanup", "track_deleted", "library_track_id",
                                                     "completed_at", "original_unlink_uncertain")} if deletion else None,
            "deletion_retry": bool(deletion) and files.resumable(deletion) and can_library,
            # D4.1: the programs this physical file holds (or may hold), and this row's own relation to it.
            "covers": facts.get("covers", []), "covers_unknown": facts.get("covers_unknown", []),
            "handles_only": facts.get("handles_only", False),
            "membership": dict(zip(("status", "extent"), facts.get("membership", {}).get(
                getattr(occurrence, "pk", None), ("unknown", None)))),
            "problem": leg.problem[:300] if leg.problem and published else "",
            "acknowledged": facts.get("acknowledged"),
            "url": reverse("aircheck:recording-file", args=[leg.pk]) if availability == "available" else None,
            "verify_url": reverse("aircheck:recording-file", args=[leg.pk]) if availability == "unverified" else None,
            "actions": {"add_to_library": add and can_library, "delete": delete and can_library,
                        "review_required": add and not files.reviewed(leg)}}


def occurrence_dict(occurrence, zone, *, legs=None, tracks=None, facts=None, can_library=False,
                    opens=lambda path: False):
    outcome = occurrence.outcome or {}
    captured = outcome.get("captured") or {}
    entries = [file_dict(leg, tracks=tracks or {}, facts=(facts or {}).get(leg.pk, {}), can_library=can_library,
                         opens=opens, occurrence=occurrence) for leg in legs or []]
    return {"id": str(occurrence.pk), "key": occurrence.key, "label": occurrence.label, "mode": occurrence.mode,
            "state": occurrence.state, "display": display_state(occurrence),
            "recovered": bool(outcome.get("recovered")), "combined": bool(outcome.get("combined")),
            "limit_reached": bool(outcome.get("limit_reached")), "manual": bool(outcome.get("manual_coverage")),
            "nominal_start": _local(occurrence.nominal_start, zone), "nominal_end": _local(occurrence.nominal_end, zone),
            "actual_start": _local(occurrence.actual_start, zone), "actual_end": _local(occurrence.actual_end, zone),
            "reason": outcome.get("reason") or outcome.get("final_reason") or outcome.get("last_refusal"),
            "provenance": occurrence.provenance, "library": occurrence.library,
            "captured": {k: captured.get(k) for k in ("first_captured", "last_captured", "covered_seconds",
                                                      "wanted_seconds", "gaps")} if captured else None,
            "notes": (outcome.get("notes") or []) + (["capture_timing_unverified"] if outcome.get(
                "capture_timing_unverified") else []),
            "cancelled_by": occurrence.cancelled_by.get_username() if occurrence.cancelled_by_id else None,
            "files": entries}


def _legs_for(occurrences):
    """{occurrence id: [leg, ...]} and {leg id: placement facts}, from the shared per-leg membership (D4.1).

    A file is listed under each program it holds or may hold (membership ``member`` or ``unknown``), never
    under one it is known not to hold (``absent``, or only ``incidental`` handle audio). A file that holds none of its recording's programs (only handle
    audio) stays reachable under the recording's opening program, marked as such."""
    from aircheck.manual.acknowledge import observed
    from aircheck.scheduling.membership import NOT_HELD, UNKNOWN, memberships, ordered_associations

    coverage = RecordingCoverage.objects.filter(occurrence__in=occurrences, recording__isnull=False)
    wanted = {o.pk for o in occurrences}
    all_roots = set(coverage.values_list("recording_id", flat=True))
    legs, facts = {}, {}
    order = {}
    for leg in observed(ManualRecordingLeg.objects.filter(recording_id__in=all_roots)).order_by("started_at"):
        if leg.recording_id not in order:
            order[leg.recording_id] = ordered_associations(leg.recording)
        decisions = memberships(leg, order[leg.recording_id])
        held = [m for m in decisions if m.status not in NOT_HELD]
        facts[leg.pk] = {
            "covers": [m.occurrence.label for m in held],
            "covers_unknown": [m.occurrence.label for m in held if m.status == UNKNOWN],
            "membership": {m.occurrence.pk: (m.status, m.extent) for m in decisions},
            "handles_only": not held,
        }
        placed = held or decisions[:1]
        for m in placed:
            if m.occurrence.pk in wanted:
                legs.setdefault(m.occurrence.pk, []).append(leg)
    return legs, facts


def file_views(leg, tracks, status):
    """Which History views this file belongs to, from the same ``status`` (aircheck.manual.acknowledge) its row
    shows: "available" and confirmed "deleted" are what they say; a file that is merely not there is both gone
    and worth attention; everything unconfirmed, unfinished or unidentified is attention only."""
    views = set()
    if status.presentation == "available":
        views.add("available")
    if status.presentation in ("deleted", "missing"):
        views.add("gone")
    if leg.state != "published" or status.presentation not in ("available", "deleted"):
        views.add("attention")
    elif status.presentation == "available" and not status.acknowledged and (
            leg.problem or library_status(leg, tracks) in ("failed", "stale", "review", "pending")):
        views.add("attention")
    return views


def _classify(legs, known):
    """Classify into ``known`` ({leg pk: (row version, status)}) the files not yet there as they now are. A
    request looks at each file once, so a row's label and the view it is listed in cannot disagree. Imported
    here: the recorder imports this module too and must not need the web-only acknowledgment code."""
    from aircheck.manual.acknowledge import statuses

    new = {leg.pk: leg for leg in legs if known.get(leg.pk, (None, None))[0] != leg.row_xid}
    known.update({pk: (new[pk].row_xid, status) for pk, status in statuses(new.values()).items()})


def _filtered_history(base, wanted, known):
    """(occurrences, legs, facts, number searched, whether older occurrences exist beyond the window): the newest
    HISTORY_LIMIT of the newest HISTORY_FILTER_WINDOW occurrences that belong to the ``wanted`` view. Files are
    classified first, into ``known``; program membership is worked out only for occurrences that could match."""
    from aircheck.manual.acknowledge import observed

    window = list(base[:HISTORY_FILTER_WINDOW + 1])         # one more than is searched: tells whether older exist
    older = len(window) > HISTORY_FILTER_WINDOW
    window = window[:HISTORY_FILTER_WINDOW]
    covered = list(RecordingCoverage.objects.filter(occurrence__in=window, recording__isnull=False)
                   .values_list("occurrence_id", "recording_id"))
    candidates = list(observed(ManualRecordingLeg.objects.filter(recording_id__in={root for _o, root in covered})))
    tracks = _file_context({None: candidates})
    _classify(candidates, known)

    def in_view(leg):
        return wanted in file_views(leg, tracks, known[leg.pk][1])

    matching_roots = {leg.recording_id for leg in candidates if in_view(leg)}
    possible = {occurrence for occurrence, root in covered if root in matching_roots}

    def by_state(occurrence):
        return wanted == "attention" and display_state(occurrence) in ATTENTION_DISPLAYS

    possible_rows = [o for o in window if o.pk in possible or by_state(o)]
    found, legs, facts = [], {}, {}
    for start in range(0, len(possible_rows), HISTORY_LIMIT):
        chunk = possible_rows[start:start + HISTORY_LIMIT]
        chunk_legs, chunk_facts = _legs_for(chunk)
        _classify([leg for held in chunk_legs.values() for leg in held], known)
        for occurrence in chunk:
            held = chunk_legs.get(occurrence.pk, [])
            if by_state(occurrence) or any(in_view(leg) for leg in held):
                found.append(occurrence)
                legs[occurrence.pk] = held
                facts.update({leg.pk: chunk_facts[leg.pk] for leg in held})
                if len(found) == HISTORY_LIMIT:
                    return found, legs, facts, len(window), older
    return found, legs, facts, len(window), older


def _file_context(legs):
    """Live Track paths for the file rows."""
    from library.models import Track

    all_legs = [leg for values in legs.values() for leg in values]
    return dict(Track.objects.filter(pk__in={leg.library_track_id for leg in all_legs if leg.library_track_id})
                .values_list("pk", "filepath"))


def _opens_for(user):
    from library.views import _path_reachable_for

    return lambda path: _path_reachable_for(user, path)


def _can_manage_library(user):
    try:
        return bool(authorize(user, "library.manage_tracks", bypass_cache=True))
    except (ValueError, DatabaseError):
        return False


@require_GET
@never_cache
def workspace(request):
    if response := operator_denial(request):
        if response.status_code == 401:
            from django.contrib.auth.views import redirect_to_login

            return redirect_to_login(request.get_full_path())
        return response
    from library.models import Playlist, Rotation

    return render(request, "aircheck/recording.html", {
        "can_edit": _can_edit(request.user), "rotations": Rotation.objects.order_by("name"),
        "playlists": Playlist.objects.order_by("name"), "confirm_text": CANCEL_CONFIRMATION,
        "files_url": reverse("aircheck:recording-file-library", args=[_NIL]).split(str(_NIL))[0]})


@require_GET
@never_cache
def overview(request):
    if response := operator_denial(request):
        return response
    wanted = request.GET.get("history", "all")
    if wanted not in HISTORY_FILTERS:
        return JsonResponse({"error": f"history must be one of {', '.join(HISTORY_FILTERS)}."}, status=400)
    zone = station_zone()
    now = timezone.now()
    active = list(RecordingOccurrence.objects.filter(state__in=RecordingOccurrence.ACTIVE_STATES)
                  .exclude(state="scheduled").select_related("cancelled_by").order_by("nominal_start"))
    past = (RecordingOccurrence.objects.exclude(state__in=RecordingOccurrence.ACTIVE_STATES)
            .exclude(state="superseded").select_related("cancelled_by").order_by("-nominal_start"))
    known = {}
    if wanted == "all":
        rows = list(past[:HISTORY_LIMIT + 1])               # one more than shown: tells whether older exist
        history, older = rows[:HISTORY_LIMIT], len(rows) > HISTORY_LIMIT
        searched = len(history)
        legs, facts = _legs_for(active + history)
    else:
        history, legs, facts, searched, older = _filtered_history(past, wanted, known)
        active_legs, active_facts = _legs_for(active)
        legs.update(active_legs)
        facts.update(active_facts)
    tracks = _file_context(legs)
    shown = [leg for values in legs.values() for leg in values]
    _classify(shown, known)
    for leg in shown:
        _version, status = known[leg.pk]
        facts[leg.pk].update(presentation=status.presentation, acknowledged=status.acknowledged)
    can_library = _can_manage_library(request.user)
    opens = _opens_for(request.user)
    persisted = {o.key: o for o in RecordingOccurrence.objects.filter(
        nominal_start__gte=now - timedelta(hours=26), nominal_start__lte=now + timedelta(days=UPCOMING_DAYS))}
    try:
        upcoming = [candidate_dict(c, zone, persisted.get(c.key))
                    for c in resolve(now, now + timedelta(days=UPCOMING_DAYS), zone=zone, include_excluded=True)
                    if c.nominal_end > now and (c.key not in persisted
                                                or persisted[c.key].state in ("scheduled", "cancelled"))]
        problem = None
    except Exception as exc:                          # noqa: BLE001 -- the page still shows history
        upcoming, problem = [], f"Upcoming recordings could not be resolved: {exc}"
    rules = [rule_dict(r) for r in RecordingRule.objects.select_related("rotation", "playlist", "created_by")
             .order_by("action", "kind", "id")]
    config = ManualAircheckConfig.objects.filter(pk=1).values("enabled", "pre_roll", "post_roll",
                                                             "register_library", "max_duration_minutes").first()
    return JsonResponse({
        "now": _local(now, zone), "zone": zone.key, "configuration": config, "upcoming": upcoming,
        "upcoming_problem": problem,
        "active": [occurrence_dict(o, zone, legs=legs.get(o.pk), tracks=tracks, facts=facts,
                                   can_library=can_library, opens=opens) for o in active],
        "history": [occurrence_dict(o, zone, legs=legs.get(o.pk), tracks=tracks, facts=facts,
                                    can_library=can_library, opens=opens) for o in history],
        "history_view": {"filter": wanted, "shown": len(history), "searched": searched, "older": older,
                         "limit": HISTORY_LIMIT},
        "can_manage_library": can_library,
        "rules": rules, "can_edit": _can_edit(request.user)})


def _parse_rule(data, rule):
    def date_value(name):
        value = data.get(name)
        return datetime.strptime(value, "%Y-%m-%d").date() if value else None

    def time_value(name):
        value = data.get(name)
        return datetime.strptime(value, "%H:%M").time() if value else None

    def int_value(name):
        value = data.get(name)
        if value in (None, ""):
            return None
        if type(value) is not int:
            raise ValueError(name)
        return value

    from library.models import Playlist, Rotation

    rule.kind = str(data.get("kind", rule.kind or ""))
    rule.action = str(data.get("action", rule.action or "record"))
    rule.mode = str(data.get("mode", rule.mode or "program"))
    rule.date, rule.weekday, rule.start_minute = date_value("date"), int_value("weekday"), int_value("start_minute")
    rotation, playlist = int_value("rotation"), int_value("playlist")
    rule.rotation = Rotation.objects.get(pk=rotation) if rotation is not None else None
    rule.playlist = Playlist.objects.get(pk=playlist) if playlist is not None else None
    rule.clock_start, rule.clock_end = time_value("clock_start"), time_value("clock_end")
    weekdays = data.get("weekdays") or []
    rule.weekdays = weekdays if isinstance(weekdays, list) else None
    rule.label = str(data.get("label") or "")[:60]
    rule.library = str(data.get("library") or "inherit")
    parent = int_value("parent")
    rule.parent = RecordingRule.objects.get(pk=parent) if parent is not None else None
    rule.enabled = bool(data.get("enabled", True))
    return rule


def _body(request):
    if len(request.body) > 4096:
        raise ValueError("request too large")
    data = json.loads(request.body or b"{}")
    if not isinstance(data, dict):
        raise ValueError("JSON object required")
    return data


@require_http_methods(["GET", "POST"])
@csrf_protect
@never_cache
def rules(request):
    if request.method == "GET":
        if response := operator_denial(request):
            return response
        return JsonResponse({"rules": [rule_dict(r) for r in RecordingRule.objects.select_related(
            "rotation", "playlist", "created_by").order_by("action", "kind", "id")], "can_edit": _can_edit(request.user)})
    if response := _rule_denial(request):
        return response
    try:
        rule = _parse_rule(_body(request), RecordingRule(uuid=uuid.uuid4(), created_by=request.user))
        rule.full_clean()
        rule.save()
    except ValidationError as exc:
        return JsonResponse({"error": "Invalid recording rule.", "fields": exc.message_dict}, status=400)
    except (ValueError, TypeError, KeyError, json.JSONDecodeError, ObjectDoesNotExist) as exc:
        return JsonResponse({"error": f"Invalid recording rule: {exc}"}, status=400)
    return JsonResponse({"rule": rule_dict(rule)}, status=201)


@require_http_methods(["POST", "DELETE"])
@csrf_protect
@never_cache
def rule_detail(request, pk):
    if response := _rule_denial(request):
        return response
    try:
        rule = RecordingRule.objects.get(pk=pk)
    except RecordingRule.DoesNotExist:
        return JsonResponse({"error": "No such rule."}, status=404)
    if request.method == "DELETE":
        rule.delete()                         # exceptions go with it; occurrences keep their history (SET_NULL)
        return JsonResponse({"deleted": pk})
    try:
        data = _body(request)
        for name in ("enabled", "mode", "library", "label"):
            if name in data:
                value = data[name]
                setattr(rule, name, bool(value) if name == "enabled" else str(value)[:60])
        rule.full_clean()
        rule.save()
    except ValidationError as exc:
        return JsonResponse({"error": "Invalid recording rule.", "fields": exc.message_dict}, status=400)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        return JsonResponse({"error": f"Invalid request: {exc}"}, status=400)
    return JsonResponse({"rule": rule_dict(rule)})


def scheduled_hold(target):
    """Active occurrences a scheduler-opened recording (named by root or leg ID) is capturing."""
    from aircheck.manual import protocol
    from aircheck.models import ManualRecording

    from django.db.models import Q

    root = ManualRecording.objects.filter(Q(pk=target) | Q(current_leg_id=target), open=True).first()
    if root is None or not root.authority.startswith(protocol.SCHEDULER_PREFIX):
        return []
    owner = root.authority[len(protocol.SCHEDULER_PREFIX):]
    return list(RecordingOccurrence.objects.filter(state__in=RecordingOccurrence.ACTIVE_STATES).filter(
        Q(pk=owner) | Q(coverage__recording=root, coverage__ended_at__isnull=True)).distinct())


def cancel_occurrences(ids, user, reason):
    """Suppress these occurrences only (never their rules). Returns how many changed."""
    now = timezone.now()
    changed = 0
    with transaction.atomic():
        for occurrence in RecordingOccurrence.objects.select_for_update().filter(
                pk__in=ids, state__in=RecordingOccurrence.ACTIVE_STATES):
            changed += RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                state="cancelled", cancelled_by=user, cancelled_at=now,
                outcome=dict(occurrence.outcome, reason=reason), updated_at=now)
    return changed


def _begun(row):
    """Corrections D7: has the scheduler begun this occurrence (a Start in flight, a live or joined recording, or
    its ending)? Only an occurrence that has not begun is an upcoming one a rule editor may cancel."""
    return row.state in ("active", "ending") or RecordingCoverage.objects.filter(occurrence=row,
                                                                                ended_at__isnull=True).exists()


@require_POST
@csrf_protect
@never_cache
def cancel(request):
    """Cancel one upcoming or active occurrence. An active one's recording stops
    when the recorder's coordinator determines that no occurrence still needs it.

    Corrections D7: a scheduled occurrence is independently authorized, so an
    ordinary Aircheck operator cannot cancel it. An upcoming occurrence (no live
    recording) may be cancelled by a rule editor (schedule.edit with
    aircheck.control) or an override holder; one being recorded only with the
    explicit aircheck.stop_any override, freshly checked, against a recorder
    that speaks this release's command contract. Authorization is decided before
    any occurrence row is created or changed, and "not begun" is re-decided with
    the occurrence row locked, in the same transaction as the cancellation."""
    from aircheck.manual import protocol
    from aircheck.manual.authority import write_authority
    from aircheck.manual.views import UPDATE_PENDING, audit_override, may_override, recorder_compatible
    from aircheck.models import ManualRecording

    if response := operator_denial(request):
        return response
    try:
        data = _body(request)
        key = str(data["key"])[:160]
        reason = str(data.get("reason") or "")[:200]
    except (ValueError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
        return JsonResponse({"error": "Name the occurrence to cancel."}, status=400)
    now = timezone.now()
    zone = station_zone()
    refused_live = JsonResponse({"error": "Scheduled recording in progress. You are not authorized to cancel it.",
                                 "reason": "scheduled_recording"}, status=403)
    needs_edit = JsonResponse({"error": "Cancelling a scheduled recording needs schedule editing access.",
                               "reason": "schedule_edit_required"}, status=403)

    def editor():
        try:
            return bool(authorize(request.user, "schedule.edit", bypass_cache=True))
        except ValueError:
            return False

    try:
        override = may_override(request.user)
        row = RecordingOccurrence.objects.filter(key=key).first()
        if not (override or editor()):
            return refused_live if row is not None and _begun(row) else needs_edit
    except DatabaseError:
        return JsonResponse({"error": "Recording status cannot be confirmed right now."}, status=503)
    defaults = None
    if row is None:
        found = [c for c in resolve(now - timedelta(hours=1), now + timedelta(days=UPCOMING_DAYS), zone=zone)
                 if c.key == key]
        if not found:
            return JsonResponse({"error": "That recording is not scheduled."}, status=404)
        c = found[0]
        defaults = dict(id=occurrence_id(key), mode=c.mode, content_kind=c.content_kind, content_id=c.content_id,
                        label=c.label[:160], provenance=c.provenance, nominal_start=c.nominal_start,
                        nominal_end=c.nominal_end, rule=c.rule, rule_ids=c.rule_ids, library=c.library,
                        state="scheduled", evidence={"name": c.identity})
    try:
        # The status exchange never holds the recorder's database authority.
        compatible = override and recorder_compatible()
        with write_authority(durable=False):
            override, rule_editor = may_override(request.user), editor()
            rows = RecordingOccurrence.objects.select_for_update()
            row = rows.filter(key=key).first()
            if row is None:
                if not (override or rule_editor):
                    return needs_edit
                if defaults is None:
                    return JsonResponse({"error": "That recording is no longer scheduled."}, status=404)
                row, _ = rows.get_or_create(key=key, defaults=defaults)
            if row.state not in RecordingOccurrence.ACTIVE_STATES:
                return JsonResponse({"error": "That recording has already finished.", "state": row.state}, status=409)
            live = list(RecordingCoverage.objects.filter(occurrence=row, ended_at__isnull=True, recording__open=True)
                        .select_related("recording"))
            # Authority.start can have committed the root before the coordinator links the coverage row.
            opener = ManualRecording.objects.filter(open=True, authority=protocol.scheduler_actor(row.pk)).first()
            begun = bool(opener or live or _begun(row))
            if begun and not override:
                return refused_live
            if not (override or rule_editor):
                return needs_edit
            if (opener or any(cov.role != "manual" for cov in live)) and not compatible:
                return JsonResponse({"error": UPDATE_PENDING, "reason": "incompatible_command_contract"}, status=503)
            cancel_occurrences([row.pk], request.user, "operator_cancelled")
            for cov in live:
                # Leave the scheduler's opening command history in place. The next coordinator pass can close
                # the root or attach independently eligible coverage first.
                if cov.role != "manual" and RecordingCoverage.objects.filter(
                        recording=cov.recording, ended_at__isnull=True,
                        occurrence__state__in=RecordingOccurrence.ACTIVE_STATES).exclude(occurrence=row).exists():
                    RecordingCoverage.objects.filter(pk=cov.pk, ended_at__isnull=True).update(
                        ended_at=now, end_reason="operator_cancelled")
    except DatabaseError:
        return JsonResponse({"error": "Recording status cannot be confirmed right now."}, status=503)
    if begun or not rule_editor:
        # Explicit override: acting account, mode, target logical root (if recording) and reason.
        target = opener or (live[0].recording if live else None)
        audit_override(request.user, "cancel", target, "scheduled_recording" if begun else "schedule_edit_required",
                       reason, occurrence=row)
    return JsonResponse({"cancelled": key, "stopped": []})


@require_GET
@never_cache
def schedule_marks(request):
    """Rules as the Schedule grid shows them: positions, content-wide rules and exceptions."""
    if not request.user.is_authenticated:
        return JsonResponse({}, status=401)
    try:
        visible = bool(authorize(request.user, "aircheck.control", bypass_cache=True))
    except (ValueError, DatabaseError):
        visible = False
    if not visible:
        return JsonResponse({"visible": False, "rules": [], "can_edit": False})
    rows = RecordingRule.objects.select_related("rotation", "playlist", "created_by").filter(
        kind__in=("weekly", "occurrence", "rotation", "playlist", "date"))
    return JsonResponse({"visible": True, "can_edit": _can_edit(request.user), "rules": [rule_dict(r) for r in rows]})


@require_GET
@never_cache
def recording_file(request, pk):
    """Play or download one published recording from the Aircheck destination."""
    if response := operator_denial(request):
        return response
    try:
        leg = ManualRecordingLeg.objects.select_related("recording").get(pk=pk, state="published")
    except (ManualRecordingLeg.DoesNotExist, ValidationError, ValueError):
        raise Http404("No such published recording.")
    # 2.1-B Release D corrections (D5.2): the descriptor served is the one verified against the recording's
    # durable publication identity (inode, size and content digest), never a pathname reopened afterwards.
    # Verification is bounded and holds no recorder lock.
    try:
        fd, witness = files.open_verified(leg)
    except files.Unavailable as problem:
        if problem.availability == "busy":
            return JsonResponse({"error": problem.message}, status=503)
        if request.GET.get("verify") == "1":
            return JsonResponse({"error": problem.message}, status=409)
        raise Http404(problem.message)
    if request.GET.get("verify") == "1":
        os.close(fd)
        try:
            files.record_verification(leg, witness)
        except files.Refused as refusal:
            return JsonResponse({"error": refusal.message}, status=refusal.status)
        except DatabaseError:
            return JsonResponse({"error": "The recorder's records are busy. Try again."}, status=503)
        return JsonResponse({"verified": True})
    return FileResponse(os.fdopen(fd, "rb"), as_attachment=request.GET.get("download") == "1",
                        filename=leg.publication["name"])


# ---------------------------------------------------------------------------
# 2.1-B Release D (D5): per-file actions. Both need Aircheck control (fresh)
# AND Library track management, enforced here whatever the page shows.
# ---------------------------------------------------------------------------
_Refused = files.Refused


def _file_denial(request):
    if response := operator_denial(request):
        return response
    try:
        result = authorize(request.user, "library.manage_tracks", bypass_cache=True)
    except ValueError:
        return JsonResponse({"error": "Library permission is unavailable."}, status=403)
    except DatabaseError:
        return JsonResponse({"error": "Library authority is unavailable.", "uncertain": True}, status=503)
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")
    return None


def _locked_leg(pk):
    """The leg row, locked against the recorder's worker and other requests (same advisory lock)."""
    try:
        return (ManualRecordingLeg.objects.select_for_update(of=("self",)).select_related("recording")
                .get(pk=pk))
    except (ManualRecordingLeg.DoesNotExist, ValidationError, ValueError):
        raise _Refused(404, "No such recorded file.")


def _check_settled(leg, body, *, will_verify=False):
    publication = leg.publication or {}
    if leg.state != "published":
        raise _Refused(409, "This file has not been published.")
    if str(body.get("name") or "") != str(publication.get("name") or ""):
        raise _Refused(409, "This file changed since the page was loaded. Refresh and try again.")
    if publication.get("deletion"):
        raise _Refused(409, "This file was already deleted.")
    if leg.recording.open or leg.claim is not None or leg.due is not None:
        raise _Refused(409, "The recorder is still working on this file. Try again shortly.")
    availability = file_availability(leg)
    if availability != "available" and not (will_verify and availability == "unverified"):
        raise _Refused(409, {"missing": "The file is no longer available.",
                             "replaced": "A different file now has this name; nothing was changed."}.get(
                                 availability, "The file's identity could not be verified; nothing was changed."),
                       availability=availability)


@require_POST
@csrf_protect
@never_cache
def file_library(request, pk):
    """Add one published file to the Library through the recorder's own registration path."""
    if response := _file_denial(request):
        return response
    from aircheck.manual.authority import write_authority

    try:
        body = _body(request)
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Send the file's name."}, status=400)
    try:
        with write_authority(durable=False):
            leg = _locked_leg(pk)
            _check_settled(leg, body)               # also refuses an intentionally deleted file, for good
            publication = dict(leg.publication or {})
            # D5.4: every recovered recording needs an explicit review of exactly this publication, whatever
            # its registration state (disabled, failed or review). The review is recorded with it.
            if leg.recovered and not files.reviewed(leg):
                if body.get("reviewed") is not True:
                    raise _Refused(409, "This recovered file is incomplete. Confirm that you reviewed it first.",
                                   review_required=True)
                publication["review"] = files.review_record(leg, request.user.get_username())
            if leg.library_state not in ("disabled", "failed", "review"):
                raise _Refused(409, {"pending": "Library registration is already in progress.",
                                     "registered": "This file is already in the Library."}.get(
                                         leg.library_state, "This file cannot be added to the Library."))
            if not registrable(leg):
                raise _Refused(409, "This file is not in a Library category folder, so it cannot be added. "
                                    "Recordings are added from the Aircheck destination configured for the Library.")
            # The recorder's worker registers it (sync_track_file, one Track per path, bound to the verified
            # publication), as for any recording.
            ManualRecordingLeg.objects.filter(pk=leg.pk, claim__isnull=True, library_state=leg.library_state).update(
                library_state="pending", attempts=0, due=timezone.now(), problem="", publication=publication)
    except _Refused as refusal:
        return JsonResponse({"error": refusal.message, **refusal.extra}, status=refusal.status)
    except DatabaseError:
        return JsonResponse({"error": "The recorder's records are busy. Try again.", "uncertain": True}, status=503)
    return JsonResponse({"ok": True, "library": "pending"})


DELETE_MESSAGES = {
    "retained_recent": "it changed within the last minute.", "retained_busy": "another operation held it.",
    "retained_live_owner": "a Library entry now uses it.", "retained_replaced": "it changed during deletion.",
    "retained_shared": "it has another name (a shared physical file).",
    "retained_invalid_path": "its location is not a canonical Library path.",
    "failed": "removing it failed; retry, or remove it by hand.",
}


def _delete_result(marker, *, resumed=False):
    """The response for a deletion's state after phase 2."""
    if marker.get("busy"):
        return JsonResponse({"error": "The deletion is recorded but another operation holds the file; retry to "
                                      "finish it.", "pending": True, "file": marker.get("file"),
                             "cleanup": marker.get("cleanup")}, status=503)
    file, cleanup = marker.get("file"), marker.get("cleanup")
    track_id = marker.get("library_track_id") if marker.get("track_deleted") else None
    if file in files.IN_PROGRESS:
        return JsonResponse({"error": "The deletion did not finish. Retry to complete it.", "pending": True,
                             "file": file, "library_track_deleted": track_id}, status=503)
    gone = file in files.FINISHED
    if gone:
        message = "File deleted." if file == "removed" else "The file was already gone."
    else:
        message = "The file was kept: " + DELETE_MESSAGES.get(cleanup, "its identity could not be verified.")
        if marker.get("cleared"):
            message += " Nothing was deleted."
    uncertain = bool(marker.get("original_unlink_uncertain"))
    if uncertain:
        message = ("The original file's removal could not be confirmed." if gone else
                   message + " The original file's removal could not be confirmed.")
    if track_id:
        message = f"Library entry deleted. {message}"
    return JsonResponse({"ok": gone or bool(track_id), "file": "removed" if gone else file,
                         "source": file, "cleanup": cleanup, "library_track_deleted": track_id,
                         "original_unlink_uncertain": uncertain,
                         "resumed": resumed, "retry": files.resumable(marker) and not marker.get("cleared"),
                         "message": message}, status=200 if gone or track_id else 409)


@require_POST
@csrf_protect
@never_cache
def file_delete(request, pk):
    """Delete one published file through the Library's deletion authority. The occurrence history stays.

    D5.1-D5.3 (corrections): two durable phases bound to the publication's verified identity
    (``aircheck.scheduling.files``). Posting again for a deletion that did not finish resumes it against
    the original identity; nothing else is ever removed."""
    if response := _file_denial(request):
        return response
    try:
        body = _body(request)
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Confirm the deletion."}, status=400)
    if str(body.get("confirm") or "").strip().lower() != DELETE_CONFIRMATION:
        return JsonResponse({"error": "Deleting a recording needs explicit confirmation."}, status=400)
    try:
        current = ManualRecordingLeg.objects.filter(pk=pk).values_list("publication", flat=True).first()
    except (ValidationError, ValueError):
        current = None
    marker = (current or {}).get("deletion") or {}
    resumed = bool(marker) and files.resumable(marker)
    try:
        op = marker["op"] if resumed else files.begin(pk, body, request.user)
    except _Refused as refusal:
        return JsonResponse({"error": refusal.message, **refusal.extra}, status=refusal.status)
    except DatabaseError:
        return JsonResponse({"error": "The recorder's records are busy. Nothing was deleted.", "uncertain": True},
                            status=503)
    try:
        marker = files.finish(pk, op)
    except DatabaseError:
        return JsonResponse({"error": "The deletion is recorded but did not finish. Retry to complete it.",
                             "pending": True, "uncertain": True}, status=503)
    return _delete_result(marker, resumed=resumed)
