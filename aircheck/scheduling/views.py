"""Scheduled recording: the /recording/ workspace, its API and the Schedule cassette.

Authority (decision D4, no new capability):

* reading the workspace and cancelling an occurrence: ``aircheck.control``;
* creating, changing or deleting a rule: ``schedule.edit`` and
  ``aircheck.control`` together.

Site reachability is unchanged: these paths are new, so a non-staff group
reaches them only if an administrator adds them to its GroupAccess. Remote DJ
gains nothing.
"""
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

from aircheck.manual.views import operator_denial
from aircheck.models import (ManualAircheckConfig, ManualRecordingLeg, RecordingCoverage, RecordingOccurrence,
                             RecordingRule)
from aircheck.scheduling.describe import describe_rule
from aircheck.scheduling.resolve import occurrence_id, resolve
from aircheck.scheduling.timeline import station_zone
from authz.evaluator import authorize, forbidden_response

UPCOMING_DAYS = 7
HISTORY_LIMIT = 60
CANCEL_CONFIRMATION = "A scheduled recording is in progress! Cancel anyway?"
LEVELS = {"occurrence": "explicit", "weekly": "explicit", "clock": "explicit", "rotation": "recurring",
          "playlist": "recurring", "date": "explicit"}


def _rule_denial(request):
    if response := operator_denial(request, fresh=True):
        return response
    result = authorize(request.user, "schedule.edit", bypass_cache=True)
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="schedule.edit")


def _can_edit(user):
    try:
        return bool(authorize(user, "schedule.edit")) and bool(authorize(user, "aircheck.control"))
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
    """'available', 'missing', 'replaced', 'deleted' (removed here) or 'unknown'."""
    if leg.state != "published":
        return "unknown"
    deletion = (leg.publication or {}).get("deletion") or {}
    path = leg_path(leg)
    if path is None:
        return "unknown"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "deleted" if deletion.get("file") == "removed" else "missing"
    except OSError:
        return "unknown"
    publication = leg.publication or {}
    if not stat.S_ISREG(info.st_mode) or (publication.get("inode") not in (None, info.st_ino)) or (
            publication.get("bytes") not in (None, info.st_size)):
        return "replaced"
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


def file_dict(leg, *, tracks, covers, can_library):
    publication = leg.publication or {}
    deletion = publication.get("deletion") or {}
    availability = file_availability(leg)
    library = library_status(leg, tracks)
    published = leg.state == "published"
    settled = published and leg.claim is None and leg.due is None and not leg.recording.open
    removed = deletion.get("file") in ("removed", "pending")
    add = (settled and availability == "available" and not deletion and library in ("disabled", "failed", "review")
           and registrable(leg))
    delete = (settled and availability == "available" and not removed and library != "pending"
              and library != "stale" and bool(publication.get("cleanup_complete")))
    return {"id": str(leg.pk), "name": publication.get("name"), "state": leg.state, "ordinal": leg.ordinal,
            "continuation": leg.ordinal > 0, "duration_seconds": publication.get("duration_seconds"),
            "recovered": leg.recovered, "library_state": leg.library_state, "library": library,
            "library_track": leg.library_track_id if library == "registered" else None,
            "track_url": f"/track/{leg.library_track_id}/" if library == "registered" else None,
            "availability": availability, "deleted": {k: deletion.get(k) for k in ("at", "by", "file")} if deletion else None,
            "covers": covers, "problem": leg.problem[:300] if leg.problem and published else "",
            "url": f"/recording/file/{leg.pk}/" if published and availability == "available" else None,
            "actions": {"add_to_library": add and can_library, "delete": delete and can_library,
                        "review_required": add and library == "review"}}


def occurrence_dict(occurrence, zone, *, legs=None, tracks=None, covers=None, can_library=False):
    outcome = occurrence.outcome or {}
    captured = outcome.get("captured") or {}
    files = [file_dict(leg, tracks=tracks or {}, covers=(covers or {}).get(leg.recording_id, []),
                       can_library=can_library) for leg in legs or []]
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
            "files": files}


def _legs_for(occurrences):
    coverage = RecordingCoverage.objects.filter(occurrence__in=occurrences, recording__isnull=False)
    roots = {}
    for row in coverage.values("occurrence_id", "recording_id"):
        roots.setdefault(row["occurrence_id"], set()).add(row["recording_id"])
    legs = {}
    all_roots = {root for values in roots.values() for root in values}
    by_root = {}
    for leg in ManualRecordingLeg.objects.filter(recording_id__in=all_roots).select_related("recording").order_by(
            "started_at"):
        by_root.setdefault(leg.recording_id, []).append(leg)
    for key, values in roots.items():
        legs[key] = [leg for root in values for leg in by_root.get(root, [])]
    return legs


def _file_context(legs):
    """Live Track paths and each recording's covered occurrences, for the file rows."""
    from library.models import Track

    all_legs = [leg for values in legs.values() for leg in values]
    tracks = dict(Track.objects.filter(pk__in={leg.library_track_id for leg in all_legs if leg.library_track_id})
                  .values_list("pk", "filepath"))
    covers = {}
    for row in (RecordingCoverage.objects.filter(recording_id__in={leg.recording_id for leg in all_legs})
                .select_related("occurrence").order_by("begun_at")):
        labels = covers.setdefault(row.recording_id, [])
        if row.occurrence.label not in labels:
            labels.append(row.occurrence.label)
    return tracks, covers


def _can_manage_library(user):
    try:
        return bool(authorize(user, "library.manage_tracks"))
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
    zone = station_zone()
    now = timezone.now()
    active = list(RecordingOccurrence.objects.filter(state__in=RecordingOccurrence.ACTIVE_STATES)
                  .exclude(state="scheduled").select_related("cancelled_by").order_by("nominal_start"))
    history = list(RecordingOccurrence.objects.exclude(state__in=RecordingOccurrence.ACTIVE_STATES)
                   .exclude(state="superseded").select_related("cancelled_by").order_by("-nominal_start")[:HISTORY_LIMIT])
    legs = _legs_for(active + history)
    tracks, covers = _file_context(legs)
    can_library = _can_manage_library(request.user)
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
        "active": [occurrence_dict(o, zone, legs=legs.get(o.pk), tracks=tracks, covers=covers,
                                   can_library=can_library) for o in active],
        "history": [occurrence_dict(o, zone, legs=legs.get(o.pk), tracks=tracks, covers=covers,
                                    can_library=can_library) for o in history],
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


@require_POST
@csrf_protect
@never_cache
def cancel(request):
    """Cancel one upcoming or active occurrence. An active one's recording stops
    unless it also carries another occurrence (then only this one is dropped)."""
    if response := operator_denial(request, fresh=True):
        return response
    try:
        data = _body(request)
        key = str(data["key"])[:160]
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Name the occurrence to cancel."}, status=400)
    now = timezone.now()
    zone = station_zone()
    row = RecordingOccurrence.objects.filter(key=key).first()
    if row is None:
        found = [c for c in resolve(now - timedelta(hours=1), now + timedelta(days=UPCOMING_DAYS), zone=zone)
                 if c.key == key]
        if not found:
            return JsonResponse({"error": "That recording is not scheduled."}, status=404)
        c = found[0]
        row, _ = RecordingOccurrence.objects.get_or_create(key=key, defaults=dict(
            id=occurrence_id(key), mode=c.mode, content_kind=c.content_kind, content_id=c.content_id,
            label=c.label[:160], provenance=c.provenance, nominal_start=c.nominal_start, nominal_end=c.nominal_end,
            rule=c.rule, rule_ids=c.rule_ids, library=c.library, state="scheduled", evidence={"name": c.identity}))
    if row.state not in RecordingOccurrence.ACTIVE_STATES:
        return JsonResponse({"error": "That recording has already finished.", "state": row.state}, status=409)
    live = list(RecordingCoverage.objects.filter(occurrence=row, ended_at__isnull=True, recording__isnull=False)
                .select_related("recording"))
    cancel_occurrences([row.pk], request.user, "operator_cancelled")
    stopped = []
    for cov in live:
        root = cov.recording
        if not root.open or cov.role == "manual":
            continue                             # never stop an operator's own manual recording
        others = RecordingCoverage.objects.filter(recording=root, ended_at__isnull=True).exclude(occurrence=row).filter(
            occurrence__state__in=RecordingOccurrence.ACTIVE_STATES)
        if others.exists():
            RecordingCoverage.objects.filter(pk=cov.pk, ended_at__isnull=True).update(
                ended_at=now, end_reason="operator_cancelled")
            continue
        from aircheck.manual import protocol

        try:
            reply = protocol.request(protocol.signed_command("stop", str(uuid.uuid4()), str(root.pk),
                                                             protocol.actor_for(request.user)), timeout=2.5)
            stopped.append({"recording_id": str(root.pk), "accepted": reply.get("accepted"),
                            "reason": reply.get("reason")})
        except (OSError, ValueError):
            # The coordinator stops a recording no active occurrence wants.
            stopped.append({"recording_id": str(root.pk), "accepted": None, "uncertain": True})
    return JsonResponse({"cancelled": key, "stopped": stopped})


@require_GET
@never_cache
def schedule_marks(request):
    """Rules as the Schedule grid shows them: positions, content-wide rules and exceptions."""
    if not request.user.is_authenticated:
        return JsonResponse({}, status=401)
    try:
        visible = bool(authorize(request.user, "aircheck.control"))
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
        leg = ManualRecordingLeg.objects.get(pk=pk, state="published")
    except (ManualRecordingLeg.DoesNotExist, ValidationError, ValueError):
        raise Http404("No such published recording.")
    destination = leg.recording.applied.get("destination") or {}
    root = destination.get("path") if isinstance(destination, dict) else None
    name = (leg.publication or {}).get("name")
    if not root or not name or "/" in name or name.startswith("."):
        raise Http404("The published recording's location is unknown.")
    try:
        fd = os.open(os.path.join(root, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise Http404("The published recording is no longer available.")
    handle = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        handle.close()
        raise Http404("The published recording is not a regular file.")
    return FileResponse(handle, as_attachment=request.GET.get("download") == "1", filename=name)


# ---------------------------------------------------------------------------
# 2.1-B Release D (D5): per-file actions. Both need Aircheck control (fresh)
# AND Library track management, enforced here whatever the page shows.
# ---------------------------------------------------------------------------
class _Refused(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


def _file_denial(request):
    if response := operator_denial(request, fresh=True):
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


def _check_settled(leg, body):
    publication = leg.publication or {}
    if leg.state != "published":
        raise _Refused(409, "This file has not been published.")
    if str(body.get("name") or "") != str(publication.get("name") or ""):
        raise _Refused(409, "This file changed since the page was loaded. Refresh and try again.")
    if (publication.get("deletion") or {}).get("file") in ("removed", "pending"):
        raise _Refused(409, "This file was already deleted.")
    if leg.recording.open or leg.claim is not None or leg.due is not None:
        raise _Refused(409, "The recorder is still working on this file. Try again shortly.")
    availability = file_availability(leg)
    if availability != "available":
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
            _check_settled(leg, body)
            if (leg.publication or {}).get("deletion"):
                raise _Refused(409, "This file's Library entry was deleted with it; it is not added again.")
            if leg.library_state == "review" and body.get("reviewed") is not True:
                raise _Refused(409, "This recovered file is incomplete. Confirm that you reviewed it first.",
                               review_required=True)
            if leg.library_state not in ("disabled", "failed", "review"):
                raise _Refused(409, {"pending": "Library registration is already in progress.",
                                     "registered": "This file is already in the Library."}.get(
                                         leg.library_state, "This file cannot be added to the Library."))
            if not registrable(leg):
                raise _Refused(409, "This file is not in a Library category folder, so it cannot be added. "
                                    "Recordings are added from the Aircheck destination configured for the Library.")
            # The recorder's worker registers it (sync_track_file, one Track per path), as for any recording.
            ManualRecordingLeg.objects.filter(pk=leg.pk, claim__isnull=True, library_state=leg.library_state).update(
                library_state="pending", attempts=0, due=timezone.now(), problem="")
    except _Refused as refusal:
        return JsonResponse({"error": refusal.message, **refusal.extra}, status=refusal.status)
    except DatabaseError:
        return JsonResponse({"error": "The recorder's records are busy. Try again.", "uncertain": True}, status=503)
    return JsonResponse({"ok": True, "library": "pending"})


@require_POST
@csrf_protect
@never_cache
def file_delete(request, pk):
    """Delete one published file through the Library's deletion authority. The occurrence history stays."""
    if response := _file_denial(request):
        return response
    from django.db.models.deletion import ProtectedError

    from aircheck.manual.authority import write_authority
    from library.models import Track
    from library.services.track_deletion import remove_unregistered_source
    from library.views import _delete_track_and_file

    try:
        body = _body(request)
    except (ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Confirm the deletion."}, status=400)
    if str(body.get("confirm") or "").strip().lower() != DELETE_CONFIRMATION:
        return JsonResponse({"error": "Deleting a recording needs explicit confirmation."}, status=400)
    cleanup, warning, track_id = None, None, None
    try:
        with write_authority(durable=False):
            leg = _locked_leg(pk)
            _check_settled(leg, body)
            publication = dict(leg.publication or {})
            if not publication.get("cleanup_complete"):
                raise _Refused(409, "The recorder is still finalizing this file.")
            if leg.library_state == "pending":
                raise _Refused(409, "Library registration is in progress. Try again when it finishes.")
            path = leg_path(leg)
            track = None
            if leg.library_track_id:
                track = Track.objects.select_for_update(of=("self",)).filter(pk=leg.library_track_id).first()
            # The page names the Library entry it showed; a different (or newly created) one is never deleted.
            if (body.get("library_track") or None) != (track.pk if track is not None else None):
                raise _Refused(409, "The Library entry changed since the page was loaded. Refresh and try again.")
            if track is not None and track.filepath != path:
                raise _Refused(409, "The linked Library entry points at a different file. "
                                    "Nothing was deleted; resolve it in the Library first.")
            if track is not None:
                track_id = track.pk
                try:
                    ok, warning, _status = _delete_track_and_file(track, include_cleanup=True)
                except ProtectedError:
                    ok, warning = False, "still referenced elsewhere in the Library"
                if not ok:
                    raise _Refused(409, f"Not deleted: the Library entry is {warning}.")
            else:
                cleanup = remove_unregistered_source(path)
            earlier = publication.get("deletion") or {}
            publication["deletion"] = {"at": timezone.now().isoformat(), "by": request.user.get_username(),
                                       "library_track_id": track_id or earlier.get("library_track_id"),
                                       "file": "pending"}
            ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication=publication)
    except _Refused as refusal:
        return JsonResponse({"error": refusal.message, **refusal.extra}, status=refusal.status)
    except DatabaseError:
        return JsonResponse({"error": "The recorder's records are busy. Nothing was deleted.", "uncertain": True},
                            status=503)
    # After commit: what actually happened to the file (the cleanup ran under the path lock).
    try:
        os.lstat(path)
        gone = False
    except FileNotFoundError:
        gone = True
    except OSError:
        gone = False
    status = cleanup.status if cleanup is not None else ("removed" if gone else "retained")
    outcome = "removed" if gone else "retained"
    leg = ManualRecordingLeg.objects.get(pk=leg.pk)
    publication = dict(leg.publication or {})
    if cleanup is not None and not gone and not track_id:
        # Nothing was removed: the file stays published and available, as before.
        earlier = publication.pop("deletion", None) or {}
        if earlier.get("library_track_id"):
            publication["deletion"] = dict(earlier, file="retained", cleanup=status)
    else:
        publication["deletion"] = dict(publication.get("deletion") or {}, file=outcome, cleanup=status)
    ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication=publication)
    message = ("File deleted." if gone else "The file was kept: " + {
        "retained_recent": "it changed within the last minute.", "retained_busy": "another operation held it.",
        "retained_live_owner": "a Library entry now uses it.", "retained_replaced": "it changed during deletion.",
    }.get(status, "its identity could not be verified."))
    if track_id:
        message = f"Library entry deleted. {message}"
    return JsonResponse({"ok": gone or bool(track_id), "file": outcome, "cleanup": status,
                         "library_track_deleted": track_id, "message": message},
                        status=200 if gone or track_id else 409)
