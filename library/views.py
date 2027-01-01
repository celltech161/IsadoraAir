import hashlib
import json
import logging
import os
import re
import time as time_mod
import uuid
from datetime import date as date_type, time
from itertools import islice
from pathlib import Path
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.http import (FileResponse, Http404, JsonResponse, HttpResponseForbidden, HttpResponseNotFound,
                         StreamingHttpResponse)
from django.http.request import RawPostDataException
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from django.shortcuts import get_object_or_404

from authz.evaluator import authorize, forbidden_response

from isadoraair.engine_commands import EngineCommandError, enqueue_engine_command

from .models import (
    Artist, Album, Category, CategoryKind, Genre, Holiday, LogItem, Playlist,
    PlaylistItem, PlaylistLog, Rotation, RotationSlot, ScheduleBlock,
    ScheduleProfile, ScheduleProfileState, Track, UploadItem, validate_category_storage_component,
)
from .services import media_holds, upload_history
from .services.log_builder import (
    LOCK_CONTENDED, _build_from_playlist, build_hour_log_for_admin, get_active_schedule_profile,
    preview_hour_log,
)
from .services.remote_dj_connection import browser_ice_servers, mint_remote_dj_token
from .services.related_artists import (
    autofill_related_artists_for_queryset, canonicalize_related_artists,
    format_related_artists, resolve_fallback_metadata,
)
from .services.track_filters import count_distinct_artists, filter_tracks, parse_added, parse_weights
from .services.schedule_resolution import (
    detail_counts_for_date, effective_segments, load_hour_rows,
    load_weekly_hour_rows, minute_map,
)
from .services.schedule_profiles import (
    ProfileLifecycleError, activate_profile, archive_profile, clone_profile,
    create_profile, delete_profile, edit_profile, restore_profile,
    set_default_profile,
)

logger = logging.getLogger(__name__)

# _read_engine_state (not the whole module) -- webrequests.services
# already defines the one shared "is the running engine's state fresh
# enough to trust" reader; duplicating that staleness logic here would
# be exactly the kind of drift-prone parallel reimplementation the rest
# of this codebase avoids. No circularity: webrequests.services imports
# from library.models/library.services.*, never from library.views.
from webrequests.services import _read_engine_state


# The staging mechanics of Track Detail's category relocation moved, unchanged, to the shared guarded relocation
# service (3.11: library.services.media_relocation), which all three relocating workflows use. Kept under their
# old names here for anything that imports them from this module.
from library.services.media_relocation import (  # noqa: E402
    StagedMediaRelocation as _StagedMediaRelocation, stage_no_replace as _stage_media_relocation_no_replace,
)


def _enqueue_engine_command_response(payload):
    """Return a truthful 503 response on bounded IPC failure, else ``None``."""

    try:
        enqueue_engine_command(payload)
    except EngineCommandError as exc:
        return JsonResponse(
            {"error": f"engine command dispatch failed: {exc}"}, status=503
        )
    return None


# Roadmap 2.23 (D10): the Console's capability-sensitive controls. Keys are
# the JSON names the template reads; values are capability slugs.
CONSOLE_CAPABILITY_FLAGS = {
    "playout_control": "playout.control",
    "start_next": "playout.start_next",
    # Roadmap 2.17A: Station Administrator emergency controls (full Console only).
    "rdj_emergency_mute": "remote_dj.emergency_mute",
    "rdj_force_disconnect": "remote_dj.force_disconnect",
}


def _console_capabilities(user):
    """Which capability-gated Console controls to RENDER for this user.

    Presentation only, never a security boundary: every control's endpoint
    still calls ``authorize()`` with the real schedule policy. Possession is
    evaluated with ``SCHEDULE_POLICY_IGNORE`` -- the same reachability
    convention ``remote_dj_page`` uses -- so a holder outside their window
    still sees the control and receives the endpoint's own truthful denial,
    while a user who does not hold the capability at all (e.g. the Remote
    Host role and ``playout.control``) never sees a control that cannot work.
    """
    from authz.evaluator import SCHEDULE_POLICY_IGNORE

    caps = {}
    for key, slug in CONSOLE_CAPABILITY_FLAGS.items():
        try:
            caps[key] = bool(authorize(user, slug, schedule_policy=SCHEDULE_POLICY_IGNORE))
        except ValueError:
            # Unknown slug (capability row absent): render nothing extra
            # rather than failing the whole on-air Console page.
            caps[key] = False
    # Queue Swap: the capability AND the account's GroupAccess path reach (the middleware refuses an
    # unlisted path before the view's own authorize() runs). Presentation only, like the rest.
    try:
        holds = bool(authorize(user, "playout.queue_manage", schedule_policy=SCHEDULE_POLICY_IGNORE))
    except ValueError:
        holds = False
    caps["queue_swap"] = holds and _path_reachable_for(user, QUEUE_REPLACE_PATH)
    return caps


QUEUE_REPLACE_PATH = "/api/engine/queue/replace/"


def _path_reachable_for(user, path):
    """Whether GroupBasedAccessMiddleware would let ``user`` reach ``path`` (same rules, read-only).
    Presentation only: the middleware itself remains the enforcement."""
    from library.middleware import get_group_access_map

    if not getattr(user, "is_authenticated", False):
        return False
    if user.is_staff or user.is_superuser:
        return True
    access_map = get_group_access_map(path=path)
    for name in set(user.groups.values_list("name", flat=True)) & set(access_map):
        access = access_map[name]
        if path in access["exact"] or any(path.startswith(prefix) for prefix in access["prefixes"]) \
                or any(rx.match(path) for rx in access["regex"]):
            return True
    return False


def _show_manual_aircheck(user):
    from authz.evaluator import SCHEDULE_POLICY_IGNORE

    try:
        holds = bool(authorize(user, "aircheck.control", schedule_policy=SCHEDULE_POLICY_IGNORE, bypass_cache=True))
    except ValueError:
        return False
    return holds and all(
        _path_reachable_for(user, reverse(name))
        for name in ("aircheck:manual-command", "aircheck:manual-status")
    )


@ensure_csrf_cookie
def dashboard_page(request):
    from library.models import AnalysisConfig, FXCart
    from hardware.models import AudioPipeline

    playlists = Playlist.objects.all().order_by("name")
    fx_carts = FXCart.objects.filter(enabled=True).order_by("sort_order", "name")
    return render(request, "library/dashboard.html", {
        "playlists": playlists,
        "analysis_config": AnalysisConfig.load(),
        "vu_min_db": AudioPipeline.load().vu_meter_min_db,
        "mode": "full",
        "fx_carts": fx_carts,
        "console_caps": _console_capabilities(request.user),
        "show_manual_aircheck": _show_manual_aircheck(request.user),
    })


@ensure_csrf_cookie
def schedule_page(request):
    rotations = Rotation.objects.all().order_by("name")
    playlists = Playlist.objects.all().order_by("name")
    return render(request, "library/schedule.html", {"rotations": rotations, "playlists": playlists})


def _block_to_dict(b):
    """Serialize a ScheduleBlock, including either rotation or playlist details."""
    content_kind = b.content_kind
    content = b.content
    return {
        "id": b.id,
        "day_of_week": b.day_of_week,
        "start_hour": b.start_time.hour,
        "start_minute": b.start_time.minute,
        "content_kind": content_kind,
        "content_id": content.id if content else None,
        "content_name": content.name if content else None,
    }


def _json_body(request):
    try:
        value = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        raise ValidationError("Invalid JSON")
    if not isinstance(value, dict):
        raise ValidationError("JSON body must be an object")
    return value


def _lifecycle_error_response(exc):
    payload = {"error": exc.message}
    if exc.blockers:
        payload["blockers"] = exc.blockers
    if exc.current_active_uuid:
        payload["current_active_profile_uuid"] = exc.current_active_uuid
    return JsonResponse(payload, status=exc.status)


def _schedule_edit_denial(request):
    result = authorize(request.user, "schedule.edit")
    if result:
        return None
    return forbidden_response(result, user=request.user, capability_slug="schedule.edit")


def _profile_for_uuid(value):
    try:
        return ScheduleProfile.objects.get(uuid=value)
    except (ScheduleProfile.DoesNotExist, ValidationError, ValueError):
        raise Http404("Schedule profile not found")


def _selected_profile(request, body=None):
    value = request.GET.get("profile")
    if body is not None:
        value = body.get("profile_uuid", value)
    return _profile_for_uuid(value) if value else get_active_schedule_profile()


def _profile_to_dict(profile, state, *, block_count=None, log_count=None):
    if block_count is None:
        block_count = profile.schedule_blocks.count()
    if log_count is None:
        log_count = profile.playlist_logs.count()
    is_active = state.active_profile_id == profile.pk
    is_default = state.default_profile_id == profile.pk
    return {
        "uuid": str(profile.uuid),
        "name": profile.name,
        "description": profile.description,
        "sort_order": profile.sort_order,
        "is_archived": profile.is_archived,
        "is_active": is_active,
        "is_default": is_default,
        "block_count": block_count,
        "playlist_log_count": log_count,
        "can_delete": not is_active and not is_default and block_count == 0 and log_count == 0,
    }


def _parse_hour(value):
    try:
        hour = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("hour must be 0-23") from exc
    if not 0 <= hour <= 23:
        raise ValidationError("hour must be 0-23")
    return hour


def _parse_minute(value):
    """Minute-of-hour 0..59, default 0 when omitted. Strict: integers only (or
    an integer string); floats and other values are rejected, never rounded."""
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValidationError("minute must be an integer 0-59")
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        value = int(value.strip())
    if not isinstance(value, int) or not 0 <= value <= 59:
        raise ValidationError("minute must be an integer 0-59")
    return value


def _parse_iso_date(value):
    try:
        return date_type.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise ValidationError("date must be a valid ISO YYYY-MM-DD date") from exc


def _effective_date_payload(profile, target_date):
    weekly = {
        row.start_time: row
        for row in ScheduleBlock.objects.filter(
            profile=profile, day_of_week=target_date.weekday(), specific_date__isnull=True,
        ).select_related("rotation", "playlist")
    }
    overrides = {
        row.start_time: row
        for row in ScheduleBlock.objects.filter(
            profile=profile, specific_date=target_date, day_of_week__isnull=True,
        ).select_related("rotation", "playlist")
    }
    detail_counts = detail_counts_for_date(profile, target_date)
    cells = []
    for hour in range(24):
        slot = time(hour, 0)
        explicit = overrides.get(slot)
        inherited = weekly.get(slot)
        effective = explicit or inherited
        cell = {
            "hour": hour,
            "origin": "date_override" if explicit else ("weekly" if inherited else "none"),
            "explicit_block_id": explicit.pk if explicit else None,
            "inherited_block_id": inherited.pk if inherited else None,
            "effective_block": _block_to_dict(effective) if effective else None,
            # Server-derived (layered resolver): effective transitions after
            # the base in this hour, for the "detailed hour" indicator.
            "detail_count": detail_counts.get(hour, 0),
        }
        cells.append(cell)
    return {
        "profile_uuid": str(profile.uuid),
        "date": target_date.isoformat(),
        "weekday": target_date.weekday(),
        "cells": cells,
    }


@require_http_methods(["GET", "POST"])
def api_schedule_profiles(request):
    if request.method == "GET":
        state = ScheduleProfileState.load()
        profiles = ScheduleProfile.objects.annotate(
            _block_count=Count("schedule_blocks", distinct=True),
            _log_count=Count("playlist_logs", distinct=True),
        ).order_by("sort_order", "name")
        return JsonResponse({
            "active_profile_uuid": str(state.active_profile.uuid),
            "default_profile_uuid": str(state.default_profile.uuid),
            "profiles": [
                _profile_to_dict(p, state, block_count=p._block_count, log_count=p._log_count)
                for p in profiles
            ],
        })
    denied = _schedule_edit_denial(request)
    if denied:
        return denied
    try:
        body = _json_body(request)
        sort_order = body.get("sort_order")
        if sort_order is not None:
            sort_order = int(sort_order)
        profile = create_profile(
            name=body.get("name"), description=body.get("description", ""),
            sort_order=sort_order, actor=request.user,
        )
    except (ProfileLifecycleError, ValidationError, TypeError, ValueError) as exc:
        if isinstance(exc, ProfileLifecycleError):
            return _lifecycle_error_response(exc)
        return JsonResponse({"error": str(exc)}, status=400)
    state = ScheduleProfileState.load()
    return JsonResponse(_profile_to_dict(profile, state), status=201)


@require_http_methods(["GET", "PATCH", "DELETE"])
def api_schedule_profile_detail(request, profile_uuid):
    profile = _profile_for_uuid(profile_uuid)
    state = ScheduleProfileState.load()
    if request.method == "GET":
        return JsonResponse(_profile_to_dict(profile, state))
    denied = _schedule_edit_denial(request)
    if denied:
        return denied
    try:
        if request.method == "DELETE":
            identity = delete_profile(profile, actor=request.user)
            return JsonResponse({"ok": True, **identity})
        profile = edit_profile(profile, changes=_json_body(request), actor=request.user)
        return JsonResponse(_profile_to_dict(profile, ScheduleProfileState.load()))
    except (ProfileLifecycleError, ValidationError) as exc:
        if isinstance(exc, ProfileLifecycleError):
            return _lifecycle_error_response(exc)
        return JsonResponse({"error": str(exc)}, status=400)


@require_http_methods(["POST"])
def api_schedule_profile_action(request, profile_uuid, action):
    denied = _schedule_edit_denial(request)
    if denied:
        return denied
    profile = _profile_for_uuid(profile_uuid)
    try:
        body = _json_body(request)
        if action == "clone":
            clone = clone_profile(
                profile, name=body.get("name"), description=body.get("description"),
                sort_order=body.get("sort_order"),
                include_date_overrides=body.get("include_date_overrides", False) is True,
                actor=request.user,
            )
            return JsonResponse(_profile_to_dict(clone, ScheduleProfileState.load()), status=201)
        if action == "activate":
            state, changed = activate_profile(
                profile, expected_active_profile_uuid=body.get("expected_active_profile_uuid"), actor=request.user,
            )
        elif action == "set-default":
            state, changed = set_default_profile(profile, actor=request.user)
        elif action == "archive":
            profile, changed = archive_profile(profile, actor=request.user)
            state = ScheduleProfileState.load()
        elif action == "restore":
            profile, changed = restore_profile(profile, actor=request.user)
            state = ScheduleProfileState.load()
        else:
            raise Http404("Unknown profile action")
        payload = _profile_to_dict(profile, state)
        payload["changed"] = changed
        return JsonResponse(payload)
    except (ProfileLifecycleError, ValidationError, TypeError, ValueError) as exc:
        if isinstance(exc, ProfileLifecycleError):
            return _lifecycle_error_response(exc)
        return JsonResponse({"error": str(exc)}, status=400)


@require_http_methods(["GET", "POST"])
def api_schedule_list(request):
    # 3.1A: the ordinary /schedule/ page still shows ONE schedule -- the
    # active profile's. The profile is read once per request and used for
    # both the read and the write below; the request/response shape is
    # unchanged from r0095.
    if request.method == "GET":
        profile = _selected_profile(request)
        if request.GET.get("date") is not None:
            try:
                target_date = _parse_iso_date(request.GET.get("date"))
            except ValidationError as exc:
                return JsonResponse({"error": exc.message}, status=400)
            return JsonResponse(_effective_date_payload(profile, target_date))
        blocks = (
            ScheduleBlock.objects
            .filter(profile=profile, day_of_week__isnull=False)
            .select_related("rotation", "playlist")
            .order_by("day_of_week", "start_time")
        )
        return JsonResponse({"blocks": [_block_to_dict(b) for b in blocks]})

    denied = _schedule_edit_denial(request)
    if denied:
        return denied

    try:
        body = _json_body(request)
    except ValidationError as exc:
        return JsonResponse({"error": exc.message}, status=400)

    profile = _selected_profile(request, body)

    day_of_week = body.get("day_of_week")
    specific_date_value = body.get("specific_date")
    try:
        hour = _parse_hour(body.get("hour"))
        minute = _parse_minute(body.get("minute"))
    except ValidationError as exc:
        return JsonResponse({"error": exc.message}, status=400)
    # Accept either {"rotation_id": ...} or {"playlist_id": ...}. The
    # schedule grid UI only writes rotations right now; playlist-backed
    # blocks come from admin and are read-only via this endpoint.
    rotation_id = body.get("rotation_id")
    playlist_id = body.get("playlist_id")

    if day_of_week is None and specific_date_value is None:
        return JsonResponse({"error": "day_of_week or specific_date is required"}, status=400)
    if day_of_week is not None and specific_date_value is not None:
        return JsonResponse({"error": "day_of_week and specific_date are mutually exclusive"}, status=400)
    if (rotation_id is None) == (playlist_id is None):
        return JsonResponse({"error": "exactly one of rotation_id or playlist_id is required"}, status=400)

    target_date = None
    if specific_date_value is not None:
        try:
            target_date = _parse_iso_date(specific_date_value)
        except ValidationError as exc:
            return JsonResponse({"error": exc.message}, status=400)
        day_of_week = None
    else:
        try:
            day_of_week = int(day_of_week)
        except (TypeError, ValueError):
            return JsonResponse({"error": "day_of_week must be 0-6"}, status=400)
        if not 0 <= day_of_week <= 6:
            return JsonResponse({"error": "day_of_week must be 0-6"}, status=400)

    defaults = {"end_time": time((hour + 1) % 24, 0)}
    if rotation_id is not None:
        try:
            defaults["rotation"] = Rotation.objects.get(id=rotation_id)
        except Rotation.DoesNotExist:
            return JsonResponse({"error": "Rotation not found"}, status=404)
        defaults["playlist"] = None
    else:
        try:
            defaults["playlist"] = Playlist.objects.get(id=playlist_id)
        except Playlist.DoesNotExist:
            return JsonResponse({"error": "Playlist not found"}, status=404)
        defaults["rotation"] = None

    with transaction.atomic():
        profile = ScheduleProfile.objects.select_for_update().get(pk=profile.pk)
        if profile.is_archived:
            return JsonResponse({"error": "Archived profiles are read-only."}, status=409)
        block, created = ScheduleBlock.objects.update_or_create(
            profile=profile,
            day_of_week=day_of_week,
            start_time=time(hour, minute),
            specific_date=target_date,
            defaults=defaults,
        )

    payload = _block_to_dict(block)
    payload["created"] = created
    return JsonResponse(payload)


@require_http_methods(["DELETE"])
def api_schedule_delete(request, pk):
    denied = _schedule_edit_denial(request)
    if denied:
        return denied

    profile = _selected_profile(request)
    with transaction.atomic():
        profile = ScheduleProfile.objects.select_for_update().get(pk=profile.pk)
        if profile.is_archived:
            return JsonResponse({"error": "Archived profiles are read-only."}, status=409)

        # Scope both the block identity and the selected profile. A stale id
        # from another profile can never delete that other profile's row.
        blocks = ScheduleBlock.objects.filter(pk=pk, profile=profile)
        if request.GET.get("date") is not None:
            try:
                target_date = _parse_iso_date(request.GET.get("date"))
            except ValidationError as exc:
                return JsonResponse({"error": exc.message}, status=400)
            blocks = blocks.filter(specific_date=target_date)
        row = blocks.select_related("profile").first()
        if row is None:
            return JsonResponse({"ok": True, "deleted": False})
        # Exactly this one explicit row; never the base or sibling transitions.
        deleted, _ = ScheduleBlock.objects.filter(pk=row.pk, profile=profile).delete()
    return JsonResponse({"ok": True, "deleted": deleted > 0})


@require_http_methods(["GET"])
def api_schedule_hour_detail(request):
    """Server-derived minute detail for ONE hour of one profile.

    Weekly mode (?day_of_week=N) or Date mode (?date=YYYY-MM-DD), plus
    ?hour=H and optional ?profile=<uuid>. The layered resolver is
    authoritative; the browser only renders what is returned here.
    """
    profile = _selected_profile(request)
    try:
        hour = _parse_hour(request.GET.get("hour"))
        date_value = request.GET.get("date")
        if date_value is not None:
            target_date = _parse_iso_date(date_value)
            weekly_rows, dated_rows = load_hour_rows(profile, target_date, hour)
            layer, day_of_week = "date", target_date.weekday()
        else:
            try:
                day_of_week = int(request.GET.get("day_of_week"))
            except (TypeError, ValueError):
                raise ValidationError("day_of_week must be 0-6")
            if not 0 <= day_of_week <= 6:
                raise ValidationError("day_of_week must be 0-6")
            target_date = None
            weekly_rows, dated_rows = load_weekly_hour_rows(profile, day_of_week, hour), []
            layer = "weekly"
    except ValidationError as exc:
        return JsonResponse({"error": exc.message}, status=400)

    entries = minute_map(weekly_rows, dated_rows, layer=layer)
    segments = effective_segments(weekly_rows, dated_rows)
    return JsonResponse({
        "profile_uuid": str(profile.uuid),
        "is_archived": profile.is_archived,
        "mode": layer,
        "day_of_week": day_of_week,
        "date": target_date.isoformat() if target_date else None,
        "hour": hour,
        "has_base": bool(segments and segments[0].start_minute == 0),
        "is_partial_hour": bool(segments and segments[0].start_minute > 0),
        "takeover_minute": segments[0].start_minute if segments else None,
        "minutes": [
            {
                "minute": entry["minute"],
                "origin": entry["origin"],
                "effective_block": _block_to_dict(entry["effective_block"]) if entry["effective_block"] else None,
                "explicit_block_id": entry["explicit_block"].pk if entry["explicit_block"] else None,
                "inherited_transition": entry["inherited_transition"],
                "segment_start": entry["segment_start"],
                "continuation": entry["continuation"],
                "orphan": entry["orphan"],
            }
            for entry in entries
        ],
        "segments": [
            {
                "start_minute": segment.start_minute,
                "start_time": f"{hour:02d}:{segment.start_minute:02d}",
                "origin": segment.origin,
                "block": _block_to_dict(segment.block),
            }
            for segment in segments
        ],
    })


PAST_OVERRIDES_DEFAULT_DATES = 30
PAST_OVERRIDES_MAX_DATES = 100


def _station_local_today():
    """Today's date in the configured station timezone, independent of the
    request's activated timezone (the middleware activates the same zone, but
    this must not depend on it).

    get_station_timezone() returns the zone NAME (a str), so it is resolved to
    a tzinfo here. An unusable name follows StationTimeActivateMiddleware's
    policy: never fail the request, use the default timezone (settings.TIME_ZONE).
    """
    from library.middleware import get_station_timezone
    try:
        zone = ZoneInfo(get_station_timezone())
    except Exception:
        zone = timezone.get_default_timezone()
    return timezone.localtime(timezone.now(), zone).date()


@require_http_methods(["GET"])
def api_schedule_past_overrides(request):
    """Stored, explicit date-specific schedule rows of one profile, dated
    BEFORE today (station time) -- newest date first.

    Answers "which old date still references this rotation/playlist?". It reads
    ScheduleBlock rows directly (never the effective/inherited resolution), so
    every explicit transition appears, including those at minutes other than
    :00, and weekly rows never do. Today's and future overrides are excluded.

    Read-only, same access as the other schedule reads. Paginated by whole
    dates so one date is never split: ``?limit=N`` dates (default 30, max 100)
    and ``?before=YYYY-MM-DD`` (exclusive) for the next page. ``?q=`` narrows
    to rows whose rotation or playlist name contains the text.
    """
    profile = _selected_profile(request)
    today = _station_local_today()
    try:
        before = _parse_iso_date(request.GET["before"]) if request.GET.get("before") else today
        limit = int(request.GET.get("limit") or PAST_OVERRIDES_DEFAULT_DATES)
    except (ValidationError, ValueError):
        return JsonResponse({"error": "before must be YYYY-MM-DD and limit an integer"}, status=400)
    limit = max(1, min(limit, PAST_OVERRIDES_MAX_DATES))
    before = min(before, today)
    query = (request.GET.get("q") or "").strip()[:100]

    rows = ScheduleBlock.objects.filter(
        profile=profile, specific_date__isnull=False, day_of_week__isnull=True, specific_date__lt=before,
    )
    if query:
        rows = rows.filter(Q(rotation__name__icontains=query) | Q(playlist__name__icontains=query))
    dates = list(
        rows.order_by("-specific_date").values_list("specific_date", flat=True).distinct()[: limit + 1]
    )
    has_more = len(dates) > limit
    dates = dates[:limit]
    grouped = {day: [] for day in dates}
    if dates:
        for block in (
            rows.filter(specific_date__in=dates)
            .select_related("rotation", "playlist")
            .order_by("-specific_date", "start_time", "pk")
        ):
            item = _block_to_dict(block)
            item["start_time"] = block.start_time.strftime("%H:%M")
            item["minute"] = block.start_time.minute
            item["specific_date"] = block.specific_date.isoformat()
            grouped[block.specific_date].append(item)
    return JsonResponse({
        "profile_uuid": str(profile.uuid),
        "is_archived": profile.is_archived,
        "today": today.isoformat(),
        "query": query,
        "dates": [{"date": day.isoformat(), "overrides": grouped[day]} for day in dates],
        "has_more": has_more,
        "next_before": dates[-1].isoformat() if has_more else None,
    })


# ---------------------------------------------------------------
# Categories
# ---------------------------------------------------------------

def _blank_to_none(value):
    """0 is a meaningful separation-hours value (no gap required), so a
    plain `value or None` would wrongly collapse it to None -- only an
    actually-blank field (None/"") should mean 'use the global default'."""
    return None if value in (None, "") else value


def _category_to_dict(category):
    return {
        "id": category.id,
        "code": category.code,
        "name": category.name,
        "kind_id": category.kind_id,
        "kind_code": category.kind.code if category.kind_id else "",
        "kind_name": category.kind.name if category.kind_id else "",
        "description": category.description,
        "color": category.color,
        "sort_order": category.sort_order,
        "recency_mode": category.recency_mode,
        "artist_separation": category.artist_separation,
        "title_separation": category.title_separation,
        "next_start_threshold_db_override": category.next_start_threshold_db_override,
        "cue_in_threshold_db_override": category.cue_in_threshold_db_override,
        "cue_out_mode_override": category.cue_out_mode_override or "",
        "cue_out_threshold_db_override": category.cue_out_threshold_db_override,
        "rbds_pty_override": category.rbds_pty_override,
        "rbds_ptyn": category.rbds_ptyn,
        "track_count": getattr(category, "_track_count", None),
    }


@ensure_csrf_cookie
def categories_page(request):
    from rbds.services.rbds_pty import CATEGORY_PTY_OVERRIDE_CHOICES

    kinds = CategoryKind.objects.order_by("sort_order", "name")
    return render(request, "library/categories.html", {
        "kinds": kinds,
        "pty_choices": CATEGORY_PTY_OVERRIDE_CHOICES,
    })


@require_http_methods(["GET", "POST"])
def api_category_list(request):
    if request.method == "GET":
        categories = (
            Category.objects.select_related("kind")
            .annotate(_track_count=Count("tracks", distinct=True))
            .order_by("sort_order", "code")
        )
        return JsonResponse({"categories": [_category_to_dict(c) for c in categories]})

    # Roadmap 2.5A: category CREATE requires library.manage_categories.
    # Reads (the GET branch above) are deliberately left open -- the
    # /library/import/ upload page's category dropdown depends on
    # Contributor accounts being able to read this list.
    result = authorize(request.user, "library.manage_categories")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_categories")

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    code = (body.get("code") or "").strip()
    name = (body.get("name") or "").strip()
    kind_id = body.get("kind_id")

    if not code or not name or not kind_id:
        return JsonResponse({"error": "code, name, and kind_id are required"}, status=400)

    if Category.objects.filter(code=code).exists():
        return JsonResponse({"error": "A category with that code already exists"}, status=400)

    kind = get_object_or_404(CategoryKind, pk=kind_id)

    category = Category(
        code=code,
        name=name,
        kind=kind,
        description=body.get("description", ""),
        color=body.get("color", ""),
        sort_order=body.get("sort_order") or 0,
        recency_mode=body.get("recency_mode") or "time",
        artist_separation=_blank_to_none(body.get("artist_separation")),
        title_separation=_blank_to_none(body.get("title_separation")),
        next_start_threshold_db_override=_blank_to_none(body.get("next_start_threshold_db_override")),
        cue_in_threshold_db_override=_blank_to_none(body.get("cue_in_threshold_db_override")),
        cue_out_mode_override=_blank_to_none(body.get("cue_out_mode_override")),
        cue_out_threshold_db_override=_blank_to_none(body.get("cue_out_threshold_db_override")),
        rbds_pty_override=_blank_to_none(body.get("rbds_pty_override")),
        rbds_ptyn=body.get("rbds_ptyn", ""),
    )
    try:
        category.full_clean()
    except ValidationError as e:
        return JsonResponse({"error": "; ".join(e.messages)}, status=400)
    category.save()

    category = Category.objects.select_related("kind").annotate(_track_count=Count("tracks", distinct=True)).get(pk=category.pk)
    return JsonResponse(_category_to_dict(category))


@require_http_methods(["GET", "PATCH", "DELETE"])
def api_category_detail(request, pk):
    category = get_object_or_404(
        Category.objects.select_related("kind").annotate(_track_count=Count("tracks", distinct=True)),
        pk=pk,
    )

    if request.method == "GET":
        data = _category_to_dict(category)
        # Roadmap 4.2: which Rotations currently reference this Category,
        # for the "Used by rotations" section on the Category edit pane.
        # Deliberately only computed here (the single-category detail
        # fetch), not folded into _category_to_dict itself -- that
        # function is also used by api_category_list's per-row dict for
        # EVERY category, where adding this query per row would be an
        # N+1. Rotation.slots is the real (only) ownership relationship
        # -- a RotationSlot referencing this Category -- so .distinct()
        # collapses a Rotation that uses the Category in multiple slots
        # down to one entry, matching Rotation's own default `name`
        # ordering (Rotation.Meta.ordering) for a stable list.
        data["used_by_rotations"] = [
            {"id": r.id, "name": r.name}
            for r in Rotation.objects.filter(slots__category=category).distinct()
        ]
        return JsonResponse(data)

    # Roadmap 2.5A: category UPDATE/DELETE require library.manage_categories.
    # Previously reachable by any Contributor account (their GroupAccess
    # prefix /api/categories/ was granted only for the GET branch above,
    # to populate the upload page's dropdown) with zero other check --
    # see PROJECT_NOTES.md's "Roadmap 2.5" section.
    result = authorize(request.user, "library.manage_categories")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_categories")

    if request.method == "DELETE":
        try:
            category.delete()
        except ProtectedError:
            slot_count = category.rotation_slots.count()
            return JsonResponse({
                "error": f"Category is used by {slot_count} rotation slot(s). Remove those first.",
            }, status=400)
        return JsonResponse({"ok": True})

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if "code" in body:
        code = (body["code"] or "").strip()
        if not code:
            return JsonResponse({"error": "code cannot be blank"}, status=400)
        if Category.objects.exclude(pk=category.pk).filter(code=code).exists():
            return JsonResponse({"error": "A category with that code already exists"}, status=400)
        category.code = code
    if "name" in body:
        name = (body["name"] or "").strip()
        if not name:
            return JsonResponse({"error": "name cannot be blank"}, status=400)
        category.name = name
    if "kind_id" in body:
        category.kind = get_object_or_404(CategoryKind, pk=body["kind_id"])
    if "description" in body:
        category.description = body["description"]
    if "color" in body:
        category.color = body["color"]
    if "sort_order" in body:
        category.sort_order = body["sort_order"] or 0
    if "recency_mode" in body:
        category.recency_mode = body["recency_mode"]
    if "artist_separation" in body:
        category.artist_separation = _blank_to_none(body["artist_separation"])
    if "title_separation" in body:
        category.title_separation = _blank_to_none(body["title_separation"])
    if "next_start_threshold_db_override" in body:
        category.next_start_threshold_db_override = _blank_to_none(body["next_start_threshold_db_override"])
    if "cue_in_threshold_db_override" in body:
        category.cue_in_threshold_db_override = _blank_to_none(body["cue_in_threshold_db_override"])
    if "cue_out_mode_override" in body:
        category.cue_out_mode_override = _blank_to_none(body["cue_out_mode_override"])
    if "cue_out_threshold_db_override" in body:
        category.cue_out_threshold_db_override = _blank_to_none(body["cue_out_threshold_db_override"])
    if "rbds_pty_override" in body:
        category.rbds_pty_override = _blank_to_none(body["rbds_pty_override"])
    if "rbds_ptyn" in body:
        category.rbds_ptyn = body["rbds_ptyn"]

    try:
        category.full_clean()
    except ValidationError as e:
        return JsonResponse({"error": "; ".join(e.messages)}, status=400)
    category.save()

    return JsonResponse(_category_to_dict(category))


@require_http_methods(["POST"])
def api_track_repick_cue_points(request, pk):
    """Fast cue-point repick for a single track from its saved envelope,
    with the track's effective thresholds (category overrides on top of
    global AnalysisConfig defaults). No ffmpeg decode.

    Only a waveform cache trusted for the track's current audio is used
    (library.services.waveform_cache); otherwise 409 with the reason and
    every marker unchanged. Cue In / Next Start / Cue Out change through the
    cue-marker authority: protected markers are kept unless the body
    names them in ``override`` with ``"confirm": true``.

    Roadmap 2.5A: requires library.manage_tracks -- previously reachable
    by any Contributor/remote_dj account via their /api/tracks/
    GroupAccess prefix with zero other check. See PROJECT_NOTES.md's
    "Roadmap 2.5" section."""
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")

    track = get_object_or_404(Track.objects.select_related("category"), pk=pk)
    body = _optional_json(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    outcome = _repick_track(track, _category_thresholds(track.category), requested_by=request.user,
                            override=body.get("override") or (), confirm=body.get("confirm") is True)
    if not outcome["ok"]:
        return JsonResponse({"error": outcome["error"], "cue_markers": outcome.get("markers"),
                             "cue_marker_revision": track.cue_marker_revision}, status=outcome["status"])
    track.refresh_from_db()
    return JsonResponse({**_track_to_dict(track), "cue_markers": outcome["markers"],
                         "cue_out_needs_analysis": outcome["cue_out_needs_analysis"]})


def _waveform_trust_text(verdict):
    """(short label, tone, explanation) for Track Detail. Presentation only: the validator's verdict decides
    trust, and travels beside this unchanged. Of the validator's four unverified-audio reasons, the two that are not
    a changed or moved file (no identity, an unsupported identity algorithm) are explained as what they are."""
    from library.services import audio_identity, waveform_cache

    status = verdict.status
    if status == waveform_cache.UNVERIFIED_AUDIO:
        payload = verdict.payload or {}
        identity = payload.get("audio_identity")
        if identity is None:
            return "Audio not verified", "warn", (
                "Shown for display, not verified: this file's decoded audio could not be identified (for example a "
                "damaged or nonstandard stream), so Reanalyze Track cannot verify it. Locked cue points are "
                "unaffected; Reset Cue Points stays unavailable.")
        if isinstance(identity, dict) and (
                identity.get("algorithm") not in (audio_identity.ALGORITHM, audio_identity.RANGE_ALGORITHM, audio_identity.CUT_ALGORITHM)
                or waveform_cache.range_problem(payload)):
            return "Audio check not supported", "warn", (
                "Shown for display, not verified: this waveform identifies its audio by a method this release does "
                "not support. The file has not been shown to differ. Reanalyze Track rebuilds the waveform with the "
                "current method (locked cue points are kept).")
        return "Audio not verified", "warn", (
            "Shown for display, not verified: the file changed or moved since this waveform was made. Reanalyze "
            "Track to re-verify it (locked cue points are kept).")
    if verdict.incomplete_end:
        return ("Audio verified except the last frame" + ("" if verdict.markers_current else ", saved cue copy outdated"), "warn", (
            "The final MP3 frame is incomplete. The preceding audio was verified and analyzed. The original file was not modified. "
            "Whether the recording is complete is not known: audition it before accepting it."))
    if verdict.range_verified:
        complete = verdict.payload["verification"]["completeness"] == "complete"
        return ("Audio range verified" + ("" if verdict.markers_current else ", saved cue copy outdated"), "note", (
            "Measured on this file's audio, which decodes without errors. The file as a whole does not, because of other "
            "data around the audio. " + ("The audio is complete. " if complete else
                                         "No loss was found, but the file does not state its original length. ")
            + "Cue points can be used as usual."))
    return {
        waveform_cache.TRUSTED: ("Verified", "ok", "Verified for the current audio."),
        waveform_cache.TRUSTED_STALE_MARKERS: (
            "Verified, saved cue copy outdated", "note",
            "Verified for the current audio. Only the copy of the cue points saved with the waveform is older than "
            "the Track's; the cue points shown here are current, and no reanalysis is needed."),
        waveform_cache.LEGACY: (
            "Older format", "note",
            "Older waveform format: shown for display only. Reanalyze Track to rebuild and verify it (locked cue "
            "points are kept)."),
        waveform_cache.INCOMPLETE: (
            "Incomplete", "warn", "Incomplete waveform (no stereo samples). Reanalyze Track to rebuild it."),
        waveform_cache.MISSING: ("No waveform", "warn", "No waveform yet. Reanalyze Track makes one."),
        waveform_cache.MALFORMED: (
            "Damaged cache", "bad",
            "The saved waveform is damaged or badly formed, so it is not used. Reanalyze Track rebuilds it; the "
            "audio file and cue points are not affected."),
        waveform_cache.UNREADABLE: (
            "Cache unreadable", "bad",
            "The saved waveform could not be read. Reanalyze Track rebuilds it; if that fails, the waveform folder "
            "needs attention."),
        waveform_cache.INCONSISTENT: (
            "Does not match this Track", "bad",
            "The saved waveform contradicts this Track's length or cue points, so it is not trusted. Reanalyze Track "
            "rebuilds it."),
        waveform_cache.UNSUPPORTED: (
            "Unsupported format", "warn",
            "The saved waveform uses a format this release does not read. Reanalyze Track rebuilds it."),
        waveform_cache.WRONG_TRACK: (
            "Wrong Track", "bad",
            "The saved waveform belongs to a different Track, so it is not used. Reanalyze Track rebuilds it."),
    }.get(status, ("Unusable", "bad", "Waveform cache is unusable (Reanalyze Track rebuilds it)."))


def _cue_out_settings_state(track, verdict):
    """The automatic Cue Out settings in effect for this Track, and whether its saved analysis can answer them."""
    from library.services import cue_out
    mode, threshold = cue_out.settings_for(track.category)
    return {"mode": mode, "threshold_db": threshold,
            "needs_analysis": mode != cue_out.OFF and not (verdict.measurable and cue_out.usable(
                verdict.payload.get("tail"), verdict.payload["audio_identity"]))}


def _cue_marker_state(track):
    """Track Detail's authoritative cue-marker view (Package C): current values and revision, each
    marker's protection/provenance/review state (cue_markers.review) with actor names, and the
    waveform cache's trust -- which decides whether Repick is available."""
    from django.contrib.auth import get_user_model

    from library.services import cue_markers, waveform_cache
    verdict = waveform_cache.validate(track)
    current_revision = waveform_cache.measured_revision_of(verdict)
    row = cue_markers.snapshot(track.pk)
    review = cue_markers.review(row, current_revision)
    ids = {info.get(key) for info in review.values() for key in ("set_by", "approved_by", "unlocked_by")}
    ids |= {record.get("approved_by") for info in review.values() for record in info.get("approval_history") or []}
    ids |= {(info.get("previous_approval") or {}).get("approved_by") for info in review.values()}
    names = dict(get_user_model().objects.filter(pk__in={i for i in ids if isinstance(i, int)})
                 .values_list("pk", "username"))

    def named(record):
        if isinstance(record, dict) and isinstance(record.get("approved_by"), int):
            return {**record, "approved_by_name": names.get(record["approved_by"], f"user {record['approved_by']}")}
        return record
    for info in review.values():
        for key in ("set_by", "approved_by", "unlocked_by"):
            if isinstance(info.get(key), int):
                info[key + "_name"] = names.get(info[key], f"user {info[key]}")
        # The whole retired-approval history, oldest first; previous_approval is its latest record.
        history = cue_markers.approval_history(info)
        if history:
            info["approval_history"] = [named(record) for record in history]
            info["previous_approval"] = info["approval_history"][-1]
    label, tone, explanation = _waveform_trust_text(verdict)
    return {
        "track_id": track.pk,
        "markers": {name: row[name] for name in cue_markers.MARKERS},
        "cue_marker_revision": row["cue_marker_revision"],
        "cue_marker_review": review,
        "audio_verified": verdict.trusted,
        "audio_identified": current_revision is not None,      # strictly, or as an audio range
        "waveform": {"status": verdict.status, "trusted": verdict.trusted, "range_verified": verdict.range_verified,
                     "markers_current": verdict.markers_current, "displayable": verdict.displayable, "reason": verdict.reason,
                     "label": label, "tone": tone, "explanation": explanation},
        "repick_available": verdict.measurable,
        "cue_out": _cue_out_settings_state(track, verdict),
    }


@require_http_methods(["GET", "POST"])
def api_track_cue_markers(request, pk):
    """Track Detail's cue-marker controls (r0123 Package C).

    GET: the authoritative state (``_cue_marker_state``). POST (library.manage_tracks), one coherent
    authority operation per request, conditional on ``cue_marker_revision``::

        {"cue_marker_revision": N, "approve": [names]}     lock/approve current values
        {"cue_marker_revision": N, "unlock": [names]}      allow authorized recalculation
        {"cue_marker_revision": N, "action": "lock_all"}   every marker with a meaningful value
        {"cue_marker_revision": N, "action": "unlock_all"} every marker with a value

    No value ever changes here. Approving an empty Cue Out locks "play to the end of the file".
    Approvals record the current audio revision only when a trusted
    or range-verified waveform cache establishes it (``audio_identified``); otherwise they are locked but unverified.
    409 on a stale revision, 400 on an invalid request; the response always carries the state."""
    from library.services import cue_markers, waveform_cache
    track = get_object_or_404(Track, pk=pk)
    if request.method == "GET":
        return JsonResponse(_cue_marker_state(track))
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")
    body = _optional_json(request)
    if not body:
        return JsonResponse({"error": "a JSON body is required"}, status=400)
    action = body.get("action")
    approve, unlock = body.get("approve") or [], body.get("unlock") or []
    if not all(isinstance(v, list) and all(isinstance(n, str) for n in v) for v in (approve, unlock)):
        return JsonResponse({"error": "approve/unlock must be lists of cue-marker names"}, status=400)
    row = cue_markers.snapshot(track.pk)
    if action == "lock_all":
        # Meaningful values only: an unset marker and the never-analyzed Cue In default stay as they are.
        approve = [n for n in cue_markers.MARKERS if cue_markers.meaningful(n, row)]
    elif action == "unlock_all":
        unlock = [n for n in cue_markers.MARKERS if row[n] is not None
                  or cue_markers.protection_of(n, row) == cue_markers.LOCKED]
    elif action is not None:
        return JsonResponse({"error": f"unknown action {action!r}"}, status=400)
    if not approve and not unlock:
        return JsonResponse({"error": "nothing to approve or unlock", **_cue_marker_state(track)}, status=400)
    audio_revision = waveform_cache.measured_audio_revision(track)
    outcome = cue_markers.operator_edit(track.pk, expected_revision=body.get("cue_marker_revision"),
                                        user=request.user, approve=approve, unlock=unlock,
                                        audio_revision=audio_revision)
    track.refresh_from_db()
    payload = {"ok": outcome.ok, "result": outcome.to_dict(), "error": outcome.conflict or outcome.error,
               "conflict": bool(outcome.conflict), **_cue_marker_state(track)}
    if not outcome.ok:
        return JsonResponse(payload, status=409 if outcome.conflict else 400)
    return JsonResponse(payload)


def _optional_json(request):
    """The request's JSON object body: {} without one (no body, or not JSON -- the UI posts
    these actions bare), None when a JSON body is not an object."""
    if not request.body or request.content_type != "application/json":
        return {}
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def _category_thresholds(category):
    from library.management.commands.analyze_tracks import apply_category_thresholds
    from library.models import AnalysisConfig
    cfg = AnalysisConfig.load()
    _sr, _ws, _tp, ns_db, ci_db, ci_min = apply_category_thresholds(
        (cfg.analysis_sample_rate, cfg.analysis_window_seconds, cfg.waveform_points,
         cfg.next_start_threshold_db, cfg.cue_in_threshold_db, cfg.cue_in_min_seconds),
        category.next_start_threshold_db_override if category else None,
        category.cue_in_threshold_db_override if category else None,
    )
    return ns_db, ci_db, ci_min


def _repick_track(track, thresholds, *, requested_by, override=(), confirm=False, cue_out_settings=None):
    """Re-pick Cue In / Next Start / Cue Out for one Track from its waveform cache -- only a cache that
    library.services.waveform_cache accepts as measured on this Track's current audio. Otherwise abstain:
    no marker changes, nothing nulled, nothing queued. Protected markers are preserved unless
    the operator names them in ``override`` and confirms. Never rewrites the cache file.

    Trust is re-verified without decoding (the cache's source witness against the Track's file),
    so a Category Repick costs one cache read and one stat per Track. A trusted cache whose
    marker snapshot is older than the Track's markers is still used: Repick reads only its
    envelope and checks the calculation against the Track's *current* marker revision.

    Cue Out comes from the cache's own table of the final silence. A cache without one (an older one, or
    from legacy analysis) leaves it as it is and says so in ``cue_out_needs_analysis``."""
    from library.management.commands.analyze_tracks import repick_from_payload
    from library.services import cue_markers, cue_out, waveform_cache
    verdict = waveform_cache.validate(track)
    if not verdict.measurable:
        return {"ok": False, "status": 409, "reason": verdict.status,
                "error": f"Cue points unchanged: {verdict.reason}."}
    try:
        next_start, cue_in = repick_from_payload(verdict.payload, *thresholds)
    except LookupError as exc:
        return {"ok": False, "status": 409, "reason": "no_envelope", "error": f"Cue points unchanged: {exc}."}
    calculated = {name: value for name, value in (("cue_in_seconds", cue_in), ("next_start_seconds", next_start))
                  if value is not None}
    tail = cue_out.calculation(verdict.payload.get("tail"), verdict.payload["audio_identity"],
                               cue_out_settings or cue_out.settings_for(track.category))
    calculated |= tail
    result = cue_markers.apply_calculation(
        track.id, calculated, basis_revision=track.cue_marker_revision, requested_by=requested_by,
        override=tuple(override), override_confirmed=bool(confirm), duration=verdict.payload["analysis_duration"],
        audio_revision=waveform_cache.measured_revision_of(verdict),
    )
    if not result.ok:
        return {"ok": False, "status": 409 if result.conflict else 400, "reason": "refused",
                "error": result.conflict or result.error, "markers": result.to_dict()}
    return {"ok": True, "markers": result.to_dict(), "cue_out_needs_analysis": not tail}


@require_http_methods(["POST"])
def api_category_repick_cue_points(request, pk):
    """Cue-point refresh for every track in this category from its saved
    envelope, with the category's effective thresholds. No ffmpeg decode.

    Batch policy: each track stands alone. A track whose waveform cache is
    not trusted for its current audio is skipped with every marker
    unchanged (nothing nulled, nothing queued); eligible tracks are
    re-picked through the cue-marker authority, which keeps protected
    markers. The response lists skipped tracks by reason and preserved
    markers by name. No override is offered for a whole category.

    Roadmap 2.5A: requires library.manage_categories -- same
    reachability-only gap as api_category_detail (see its comment)."""
    result = authorize(request.user, "library.manage_categories")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_categories")

    from library.models import Track
    category = get_object_or_404(Category, pk=pk)
    from library.services import cue_out
    thresholds, cue_out_settings = _category_thresholds(category), cue_out.settings_for(category)
    needs_analysis = []
    repicked, unchanged, preserved, skipped = [], [], {}, {}
    for track in Track.objects.filter(category=category).order_by("id"):
        try:
            outcome = _repick_track(track, thresholds, requested_by=request.user, cue_out_settings=cue_out_settings)
        except Exception as exc:          # one bad Track never stops the batch, and changes nothing
            outcome = {"ok": False, "reason": "error", "error": f"{type(exc).__name__}: {exc}"}
        if not outcome["ok"]:
            skipped.setdefault(outcome["reason"], []).append(track.id)
            continue
        markers = outcome["markers"]
        (repicked if markers["changed"] else unchanged).append(track.id)
        if outcome["cue_out_needs_analysis"]:
            needs_analysis.append(track.id)
        for name in markers["preserved"]:
            preserved.setdefault(name, []).append(track.id)
    total = len(repicked) + len(unchanged) + sum(len(ids) for ids in skipped.values())
    skipped_count = sum(len(ids) for ids in skipped.values())
    message = f"Category '{category.code}': re-picked {len(repicked)} track(s)"
    if unchanged:
        message += f", {len(unchanged)} unchanged"
    if skipped_count:
        message += (f"; {skipped_count} skipped with cue points untouched (no trusted waveform cache for "
                    f"their current audio)")
    if preserved:
        message += f"; protected markers kept on {len({i for ids in preserved.values() for i in ids})} track(s)"
    if needs_analysis:
        message += (f"; Cue Out left as it was on {len(needs_analysis)} track(s) whose saved analysis cannot show where "
                    f"the final silence begins (use Reanalyze All Tracks)")
    return JsonResponse({
        "ok": True,
        "repicked": len(repicked),
        "unchanged": len(unchanged),
        "skipped": skipped_count,
        "skipped_by_reason": skipped,
        "preserved_by_marker": preserved,
        "cue_out_needs_analysis": len(needs_analysis),
        "queued_full_analyze": 0,
        "total": total,
        "message": message + ".",
    })


@require_http_methods(["POST"])
def api_category_reset_analysis(request, pk):
    """Request re-analysis (`Track.analysis_requested_at`) of every track in
    this category so the background analyzer picks them up (after operator
    requests and new Tracks) and re-runs the cue-point analysis using the category's current
    threshold overrides. No marker is cleared or changed here: Next Start
    stays valid until analysis replaces it, and the analyzer recalculates
    only markers that are not protected (library.services.cue_markers).

    Manual cue-point edits (`intro_until_seconds`, `sweep_start_seconds`,
    `outro_starts_seconds`, `hook_in_seconds`, `hook_out_seconds`) are
    NEVER written by analyze_one_track and so are preserved -- an
    operator's careful hand-tuning of a hook or outro survives a
    category-wide re-analysis untouched.

    Categories page: Reanalyze All Tracks. Deliberately fires the work
    asynchronously (via the background analyzer) rather than blocking the HTTP request on a
    potentially-minutes-long re-analysis loop -- same pattern as
    api_library_upload since 178dc70.

    Roadmap 2.5A: requires library.manage_categories -- same
    reachability-only gap as api_category_detail (see its comment)."""
    result = authorize(request.user, "library.manage_categories")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_categories")

    category = get_object_or_404(Category, pk=pk)
    from library.models import Track
    from library.services import cue_markers
    # An analysis request, not a marker change: every marker keeps its value, and the analyzer
    # recalculates only the ones that are not protected.
    count = cue_markers.request_analysis(Track.objects.filter(category=category))
    return JsonResponse({
        "ok": True,
        "queued": count,
        "message": (
            f"{count} track(s) in '{category.code}' queued for reanalysis in the background. "
            f"Operator requests for single Tracks go first."
        ),
    })


@require_http_methods(["GET", "POST"])
def api_rotation_list(request):
    if request.method == "GET":
        rotations = Rotation.objects.all().order_by("name").annotate(_slot_count=Count("slots"))
        data = [
            {"id": r.id, "name": r.name, "description": r.description, "slot_count": r._slot_count}
            for r in rotations
        ]
        return JsonResponse({"rotations": data})

    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    name = (body.get("name") or "").strip()
    if not name:
        return JsonResponse({"error": "name is required"}, status=400)

    if Rotation.objects.filter(name=name).exists():
        return JsonResponse({"error": "A rotation with that name already exists"}, status=400)

    rotation = Rotation.objects.create(name=name, description=body.get("description", ""))
    return JsonResponse(_rotation_to_dict(rotation))


def _rotation_to_dict(rotation):
    slots = (
        rotation.slots
        .select_related("category", "track", "track__artist", "track__category")
        .order_by("position")
    )
    slot_data = []
    for slot in slots:
        if slot.track_id:
            slot_data.append({
                "id": slot.id,
                "position": slot.position,
                "slot_type": "track",
                "track_id": slot.track_id,
                "title": slot.track.title,
                "artist": slot.track.artist.name if slot.track.artist else "",
                "category_code": slot.track.category.code if slot.track.category else "",
            })
        else:
            slot_data.append({
                "id": slot.id,
                "position": slot.position,
                "slot_type": "category",
                "category_id": slot.category_id,
                "category_code": slot.category.code,
                "category_name": slot.category.name,
            })
    return {
        "id": rotation.id,
        "name": rotation.name,
        "description": rotation.description,
        "slots": slot_data,
    }


@require_http_methods(["GET", "PATCH", "DELETE"])
def api_rotation_detail(request, pk):
    if request.method == "GET":
        rotation = get_object_or_404(Rotation, pk=pk)
        return JsonResponse(_rotation_to_dict(rotation))

    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    rotation = get_object_or_404(Rotation, pk=pk)

    if request.method == "DELETE":
        try:
            rotation.delete()
        except ProtectedError:
            block_count = rotation.schedule_blocks.count()
            return JsonResponse({
                "error": f"Rotation is used by {block_count} schedule block(s). Remove those from the schedule first.",
            }, status=400)
        return JsonResponse({"ok": True})

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if "name" in body:
        name = (body["name"] or "").strip()
        if not name:
            return JsonResponse({"error": "name cannot be blank"}, status=400)
        rotation.name = name
    if "description" in body:
        rotation.description = body["description"]
    rotation.save()

    return JsonResponse(_rotation_to_dict(rotation))


@require_http_methods(["POST"])
def api_rotation_add_slot(request, pk):
    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    rotation = get_object_or_404(Rotation, pk=pk)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    category_id = body.get("category_id")
    track_id = body.get("track_id")
    if bool(category_id) == bool(track_id):
        return JsonResponse({"error": "Provide exactly one of category_id or track_id"}, status=400)

    next_position = rotation.slots.count()
    if track_id:
        track = get_object_or_404(Track, pk=track_id)
        slot = RotationSlot(rotation=rotation, position=next_position, track=track)
    else:
        category = get_object_or_404(Category, pk=category_id)
        slot = RotationSlot(rotation=rotation, position=next_position, category=category)

    try:
        slot.full_clean()
    except ValidationError as e:
        return JsonResponse({"error": "; ".join(e.messages)}, status=400)
    slot.save()

    return JsonResponse(_rotation_to_dict(rotation))


@require_http_methods(["DELETE"])
def api_rotation_remove_slot(request, slot_id):
    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    slot = get_object_or_404(RotationSlot.objects.select_related("rotation"), pk=slot_id)
    rotation = slot.rotation
    slot.delete()

    remaining = list(rotation.slots.order_by("position"))
    _reposition_items(remaining, model=RotationSlot)

    return JsonResponse(_rotation_to_dict(rotation))


@require_http_methods(["POST"])
def api_rotation_reorder(request, pk):
    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    rotation = get_object_or_404(Rotation, pk=pk)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    order = body.get("order")
    if not order or not isinstance(order, list):
        return JsonResponse({"error": "order (list of slot IDs) is required"}, status=400)

    slots_by_id = {slot.id: slot for slot in rotation.slots.all()}
    ordered = [slots_by_id[i] for i in order if i in slots_by_id]
    _reposition_items(ordered, model=RotationSlot)

    return JsonResponse(_rotation_to_dict(rotation))


@require_http_methods(["POST"])
def api_rotation_copy(request, pk):
    """Duplicate a rotation and all its slots under a new name -- for
    building a variant rotation without starting from an empty slot list."""
    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    source = get_object_or_404(Rotation, pk=pk)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    name = (body.get("name") or "").strip()
    if not name:
        return JsonResponse({"error": "name is required"}, status=400)
    if Rotation.objects.filter(name=name).exists():
        return JsonResponse({"error": "A rotation with that name already exists"}, status=400)

    new_rotation = Rotation.objects.create(name=name, description=source.description)
    RotationSlot.objects.bulk_create([
        RotationSlot(
            rotation=new_rotation,
            position=slot.position,
            category_id=slot.category_id,
            track_id=slot.track_id,
        )
        for slot in source.slots.order_by("position")
    ])

    return JsonResponse(_rotation_to_dict(new_rotation))


@ensure_csrf_cookie
def rotations_page(request):
    categories = Category.objects.order_by("name")
    return render(request, "library/rotations.html", {"categories": categories})


@require_http_methods(["GET", "POST"])
def api_playlist_list(request):
    if request.method == "GET":
        playlists = Playlist.objects.all().order_by("name").annotate(_item_count=Count("items"))
        data = [
            {"id": p.id, "name": p.name, "description": p.description, "item_count": p._item_count}
            for p in playlists
        ]
        return JsonResponse({"playlists": data})

    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    name = (body.get("name") or "").strip()
    if not name:
        return JsonResponse({"error": "name is required"}, status=400)

    if Playlist.objects.filter(name=name).exists():
        return JsonResponse({"error": "A playlist with that name already exists"}, status=400)

    playlist = Playlist.objects.create(name=name, description=body.get("description", ""))
    return JsonResponse(_playlist_to_dict(playlist))


def _playlist_to_dict(playlist):
    items = (
        playlist.items
        .select_related("track", "track__artist", "track__category")
        .order_by("position")
    )
    return {
        "id": playlist.id,
        "name": playlist.name,
        "description": playlist.description,
        "items": [
            {
                "id": item.id,
                "position": item.position,
                "track_id": item.track_id,
                "title": item.track.title,
                "artist": item.track.artist.name if item.track.artist else "",
                "duration_seconds": item.track.duration_seconds,
                "next_start_seconds": item.track.next_start_seconds,
                "category_code": item.track.category.code if item.track.category else "",
            }
            for item in items
        ],
    }


@require_http_methods(["GET", "PATCH", "DELETE"])
def api_playlist_detail(request, pk):
    if request.method == "GET":
        playlist = get_object_or_404(Playlist, pk=pk)
        return JsonResponse(_playlist_to_dict(playlist))

    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    playlist = get_object_or_404(Playlist, pk=pk)

    if request.method == "DELETE":
        try:
            playlist.delete()
        except ProtectedError:
            block_count = playlist.schedule_blocks.count()
            return JsonResponse({
                "error": f"Playlist is used by {block_count} schedule block(s). Remove those from the schedule first.",
            }, status=400)
        return JsonResponse({"ok": True})

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if "name" in body:
        name = (body["name"] or "").strip()
        if not name:
            return JsonResponse({"error": "name cannot be blank"}, status=400)
        playlist.name = name
    if "description" in body:
        playlist.description = body["description"]
    playlist.save()

    return JsonResponse(_playlist_to_dict(playlist))


@require_http_methods(["POST"])
def api_playlist_add_item(request, pk):
    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    playlist = get_object_or_404(Playlist, pk=pk)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    track_id = body.get("track_id")
    if not track_id:
        return JsonResponse({"error": "track_id is required"}, status=400)

    track = get_object_or_404(Track, pk=track_id)

    next_position = playlist.items.count()
    PlaylistItem.objects.create(playlist=playlist, position=next_position, track=track)

    return JsonResponse(_playlist_to_dict(playlist))


@require_http_methods(["DELETE"])
def api_playlist_remove_item(request, item_id):
    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    item = get_object_or_404(PlaylistItem.objects.select_related("playlist"), pk=item_id)
    playlist = item.playlist
    item.delete()

    remaining = list(playlist.items.order_by("position"))
    _reposition_items(remaining, model=PlaylistItem)

    return JsonResponse(_playlist_to_dict(playlist))


@require_http_methods(["POST"])
def api_playlist_reorder(request, pk):
    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    playlist = get_object_or_404(Playlist, pk=pk)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    order = body.get("order")
    if not order or not isinstance(order, list):
        return JsonResponse({"error": "order (list of item IDs) is required"}, status=400)

    items_by_id = {item.id: item for item in playlist.items.all()}
    ordered = [items_by_id[i] for i in order if i in items_by_id]
    _reposition_items(ordered, model=PlaylistItem)

    return JsonResponse(_playlist_to_dict(playlist))


@require_http_methods(["POST"])
def api_playlist_copy(request, pk):
    """Duplicate a playlist and all its items under a new name -- for
    building a variant playlist without starting from an empty list."""
    result = authorize(request.user, "rotations_playlists.edit")
    if not result:
        return forbidden_response(
            result, user=request.user, capability_slug="rotations_playlists.edit"
        )

    source = get_object_or_404(Playlist, pk=pk)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    name = (body.get("name") or "").strip()
    if not name:
        return JsonResponse({"error": "name is required"}, status=400)
    if Playlist.objects.filter(name=name).exists():
        return JsonResponse({"error": "A playlist with that name already exists"}, status=400)

    new_playlist = Playlist.objects.create(name=name, description=source.description)
    PlaylistItem.objects.bulk_create([
        PlaylistItem(playlist=new_playlist, position=item.position, track_id=item.track_id)
        for item in source.items.order_by("position")
    ])

    return JsonResponse(_playlist_to_dict(new_playlist))


@csrf_exempt
@require_http_methods(["POST"])
def api_playlist_play_now(request, pk):
    """Force the engine to play this playlist immediately, replacing
    whatever's assigned to the current hour rather than waiting for a
    scheduled slot.

    Roadmap 2.5C: requires playout.queue_manage. Found during the
    mandated repository-wide re-sweep -- same shape as api_engine_set_next/
    api_engine_insert_track (remote_dj_page's own docstring names "Play
    Now" as an intended Remote Host feature; previously reachable only
    via the seeded regex GroupAccess grant, with no other check at
    all)."""
    result = authorize(request.user, "playout.queue_manage")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="playout.queue_manage")

    playlist = get_object_or_404(Playlist, pk=pk)

    now = timezone.localtime()
    log, error = _build_from_playlist(now.date(), now.hour, playlist)
    if error:
        return JsonResponse({"error": error}, status=400)

    log.status = "approved"
    log.save(update_fields=["status"])

    error_response = _enqueue_engine_command_response(
        {"command": "reload_current_log"}
    )
    if error_response is not None:
        return error_response

    return JsonResponse({"ok": True, "log_id": log.id, "item_count": log.items.count()})


@ensure_csrf_cookie
def playlists_page(request):
    categories = Category.objects.order_by("name")
    return render(request, "library/playlists.html", {"categories": categories})


def welcome_page(request):
    """Landing page for authenticated users who don't belong to any
    recognized group -- shown instead of the studio-operator dashboard
    they'd otherwise land on. Content is intentionally minimal: the
    station's brand, a short "you don't have privileges" message, and
    contact details so the user can reach out if that's unexpected.

    Also reachable directly by anyone (staff/superuser included) via
    /welcome/ -- there's no reason to hide it, and a superuser can use
    the URL to preview what an unprivileged user would see."""
    return render(request, "library/welcome.html", {})


def library_page(request):
    from library.services import track_bulk_edit

    categories = Category.objects.order_by("name")
    holidays = Holiday.objects.order_by("month", "day")
    return render(request, "library/library.html", {
        "categories": categories,
        "holidays": holidays,
        # r0125: the bulk editor is offered only to accounts that may use it (the endpoints check again).
        "can_bulk_edit": bool(authorize(request.user, "library.manage_tracks")),
        "bulk_edit_max": track_bulk_edit.MAX_TRACKS,
        "bulk_edit_move_limit": track_bulk_edit.MOVE_LIMIT,
        "energy_choices": Track.ENERGY_CHOICES,
        "vocal_type_choices": Track.VOCAL_TYPE_CHOICES,
        "end_type_choices": Track.END_TYPE_CHOICES,
    })


# ---- Library reconciliation (roadmap 3.11 Phase B; docs/LIBRARY_RECONCILIATION.md) ----------------------

def split_notice(request):
    from library.views_split import notice            # imports this module
    return notice(request)


def _require_track_manager(request):
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")
    return None


@ensure_csrf_cookie
@require_http_methods(["GET"])
def library_reconciliation_page(request):
    """Review page for the read-only reconciliation scan (library.manage_tracks)."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_reconciliation as reconciliation
    from library.services import integrity_evidence, media_review
    return render(request, "library/reconciliation.html", {
        "split_notice": split_notice(request),
        "finding_types": reconciliation.TYPES, "review_states": media_review.STATES, "review_sorts": media_review.SORTS,
        "review_findings": [(media_review.CONFIRMED, "Confirmed damaged (any of the damage findings)")]
        + [(code, f"{label}: {text}") for code, (label, text, _tone, _adverse) in media_review.FINDINGS.items()
           if code != "range"],
        "evidence_conditions": integrity_evidence.CONDITIONS, "evidence_standings": integrity_evidence.STANDINGS,
        "evidence_sorts": integrity_evidence.SORTS,
        "categories": Category.objects.order_by("code").values("id", "code", "name"),
        "formats": sorted(_AUDIO_CONTENT_TYPES)})


@require_http_methods(["GET"])
def api_media_review_list(request):
    """Media review (docs/MEDIA_REVIEW.md): one page of Tracks with an adverse finding or a decision. Changes nothing, and
    reads or requests no audio."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import media_review
    get = request.GET.get
    state, finding, sort = get("state") or media_review.NEEDS_REVIEW, get("finding") or "", get("sort") or "next_air"
    category, page, ready = get("category") or "", get("page") or "1", get("ready") or ""
    listed = {*media_review.FINDINGS, "not_inspected", media_review.CONFIRMED} - {"range"}
    if state not in media_review.STATES or sort not in media_review.SORTS or finding and finding not in listed \
            or ready not in ("", "yes", "no") or not page.isdecimal() or len(page) > 9 \
            or category and (not category.isdecimal() or len(category) > 9):
        return JsonResponse({"error": "Unknown filter"}, status=400)
    return JsonResponse(media_review.listing(
        state=state, finding=finding, category=int(category) if category else None, ready=ready,
        format=get("format") or "", q=(get("q") or "").strip()[:100], sort=sort, page=int(page)))


def _evidence_filters(values):
    """The filters of the integrity evidence from a query or a JSON body, or None if one is unknown."""
    from library.services import integrity_evidence as evidence
    condition, standing, category, q = (values.get(name) or "" for name in ("condition", "standing", "category", "q"))
    if not all(isinstance(value, str) for value in (condition, standing, category, q)) \
            or condition and condition not in evidence.CONDITIONS or standing and standing not in evidence.STANDINGS \
            or category and (not category.isdecimal() or len(category) > 9):
        return None
    return {"condition": condition, "standing": standing, "category": int(category) if category else None, "q": q.strip()[:100]}


@require_http_methods(["GET"])
def api_integrity_evidence(request):
    """What is known about the audio of the Library (docs/INTEGRITY_EVIDENCE.md), one page. Reads the last scan's rows, the
    database and the waveform files of the page; opens no audio file and requests nothing."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import integrity_evidence as evidence
    filters, page, sort = _evidence_filters(request.GET), request.GET.get("page") or "1", request.GET.get("sort") or "id"
    if filters is None or sort not in evidence.SORTS or not page.isdecimal() or len(page) > 9:
        return JsonResponse({"error": "Unknown filter"}, status=400)
    return JsonResponse(evidence.listing(**filters, sort=sort, page=int(page)))


@require_http_methods(["GET", "POST"])
def api_integrity_census(request):
    """The integrity census (docs/INTEGRITY_EVIDENCE.md), or with ``kind`` "refresh" the waveform refresh of many Tracks
    (docs/WAVEFORM_REFRESH.md): its progress, or start, pause, resume and cancel it. Only a request is recorded here; the
    background analyzer reads the files."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import integrity_census as census
    if request.method == "GET":
        return JsonResponse(census.status())
    body = _optional_json(request)
    if not isinstance(body, dict):
        return JsonResponse({"error": "Invalid request"}, status=400)
    try:
        limits = {name: body.get(name) for name in ("max_files", "max_minutes")}
        action = body.get("action")
        if action == "start":
            ids, filters = body.get("track_ids"), _evidence_filters(body.get("filters") or {}) \
                if isinstance(body.get("filters") or {}, dict) else None
            if filters is None or ids is not None and (not isinstance(ids, list) or not all(type(pk) is int for pk in ids)):
                return JsonResponse({"error": "Invalid request"}, status=400)
            kind = body.get("kind") or "check"
            if kind not in ("check", "refresh"):
                return JsonResponse({"error": "Invalid request"}, status=400)
            census.start(request.user, filters=filters, track_ids=ids, kind=kind, **limits)
        elif action == "resume":
            census.resume(body.get("census"), request.user, **limits)
        elif action in ("pause", "cancel"):
            getattr(census, action)(body.get("census"), request.user)
        else:
            return JsonResponse({"error": "Unknown action"}, status=400)
    except census.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=409)
    return JsonResponse(census.status(), status=202)


@require_http_methods(["GET", "POST"])
def api_track_review(request, pk):
    """The review of one Track's media, and an operator's decision about it (library.manage_tracks). A Contributor may see
    the state of their own upload, without who decided and why."""
    from library.middleware import user_is_contributor
    from library.services import media_review

    if request.method == "GET" and user_is_contributor(request.user) \
            and Track.objects.filter(pk=pk, uploaded_by=request.user).exists():
        return JsonResponse(media_review.contributor_view(pk))
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    if request.method == "GET":
        data = media_review.describe(pk)
        return JsonResponse(data) if data else JsonResponse({"error": "The Track no longer exists."}, status=404)
    body = _optional_json(request)
    if body is None or not isinstance(body.get("token"), str):
        return JsonResponse({"error": "Invalid request"}, status=400)
    try:
        if body.get("action") == "confirm_same_file":
            return JsonResponse(media_review.confirm_same_file(pk, user=request.user, token=body["token"]))
        return JsonResponse(media_review.decide(
            pk, body.get("action"), user=request.user, token=body["token"], reason=body.get("reason") or "",
            need=body.get("need") or "", ready=body.get("ready2air")))
    except media_review.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)


@require_http_methods(["POST"])
def api_track_playback_check(request, pk):
    """Ask the background analyzer whether the on-air decoder plays this file. Nothing about the Track is changed."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import media_review, playback_checks
    track = get_object_or_404(Track, pk=pk)
    playback_checks.request(track, request.user)
    return JsonResponse(media_review.describe(pk), status=202)


@require_http_methods(["POST"])
def api_track_verify(request, pk):
    """The Integrity status on Track Detail: ask the background analyzer to verify the file and to play it with the on-air
    decoder. ``api_track_analysis`` follows both. Nothing about the Track is changed."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import media_review
    try:
        media_review.verify(pk, request.user)
    except media_review.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    return JsonResponse({"track_id": pk, "queued": True}, status=202)


@require_http_methods(["POST"])
def api_track_remediation(request, pk):
    """Repair or replace the Track's file (docs/MEDIA_REPAIR.md): a file upload prepares a replacement; otherwise ``action`` is
    repair, original, approve or cancel. Only a request is recorded here; the background analyzer does the work. Answers
    with the review of the Track, which includes the operation."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import media_remediation, media_review
    try:
        if "file" in request.FILES:
            media_remediation.request_replacement(pk, request.user, request.FILES["file"])
        else:
            body = _optional_json(request) if request.content_type == "application/json" else None
            if not body:
                return JsonResponse({"error": "Invalid request"}, status=400)
            action, operation = body.get("action"), body.get("operation")
            if action != "repair" and (not isinstance(operation, int) or isinstance(operation, bool)):
                return JsonResponse({"error": "Invalid request"}, status=400)
            if action == "repair":
                media_remediation.request_repair(pk, request.user)
            elif action == "original":
                media_remediation.request_original(pk, request.user, operation)
            elif action == "approve":
                media_remediation.approve(pk, operation, user=request.user, token=body.get("token"))
            elif action == "cancel":
                media_remediation.cancel(pk, operation, user=request.user)
            else:
                return JsonResponse({"error": "Unknown action"}, status=400)
    except media_remediation.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    data = media_review.describe(pk)
    return JsonResponse(data, status=202) if data else JsonResponse({"error": "The Track no longer exists."}, status=404)


@require_http_methods(["GET"])
def api_reconciliation_summary(request):
    """The latest complete scan's totals, and the last attempt / a running scan."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_reconciliation as reconciliation
    report = reconciliation.load_report()
    status = reconciliation.scan_status()
    from library.services import unregistered_deletion
    left = unregistered_deletion.left()
    body = {"status": status, "report": None, "left": left, "left_total": unregistered_deletion.left_total(left)}
    if report is not None:
        body["report"] = {key: report.get(key) for key in (
            "scan_id", "status", "status_reason", "started_at", "finished_at", "library_root", "counts", "budgets",
            "unsupported_extensions", "hidden_samples", "errors")}
        from library.services import library_registration
        gone = len(report["findings"]) - len(library_registration.outstanding(report["findings"]))
        if gone:                                         # registered since the scan
            body["report"]["counts"] = {**report["counts"], "unregistered": report["counts"].get("unregistered", 0) - gone}
    return JsonResponse(body)


def _unique_json_members(pairs):
    """A JSON object read one way only: a repeated member name would silently keep the last."""
    names = [name for name, _value in pairs]
    if len(names) != len(set(names)):
        raise ValueError("duplicate member")
    return dict(pairs)


def _no_json_constant(name):
    """NaN and Infinity are not JSON, wherever they appear; the decoder would accept them."""
    raise ValueError(name)


@require_http_methods(["POST"])
def api_reconciliation_run(request):
    """Run Reconciliation (library.manage_tracks; CSRF-protected): start the read-only ``reconcile_library``
    command with its defaults. The only things taken from the request are the optional ``verify_audio_pairs``
    choice (0 or one of ``VERIFY_AUDIO_PAIR_CHOICES``) and the optional ``max_hash_gib`` choice (one of
    ``HASH_BUDGET_GIB_CHOICES``); anything else is refused: no other argument or path can be chosen. 202 once this request's own scan process is running (or has already finished); 409 if
    a scan is running or being started; 500 if it could not start. See library_reconciliation_launch."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_reconciliation as reconciliation
    from library.services import library_reconciliation_launch as launcher
    body = {}
    if request.content_type == "application/json" and request.body:
        # A body that was supplied but cannot be read is refused, never read as "no choices" and run with the
        # defaults (an empty body still means the defaults).
        try:
            body = json.loads(request.body, object_pairs_hook=_unique_json_members,
                              parse_constant=_no_json_constant)
        except (ValueError, UnicodeDecodeError, RawPostDataException):
            body = None
        if not isinstance(body, dict):
            return JsonResponse({"error": "The request body must be one valid JSON object.",
                                 "code": "invalid_json"}, status=400)
    pairs = body.get("verify_audio_pairs", 0)
    if not (type(pairs) is int and (pairs == 0 or pairs in reconciliation.VERIFY_AUDIO_PAIR_CHOICES)):
        choices = ", ".join(str(c) for c in reconciliation.VERIFY_AUDIO_PAIR_CHOICES)
        return JsonResponse({"error": f"verify_audio_pairs must be 0 or one of {choices}.",
                             "code": "invalid_choice"}, status=400)
    options = {}
    if "max_hash_gib" in body:
        budget = body["max_hash_gib"]
        if not (type(budget) is int and budget in reconciliation.HASH_BUDGET_GIB_CHOICES):
            choices = ", ".join(str(c) for c in reconciliation.HASH_BUDGET_GIB_CHOICES)
            return JsonResponse({"error": f"max_hash_gib must be one of {choices}.", "code": "invalid_choice"},
                                status=400)
        options["max_hash_gib"] = budget
    try:
        result = launcher.launch(username=request.user.get_username(), verify_audio_pairs=pairs, **options)
    except launcher.LaunchRefused as exc:
        return JsonResponse({"error": exc.message, "code": exc.code}, status=exc.status)
    return JsonResponse(result, status=202)


def _finding_matches(finding, q):
    if not q:
        return True
    track = finding.get("track") or {}
    haystack = [str(track.get("id", "")), track.get("title") or "", track.get("artist") or "",
                track.get("filepath") or "", (finding.get("file") or {}).get("rel") or ""]
    haystack += [c.get("rel") or "" for c in finding.get("candidates") or []]
    haystack += [f.get("rel") or "" for f in finding.get("files") or []]
    haystack += [str(t) for t in finding.get("members") or finding.get("track_ids") or []]
    if q.isdigit():                      # a number is a Track id, matched exactly
        ids = [track.get("id")] + list(finding.get("members") or finding.get("track_ids") or [])
        return int(q) in ids
    q = q.casefold()
    return any(q in h.casefold() for h in haystack)


def _track_review_details(track_ids, *, limit=100):
    """Current facts the operator needs to judge a duplicate group (read only)."""
    from collections import defaultdict

    from django.db.models import Count, Q
    from django.utils import timezone as django_tz

    # Defense in depth: the caller also budgets duplicate members across the whole response.  Never allow a
    # future caller to turn one large group into an unbounded IN query and response expansion.
    limit = max(0, int(limit))
    bounded, seen = [], set()
    for track_id in track_ids:
        if len(bounded) >= limit:
            break
        if track_id in seen:
            continue
        seen.add(track_id)
        bounded.append(track_id)
    track_ids = bounded
    now = django_tz.now()
    rows = (Track.objects.filter(pk__in=track_ids)
            .select_related("artist", "album", "category")
            .annotate(playlist_refs=Count("playlist_items", distinct=True),
                      rotation_refs=Count("rotation_slot_inserts", distinct=True),
                      upcoming_log_items=Count("log_items", filter=Q(log_items__scheduled_time__gte=now), distinct=True),
                      voicetrack_count=Count("voicetracks", distinct=True)))
    additional = defaultdict(list)
    for track_id, code in Track.additional_categories.through.objects.filter(
            track_id__in=track_ids).values_list("track_id", "category__code"):
        additional[track_id].append(code)
    details = {}
    for t in rows:
        try:
            info = os.lstat(t.filepath)
            size, present = info.st_size, True
        except OSError:
            size, present = None, False
        details[t.pk] = {
            "id": t.pk, "title": t.title, "artist": t.artist.name if t.artist_id else "",
            "album": t.album.title if t.album_id else "", "duration": t.duration_seconds, "format": t.format,
            "sample_rate": t.sample_rate, "channels": t.channels, "bit_depth": t.bit_depth,
            "filepath": t.filepath, "directory": os.path.dirname(t.filepath), "filename": t.filename,
            "size": size, "file_present": present, "category": t.category.code if t.category_id else "",
            "additional_categories": sorted(additional.get(t.pk, [])), "ready2air": t.ready2air,
            "isrc": t.isrc, "play_count": t.play_count,
            "playlist_refs": t.playlist_refs, "rotation_refs": t.rotation_refs,
            "upcoming_log_items": t.upcoming_log_items, "voicetracks": t.voicetrack_count,
        }
    return details


@require_http_methods(["GET"])
def api_reconciliation_findings(request):
    """One page of the latest scan's findings, filtered by type and searched by Track id, title, artist or
    file name. Duplicate groups carry each member Track's current review facts."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_reconciliation as reconciliation
    report = reconciliation.load_report()
    if report is None:
        return JsonResponse({"items": [], "total": 0, "page": 1, "pages": 1, "scan_id": None})
    kind = request.GET.get("type", "")
    q = request.GET.get("q", "").strip()
    open_only = request.GET.get("open") == "1"
    try:
        page = max(1, int(request.GET.get("page", 1)))
        per_page = min(max(1, int(request.GET.get("per_page", 25))), 100)
    except ValueError:
        return JsonResponse({"error": "page and per_page must be numbers"}, status=400)
    if kind and kind not in reconciliation.TYPES:
        return JsonResponse({"error": "unknown finding type"}, status=400)
    from library.services import library_registration
    findings = library_registration.outstanding(report["findings"]) if kind in ("", "unregistered") else report["findings"]
    items = [f for f in findings
             if (not kind or f["type"] == kind) and (not open_only or f["type"] != "duplicate" or f.get("open"))
             and _finding_matches(f, q)]
    # Category drift (3.11): filter by the file's current folder and/or the primary Category, grouped and sorted
    # by that mismatch. The groups count every drift finding the type and search select, before those filters.
    from library.services import library_category_drift as category_drift
    drift_groups = None
    if kind == "category_drift":
        tally = {}
        for f in items:
            tally[category_drift.keys(f)] = tally.get(category_drift.keys(f), 0) + 1
        drift_groups = [{"folder": k[0], "category": k[1], "count": n}
                        for k, n in sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))[:100]]
    if "folder" in request.GET or "category" in request.GET:
        folder, category = request.GET.get("folder"), request.GET.get("category")
        items = [f for f in items if f["type"] == "category_drift"
                 and (folder is None or category_drift.keys(f)[0] == folder)
                 and (category is None or category_drift.keys(f)[1] == category)]
    if request.GET.get("sort") == "mismatch":
        items = sorted(items, key=lambda f: (f["type"] != "category_drift", *category_drift.keys(f),
                                             ((f.get("track") or {}).get("title") or "").casefold(), f["id"]))
    total = len(items)
    pages = max(1, -(-total // per_page))
    page = min(page, pages)
    window = [dict(f) for f in items[(page - 1) * per_page:page * per_page]]
    # A finding remains one finding regardless of group size.  Member/file/decision expansions are separately
    # bounded across this HTTP response; their exact totals remain visible so truncation can never look complete.
    member_budget = reconciliation.DUPLICATE_DETAIL_RESPONSE_LIMIT
    file_budget = reconciliation.DUPLICATE_DETAIL_RESPONSE_LIMIT
    decision_budget = reconciliation.DUPLICATE_DETAIL_RESPONSE_LIMIT
    pending_budget = reconciliation.DUPLICATE_DETAIL_RESPONSE_LIMIT
    member_ids = []
    searched_track_id = int(q) if q.isdigit() else None
    for finding in window:
        if finding["type"] != "duplicate":
            continue
        all_members = finding.get("members") or finding.get("track_ids") or []
        member_take = min(reconciliation.DUPLICATE_DETAIL_MEMBER_LIMIT, member_budget, len(all_members))
        if member_take and searched_track_id in all_members:
            finding["members"] = [searched_track_id, *islice(
                (track_id for track_id in all_members if track_id != searched_track_id), member_take - 1)]
        else:
            finding["members"] = list(islice(all_members, member_take))
        finding.pop("track_ids", None)
        finding["member_count"] = finding.get("member_count", len(all_members))
        finding["members_returned"] = member_take
        finding["members_truncated"] = finding["member_count"] > member_take
        member_ids.extend(finding["members"])
        member_budget -= member_take

        all_files = finding.get("files") or []
        file_take = min(reconciliation.DUPLICATE_DETAIL_MEMBER_LIMIT, file_budget, len(all_files))
        if "files" in finding:
            finding["files"] = list(islice(all_files, file_take))
            finding["file_count"] = finding.get("file_count", len(all_files))
            finding["files_returned"] = file_take
            finding["files_truncated"] = finding["file_count"] > file_take
        file_budget -= file_take

        all_decisions = finding.get("decisions") or {}
        decision_take = min(reconciliation.DUPLICATE_DETAIL_DECISION_LIMIT,
                            decision_budget, len(all_decisions))
        finding["decisions"] = dict(islice(all_decisions.items(), decision_take))
        finding["decision_count"] = finding.get("decision_count", len(all_decisions))
        finding["decisions_returned"] = decision_take
        finding["decisions_truncated"] = finding["decision_count"] > decision_take
        decision_budget -= decision_take

        pending = finding.get("pending_deletion_decisions") or []
        pending_take = min(reconciliation.DUPLICATE_DETAIL_DECISION_LIMIT, pending_budget, len(pending))
        finding["pending_deletion_decisions"] = list(islice(pending, pending_take))
        finding["pending_deletion_decision_count"] = finding.get(
            "pending_deletion_decision_count", len(pending))
        finding["pending_deletion_decisions_truncated"] = (
            finding["pending_deletion_decision_count"] > pending_take)
        pending_budget -= pending_take
    from library.services import unregistered_deletion
    for finding_id, note in unregistered_deletion.notes(window).items():
        next(f for f in window if f["id"] == finding_id)["deleted_track"] = note
    from library.services import library_duplicate_resolution as duplicate_resolution
    for f in window:
        if f["type"] == "duplicate":
            # Computed from the scan's own finding (the page only displays it; preview and apply recheck it).
            original = next((o for o in report["findings"] if o.get("id") == f["id"]), f)
            deletable, why = duplicate_resolution.finding_eligibility(original)
            f["resolution"] = {"deletable": deletable and report.get("status") == "complete",
                               "reason": why if deletable is False else
                               ("" if report.get("status") == "complete" else "the scan is not complete")}
            # What proves a deletable pair (exact bytes, or verified decoded audio): display only.
            f["evidence"] = duplicate_resolution.evidence_summary(original) if deletable else None
            # The operator's manual editorial route for what the scan could not prove (display only; preview and
            # apply recheck it). The scan's per-member file witnesses stay on the server.
            f["manual"] = duplicate_resolution.manual_summary(original, complete=report.get("status") == "complete")
            f.pop("member_files", None)
    for f in window:
        if f["type"] == "unregistered":                  # the scan's file witness stays on the server
            f["file"] = {k: v for k, v in f["file"].items() if k != "witness"}
        if f["type"] == "category_drift":
            original = next((o for o in report["findings"] if o.get("id") == f["id"]), f)
            # Which repairs the page may offer (display only; preview and apply recheck everything). The scan's
            # file witness stays on the server.
            f["drift_review"] = category_drift.summary(original, complete=report.get("status") == "complete")
            if isinstance(f.get("drift"), dict):
                f["drift"] = {k: v for k, v in f["drift"].items() if k not in ("witness", "fingerprint")}
    if member_ids:
        details = _track_review_details(member_ids, limit=reconciliation.DUPLICATE_DETAIL_RESPONSE_LIMIT)
        for f in window:
            if f["type"] == "duplicate":
                f["tracks"] = [details.get(t, {"id": t, "deleted": True}) for t in f.get("members", [])]
    body = {"items": window, "total": total, "page": page, "pages": pages, "per_page": per_page,
            "scan_id": report["scan_id"]}
    if drift_groups is not None:
        body["drift_groups"] = drift_groups
        body["drift_max_selections"] = category_drift.MAX_SELECTIONS
    return JsonResponse(body)


@require_http_methods(["POST"])
def api_reconciliation_not_duplicate(request):
    """Record an operator's review that two Tracks of a duplicate group are *not* duplicates
    (DuplicateCandidate ``keep_both``). The only decision Phase B records: it deletes nothing, never records
    a deletion decision, and never changes a decision already made."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.models import DuplicateCandidate
    from library.services import library_reconciliation as reconciliation
    try:
        body = json.loads(request.body)
        a, b = int(body["track_a"]), int(body["track_b"])
        scan_id, finding_id = str(body["scan_id"]), str(body["finding_id"])
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "scan_id, finding_id, track_a and track_b are required"}, status=400)
    report = reconciliation.load_report()
    if report is None or report["scan_id"] != scan_id:
        return JsonResponse({"error": "A newer scan replaced the one this page shows. Reload the page."}, status=409)
    finding = next((f for f in report["findings"] if f["id"] == finding_id and f["type"] == "duplicate"), None)
    if finding is None or a == b or not {a, b} <= set(finding.get("members", [])):
        return JsonResponse({"error": "Those Tracks are not a pair of this duplicate group"}, status=400)
    from library.services import library_duplicate_resolution as duplicate_resolution
    result = duplicate_resolution.record_keep_both(scan_id, finding_id, finding, a, b, user=request.user)
    if result["result"] == "missing":
        return JsonResponse({"error": "One of the Tracks no longer exists"}, status=409)
    if result["result"] == "busy":
        return JsonResponse({"error": "Another operation is changing this pair's decision; nothing was recorded. "
                                      "Try again."}, status=409)
    return JsonResponse(result)


def _duplicate_resolution_response(call):
    from library.services import library_duplicate_resolution as duplicate_resolution
    try:
        return JsonResponse(call())
    except duplicate_resolution.ResolutionRefused as exc:
        return JsonResponse({"result": "refused", "error": str(exc)}, status=exc.status)


@require_http_methods(["POST"])
def api_reconciliation_duplicates_preview(request):
    """Roadmap 3.12: what resolving the selected exact duplicate pairs (one findings page) would do now, and one
    token per applicable pair for apply. Writes nothing. See library.services.library_duplicate_resolution."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_duplicate_resolution as duplicate_resolution
    try:
        body = json.loads(request.body)
        scan_id, selections = str(body["scan_id"]), body["selections"]
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "scan_id and selections are required"}, status=400)
    return _duplicate_resolution_response(
        lambda: duplicate_resolution.preview(scan_id, selections, user=request.user))


@require_http_methods(["POST"])
def api_reconciliation_duplicates_apply(request):
    """Roadmap 3.12: apply ONE previewed pair (its own single-use token; categories and deletion together), after
    confirmation; its outcome and file-cleanup result are reported. The page sends a confirmed batch one pair per
    request, so no request does more than one deletion."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_duplicate_resolution as duplicate_resolution
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise TypeError
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    return _duplicate_resolution_response(lambda: duplicate_resolution.apply(
        body.get("token"), body.get("choice"), confirm=body.get("confirm"), user=request.user))


def _category_drift_response(call):
    from library.services import library_category_drift as category_drift
    try:
        return JsonResponse(call())
    except category_drift.DriftRefused as exc:
        return JsonResponse({"result": "refused", "error": str(exc)}, status=exc.status)


@require_http_methods(["POST"])
def api_reconciliation_drift_preview(request):
    """3.11: what repairing the selected category-drift findings (at most one findings page) would do now -- move
    the file to the primary Category's folder, or change the primary Category to the folder's -- and one
    single-use token per repair that can be applied. Writes nothing. See library.services.library_category_drift."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_category_drift as category_drift
    try:
        body = json.loads(request.body)
        scan_id, selections = str(body["scan_id"]), body["selections"]
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "scan_id and selections are required"}, status=400)
    return _category_drift_response(lambda: category_drift.preview(
        scan_id, selections, user=request.user, session_key=request.session.session_key))


@require_http_methods(["POST"])
def api_reconciliation_drift_apply(request):
    """3.11: apply ONE previewed category-drift repair (its own single-use token), after confirmation, through the
    shared guarded relocation service; its outcome and any file-cleanup result are reported. The page sends a
    confirmed batch one repair per request and stops on an uncertain answer."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_category_drift as category_drift
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise TypeError
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    return _category_drift_response(lambda: category_drift.apply(
        body.get("token"), confirm=body.get("confirm"), user=request.user, session_key=request.session.session_key))


def _relink_response(call):
    from library.services import library_relink
    try:
        return JsonResponse(call())
    except library_relink.RelinkRefused as exc:
        return JsonResponse({"result": "refused", "error": str(exc)}, status=exc.status)


@require_http_methods(["POST"])
def api_reconciliation_relink_preview(request):
    """Revalidate a scan's relink offer and return the exact change plus a signed token (no decode, no write)."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_reconciliation as reconciliation
    from library.services import library_relink
    try:
        body = json.loads(request.body)
        scan_id, finding_id = str(body["scan_id"]), str(body["finding_id"])
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "scan_id and finding_id are required"}, status=400)
    report = reconciliation.load_report()
    if report is None or report["scan_id"] != scan_id:
        return JsonResponse({"result": "refused",
                             "error": "A newer scan replaced the one this page shows. Reload the page."}, status=409)
    return _relink_response(lambda: library_relink.preview(report, finding_id, user=request.user))


@require_http_methods(["POST"])
def api_reconciliation_relink_apply(request):
    """Apply a previewed relink: path locks, then the Track row, full revalidation, guarded write."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_relink
    try:
        token = json.loads(request.body).get("token")
    except (ValueError, AttributeError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    return _relink_response(lambda: library_relink.apply(token, user=request.user))


def _registration(request, call, *, deleting=False):
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import library_registration, unregistered_deletion
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    try:
        return JsonResponse(call(unregistered_deletion if deleting else library_registration, body))
    except library_registration.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)


@require_http_methods(["POST"])
def api_reconciliation_register_preview(request):
    """What would be recorded for the selected unregistered files, from their tags, names and folders. Changes nothing."""
    return _registration(request, _of_this_scan(request))


def _of_this_scan(request):
    def call(service, body):
        from library.services import library_reconciliation as reconciliation
        report = reconciliation.load_report()
        if report is None or report["scan_id"] != body.get("scan_id"):
            raise service.Refused("A newer scan replaced the one this page shows. Reload the page.")
        return service.preview(report, body.get("finding_ids"), user=request.user)
    return call


@require_http_methods(["POST"])
def api_reconciliation_delete_preview(request):
    """Which of the selected unregistered files can be deleted from the disk. Changes nothing."""
    return _registration(request, _of_this_scan(request), deleting=True)


@require_http_methods(["POST"])
def api_reconciliation_delete_apply(request):
    """Delete previewed unregistered files, after everything has been checked again; each has its own answer."""
    return _registration(request, lambda deletion, body: deletion.apply(
        body.get("token"), body.get("confirm"), user=request.user), deleting=True)


@require_http_methods(["POST"])
def api_reconciliation_left(request):
    """The file of a deleted Track that is still there: keep it, or try again to remove it."""
    def call(deletion, body):
        deletion.decide(body.get("id"), body.get("action"), user=request.user)
        return {"ok": True}
    return _registration(request, call, deleting=True)


@require_http_methods(["POST"])
def api_reconciliation_register_apply(request):
    """Make Tracks of previewed files where they are; each file has its own answer. The background analyzer does the rest."""
    return _registration(request, lambda registration, body: registration.apply(
        body.get("token"), body.get("files"), user=request.user))


TRACK_SORT_FIELDS = {
    "title": "title",
    "artist": "artist__name",
    "album": "album__title",
    "category": "category__code",
    "duration": "duration_seconds",
    "ready2air": "ready2air",
    "format": "format",
    "weight": "rotation_weight",
    "added": "created_at",
}


@require_http_methods(["GET"])
def api_track_list(request):
    qs = Track.objects.select_related("artist", "album", "category")

    q = request.GET.get("q", "").strip()
    cat_id = request.GET.get("category")
    ready = request.GET.get("ready2air")
    ready2air = True if ready == "true" else False if ready == "false" else None
    try:
        weights = parse_weights(request.GET.get("weight"))
        added = parse_added(request.GET.get("added_from"), request.GET.get("added_to"))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    # Shared with the related-artists autofill endpoint/command -- see
    # track_filters.filter_tracks's docstring for exactly what "+" and
    # category_id mean here.
    qs = filter_tracks(qs, q=q, category_id=cat_id, ready2air=ready2air, weights=weights, added=added)
    # Distinct Artists across ALL Tracks matching these same filters (not just
    # this page), from the very queryset the Track total below is counted on.
    artist_total = count_distinct_artists(qs)

    sort_field = request.GET.get("sort", "title")
    sort_dir = request.GET.get("dir", "asc")
    db_field = TRACK_SORT_FIELDS.get(sort_field, "title")
    if sort_dir == "desc":
        db_field = "-" + db_field
    # Equal values need an order of their own, or a Track could come on two pages and another on none.
    qs = qs.order_by(db_field, *(("title",) if sort_field in ("weight", "added") else ()), "pk")

    per_page = min(int(request.GET.get("per_page", 50)), 200)
    page_num = int(request.GET.get("page", 1))
    paginator = Paginator(qs, per_page)
    page = paginator.get_page(page_num)

    items = [
        {
            "id": t.id,
            "title": t.title,
            "artist": t.artist.name if t.artist else "",
            "album": t.album.title if t.album else "",
            "category_code": t.category.code if t.category else "",
            "category_name": t.category.name if t.category else "",
            "duration_seconds": t.duration_seconds,
            "next_start_seconds": t.next_start_seconds,
            "format": t.format,
            "ready2air": t.ready2air,
            "rotation_weight": t.rotation_weight,
            "added": timezone.localtime(t.created_at).date().isoformat(),
        }
        for t in page
    ]

    return JsonResponse({
        "items": items,
        "total": paginator.count,
        "artist_total": artist_total,
        "page": page.number,
        "pages": paginator.num_pages,
        "per_page": per_page,
    })


@require_http_methods(["GET"])
def api_track_export(request):
    """Download every Track matching the Library's current filters as a CSV.

    Read-only and side-effect free. It takes the same search/category/ready2air/
    sort/dir parameters as api_track_list and applies them through the very same
    filter_tracks() and TRACK_SORT_FIELDS, but ignores page/per_page (and any
    selection): the file holds ALL matches. Reachable exactly where
    /api/tracks/ is (the GroupAccess prefix), so it exposes no Track or field
    the account's Library list does not. See library/services/track_csv_export.py
    for the column format, rounding, UTF-8 BOM and formula-injection guard.

    Streams: rows come from QuerySet.iterator() in bounded chunks and the body
    is yielded in bounded batches, so the whole Library is never in memory and
    no export file is written to disk.
    """
    from library.services import track_csv_export as export

    q = request.GET.get("q", "").strip()
    cat_id = request.GET.get("category")
    if cat_id and not cat_id.isdecimal():
        return JsonResponse({"error": "category must be a Category id"}, status=400)
    ready = request.GET.get("ready2air")
    ready2air = True if ready == "true" else False if ready == "false" else None
    try:
        weights = parse_weights(request.GET.get("weight"))
        added = parse_added(request.GET.get("added_from"), request.GET.get("added_to"))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    qs = filter_tracks(Track.objects.all(), q=q, category_id=cat_id, ready2air=ready2air, weights=weights, added=added)

    db_field = TRACK_SORT_FIELDS.get(request.GET.get("sort", "title"), "title")
    if request.GET.get("dir", "asc") == "desc":
        db_field = "-" + db_field
    # "pk" is a deterministic tie-break only (ties are otherwise in arbitrary order, which could
    # differ between two downloads); it never reorders rows the chosen sort already separates.
    qs = qs.order_by(db_field, *(("title",) if db_field.endswith(("rotation_weight", "created_at")) else ()), "pk")

    rows = export.export_queryset(qs).iterator(chunk_size=export.ITERATOR_CHUNK_SIZE)
    response = StreamingHttpResponse(export.stream_rows(rows), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="isadoraair-library-{_station_local_today().isoformat()}.csv"')
    response["Cache-Control"] = "no-store"
    # Tell a buffering reverse proxy (nginx) to pass the stream through instead of spooling a
    # large export to a temporary file.
    response["X-Accel-Buffering"] = "no"
    return response


#: r0125: the direct bulk edits /api/tracks/bulk/ used to apply without review (now 410 Gone).
RETIRED_BULK_EDIT_ACTIONS = frozenset({
    "ready2air_on", "ready2air_off", "set_category", "add_additional_category", "add_holiday",
})


@require_http_methods(["POST"])
def api_track_bulk(request):
    """Roadmap 2.5A: requires library.manage_tracks -- includes a bulk
    "delete" action, previously reachable by any Contributor/remote_dj
    account via their /api/tracks/ GroupAccess prefix with zero other
    check. See PROJECT_NOTES.md's "Roadmap 2.5" section.

    r0125: only deletion remains here; the former direct edit actions answer 410 Gone and are replaced by the
    previewed bulk editor (api_track_bulk_edit_preview / api_track_bulk_edit_apply).

    r0189: deletion is previewed too. ``delete_preview`` names the Tracks and says why any cannot be deleted;
    ``delete`` takes the token it signed. Both use library.services.guarded_deletion."""
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    from library.services import guarded_deletion

    action = body.get("action")
    ids = body.get("ids", [])

    if not ids and not body.get("token"):
        return JsonResponse({"error": "No track IDs provided"}, status=400)

    if action in RETIRED_BULK_EDIT_ACTIONS:
        # r0125: every bulk metadata/category edit is previewed first; these direct, unreviewed edits were
        # used only by /library/'s own bar, which now goes through preview/apply.
        return JsonResponse({
            "error": (f"'{action}' is retired: bulk edits are previewed first. Use "
                      "/api/tracks/bulk/preview/ and then /api/tracks/bulk/apply/ with the preview's token."),
            "retired": True,
        }, status=410)
    try:
        if action == "delete_preview":
            return JsonResponse({"ok": True, **guarded_deletion.preview(ids, request.user)})
        if action == "delete":
            if not body.get("token"):
                return JsonResponse({"error": "Deleting is previewed first. Reload the page and delete again.",
                                     "retired": True}, status=410)
            return JsonResponse(_delete_previewed(guarded_deletion.signed(body["token"], request.user), request.user))
    except guarded_deletion.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    return JsonResponse({"error": "Unknown action"}, status=400)


def _bulk_edit_request(request):
    """Shared front half of the bulk-edit endpoints: authority, JSON, selection and change set."""
    from library.services import track_bulk_edit as bulk_edit

    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return None, forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return None, JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return None, JsonResponse({"error": "Expected a JSON object"}, status=400)
    try:
        ops = bulk_edit.parse_changes(body.get("changes"))
        # 3.11: what a primary-category change does to the files; omitted = metadata only (r0125 behaviour).
        file_location = bulk_edit.parse_file_location(body.get("file_location"), ops)
        selection = bulk_edit.resolve_selection(body.get("selection"))
    except bulk_edit.BulkEditError as exc:
        return None, JsonResponse({"error": str(exc), **exc.extra}, status=exc.status)
    return (body, selection, ops, file_location), None


@require_http_methods(["POST"])
def api_track_bulk_edit_preview(request):
    """r0125 (roadmap 3.11 Phase A): what a bulk metadata/category edit would do -- the resolved Track
    count, per-field change counts, Tracks a write guard would refuse, warnings, a before/after sample and
    the token apply needs. Writes nothing. See library.services.track_bulk_edit."""
    from library.services import track_bulk_edit as bulk_edit

    parsed, error = _bulk_edit_request(request)
    if error is not None:
        return error
    _body, selection, ops, file_location = parsed
    try:
        return JsonResponse(bulk_edit.preview(selection, ops, user=request.user,
                                              previews=bulk_edit.SessionPreviews(request.session),
                                              file_location=file_location))
    except bulk_edit.BulkEditError as exc:
        return JsonResponse({"error": str(exc), **exc.extra}, status=exc.status)


@require_http_methods(["POST"])
def api_track_bulk_edit_apply(request):
    """r0125: apply exactly a previewed bulk edit. The ``token`` is the signed, single-use, expiring token the
    preview issued to this operator in this session (400 if forged, 403 for another operator, 409 if
    expired, already used, or the selection or change set no longer matches). Each Track is then applied
    on its own under its row lock and reported as updated, unchanged, refused, stale (changed since the
    preview: left alone), missing or failed. Never writes audio tags, cue markers, waveforms or source
    audio, and never requests reanalysis. Files move only with the explicit ``file_location: "move"``
    policy the preview was made with (3.11; through the shared guarded relocation service)."""
    from library.services import track_bulk_edit as bulk_edit

    parsed, error = _bulk_edit_request(request)
    if error is not None:
        return error
    body, selection, ops, file_location = parsed
    try:
        return JsonResponse(bulk_edit.apply(selection, ops, body.get("token"), user=request.user,
                                            previews=bulk_edit.SessionPreviews(request.session),
                                            file_location=file_location, confirm_move=body.get("confirm_move")))
    except bulk_edit.BulkEditError as exc:
        return JsonResponse({"error": str(exc), **exc.extra}, status=exc.status)


@require_http_methods(["POST"])
def api_track_autofill_related_artists(request):
    """/library/'s "Auto-fill Related Artists" toolbar action. Applies
    automatic related-artist discovery to the COMPLETE queryset
    matching the posted filter (search/category/ready2air) -- not a
    page, not a selection, the same filter_tracks() helper
    api_track_list uses so this always matches what the operator sees
    filtered to. Calls the shared related_artists service directly
    (no subprocess, no manage.py invocation) -- the exact same function
    the autofill_related_artists management command's --apply path
    calls, so the two can never drift apart in behavior.

    Always applies (apply=True) -- the frontend's own confirm() dialog
    is this endpoint's "are you sure", there's no separate dry-run mode
    over HTTP (that's what the management command is for)."""
    # Roadmap 2.5E: replaces the prior "allowed unless Contributor/
    # remote_dj" negative check with a positive capability requirement.
    # Behaviorally identical for the two seeded non-staff Groups (neither
    # holds library.manage_tracks, so both remain blocked exactly as
    # before) but closes the gap for any future Group whose GroupAccess
    # reaches this URL without also being granted track-management
    # authority. This is a bulk operation over a filtered queryset, not
    # scoped to any one owned object, so no additional resource/ownership
    # rule applies here.
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")

    try:
        body = json.loads(request.body) if request.body else {}
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    q = (body.get("q") or "").strip()
    cat_id = body.get("category") or None
    ready_raw = body.get("ready2air")
    ready2air = True if ready_raw == "true" else False if ready_raw == "false" else None

    try:
        weights = parse_weights(body.get("weight"))
        added = parse_added(body.get("added_from"), body.get("added_to"))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    qs = filter_tracks(Track.objects.all(), q=q, category_id=cat_id, ready2air=ready2air, weights=weights, added=added)
    result = autofill_related_artists_for_queryset(qs, apply=True)

    return JsonResponse({
        "ok": True,
        "scanned": result["scanned"],
        "changed": result["changed"],
        "appended": result["appended"],
        "unchanged_no_discoveries": result["unchanged_no_discoveries"],
        "unchanged_already_current": result["unchanged_already_current"],
        "unchanged_overflow": result["unchanged_overflow"],
        "overflow_skipped": result["overflow_skipped"],
        "errors": result["errors"],
        "samples": result["samples"],
    })


@ensure_csrf_cookie
def track_detail_page(request, pk):
    from library.models import AnalysisConfig, VoiceTrack

    track = get_object_or_404(
        Track.objects.select_related("artist", "album", "genre", "category")
        .prefetch_related("additional_categories", "holidays"),
        pk=pk,
    )
    categories = Category.objects.order_by("name")
    holidays = Holiday.objects.order_by("month", "day")
    selected_additional_cat_ids = set(track.additional_categories.values_list("id", flat=True))
    selected_holiday_codes = set(track.holidays.values_list("code", flat=True))
    voicetracks = {
        vt.position: vt for vt in VoiceTrack.objects.filter(track=track)
    }
    from library.services import audio_identity, bitrate, media_review
    return render(request, "library/track_detail.html", {
        "split_notice": split_notice(request),
        "track": track,
        "track_source_folder": str(Path(track.filepath).parent) if track.filepath else "",
        "audio_revision": media_review.revision_token(audio_identity.stat_source(track.filepath)),
        "track_source_filename": Path(track.filepath).name if track.filepath else "",
        "bitrate": bitrate.of(track.filepath, track.duration_seconds)["text"],
        "categories": categories,
        "holidays": holidays,
        "selected_additional_cat_ids": selected_additional_cat_ids,
        "selected_holiday_codes": selected_holiday_codes,
        "voicetracks": voicetracks,
        "can_edit_voicetracks": _can_edit_voicetracks(request.user),
        "energy_choices": Track.ENERGY_CHOICES,
        "vocal_type_choices": Track.VOCAL_TYPE_CHOICES,
        "end_type_choices": Track.END_TYPE_CHOICES,
        "analysis_config": AnalysisConfig.load(),
    })


def _delete_previewed(seen, user) -> dict:
    """Delete what an operator confirmed, one transaction each: a refusal for one Track neither undoes nor stops
    another."""
    from library.services import guarded_deletion

    deleted, blocked, cleanup_warnings = 0, [], []
    counts = {"deleted": 0, "missing": 0, "pending": 0, "retained": 0, "failed": 0}
    for track_id, revision in seen:
        track = Track.objects.select_related("artist").filter(pk=track_id).first()
        named = {"id": track_id, "title": track.title if track else "",
                 "artist": track.artist.name if track and track.artist_id else ""}
        cleanup, reasons = guarded_deletion.delete(track_id, check=guarded_deletion.operator_check(revision), user=user)
        if cleanup is None:
            blocked.append({**named, "reason": "; ".join(reasons)})
            continue
        deleted += 1
        counts[cleanup.outcome] += 1
        if cleanup.outcome != "deleted":
            cleanup_warnings.append({**named, "status": cleanup.status, "outcome": cleanup.outcome, "reason": cleanup.message})
    return {"ok": True, "deleted": deleted, "blocked": blocked, "cleanup": counts, "cleanup_warnings": cleanup_warnings}


@require_http_methods(["GET", "PATCH", "DELETE"])
def api_track_detail(request, pk):
    from library.middleware import user_is_contributor, user_is_library_read_only

    track = get_object_or_404(
        Track.objects.select_related("artist", "album", "genre", "category"), pk=pk
    )

    if request.method == "GET":
        from library.services import bitrate
        return JsonResponse({**_track_to_dict(track), "bitrate": bitrate.of(track.filepath, track.duration_seconds)})

    # Library-read-only roles (Contributor OR remote_dj) are blocked from
    # every write EXCEPT one Contributor-specific carve-out: a Contributor
    # may DELETE their own not-yet-reviewed upload. remote_dj is fully
    # read-only -- they can only ever GET here. Staff/superuser bypass.
    if user_is_library_read_only(request.user):
        if user_is_contributor(request.user):
            is_own_upload = (
                track.uploaded_by_id == request.user.id
                and track.ready2air is False
                # An operator who reviewed it (a hold also switches Ready to Air off) decides what becomes of it.
                and not track.media_reviews.exists()
            )
            if request.method == "DELETE" and not is_own_upload:
                return JsonResponse({"error": "You can only delete your own not-yet-approved uploads."}, status=403)
            if request.method not in ("GET", "DELETE"):
                return JsonResponse({"error": "Read-only for this account."}, status=403)
            # Roadmap 2.5E: the ownership check above is a RESOURCE
            # restriction (which track), not an authority check (whether
            # this account may ever retract an upload). That authority
            # comes from the same library.upload capability that let a
            # Contributor create the upload in the first place -- this
            # vocabulary has no narrower "manage own uploads" slug, and
            # granting library.manage_tracks here would overgrant full
            # track-management authority for an unrelated reason. See
            # docs/AUTHORIZATION.md.
            result = authorize(request.user, "library.upload")
            if not result:
                return forbidden_response(result, user=request.user, capability_slug="library.upload")
        else:
            # remote_dj (or any future non-Contributor read-only role)
            return JsonResponse({"error": "Read-only for this account."}, status=403)
    else:
        # Roadmap 2.5E: previously zero check here -- any account NOT in
        # the literal Contributor/remote_dj groups (e.g. a future Group
        # whose GroupAccess widens to reach /api/tracks/) got unrestricted
        # mutate access. Staff/superuser continue to bypass via
        # authorize() itself.
        result = authorize(request.user, "library.manage_tracks")
        if not result:
            return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")

    if request.method == "DELETE":
        from library.services import guarded_deletion

        # A page says which file it was showing; a script that does not is checked for use only.
        cleanup, reasons = guarded_deletion.delete(
            track.pk, check=guarded_deletion.operator_check(request.headers.get("X-Track-Revision")), user=request.user)
        if cleanup is None:
            return JsonResponse({"error": f"Cannot delete: {'; '.join(reasons)}"}, status=409)
        return JsonResponse({"ok": True, "outcome": cleanup.outcome, "message": cleanup.message})

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    DIRECT_FIELDS = {
        "title", "year", "composer", "publisher", "record_label", "comments",
        "rotation_weight", "ready2air", "energy", "vocal_type", "end_type",
        "alt_send_enabled", "alt_send_text",
    }

    # Cue markers are not direct fields: they change only through the cue-marker
    # authority, and only those that differ from what is stored count as an edit
    # (older pages send all eight on every save). A real edit needs the revision
    # the page loaded, so a stale page cannot overwrite newer markers. Checked
    # before any side effect below.
    from library.services import cue_markers
    marker_edits = {}
    for name in cue_markers.MARKERS:
        if name in body:
            try:
                value = cue_markers.coerce(name, body[name])
            except ValueError as exc:
                return JsonResponse({"error": str(exc)}, status=400)
            if not cue_markers._same(getattr(track, name), value):
                marker_edits[name] = value
    expected_revision = body.get("cue_marker_revision")
    if marker_edits:
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) \
                or expected_revision != track.cue_marker_revision:
            return JsonResponse({
                "error": ("The cue points changed since this page was loaded. Reload the page, then make "
                          "the cue-point change again." if isinstance(expected_revision, int)
                          else "This page is out of date for cue-point editing. Reload it and try again."),
                "conflict": True, "cue_marker_revision": track.cue_marker_revision,
            }, status=409)
        stored = {name: getattr(track, name) for name in cue_markers.MARKERS} | {
            "cue_marker_state": track.cue_marker_state}
        final = cue_markers.after_edit({name: marker_edits.get(name, stored[name]) for name in cue_markers.MARKERS},
                                       marker_edits, stored, track.duration_seconds)
        problems = cue_markers.validate(final, set(marker_edits), track.duration_seconds)
        if problems:
            return JsonResponse({"error": "; ".join(problems)}, status=400)
    # Package C: replacing a protected value (locked, review or historical) needs the operator's
    # explicit confirmation, named per marker in "confirm_override" -- refused here before any
    # side effect, and again by the authority under its row lock.
    confirm_override = body.get("confirm_override") or []
    if not isinstance(confirm_override, list) or not all(isinstance(n, str) for n in confirm_override):
        return JsonResponse({"error": "confirm_override must be a list of cue-marker names"}, status=400)
    if marker_edits:
        row = {name: getattr(track, name) for name in cue_markers.MARKERS} | {
            "cue_marker_state": track.cue_marker_state, "waveform_path": track.waveform_path}
        unconfirmed = sorted(name for name in marker_edits
                             if cue_markers.protection_of(name, row) in cue_markers.PROTECTED
                             and name not in confirm_override)
        if unconfirmed:
            return JsonResponse({
                "error": "Replacing a protected cue point needs explicit confirmation: "
                         + ", ".join(cue_markers.LABELS[name] for name in unconfirmed) + ".",
                "confirmation_required": unconfirmed, "cue_marker_revision": track.cue_marker_revision,
            }, status=409)
    # The decoded audio the operator is editing, when a trusted waveform cache establishes it --
    # read before a recategorization below moves the file (a move keeps the audio, not the witness).
    from library.services import waveform_cache
    edited_audio_revision = waveform_cache.measured_audio_revision(track) if marker_edits else None

    # Captured, not applied immediately -- canonicalizing needs the
    # FINAL track.artist (which "artist" in this same request body may
    # still change below), so it's applied once after the loop instead
    # of depending on JSON key order.
    pending_related_artists = None

    for field, value in body.items():
        if field in DIRECT_FIELDS:
            setattr(track, field, value)
        elif field == "related_artists":
            pending_related_artists = value
        elif field == "artist":
            artist_obj, _ = Artist.get_or_create_ci(value)
            track.artist = artist_obj
        elif field == "album":
            if value:
                # Album.unique_together = (title, album_artist), so
                # looking up by title alone crashes with
                # MultipleObjectsReturned when two different artists
                # released same-named albums (Buckingham Nicks vs the
                # ~11 different "Greatest Hits" in this library, etc).
                # Preserve the current track's album_artist so we stay
                # on the same album row rather than getting reassigned
                # to a same-titled album owned by someone else.
                current_aa = track.album.album_artist if track.album else ""
                album_obj, _ = Album.objects.get_or_create(
                    title=value, album_artist=current_aa,
                )
                track.album = album_obj
            else:
                track.album = None
        elif field == "genre":
            if value:
                genre_obj, _ = Genre.objects.get_or_create(name=value)
                track.genre = genre_obj
            else:
                track.genre = None
        elif field == "category_id":
            if value:
                try:
                    track.category = Category.objects.get(id=value)
                except Category.DoesNotExist:
                    return JsonResponse({"error": "Category not found"}, status=404)
            else:
                track.category = None

    if pending_related_artists is not None:
        # Canonicalized through the same formatter every automatic path
        # uses (whitespace/comma-space cleanup, case-insensitive dedupe,
        # drop an entry that exactly duplicates the primary artist) --
        # applied AFTER track.artist is fully resolved above, so a PATCH
        # that changes both artist and related_artists in the same
        # request excludes against the NEW artist, not the stale one.
        canonical_related = format_related_artists(
            canonicalize_related_artists(
                pending_related_artists,
                primary_artist_name=track.artist.name if track.artist_id else None,
            )
        )
        # Track.related_artists is a real DB varchar(500) -- an
        # over-limit manual value would otherwise reach track.save()
        # below and raise an unhandled django.db.utils.DataError (a
        # bare 500), not a clean validation response. Checked BEFORE
        # any of the below (file-relocation side effects, save()) so a
        # too-long value never has a partial effect -- request is
        # rejected outright, nothing is written or moved.
        max_related_len = Track._meta.get_field("related_artists").max_length
        if len(canonical_related) > max_related_len:
            return JsonResponse(
                {
                    "error": (
                        f"Related Artists is too long ({len(canonical_related)} characters "
                        f"after cleanup; the limit is {max_related_len}). Remove an entry "
                        f"and try again."
                    )
                },
                status=400,
            )
        track.related_artists = canonical_related

    # Auto-relocate the file if primary category changed (Part D; 3.11: through the shared guarded
    # relocation service, library.services.media_relocation, which the reconciliation drift repair
    # and the bulk editor's "move files" option also use). Same convention as find_category_drift:
    # files live at LIBRARY_ROOT/<Category.code>/<basename>. The move and the Track update commit
    # together or not at all: a filesystem failure aborts the update, a database failure removes
    # the staged destination (the original is untouched), and the original directory entry is
    # removed only after the commit -- so the DB and the disk never disagree.
    from django.conf import settings as django_settings
    from library.middleware import user_is_contributor as _uic
    from library.models import TrackWriteRefused
    from library.services import media_relocation
    try:
        # A projected spoken Track's file, category, title, artist and
        # readiness belong to the spoken projection: refuse BEFORE moving
        # anything on disk.
        track.check_write_guards()
    except TrackWriteRefused as exc:
        return JsonResponse({"error": str(exc)}, status=409)

    # Whether this edit moves the file, and between which paths, is decided first from the current row, so
    # the paths' registration locks can be taken before the Track's row lock (library.services.source_paths
    # order); under the row lock the Track must still be exactly what was decided on.
    current = Track.objects.filter(pk=track.pk).values("filepath", "category_id").first()
    if current is None:
        return JsonResponse({"error": "The Track was deleted meanwhile"}, status=404)
    relocation = None
    if track.category_id and current["category_id"] != track.category_id:
        library_root = Path(
            getattr(django_settings, "LIBRARY_ROOT", "/srv/isadoraair/music")
        ).resolve()
        old_path = Path(current["filepath"]) if current["filepath"] else None
        if old_path and old_path.is_file():
            try:
                old_path.resolve().relative_to(library_root)
                inside_root = True
            except ValueError:
                inside_root = False
            if inside_root:
                try:
                    category_code = validate_category_storage_component(track.category.code)
                except ValidationError as exc:
                    return JsonResponse({"error": "; ".join(exc.messages)}, status=409)
                new_path = library_root / category_code / old_path.name
                if new_path == old_path:
                    pass                # already in that Category's folder: only the Category changes
                elif new_path.exists():
                    return JsonResponse(
                        {"error": f"Cannot relocate: destination already exists ({new_path.name} in {category_code}). Rename the existing file first."},
                        status=409,
                    )
                else:
                    relocation = (current["filepath"], str(new_path))

    if relocation is not None:
        refusal = {}

        def check(locked):
            if locked.category_id != current["category_id"]:
                raise media_relocation.Stop(media_relocation.STALE, (
                    "The Track's category changed while this edit was being saved. Reload the page and try again."))
            held = _keep_hold(track, locked.ready2air, body)
            if held:
                raise media_relocation.Stop(media_relocation.REFUSED, held)
            # This authority call takes the same row lock re-entrantly and performs the definitive
            # revision/confirmation checks before the first filesystem side effect.
            if marker_edits:
                marker_result = cue_markers.operator_edit(
                    track.pk, expected_revision=expected_revision, user=request.user, values=marker_edits,
                    audio_revision=edited_audio_revision, confirm_protected=confirm_override)
                if not marker_result.ok:
                    refusal["response"] = JsonResponse({
                        "error": marker_result.conflict or marker_result.error,
                        "conflict": bool(marker_result.conflict),
                        "confirmation_required": marker_result.confirmation_required,
                        "cue_marker_revision": marker_result.revision},
                        status=409 if marker_result.conflict or marker_result.confirmation_required else 400)
                    raise media_relocation.Stop(media_relocation.REFUSED, "The cue-point edit was refused.")

        def write(_locked, filepath):
            track.filepath = filepath
            track.save()

        result = media_relocation.execute(
            track_id=track.pk, source=relocation[0], destination=relocation[1], origin="track_detail",
            user=request.user, write=write, check=check, strict=False, allow_copy=True,
            lock_budget_seconds=TRACK_DETAIL_RELOCATION_LOCK_BUDGET_SECONDS,
            audit={"category_from": current["category_id"], "category_to": track.category_id})
        if "response" in refusal:
            return refusal["response"]
        response = _track_detail_relocation_response(result)
        if response is not None:
            return response
    else:
        commit_reached = [False]

        def _committed():
            # Registered before cue-marker audit callbacks: a failing later on_commit callback is reported
            # as post-commit processing, not as a failed update.
            commit_reached[0] = True

        try:
            with transaction.atomic(durable=True):
                locked_track = Track.objects.select_for_update().only(
                    "filepath", "category_id", "ready2air").get(pk=track.pk)
                transaction.on_commit(_committed)
                if locked_track.category_id != current["category_id"]:
                    # Decided above that no file moves; a concurrent category change would make that wrong.
                    transaction.set_rollback(True)
                    return JsonResponse({"error": "The Track's category changed while this edit was being saved. "
                                                  "Reload the page and try again."}, status=409)
                held = _keep_hold(track, locked_track.ready2air, body)
                if held:
                    transaction.set_rollback(True)
                    return JsonResponse({"error": held, "held": True}, status=409)
                # The locked row, not the preliminary request snapshot, owns the current source path.
                track.filepath = locked_track.filepath
                # This authority call takes the same row lock re-entrantly and performs the definitive
                # revision/confirmation checks.
                if marker_edits:
                    marker_result = cue_markers.operator_edit(
                        track.pk, expected_revision=expected_revision, user=request.user, values=marker_edits,
                        audio_revision=edited_audio_revision, confirm_protected=confirm_override)
                    if not marker_result.ok:
                        transaction.set_rollback(True)
                        return JsonResponse({"error": marker_result.conflict or marker_result.error,
                                             "conflict": bool(marker_result.conflict),
                                             "confirmation_required": marker_result.confirmation_required,
                                             "cue_marker_revision": marker_result.revision},
                                            status=409 if marker_result.conflict or marker_result.confirmation_required
                                            else 400)
                track.save()
        except Exception as exc:
            stage = "post-commit processing" if commit_reached[0] else "track update"
            return JsonResponse({"error": f"Failed during {stage}: {exc}"}, status=500)

    # M2M fields have to be set AFTER save() because they need the pk.
    # Not part of DIRECT_FIELDS since setattr on an M2M raises. Both
    # accept the same-shaped input the frontend already sends: a list
    # of ids (categories) or codes (holidays). Missing key = no change;
    # explicit empty list = clear the M2M.
    if "additional_category_ids" in body or "holiday_codes" in body:
        error = _sync_track_memberships(track.pk, body)
        if error is not None:
            return error

    track.refresh_from_db()
    return JsonResponse(_track_to_dict(track))


def _keep_hold(track, stored, body):
    """Under the Track's row lock: an edit from a page opened before a hold must not undo it. Returns the refusal, or None."""
    from library.services import media_review
    if track.ready2air and not stored:
        if "ready2air" not in body:
            track.ready2air = False                      # not part of this edit, only read before the hold
            return None
        return media_review.approval_refusal(track.pk)
    return None


#: Track Detail's relocation transaction: all its lock waits together (path locks, then the Track row).
TRACK_DETAIL_RELOCATION_LOCK_BUDGET_SECONDS = 10.0


def _track_detail_relocation_response(result):
    """Track Detail's answer for a relocation that did not simply succeed (None when the file moved)."""
    from library.services import media_relocation as m

    if result.outcome == m.MOVED:
        return None
    if result.outcome == m.COMMITTED_CLEANUP_REQUIRED:
        return JsonResponse({"error": (
            "Track update committed, but the old media link could not be removed safely; the database and new "
            f"path are valid, and operator cleanup is required for {result.source}: {result.cleanup_message}")},
            status=500)
    if result.outcome == m.UNCERTAIN:
        return JsonResponse({"error": (
            "The database did not confirm the Track update, so whether it was saved is unknown; both media links "
            f"were kept ({result.source} and {result.destination}). Reload the Track before changing anything. "
            f"Error: {result.error}")}, status=500)
    if result.cleanup == m.CLEANUP_DESTINATION_RETAINED:
        return JsonResponse({"error": (
            "Track update failed and its staged media destination could not be removed safely; "
            f"the original remains at {result.source}. Database error: {result.error}. "
            f"Cleanup error: {result.cleanup_message}")}, status=500)
    if result.outcome == m.COLLISION:
        return JsonResponse({"error": "Cannot relocate: " + (
            "the destination was created by another operation. Try again." if "FileExistsError" in result.error
            else result.message)}, status=409)
    if result.outcome in (m.STALE, m.BUSY, m.REFUSED):
        return JsonResponse({"error": result.message}, status=409)
    return JsonResponse({"error": f"Failed during track update: {result.error or result.message}"}, status=500)


def _sync_track_memberships(track_id, body):
    """Track Detail's additional-category and holiday update, under the Track's row lock (r0125).

    The bulk editor reads and writes these memberships, and the primary category, under the same row lock,
    so the two serialize. The primary category is re-read here, under the lock: a primary category set by
    a concurrent edit after this request loaded the Track is never also added as an additional one.
    Returns an error response, or None."""
    with transaction.atomic():
        locked = Track.objects.select_for_update().only("category_id").filter(pk=track_id).first()
        if locked is None:
            return JsonResponse({"error": "The Track was deleted meanwhile"}, status=404)
        if "additional_category_ids" in body:
            ids = body.get("additional_category_ids") or []
            cats = list(Category.objects.filter(id__in=ids))
            if len(cats) != len(ids):
                return JsonResponse({"error": "One or more additional categories not found"}, status=404)
            # Guard against a track being listed in its own additional_categories
            # -- that would double-count it in _tracks_for_category's OR
            # branch. Silently drop the primary category if it snuck in.
            if locked.category_id is not None:
                cats = [c for c in cats if c.id != locked.category_id]
            locked.additional_categories.set(cats)
        if "holiday_codes" in body:
            codes = body.get("holiday_codes") or []
            holidays = list(Holiday.objects.filter(code__in=codes))
            if len(holidays) != len(codes):
                return JsonResponse({"error": "One or more holidays not found"}, status=404)
            locked.holidays.set(holidays)
    return None


def _track_to_dict(track):
    return {
        "id": track.id,
        "title": track.title,
        "artist": track.artist.name if track.artist else "",
        "album": track.album.title if track.album else "",
        "genre": track.genre.name if track.genre else "",
        "year": track.year,
        "category_id": track.category_id,
        "category_code": track.category.code if track.category else "",
        "category_name": track.category.name if track.category else "",
        "duration_seconds": track.duration_seconds,
        "format": track.format,
        "filepath": track.filepath,
        "sample_rate": track.sample_rate,
        "channels": track.channels,
        "bit_depth": track.bit_depth,
        "cue_in_seconds": track.cue_in_seconds,
        "cue_out_seconds": track.cue_out_seconds,
        "next_start_seconds": track.next_start_seconds,
        "intro_until_seconds": track.intro_until_seconds,
        "sweep_start_seconds": track.sweep_start_seconds,
        "outro_starts_seconds": track.outro_starts_seconds,
        "hook_in_seconds": track.hook_in_seconds,
        "hook_out_seconds": track.hook_out_seconds,
        "cue_marker_revision": track.cue_marker_revision,
        "rotation_weight": track.rotation_weight,
        "ready2air": track.ready2air,
        "energy": track.energy,
        "vocal_type": track.vocal_type,
        "end_type": track.end_type,
        "play_count": track.play_count,
        "last_played_at": track.last_played_at.isoformat() if track.last_played_at else None,
        "related_artists": track.related_artists,
        "composer": track.composer,
        "publisher": track.publisher,
        "record_label": track.record_label,
        "comments": track.comments,
        "alt_send_enabled": track.alt_send_enabled,
        "alt_send_text": track.alt_send_text,
        "created_at": track.created_at.isoformat(),
        "updated_at": track.updated_at.isoformat(),
        "additional_category_ids": list(track.additional_categories.values_list("id", flat=True)),
        "holiday_codes": list(track.holidays.values_list("code", flat=True)),
    }


@require_http_methods(["POST"])
def api_track_reanalyze(request, pk):
    """Reanalyze Track: ask the background analyzer for a fresh waveform and cue-point calculation of this Track,
    whatever its length, and return 202 at once with the job's status (``api_track_analysis`` follows it). This is
    also how a failed analysis is tried again.

    Only Cue In, Next Start and (if its setting asks) Cue Out are ever calculated, and they reach the Track through the cue-marker authority:
    locked and historical markers are kept unless the body names them in ``override`` with ``"confirm": true``.
    An override applies only to the markers as they are now; if they are edited before the job runs, protected
    ones are kept.

    Roadmap 2.5A: requires library.manage_tracks (see api_track_bulk's
    comment for the reachability gap this closes)."""
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")

    from library.services import analysis_jobs

    track = get_object_or_404(Track, pk=pk)
    body = _optional_json(request)
    if body is None:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    override = body.get("override") or ()
    if isinstance(override, str) or not all(name in analysis_jobs.OVERRIDABLE for name in override):
        return JsonResponse({"error": "override must be a list of calculated markers: "
                                      + ", ".join(analysis_jobs.OVERRIDABLE)}, status=400)
    if override and body.get("confirm") is not True:
        return JsonResponse({"error": "Overriding protected cue points needs explicit confirmation."}, status=400)
    analysis_jobs.request_by_operator(track, request.user, override=override)
    return JsonResponse({"track_id": track.pk, "outcome": "queued", "queued": True,
                         "analysis": analysis_jobs.status(track)}, status=202)


@require_http_methods(["POST"])
def api_track_refresh_waveform(request, pk):
    """Refresh Waveform (docs/WAVEFORM_REFRESH.md): ask the background analyzer to measure this Track's file again and replace
    the waveform and what is known about the audio. No cue point, protection, readiness, hold or detail changes, nor the
    file. Returns 202 at once; ``api_track_analysis`` follows it."""
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")
    from library.services import analysis_jobs, library_audit, waveform_refresh
    track = get_object_or_404(Track.objects.select_related("analysis_job"), pk=pk)
    reason = waveform_refresh.why_not(track)
    if reason:
        return JsonResponse({"error": reason}, status=409)
    with transaction.atomic():
        analysis_jobs.request_refresh(track, request.user)
        library_audit.record("waveform_refresh.request", user=request.user, outcome="completed",
                             title=f"Waveform refresh of Track {track.pk} requested", detail={"track": track.pk})
    return JsonResponse({"track_id": track.pk, "analysis": analysis_jobs.status(track)}, status=202)


@require_http_methods(["GET"])
def api_track_analysis(request, pk):
    """The state of this Track's background analysis and media integrity check (polled by Track Detail while either
    is not finished)."""
    from library.services import analysis_jobs, audio_identity, integrity_checks, media_review, native_flac, waveform_cache
    track = get_object_or_404(Track.objects.select_related("analysis_job", "integrity_check", "playback_check"), pk=pk)
    data = analysis_jobs.status(track) | {"integrity": integrity_checks.status(track)}
    witness = audio_identity.stat_source(track.filepath)
    # The stored waveform is read for these, so not while the page asks every few seconds.
    waveform = None if media_review.verifying(track) else waveform_cache.validate(track)
    data |= {"condition": media_review.condition(track, witness, waveform=waveform), "file_present": witness is not None,
             "audio_revision": media_review.revision_token(witness)}
    if native_flac.is_flac(track) and data["state"] not in ("pending", "running"):
        data["native_flac"] = native_flac.describe(native_flac.current(track, waveform))
    response = JsonResponse(data)
    response["Cache-Control"] = "no-store"
    return response


@require_http_methods(["POST"])
def api_track_check_integrity(request, pk):
    """Check Media Integrity: ask the background analyzer for a read-only look at this Track's file, and return 202 at
    once. ``api_track_analysis`` reports the answer. Nothing about the Track or its file is changed."""
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")

    from library.services import integrity_checks
    track = get_object_or_404(Track, pk=pk)
    integrity_checks.request_by_operator(track, request.user)
    return JsonResponse({"track_id": track.pk, "integrity": integrity_checks.status(track)}, status=202)


@require_http_methods(["POST"])
def api_track_read_metadata(request, pk):
    """Read tags currently embedded in the file on disk -- NOT the DB --
    and return them for the form to display for review. Reuses
    import_songs.py's parse_tags(), the same multi-format (ID3/Vorbis/
    MP4) frame-name fallback logic already proven there. Deliberately
    does not touch the Track row itself -- the user reviews/edits in the
    form first, then Save Changes or Write Track Metadata commits it."""
    from library.management.commands.import_songs import parse_tags

    track = get_object_or_404(Track, pk=pk)
    fp = Path(track.filepath)
    if not fp.is_file():
        return JsonResponse({"error": "File not found on disk"}, status=400)

    tags, _info = parse_tags(fp)
    return JsonResponse({
        "title": tags.get("title"),
        "artist": tags.get("artist"),
        "album": tags.get("album"),
        "genre": tags.get("genre"),
        "year": tags.get("year"),
    })


# DB field -> mutagen "easy" tag key. Not every field has a reliable
# cross-format equivalent: EasyMP4 (m4a) has no composer/organization
# key at all, "comment" is only a valid easy key on FLAC, and
# record_label has no key of its own anywhere (ID3's TPUB is already
# "organization"/publisher -- reusing it for both would silently
# conflate two different DB fields). Those are simply never attempted;
# api_track_write_metadata reports exactly which fields made it into
# the file vs. were skipped, rather than guessing.
from library.services.tag_edits import TAG_FIELDS as _METADATA_TAG_MAP, write_tags as _write_file_tags  # noqa: E402


@require_http_methods(["POST"])
def api_track_write_metadata(request, pk):
    """Write the posted field values into the file's embedded tags AND
    save them to the Track row in the same action, so the file and DB
    can't drift apart from each other the way a file-only or DB-only
    save would risk. record_label is always DB-only (see
    _METADATA_TAG_MAP) -- still saved to the Track row, just never
    written into the file.

    Roadmap 2.5A: requires library.manage_tracks (see api_track_bulk's
    comment for the reachability gap this closes)."""
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")

    track = get_object_or_404(Track.objects.select_related("artist", "album", "genre"), pk=pk)
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    fp = Path(track.filepath)
    if not fp.is_file():
        return JsonResponse({"error": "File not found on disk"}, status=400)

    from library.services import media_publication, source_paths
    from django.conf import settings as django_settings
    from library.services import tag_edits
    from weather import provenance as weather_provenance
    edit = tag_edits.Edit(track)
    try:
        with media_publication.editing(fp), weather_provenance.authorized_tag_edit(
                getattr(django_settings, "WEATHER_DATA_DIR", "/var/lib/isadoraair/weather"), fp,
                request.user.get_username()):
            edit.begin()
            try:
                written, skipped = _write_file_tags(fp, body)
            finally:
                edit.end()
    except source_paths.PathFenced as exc:
        return JsonResponse({"error": f"Nothing was changed: {exc}. Try again in a minute."}, status=409)
    except Exception as exc:
        return JsonResponse({"error": f"Failed to write tags: {exc}", "waveform": edit.settle(request.user)}, status=400)
    waveform = edit.settle(request.user)

    if body.get("title"):
        track.title = body["title"]
    if body.get("artist"):
        artist_obj, _ = Artist.get_or_create_ci(body["artist"])
        track.artist = artist_obj
    if "album" in body:
        if body["album"]:
            # See api_track_detail comment on album lookup: scope by
            # (title, album_artist) to respect the model's
            # unique_together, preserving the current track's
            # album_artist so we don't jump to a different owner's
            # same-titled album.
            current_aa = track.album.album_artist if track.album else ""
            album_obj, _ = Album.objects.get_or_create(
                title=body["album"], album_artist=current_aa,
            )
            track.album = album_obj
        else:
            track.album = None
    if "genre" in body:
        if body["genre"]:
            genre_obj, _ = Genre.objects.get_or_create(name=body["genre"])
            track.genre = genre_obj
        else:
            track.genre = None
    for field in ("year", "composer", "publisher", "record_label", "comments"):
        if field in body:
            setattr(track, field, body[field])

    # Only what this edits: the row was read before the file was written, and a hold may have come since.
    track.save(update_fields=["title", "artist", "album", "genre", "year", "composer", "publisher", "record_label",
                              "comments", "updated_at"])
    track.refresh_from_db()

    result = _track_to_dict(track)
    result["written"] = written
    result["skipped"] = skipped
    result["waveform"] = waveform
    return JsonResponse(result)


# ---------------------------------------------------------------
# Log builder
# ---------------------------------------------------------------

@ensure_csrf_cookie
def logs_page(request):
    return render(request, "library/logs.html")


def _log_to_dict(log):
    items = (
        log.items
        .select_related("track", "track__artist", "category")
        .order_by("position")
    )
    return {
        "id": log.id,
        "date": log.date.isoformat(),
        "hour": log.hour,
        "status": log.status,
        "generated_at": log.generated_at.isoformat(),
        "items": [
            {
                "id": item.id,
                "position": item.position,
                "scheduled_time": item.scheduled_time.isoformat(),
                "track_id": item.track_id,
                "title": item.track.title if item.track else item.track_title,
                "artist": (item.track.artist.name if item.track.artist else "") if item.track else item.track_artist,
                "category": item.category.code if item.category else "",
                "duration": (item.track.next_start_seconds or item.track.duration_seconds or 0) if item.track else 0,
            }
            for item in items
        ],
    }


def _is_active_or_imminent_hour(target_date, hour):
    """Narrow guardrail (1.1 spec -- the relevant slice of roadmap item
    1.7, not the full feature): true if (target_date, hour) is the hour
    currently on air, or the hour the engine has already advanced its
    active queue to ahead of the real top-of-hour (early rollover --
    see engine.py's _advance_to_next_hour_log). No override workflow,
    no broader "imminent" lookahead window beyond what the engine
    itself has already committed to -- just enough to stop a
    destructive delete-and-rebuild (build_hour_log_for_admin always
    rebuilds, discarding whatever's there) from landing under a log
    that's actually on air right now.

    Falls back to comparing against wall-clock "now" when engine_state.
    json is missing/stale (engine down or hasn't ticked recently) --
    still refuses to rebuild the CURRENT wall-clock hour even with no
    live engine state to consult, since that hour is the one that
    SHOULD be on air regardless of whether the engine is currently
    reporting in."""
    now = timezone.localtime()
    if (target_date, hour) == (now.date(), now.hour):
        return True
    state = _read_engine_state()
    if state and state.get("date") and state.get("hour") is not None:
        try:
            active_date = date_type.fromisoformat(state["date"])
        except (ValueError, TypeError):
            return False
        return (target_date, hour) == (active_date, state["hour"])
    return False


@require_http_methods(["POST"])
def api_log_build(request):
    result = authorize(request.user, "schedule.edit")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="schedule.edit")

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    date_str = body.get("date")
    hour = body.get("hour")

    if not date_str or hour is None:
        return JsonResponse({"error": "date and hour are required"}, status=400)

    try:
        target_date = date_type.fromisoformat(date_str)
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid date format (use YYYY-MM-DD)"}, status=400)

    if not (0 <= hour <= 23):
        return JsonResponse({"error": "hour must be 0-23"}, status=400)

    if _is_active_or_imminent_hour(target_date, hour):
        return JsonResponse(
            {"error": "This hour is currently active/on-air -- rebuilding it would destroy the live log. "
                      "Wait until it's no longer the current hour before rebuilding."},
            status=409,
        )

    log, error = build_hour_log_for_admin(target_date, hour)
    if error == LOCK_CONTENDED:
        return JsonResponse({"error": "This hour is currently being built by the engine -- try again shortly"}, status=409)
    if error:
        return JsonResponse({"error": error}, status=400)

    return JsonResponse(_log_to_dict(log))


@require_http_methods(["POST"])
def api_log_preview(request):
    """Dry-run build for rotation/playlist health-checking -- calls
    preview_hour_log, which never touches PlaylistLog/LogItem, so this is
    safe to call against any date/hour (including one that's already
    live/approved/on-air) without side effects."""
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    date_str = body.get("date")
    hour = body.get("hour")

    if not date_str or hour is None:
        return JsonResponse({"error": "date and hour are required"}, status=400)

    try:
        target_date = date_type.fromisoformat(date_str)
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid date format (use YYYY-MM-DD)"}, status=400)

    if not (0 <= hour <= 23):
        return JsonResponse({"error": "hour must be 0-23"}, status=400)

    result, error = preview_hour_log(target_date, hour)
    if error:
        return JsonResponse({"error": error}, status=400)

    return JsonResponse(result)


@require_http_methods(["GET"])
def api_log_get(request, date_str, hour):
    try:
        target_date = date_type.fromisoformat(date_str)
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid date"}, status=400)

    log = PlaylistLog.objects.filter(date=target_date, hour=hour).first()
    if not log:
        return JsonResponse({"error": "No log for this hour"}, status=404)

    return JsonResponse(_log_to_dict(log))


@require_http_methods(["GET"])
def api_log_list_date(request, date_str):
    try:
        target_date = date_type.fromisoformat(date_str)
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid date"}, status=400)

    logs = PlaylistLog.objects.filter(date=target_date).order_by("hour")
    return JsonResponse({
        "date": target_date.isoformat(),
        "logs": [
            {
                "id": log.id,
                "hour": log.hour,
                "status": log.status,
                "item_count": log.items.count(),
            }
            for log in logs
        ],
    })


@require_http_methods(["PATCH"])
def api_log_update(request, pk):
    result = authorize(request.user, "schedule.edit")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="schedule.edit")

    log = get_object_or_404(PlaylistLog, pk=pk)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    status = body.get("status")
    if status and status in ("draft", "approved"):
        log.status = status
        log.save(update_fields=["status"])

    return JsonResponse(_log_to_dict(log))


@require_http_methods(["DELETE"])
def api_log_delete(request, pk):
    result = authorize(request.user, "schedule.edit")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="schedule.edit")

    deleted, _ = PlaylistLog.objects.filter(pk=pk, status="draft").delete()
    return JsonResponse({"ok": True, "deleted": deleted > 0})


@require_http_methods(["PATCH"])
def api_log_item_swap(request, item_id):
    result = authorize(request.user, "schedule.edit")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="schedule.edit")

    item = get_object_or_404(LogItem.objects.select_related("playlist_log"), pk=item_id)
    if item.playlist_log.status != "draft":
        return JsonResponse({"error": "Cannot modify an approved log"}, status=400)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    track_id = body.get("track_id")
    if not track_id:
        return JsonResponse({"error": "track_id is required"}, status=400)

    try:
        track = Track.objects.get(id=track_id)
    except Track.DoesNotExist:
        return JsonResponse({"error": "Track not found"}, status=404)
    if media_holds.is_held(track.pk):
        return _held_response()

    item.track = track
    item.track_title = track.title
    item.track_artist = track.artist.name if track.artist_id else ""
    # Editing a draft IS scheduling: this track is the row's original for a later live Swap.
    item.swap_original_track_id = item.swap_original_airtime_seconds = None
    item.save(update_fields=["track", "track_title", "track_artist",
                             "swap_original_track_id", "swap_original_airtime_seconds", *item.forget_new_music()])

    return JsonResponse(_log_to_dict(item.playlist_log))


@require_http_methods(["POST"])
def api_log_reorder(request, pk):
    result = authorize(request.user, "schedule.edit")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="schedule.edit")

    log = get_object_or_404(PlaylistLog, pk=pk)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    order = body.get("order")
    if not order or not isinstance(order, list):
        return JsonResponse({"error": "order (list of item IDs) is required"}, status=400)

    all_items = list(log.items.order_by("position"))
    items_by_id = {item.id: item for item in all_items}
    reordered = [items_by_id[i] for i in order if i in items_by_id]
    if not reordered:
        return JsonResponse({"error": "No matching items found"}, status=400)

    # `order` may only cover part of the log (e.g. the dashboard only
    # sends the currently-visible "coming up" slice, not the whole
    # hour). Splice the reordered slice back into the same span of
    # positions it came from — items before that span (already played
    # or claimed by a deck) and after it (further out in the queue than
    # what's currently rendered) both keep their place. Anything inside
    # the span that wasn't in `order` (shouldn't normally happen) rides
    # along right after the reordered items rather than being dropped.
    reordered_ids = {item.id for item in reordered}
    positions = [item.position for item in all_items if item.id in reordered_ids]
    start, end = min(positions), max(positions)

    before = [item for item in all_items if item.position < start]
    after = [item for item in all_items if item.position > end]
    stragglers = [
        item for item in all_items
        if start <= item.position <= end and item.id not in reordered_ids
    ]

    _reposition_items(before + reordered + stragglers + after)

    return JsonResponse(_log_to_dict(log))


def _read_engine_queue_state():
    """Read the engine state to find the current log's items in order,
    and the queue cursor (position of the first not-yet-claimed item —
    i.e. one past whatever the two decks currently hold)."""
    state_path = Path("/run/isadoraair/engine_state.json")
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if data.get("log_id"):
            log = PlaylistLog.objects.get(id=data["log_id"])
            items = list(log.items.order_by("position"))
            cursor = data.get("queue_cursor", len(items))
            return items, cursor
    except Exception:
        pass
    return [], 0


def _held_response():
    return JsonResponse({"error": media_holds.REFUSAL, "reason": "track_held"}, status=409)


@csrf_exempt
@require_http_methods(["POST"])
def api_engine_set_next(request):
    """Roadmap 2.5C: requires playout.queue_manage (schedule-restricted
    for non-staff/superuser). Force a queued item to play next -- the
    remote_dj-mode "force-next" button (dashboard.html's setNext())
    posts here; remote_dj_page's own docstring documents this as
    intended Remote Host behavior, distinct from playout.control (seek/
    deck transport), which stays operator-only. See authz.migrations.
    0006_correct_remote_host_playout_capability."""
    result = authorize(request.user, "playout.queue_manage")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="playout.queue_manage")

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    item_id = body.get("item_id")
    if not item_id:
        return JsonResponse({"error": "item_id required"}, status=400)

    all_items, cursor = _read_engine_queue_state()
    if not all_items:
        return JsonResponse({"error": "No active log"}, status=400)

    src_idx = None
    for i, li in enumerate(all_items):
        if li.id == item_id:
            src_idx = i
            break

    if src_idx is None:
        return JsonResponse({"error": "Item not found"}, status=404)
    if media_holds.is_held(all_items[src_idx].track_id):
        return _held_response()

    target_idx = cursor
    if src_idx <= target_idx:
        return JsonResponse({"ok": True})

    moved = all_items.pop(src_idx)
    all_items.insert(target_idx, moved)

    _reposition_items(all_items)

    return JsonResponse({"ok": True})


def _reposition_items(items, model=LogItem):
    """Two-pass position update to avoid unique constraint violations
    when reordering items (LogItem or PlaylistItem) that have a
    unique_together on (parent, position)."""
    from django.db import transaction
    OFFSET = 100000
    with transaction.atomic():
        for i, li in enumerate(items):
            li.position = i + OFFSET
        model.objects.bulk_update(items, ["position"])
        for i, li in enumerate(items):
            li.position = i
        model.objects.bulk_update(items, ["position"])


@csrf_exempt
@require_http_methods(["POST"])
def api_engine_insert_track(request):
    """Roadmap 2.5C: requires playout.queue_manage (see api_engine_set_next's
    comment)."""
    result = authorize(request.user, "playout.queue_manage")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="playout.queue_manage")

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    track_id = body.get("track_id")
    if not track_id:
        return JsonResponse({"error": "track_id required"}, status=400)

    position = body.get("position", "next")
    if position not in ("next", "end"):
        return JsonResponse({"error": "position must be 'next' or 'end'"}, status=400)

    all_items, cursor = _read_engine_queue_state()
    if not all_items:
        return JsonResponse({"error": "No active log"}, status=400)

    track = get_object_or_404(Track, pk=track_id)
    if media_holds.is_held(track.pk):
        return _held_response()
    log = all_items[0].playlist_log

    new_item = LogItem.objects.create(
        playlist_log=log,
        position=9999,
        scheduled_time=timezone.now(),
        track=track,
        track_title=track.title,
        track_artist=track.artist.name if track.artist_id else "",
        category=track.category,
        origin=LogItem.ORIGIN_OPERATOR_INSERTED,
    )

    insert_idx = cursor if position == "next" else len(all_items)
    all_items.insert(insert_idx, new_item)
    _reposition_items(all_items)

    return JsonResponse({"ok": True, "item_id": new_item.id})


@require_http_methods(["GET", "POST"])
def api_engine_queue_replace(request):
    """Operator Swap: replace ONE upcoming occurrence of the live queue with another track, in place
    (same LogItem id, position, category and origin; nothing inserted). playout.queue_manage with the
    real schedule policy, CSRF-protected. The browser's view is never the authority: the engine state
    and the locked rows are re-checked (library.services.queue_replace; docs/QUEUE_SWAP.md).

    POST body: {item_id, expected_track_id, track_id, engine_instance}. 200 {ok, changed, ...}; refusals answer
    {ok: false, reason, error} with 409 (stale/ineligible), 404 (track gone) or 422 (track not airable).
    GET ?item_id=[&track_id=] is read-only: the row's committed state and effective airtime (with how it was
    derived) for the dialog's preview and for settling a POST whose reply was lost."""
    result = authorize(request.user, "playout.queue_manage")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="playout.queue_manage")
    from library.services import queue_replace
    from library.services.log_builder import effective_airtime_seconds

    if request.method == "GET":
        # Read-only: the occurrence's COMMITTED state (database, not the engine's ~3 s snapshot) and an
        # optional candidate's effective airtime -- the dialog's airtime preview and its reconciliation of
        # an unknown POST outcome. Never mutates.
        try:
            item_id = int(request.GET.get("item_id", ""))
            track_id = int(request.GET["track_id"]) if request.GET.get("track_id") else None
            if item_id <= 0 or (track_id is not None and track_id <= 0):
                raise ValueError
        except ValueError:
            return JsonResponse({"ok": False, "reason": "invalid", "error": "item_id (and optional track_id) "
                                 "must be positive integers"}, status=400)
        described = queue_replace.describe_occurrence(item_id, track_id)
        if described is None:
            response = JsonResponse({"ok": False, "reason": "not_found", "error": "That queue row no longer exists."},
                                    status=404)
        else:
            response = JsonResponse({"ok": True, **described})
        response["Cache-Control"] = "no-store"
        return response

    try:
        body = _json_body(request)
        item_id = body.get("item_id")
        expected_track_id = body.get("expected_track_id")
        track_id = body.get("track_id")
        engine_instance = body.get("engine_instance")
        for value in (item_id, expected_track_id, track_id):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValidationError("item_id, expected_track_id and track_id must be positive integers")
        if not isinstance(engine_instance, str) or not engine_instance or len(engine_instance) > 128:
            raise ValidationError("engine_instance is required")
    except ValidationError as exc:
        return JsonResponse({"ok": False, "reason": "invalid", "error": exc.message}, status=400)

    outcome = queue_replace.replace_upcoming_item(
        item_id=item_id, expected_track_id=expected_track_id, track_id=track_id,
        engine_instance=engine_instance, state=queue_replace.read_engine_state(),
    )
    if not outcome.ok:
        return JsonResponse({"ok": False, "reason": outcome.reason, "error": outcome.message},
                            status=outcome.status)
    item = outcome.item
    payload = {"ok": True, "changed": outcome.changed, "item_id": item.id, "track_id": item.track_id,
               "title": item.track_title, "artist": item.track_artist}
    if outcome.changed:
        tracks = {t.id: t for t in Track.objects.filter(pk__in=[outcome.previous_track_id, item.track_id])}
        before, after = tracks.get(outcome.previous_track_id), tracks.get(item.track_id)
        payload["previous_track_id"] = outcome.previous_track_id
        payload["airtime_change_seconds"] = (
            round(effective_airtime_seconds(after) - effective_airtime_seconds(before), 1)
            if before is not None and after is not None else None
        )
        from monitoring.models import emit_event
        emit_event(
            category="engine", level="info", title="Queue item swapped by operator",
            detail={"log_item_id": item.id, "playlist_log_id": outcome.detail.get("log_id"),
                    "position": outcome.detail.get("position"), "previous_track_id": outcome.previous_track_id,
                    "track_id": item.track_id, "user_id": request.user.pk, "username": request.user.get_username(),
                    "airtime_change_seconds": payload["airtime_change_seconds"]},
            dedupe_key=f"engine|queue-swap|{item.id}|{item.track_id}",
        )
    return JsonResponse(payload)


@csrf_exempt
@require_http_methods(["POST"])
def api_engine_seek(request):
    """Roadmap 2.5C: requires playout.control -- operator/Station-
    Administrator only. remote_dj_page's own docstring documents
    "waveform click-seek" as hidden in remote_dj mode; this is not
    granted to the Remote Host Role."""
    result = authorize(request.user, "playout.control")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="playout.control")

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    position = body.get("position")
    if position is None:
        return JsonResponse({"error": "position required"}, status=400)

    cmd = {"command": "seek", "position": float(position)}
    slot = body.get("slot")
    if slot:
        cmd["slot"] = slot.upper()

    error_response = _enqueue_engine_command_response(cmd)
    if error_response is not None:
        return error_response
    return JsonResponse({"ok": True})


@csrf_exempt
@require_http_methods(["POST"])
def api_engine_deck_command(request, slot):
    """Roadmap 2.5C: requires playout.control -- operator/Station-
    Administrator only. remote_dj_page's own docstring documents "deck
    eject/pause" as hidden in remote_dj mode; this is not granted to the
    Remote Host Role."""
    result = authorize(request.user, "playout.control")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="playout.control")

    slot = slot.upper()
    if slot not in ("A", "B"):
        return JsonResponse({"error": "slot must be A or B"}, status=400)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    action = body.get("action")
    if action not in ("pause", "resume", "eject"):
        return JsonResponse({"error": "action must be pause, resume, or eject"}, status=400)

    payload = {"command": f"deck_{action}", "slot": slot}
    if action == "eject":
        # Roadmap 2.23 Phase 2a: bind the Eject to the occurrence the operator
        # saw; the engine ignores it if that deck now holds another one.
        expected = body.get("expected_log_item_id")
        if expected is not None:
            if isinstance(expected, bool) or not isinstance(expected, int) or expected < 1:
                return JsonResponse(
                    {"error": "expected_log_item_id must be a positive integer"}, status=400
                )
            payload["expected_log_item_id"] = expected

    error_response = _enqueue_engine_command_response(payload)
    if error_response is not None:
        return error_response
    return JsonResponse({"ok": True})


@require_http_methods(["POST"])
def api_engine_start_next(request):
    """Roadmap 2.23 Start Next: a server-authoritative soft transition.

    Requires playout.start_next (D3) with the real schedule policy; it does
    not imply playout.control (Eject/Pause/Resume/seek). Every request MUST
    carry its binding (r0117 review SN-AUTH-1; library.services.
    start_next_identity): the browser's ``client_request_id`` for this press,
    the ``engine_instance`` it saw, and ``expected.live_decks`` -- the exact
    live occurrences and generations it saw, or an explicit ``[]``. Anything
    missing or malformed is refused here before queueing, and again by the
    engine before any transport change.

    The engine ``request_id`` is derived from (user, client_request_id), so an
    HTTP retry of the same press queues the same request id and the engine
    executes it at most once. 202 means only "queued for the engine": the
    browser follows the engine-reported ``start_next`` status block.

    Unlike the older engine endpoints this one is NOT csrf_exempt: the
    Console already sends X-CSRFToken on every engine POST."""
    from library.services import start_next_identity as identity

    result = authorize(request.user, "playout.start_next")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="playout.start_next")

    try:
        body = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({"error": "body must be a JSON object"}, status=400)

    from library.services import fade_to_stop_identity

    if "action" in body:
        if body["action"] not in fade_to_stop_identity.ACTIONS:
            return JsonResponse({"error": "unknown transport action"}, status=400)
        return _queue_fade_to_stop(request, body)

    client_request_id = body.get("client_request_id")
    if not identity.valid_client_request_id(client_request_id):
        return JsonResponse(
            {"error": "client_request_id is required: 8-64 letters, digits or '-'"}, status=400)
    engine_instance = body.get("engine_instance")
    if not identity.valid_engine_instance(engine_instance):
        return JsonResponse({"error": "engine_instance is required"}, status=400)
    if "expected" not in body:
        return JsonResponse(
            {"error": "expected.live_decks is required ([] for a stopped console)"}, status=400)
    try:
        expected = identity.parse_expected_live_decks(body["expected"])
    except ValueError as exc:
        return JsonResponse({"error": f"expected: {exc}"}, status=400)

    from library.models import PlayoutTransportConfig

    config = PlayoutTransportConfig.load()
    request_id = identity.derive_request_id(request.user.pk, client_request_id)
    payload = {
        "command": "start_next",
        "request_id": request_id,
        "client_request_id": client_request_id,
        "user_id": request.user.pk,
        "issued_at": time_mod.time(),
        "engine_instance": engine_instance,
        "expected": identity.live_decks_payload(expected),
        "fade_ms": config.start_next_fade_ms,
        "release_manual": config.start_next_releases_manual,
    }
    error_response = _enqueue_engine_command_response(payload)
    if error_response is not None:
        return error_response
    return JsonResponse(
        {
            "ok": True,
            "accepted": True,
            "executed": False,
            "request_id": request_id,
            "client_request_id": client_request_id,
            "fade_ms": config.start_next_fade_ms,
        },
        status=202,
    )


def _queue_fade_to_stop(request, body):
    """New actions share Start Next's CSRF and GroupAccess route."""
    from library.models import PlayoutTransportConfig
    from library.services import fade_to_stop_identity as identity
    from library.services import remote_dj_gate_identity

    try:
        identity.parse_request(body)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    attempt_id = body.get("attempt_id")
    for cap in identity.capabilities(attempt_id)[1:]:
        result = authorize(request.user, cap)
        if not result:
            return forbidden_response(result, user=request.user, capability_slug=cap)
    if attempt_id is not None and not remote_dj_gate_identity.verify_control_key(
            request.user.pk, attempt_id, body["control_key"]):
        return JsonResponse({"reason": "not_owner"}, status=403)
    state = _read_fresh_engine_state(REMOTE_DJ_GATE_STATE_MAX_AGE_SECONDS)
    if state is None or not isinstance(state.get("fade_to_stop"), dict):
        return JsonResponse({"reason": "engine_unavailable"}, status=409)
    revision = state.get("state_revision")
    if not isinstance(revision, dict) or revision.get("instance") != body["engine_instance"]:
        return JsonResponse({"reason": "engine_restarted"}, status=409)
    if attempt_id is not None:
        owner = state.get("remote_dj_owner") if state.get("remote_dj_connected") else None
        if not isinstance(owner, dict) or (owner.get("attempt_id"), owner.get("user_id")) != (attempt_id, request.user.pk):
            return JsonResponse({"reason": "not_current_session"}, status=409)

    config = PlayoutTransportConfig.load()
    policy = config.fade_stop_silence_policy()
    try:
        if body["action"] == identity.STOP:
            policy = identity.SilenceRecovery.parse(policy.payload())
    except ValueError:
        return JsonResponse({"reason": "invalid_recovery_policy"}, status=409)
    command = identity.build_command(
        body, user_id=request.user.pk, issued_at_ms=int(time_mod.time() * 1000),
        fade_ms=config.start_next_fade_ms, release_manual=config.start_next_releases_manual,
        silence_recovery=policy,
    )
    error = _enqueue_engine_command_response(command)
    if error is not None:
        return error
    return JsonResponse({
        "ok": True, "accepted": True, "executed": False, "outcome": "queued",
        "request_id": command["request_id"], "client_request_id": command["client_request_id"],
        "fade_ms": command["fade_ms"], "issued_at_ms": command["issued_at_ms"],
    }, status=202)


@csrf_exempt
@require_http_methods(["POST"])
def api_engine_mic_ptt(request):
    """Roadmap 2.5C: requires studio.mic_ptt -- operator/Station-
    Administrator only. remote_dj_page's own docstring documents
    "Studio Mic PTT" as hidden in remote_dj mode (dashboard.html's
    micPttBtn is wrapped in {% if mode != 'remote_dj' %}); not granted
    to the Remote Host Role."""
    result = authorize(request.user, "studio.mic_ptt")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="studio.mic_ptt")

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    active = body.get("active")
    if not isinstance(active, bool):
        return JsonResponse({"error": "active must be a boolean"}, status=400)

    error_response = _enqueue_engine_command_response(
        {"command": "mic_ptt", "active": active}
    )
    if error_response is not None:
        return error_response
    return JsonResponse({"ok": True})


@require_http_methods(["POST"])
def api_engine_remote_dj_gate(request):
    """Open or close the Remote Mic of the caller's OWN connected Remote DJ
    session (roadmap 2.17A; contract in library.services.
    remote_dj_gate_identity).

    Requires remote_dj.mic_gate with the real schedule policy, plus the
    session binding: the request must name the engine's active attempt,
    prove it comes from the browser that started that attempt
    (``control_key``, returned only by api_remote_dj_token), carry that
    attempt's owning user as the authenticated caller, the engine run it saw
    and a per-attempt ``sequence``. Both directions require that exact
    ownership proof -- a stale OFF must never mute the next DJ. PTT ON also
    requires the current engine-owned generation. A proven OFF may retain an
    older generation so a recovery transition cannot defeat the owner's
    attempt to silence this exact session. There is no staff bypass: a
    Station Administrator gates only a session they own.

    Checked here against fresh engine state before queueing, and again by
    the engine against its live session immediately before the gate changes.
    202 means only "queued": the browser follows the engine-reported state.
    Not csrf_exempt (r0117's Console already sends X-CSRFToken)."""
    from library.services import remote_dj_gate_identity as gate_identity

    result = authorize(request.user, "remote_dj.mic_gate")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="remote_dj.mic_gate")

    try:
        body = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    try:
        gate_request = gate_identity.parse_request(body)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    # Ownership proof first: knowing a (non-secret) attempt id is not enough.
    if not gate_identity.verify_control_key(
            request.user.pk, gate_request["attempt_id"], gate_request["control_key"]):
        return JsonResponse(
            {"error": "this browser does not hold that Remote DJ connection", "reason": "not_owner"},
            status=403,
        )

    state = _read_fresh_engine_state(REMOTE_DJ_GATE_STATE_MAX_AGE_SECONDS)
    if state is None:
        return JsonResponse(
            {"error": "engine status is unavailable", "reason": "engine_unavailable"}, status=409)
    revision = state.get("state_revision")
    instance = revision.get("instance") if isinstance(revision, dict) else None
    if gate_request["engine_instance"] != instance:
        return JsonResponse(
            {"error": "the engine has restarted since this page saw it", "reason": "engine_restarted"},
            status=409,
        )
    owner = state.get("remote_dj_owner") if state.get("remote_dj_connected") else None
    if not (isinstance(owner, dict)
            and owner.get("attempt_id") == gate_request["attempt_id"]
            and owner.get("user_id") == request.user.pk):
        return JsonResponse(
            {"error": "that Remote DJ connection is not the active session", "reason": "not_current_session"},
            status=409,
        )
    generation = owner.get("gate_generation")
    if (isinstance(generation, bool) or not isinstance(generation, int)
            or not 0 < generation <= gate_identity.MAX_GENERATION):
        return JsonResponse(
            {"error": "the engine does not publish a usable PTT generation",
             "reason": "generation_unavailable"}, status=409)
    # r0119 final correction: generation is activation authority. It must
    # never let a stale ON through, but an authenticated OFF for this exact
    # current session remains safe when recovery advanced before status was
    # published to the owner. The engine independently repeats all checks.
    if gate_request["active"] and gate_request["generation"] != generation:
        return JsonResponse(
            {"error": "that PTT request predates a microphone safety transition",
             "reason": "stale_generation"}, status=409)

    command = gate_identity.build_command(
        user_id=request.user.pk, request=gate_request, issued_at_ms=time_mod.time() * 1000)
    error_response = _enqueue_engine_command_response(command)
    if error_response is not None:
        return error_response
    return JsonResponse(
        {
            "ok": True,
            "accepted": True,
            "executed": False,
            "request_id": command["request_id"],
            "sequence": command["sequence"],
        },
        status=202,
    )


def _audit_remote_dj_admin(user, action, outcome, **detail):
    try:
        from monitoring.models import emit_event

        emit_event(
            category="authz",
            level="warning",
            title=f"Remote DJ administrator action {outcome.split(':', 1)[0]}",
            detail={"admin_user_id": user.pk, "action": action, "outcome": outcome, **detail},
            dedupe_key=f"authz|remote_dj_admin|{user.pk}|{action}|{outcome}|{detail.get('request_id')}",
        )
    except Exception as exc:
        print(f"  Remote DJ administrator audit event failed: {exc}")


@require_http_methods(["POST"])
def api_engine_remote_dj_admin(request):
    """Role-granted emergency controls for the connected Remote DJ
    (roadmap 2.17A; contract in library.services.remote_dj_admin_identity):
    ``emergency_mute`` / ``release_mute`` need remote_dj.emergency_mute,
    ``kick`` needs remote_dj.force_disconnect. None can open a microphone.

    The request must name the session the administrator observed
    (``target_session``) and the engine run; it is refused unless fresh
    engine state shows exactly that session live, then queued as a
    server-signed command bound to the exact attempt and user. The engine
    re-checks all of it -- and the administrator's capability -- before
    acting. 202 means only "queued"; the outcome is the engine-published
    ``remote_dj_admin_result``. CSRF-enforced; no generic engine command is
    exposed."""
    from library.services import remote_dj_admin_identity as admin_identity

    try:
        body = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    action = body.get("action") if isinstance(body, dict) else None
    capability = admin_identity.ACTION_CAPABILITY.get(action)
    if capability is None:
        return JsonResponse({"error": "action must be emergency_mute, release_mute or kick"}, status=400)
    result = authorize(request.user, capability)
    if not result:
        return forbidden_response(result, user=request.user, capability_slug=capability)
    try:
        admin_request = admin_identity.parse_request(body)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    def refuse(reason, message):
        _audit_remote_dj_admin(request.user, action, f"refused:{reason}",
                               target_session=admin_request["target_session"])
        return JsonResponse({"error": message, "reason": reason}, status=409)

    state = _read_fresh_engine_state(REMOTE_DJ_GATE_STATE_MAX_AGE_SECONDS)
    if state is None:
        return refuse("engine_unavailable", "engine status is unavailable")
    revision = state.get("state_revision")
    if admin_request["engine_instance"] != (revision.get("instance") if isinstance(revision, dict) else None):
        return refuse("engine_restarted", "the engine has restarted since this page saw it")
    owner = state.get("remote_dj_owner") if state.get("remote_dj_connected") else None
    attempt_id = owner.get("attempt_id") if isinstance(owner, dict) else None
    target_user_id = owner.get("user_id") if isinstance(owner, dict) else None
    if not (isinstance(attempt_id, str) and isinstance(target_user_id, int)
            and not isinstance(target_user_id, bool) and target_user_id > 0
            and admin_identity.session_ref(attempt_id) == admin_request["target_session"]):
        return refuse("stale_target", "that Remote DJ session is no longer the live session")

    command = admin_identity.build_command(
        admin_user_id=request.user.pk, request=admin_request, attempt_id=attempt_id,
        target_user_id=target_user_id, issued_at_ms=time_mod.time() * 1000)
    error_response = _enqueue_engine_command_response(command)
    if error_response is not None:
        return error_response
    _audit_remote_dj_admin(request.user, action, "accepted", request_id=command["request_id"],
                           attempt_id=attempt_id, target_user_id=target_user_id,
                           reason=admin_request["reason"])
    return JsonResponse(
        {"ok": True, "accepted": True, "executed": False, "action": action,
         "request_id": command["request_id"]},
        status=202,
    )


@csrf_exempt
@require_http_methods(["POST"])
def api_engine_manual_mode(request):
    """Roadmap 2.5C: requires playout.manual_mode (schedule-restricted
    for non-staff/superuser). dashboard.html's manualModeBtn is shown in
    both console modes -- Remote Host holds this capability."""
    result = authorize(request.user, "playout.manual_mode")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="playout.manual_mode")

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    active = body.get("active")
    if not isinstance(active, bool):
        return JsonResponse({"error": "active must be a boolean"}, status=400)

    error_response = _enqueue_engine_command_response(
        {"command": "set_manual_mode", "active": active}
    )
    if error_response is not None:
        return error_response
    return JsonResponse({"ok": True})


ENGINE_STATE_PATH = Path("/run/isadoraair/engine_state.json")
# Roadmap 2.17A: the Remote Mic gate is checked against engine state no older
# than the Console's own staleness threshold (api_engine_status).
REMOTE_DJ_GATE_STATE_MAX_AGE_SECONDS = 10


def _read_fresh_engine_state(max_age_seconds):
    """The raw engine_state.json (server-side only), or None when it is
    missing, unreadable or older than ``max_age_seconds``."""
    try:
        state = json.loads(ENGINE_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    timestamp = state.get("timestamp")
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        return None
    if time_mod.time() - timestamp > max_age_seconds:
        return None
    return state
REMOTE_DJ_OWNER_NAME_MAX = 64
# Who may see WHO holds the Remote DJ connection: anyone who may connect as,
# or gate, the Remote DJ (staff/superuser via authorize()'s own bypass).
REMOTE_DJ_IDENTITY_CAPABILITIES = ("remote_dj.connect", "remote_dj.mic_gate")


def _can_view_remote_dj_identity(user):
    from authz.evaluator import SCHEDULE_POLICY_IGNORE

    for slug in REMOTE_DJ_IDENTITY_CAPABILITIES:
        try:
            if authorize(user, slug, schedule_policy=SCHEDULE_POLICY_IGNORE):
                return True
        except ValueError:
            continue
    return False


def _can_use_remote_dj_admin(user):
    from authz.evaluator import SCHEDULE_POLICY_IGNORE
    from library.services.remote_dj_admin_identity import ADMIN_CAPABILITIES

    for slug in ADMIN_CAPABILITIES:
        try:
            if authorize(user, slug, schedule_policy=SCHEDULE_POLICY_IGNORE):
                return True
        except ValueError:
            continue
    return False


def _public_remote_dj_owner(raw_owner, viewer):
    """Roadmap 2.23 Phase 1B -- the display-safe view of the engine's active
    Remote DJ owner (engine.PlaybackEngine._remote_dj_owner_state).

    Never returns the raw user id or attempt id in this block.
    ``browser_key`` is a digest of the owning connection attempt that lets the
    owning browser recognise its own connection. It is a PRESENTATION aid,
    not a secret and not an authority: the legacy r0116
    ``remote_dj_connection`` diagnostics still carry the raw attempt id to
    every status reader (who could therefore compute it), and no server
    component accepts it. ``identity`` is "unavailable" when the
    owner cannot be established (no user id, or the account no longer
    exists) -- the page then shows a generic connected state rather than
    inventing a name.
    """
    if not isinstance(raw_owner, dict):
        return None
    from library.services import remote_dj_gate_identity as gate_identity

    attempt_id = raw_owner.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id:
        return None
    if not _can_view_remote_dj_identity(viewer):
        return None
    owner = None
    user_id = raw_owner.get("user_id")
    if isinstance(user_id, int) and user_id > 0:
        owner = get_user_model().objects.filter(pk=user_id).first()
    display_name = None
    if owner is not None:
        display_name = (owner.get_full_name().strip() or owner.get_username())[:REMOTE_DJ_OWNER_NAME_MAX]
    is_current_user = owner is not None and owner.pk == viewer.pk
    public = {
        "identity": "known" if display_name else "unavailable",
        "display_name": display_name,
        "is_current_user": is_current_user,
        "browser_key": hashlib.sha256(attempt_id.encode("utf-8")).hexdigest()[:32],
    }
    generation = raw_owner.get("gate_generation")
    if (isinstance(generation, int) and not isinstance(generation, bool)
            and 0 < generation <= gate_identity.MAX_GENERATION):
        public["gate_generation"] = generation
    # Roadmap 2.17A: whether the station has latched this session's mic off,
    # and why the engine last forced it off (no identities).
    if raw_owner.get("emergency_mute") is True:
        public["emergency_mute"] = True
    forced = raw_owner.get("gate_forced")
    if isinstance(forced, dict) and forced.get("reason") in ("mic_permission", "authorization_unverifiable",
                                                              "emergency_mute"):
        public["gate_forced"] = forced["reason"]
    # Roadmap 2.17A: the engine's outcome for the owner's newest Remote Mic
    # command (sequence, requested state, applied/refused reason), shown only
    # to the owning account so its browser can report a refusal truthfully.
    gate_result = raw_owner.get("gate_result")
    if is_current_user and isinstance(gate_result, dict):
        sequence, active, outcome = (
            gate_result.get("sequence"), gate_result.get("active"), gate_result.get("outcome"))
        if (isinstance(sequence, int) and not isinstance(sequence, bool) and sequence > 0
                and isinstance(active, bool) and isinstance(outcome, str) and len(outcome) <= 64):
            public["gate_result"] = {"sequence": sequence, "active": active, "outcome": outcome}
    return public


@require_http_methods(["GET"])
def api_engine_status(request):
    state_path = ENGINE_STATE_PATH
    unavailable = {"version": 1, "available": False, "reason": "engine_unavailable", "active": None, "recent": []}
    if not state_path.is_file():
        return JsonResponse({"transport": "OFFLINE", "decks": {"A": None, "B": None}, "queue": [], "fx_fires": [],
                             "fade_to_stop": unavailable})
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        stale = time_mod.time() - data.get("timestamp", 0) > 10
        if stale:
            data["transport"] = "STALE"
        if stale or "fade_to_stop" not in data:
            data["fade_to_stop"] = unavailable
        if not stale and data["fade_to_stop"] is not unavailable:
            from authz.evaluator import authorize_many
            from library.services.fade_to_stop_identity import capabilities

            # Advisory only: these flags enable Console controls. The API and
            # the engine re-authorize every command. One fresh evaluation per
            # poll shares the authorization facts across both scopes.
            scopes = {"studio": capabilities(None), "remote_dj": capabilities(True)}
            try:
                results = authorize_many(
                    request.user, [cap for caps in scopes.values() for cap in caps], bypass_cache=True,
                )
            except ValueError:
                results = {}
            data["fade_to_stop_authority"] = {
                scope: all(bool(results.get(cap)) for cap in caps) for scope, caps in scopes.items()
            }
        # The raw owner block never leaves the server. A stale state file
        # can't prove the session is still active, so no identity then.
        # remote_dj_owner_supported tells the page whether this engine
        # publishes ownership at all (an older engine doesn't), so it can
        # keep r0116 behaviour there instead of locking out the real owner.
        data["remote_dj_owner_supported"] = "remote_dj_owner" in data
        raw_owner = data.pop("remote_dj_owner", None)
        admin_result = data.pop("remote_dj_admin_result", None)
        if isinstance(admin_result, dict) and _can_use_remote_dj_admin(request.user):
            data["remote_dj_admin_result"] = {
                key: admin_result.get(key) for key in ("request_id", "action", "outcome")}
        data["remote_dj_owner"] = (
            None if stale or not data.get("remote_dj_connected")
            else _public_remote_dj_owner(raw_owner, request.user)
        )
        return JsonResponse(data)
    except Exception:
        return JsonResponse({"transport": "ERROR", "decks": {"A": None, "B": None}, "queue": [], "fx_fires": [],
                             "fade_to_stop": unavailable})


@require_http_methods(["GET"])
def api_engine_log_items(request, pk):
    """Read-only: the ACTIVE log's items, for the Console / Remote DJ
    "Show played items" display. The engine's live ``queue`` stays the
    only authority for what is upcoming (and for what may be reordered);
    this only supplies the already-aired / on-deck rows the queue no
    longer carries, with ``played_at`` as the evidence an item aired.

    Lives under /api/engine/status/ so every account that may read the
    status feed may read this, with no access-map change; served only for
    the log the (fresh) engine state names as active, so it cannot be used
    to browse other hours.
    """
    state = _read_fresh_engine_state(REMOTE_DJ_GATE_STATE_MAX_AGE_SECONDS)
    if state is None or state.get("log_id") != pk:
        return JsonResponse({"error": "Not the active log"}, status=404)
    items = (
        LogItem.objects.filter(playlist_log_id=pk)
        .select_related("track", "track__artist", "track__category__kind", "category__kind")
        .order_by("position")
    )
    rows = []
    for item in items:
        track = item.track
        category = (track.category if track is not None else None) or item.category
        rows.append({
            "item_id": item.id,
            "position": item.position,
            "track_id": item.track_id,
            "title": track.title if track else item.track_title,
            "artist": ((track.artist.name if track.artist else "") if track else item.track_artist),
            "duration": (track.duration_seconds or 0) if track else 0,
            "category": category.code if category else "",
            "fill_color": category.kind.fill_color if category else None,
            "is_dedication_announcement": bool(item.category and item.category.code == "Dedications"),
            "rotation_weight": track.rotation_weight if track else None,
            "new_music": item.new_music_preference,
            "intro_until_seconds": track.intro_until_seconds if track else None,
            "played_at": item.played_at.timestamp() if item.played_at else None,
        })
    return JsonResponse({"log_id": pk, "items": rows})


@require_http_methods(["GET"])
def api_engine_levels(request):
    """Serves the pre-processor VU meter payload written by the engine's
    output_level bus handler (see engine.py::LEVELS_PATH). Polled from
    the dashboard at ~100ms cadence; the engine emits every 50ms, so
    the client will typically see fresh values on every poll. Returns
    an empty {} if the file doesn't exist yet or is currently mid-write
    (JSON parse error caught -- next poll retries)."""
    levels_path = Path("/run/isadoraair/levels.json")
    try:
        return JsonResponse(json.loads(levels_path.read_text(encoding="utf-8")))
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        return JsonResponse({})


@ensure_csrf_cookie
def remote_dj_page(request):
    """Remote-DJ-facing console: renders dashboard.html in `remote_dj`
    mode, which hides the operator-only controls (Studio Mic PTT, Line In,
    per-track edit links, waveform click-seek; deck eject/pause render only
    for playout.control holders -- roadmap 2.23 D10, see
    _console_capabilities) and
    slims Deck B on mobile portrait, but keeps search-to-add, Play
    Now, drag-to-reorder queue, and force-next buttons available
    (same as the full console) -- a remote DJ is trusted to queue,
    reorder, and jump ahead in their own show.

    Roadmap 2.5C: gated on the remote_dj.connect CAPABILITY (was: the
    literal `remote_dj` group). Deliberately schedule_policy="ignore" --
    this is page reachability, not the privileged operation itself (see
    authz.evaluator's "safe activation" docstring section): a Remote
    Host should be able to see their own console/status at any time,
    including outside their scheduled window, so they can watch their
    upcoming show approach. The actual privileged action -- minting a
    connect token -- is gated with the real schedule policy in
    api_remote_dj_token, which is where an outside-window Remote Host
    actually gets turned away with a specific reason."""
    from authz.evaluator import SCHEDULE_POLICY_IGNORE
    from library.models import AnalysisConfig, FXCart, Playlist
    from hardware.models import AudioPipeline
    result = authorize(request.user, "remote_dj.connect", schedule_policy=SCHEDULE_POLICY_IGNORE)
    if not result:
        return render(request, "library/remote_dj_unauthorized.html")
    return render(request, "library/dashboard.html", {
        "playlists": Playlist.objects.all().order_by("name"),
        "analysis_config": AnalysisConfig.load(),
        "vu_min_db": AudioPipeline.load().vu_meter_min_db,
        "mode": "remote_dj",
        "fx_carts": FXCart.objects.filter(enabled=True).order_by("sort_order", "name"),
        "console_caps": _console_capabilities(request.user),
        # 2.1-B Release D corrections (D7): the shared Aircheck cassette, only for an account holding
        # aircheck.control with the Aircheck status and command routes reachable (never every Remote DJ).
        "show_manual_aircheck": _show_manual_aircheck(request.user),
    })


FX_CART_UPLOAD_DIR = Path("/srv/isadoraair/carts")


def _can_edit_voicetracks(user):
    """Roadmap 2.5C: requires voicetrack.record (staff/superuser bypass
    unconditionally, per authorize()'s own compatibility rule; Contributor
    is library-management, not on-air, so doesn't hold it). Not schedule-
    restricted -- a host may prepare voice tracks any time, not only
    during their show (was: staff/superuser or literal `remote_dj` group
    membership; unchanged effective behavior, now capability-based)."""
    return bool(authorize(user, "voicetrack.record"))


@ensure_csrf_cookie
def voicetracks_page(request):
    """All-voicetracks index. Same access as VT recording (staff or
    remote_dj); Contributor gets redirected by the group middleware
    before reaching here since /voicetracks/ isn't in their access
    prefixes."""
    from library.models import VoiceTrack
    if not _can_edit_voicetracks(request.user):
        return HttpResponseForbidden("Voice-track management requires staff or remote_dj.")

    qs = (
        VoiceTrack.objects
        .select_related("track", "track__artist", "recorded_by")
        .order_by("-recorded_at")
    )

    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(track__title__icontains=q) |
            Q(track__artist__name__icontains=q)
        )
    position = request.GET.get("position", "")
    if position in ("intro", "outro"):
        qs = qs.filter(position=position)

    paginator = Paginator(qs, 100)
    page = paginator.get_page(request.GET.get("page"))
    return render(request, "library/voicetracks.html", {
        "voicetracks": page,
        "q": q,
        "position_filter": position,
        "total_count": paginator.count,
    })


@require_http_methods(["GET"])
def api_voicetrack_audio(request, pk):
    """Read-only preview of a VoiceTrack's CURRENT audio (what airs). Streams
    through Django so the access check is enforced. 2.22B: a VoiceTrack bound
    to an iPortal take streams that immutable ProductionMedia through the
    Phase-A safe open; a legacy VoiceTrack streams its legacy file as before.
    Recording, editing, saving and removal live in the shared iPortal
    recorder (/voicetracks/studio/) -- the destructive pre-Phase-B upload /
    save-edited / delete endpoints are retired.

    r0108: pages link here as ``?take=<VoiceTrack.preview_take>`` (the bound
    take's identity), so a rebinding changes the URL and a browser can never
    replay an earlier take under it. A request naming a take that is no longer
    this row's -- a page rendered before a re-record, restored from the
    back/forward cache -- is redirected to the current one, AFTER the access
    check: the parameter only ever selects among this row's own current
    audio, never an arbitrary take. Without ``take`` the current audio is
    served as before. Never cached by the browser (the logical URL is
    mutable)."""
    from django.http import FileResponse, HttpResponseRedirect
    from library.models import VoiceTrack
    from production.recorder.views import _stream_media
    from production.services import media_io

    if not _can_edit_voicetracks(request.user):
        return HttpResponseForbidden("Not authorized.")

    vt = get_object_or_404(VoiceTrack.objects.select_related("media"), pk=pk)
    requested = request.GET.get("take")
    if requested is not None and requested != vt.preview_take:
        response = HttpResponseRedirect(vt.preview_url)
        response["Cache-Control"] = "private, no-store"
        return response
    audio = vt.playable_audio()
    if audio is None:
        return HttpResponseNotFound("Voice-track audio missing.")
    if audio.origin == "production_media":
        try:
            return _stream_media(request, media_io.open_media(vt.media, require_valid=True))
        except Exception:  # noqa: BLE001 -- purged/inconsistent: nothing to preview
            return HttpResponseNotFound("Voice-track audio missing.")
    response = FileResponse(open(audio.path, "rb"), content_type="audio/wav")
    response["Cache-Control"] = "private, no-store"
    return response


@csrf_exempt
@require_http_methods(["POST"])
def api_fx_cart_upload(request):
    """Accept a single audio file, save it under FX_CART_UPLOAD_DIR
    with a filesystem-safe name, and return the absolute path so the
    admin form's drag-drop widget can drop it into FXCart.filepath.

    Staff/superuser only -- placing files anywhere on the filesystem
    is not something Contributor or remote_dj should be able to do.
    Multiple uploads with the same name auto-suffix (' (1)', ' (2)',
    ...) same as the /library/import/ pattern -- friendlier than
    overwriting a cart that's already in rotation.

    Format check is extension-only (no magic-byte sniff) since the
    server has to trust its own admin-authorized uploaders anyway,
    and mutagen at FXCart.save() time is the real validity gate for
    'will this play' (bad files fail duration_seconds population and
    show a ⚠ badge in the list view).
    """
    from library.management.commands.import_songs import SUPPORTED_EXT
    if not (request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser)):
        return HttpResponseForbidden("Admin only.")
    f = request.FILES.get("file")
    if f is None:
        return JsonResponse({"error": "No file uploaded"}, status=400)

    from django.utils.text import get_valid_filename
    original = get_valid_filename(f.name) or "cart.audio"
    ext = Path(original).suffix.lower()
    if ext not in SUPPORTED_EXT:
        return JsonResponse({
            "error": f"Unsupported extension {ext!r}. Allowed: {sorted(SUPPORTED_EXT)}",
        }, status=400)

    FX_CART_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    dest = FX_CART_UPLOAD_DIR / original
    if dest.exists():
        stem = Path(original).stem
        n = 1
        while True:
            dest = FX_CART_UPLOAD_DIR / f"{stem} ({n}){ext}"
            if not dest.exists():
                break
            n += 1

    with open(dest, "wb") as out:
        for chunk in f.chunks():
            out.write(chunk)

    return JsonResponse({
        "ok": True,
        "filepath": str(dest),
        "filename": dest.name,
        "size_bytes": dest.stat().st_size,
    })


@csrf_exempt
@require_http_methods(["POST"])
def api_fx_fire(request):
    """Fires an FXCart into the on-air mix.

    Roadmap 2.5C: requires fx.fire (schedule-restricted for non-staff/
    superuser). Was: reachable by anyone whose group granted /api/fx/
    with no other check (staff/superuser via bypass, remote_dj via
    GroupAccess; Contributor never reached it because it lacked the
    dashboard/remote-dj prefixes already).

    Retrigger / polyphony / access are enforced engine-side (single source
    of truth). This view just relays cart_id via the engine command file --
    an engine restart would drop any in-flight fires the same way it drops
    everything else, which is acceptable for one-shot audio."""
    result = authorize(request.user, "fx.fire")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="fx.fire")

    from library.models import FXCart
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    cart_id = body.get("cart_id")
    if not cart_id:
        return JsonResponse({"error": "cart_id required"}, status=400)
    cart = FXCart.objects.filter(id=cart_id, enabled=True).only(
        "id", "duration_seconds", "retrigger_mode", "filepath"
    ).first()
    if cart is None:
        return JsonResponse({"error": "cart not found or disabled"}, status=404)
    # A cart in "stop" mode may be playing: the click that ends it must get through. The engine refuses a new start itself.
    if cart.retrigger_mode != "stop" and media_holds.is_held_file(cart.filepath):
        return _held_response()

    error_response = _enqueue_engine_command_response(
        {"command": "fx_fire", "cart_id": int(cart_id)}
    )
    if error_response is not None:
        return error_response
    return JsonResponse({
        "ok": True,
        "cart_id": cart_id,
        "duration_seconds": cart.duration_seconds,
        "retrigger_mode": cart.retrigger_mode,
    })


@require_http_methods(["POST"])
def api_remote_dj_token(request):
    """Mints a short-lived signaling token for the Remote DJ over WebRTC
    feature. The token only needs to survive the signaling websocket's
    handshake (validated with the same max_age on the other end) -- the
    open socket itself is the session after that, not the token.

    Roadmap 2.5C: requires remote_dj.connect (was: the literal `remote_dj`
    group). Schedule-restricted -- when ScheduleAccessConfig.
    scheduled_enforcement_enabled is ON, this ALSO requires the caller's
    current station-local time to fall inside an active TalentAssignment's
    effective window; when OFF, capability possession alone is sufficient
    (compatibility policy for stations that haven't configured
    TalentAssignments yet -- see docs/AUTHORIZATION.md's "Safe
    activation" section). The denial reason (result.reason) is
    deliberately generic/operator-facing text, not raw internal state --
    see forbidden_response and AuthzResult.reason's own construction;
    nothing here exposes signing keys, other users' schedules, or
    anything beyond what this account itself needs to understand why it
    was refused.

    Roadmap 2.17A: the response also carries ``control_key``, the attempt's
    Remote Mic control credential (remote_dj_gate_identity). Only this
    response ever contains it -- never a log line, status or event -- and the
    browser keeps it in page memory for that one attempt. No longer
    csrf_exempt: the Console already sends X-CSRFToken here."""
    from library.services.remote_dj_gate_identity import control_key_for

    result = authorize(request.user, "remote_dj.connect")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="remote_dj.connect")

    from library.models import RemoteDJConfig

    try:
        ice_servers = browser_ice_servers(RemoteDJConfig.load().stun_server)
    except ValueError as exc:
        print(f"  Remote DJ token refused: invalid configured STUN server ({exc})")
        return JsonResponse(
            {"error": "Remote DJ STUN configuration is invalid"}, status=503
        )

    token, payload = mint_remote_dj_token(request.user.id)
    attempt_id = payload["attempt_id"]
    print(f"  Remote DJ token issued: attempt={attempt_id} user_id={request.user.id}")
    return JsonResponse({
        "token": token,
        "attempt_id": attempt_id,
        "control_key": control_key_for(request.user.id, attempt_id),
        "ice_servers": ice_servers,
    })


# Roadmap 2.17 Package B -- automatic fresh-session reconnect policy.
#
# A browser whose ESTABLISHED Remote DJ session ended without the operator
# asking for it may start a NEW session only after this endpoint says
# "retry", and must ask again before every attempt (so an Admin switch-off,
# a revocation, a Kick, another owner or a quarantined slot stops a sequence
# already in progress). Decisions:
#   "retry"  every condition holds now: start ONE new attempt;
#   "wait"   not decidable yet (old session still finalizing, its native
#            cleanup still running, or engine status momentarily unavailable):
#            ask again later, without consuming an attempt;
#   "stop"   never retry this sequence (manual Connect stays available,
#            subject to the normal admission checks).
# Anything the browser cannot read as "retry" -- an error, a timeout, a
# malformed answer -- must be treated as not authorized (fail closed). This
# endpoint authorizes nothing by itself: the new attempt still needs a fresh
# token (api_remote_dj_token: capability + schedule) and normal admission.
REMOTE_DJ_RECONNECT_MAX_ATTEMPT_IDS = 4      # the lost attempt + at most 3 replacements
REMOTE_DJ_RECONNECT_STOP_END_REASONS = frozenset({"kicked", "authorization_revoked", "engine_shutdown"})
REMOTE_DJ_RECONNECT_RETRYABLE_END_REASONS = frozenset({"signaling_closed", "peer_closed", "failed"})
REMOTE_DJ_RECONNECT_STOP_FAILURES = frozenset({"authorization_token"})


def _remote_dj_reconnect_decision(user, attempt_ids):
    from library.models import RemoteDJConfig
    from library.services.remote_dj_connection import ATTEMPT_ID_PATTERN

    if not attempt_ids or len(attempt_ids) > REMOTE_DJ_RECONNECT_MAX_ATTEMPT_IDS or not all(
            ATTEMPT_ID_PATTERN.fullmatch(a) for a in attempt_ids):
        return "stop", "invalid_request"
    if not authorize(user, "remote_dj.connect"):          # capability AND the real schedule policy
        return "stop", "not_authorized"
    config = RemoteDJConfig.load()
    if not config.enabled:
        return "stop", "remote_dj_disabled"
    if not config.auto_reconnect_enabled:
        return "stop", "auto_reconnect_disabled"
    state = _read_fresh_engine_state(REMOTE_DJ_GATE_STATE_MAX_AGE_SECONDS)
    if state is None:
        return "wait", "engine_status_unavailable"
    if not state.get("remote_dj_configured"):
        return "stop", "remote_dj_not_running"
    slot = state.get("remote_dj_slot")
    if slot == "quarantined":
        return "stop", "remote_dj_unavailable"
    if "remote_dj_slot" not in state:
        return "stop", "engine_unsupported"          # an engine that cannot report slot release
    last = state.get("remote_dj_connection")
    last = last if isinstance(last, dict) else {}
    ours = last.get("attempt_id") in attempt_ids
    if state.get("remote_dj_connected"):
        # Only the lost session itself still finalizing is worth waiting for;
        # anyone else's live session ends the sequence.
        if ours and last.get("status") in ("connecting", "connected", "reconnecting"):
            return "wait", "previous_session_finalizing"
        return "stop", "remote_dj_in_use"
    if not ours:
        # Another attempt (another browser or operator) or an engine restart
        # replaced the record of ours: the outcome is unknowable -> no retry.
        return "stop", "session_not_recognized"
    end_reason = last.get("end_reason")
    if end_reason in REMOTE_DJ_RECONNECT_STOP_END_REASONS:
        return "stop", end_reason
    if last.get("emergency_mute_at_end"):
        return "stop", "emergency_mute"
    failure = last.get("failure") if isinstance(last.get("failure"), dict) else {}
    if failure.get("class") in REMOTE_DJ_RECONNECT_STOP_FAILURES:
        return "stop", "not_authorized"
    if last.get("status") not in ("ended", "failed"):
        return "wait", "previous_session_finalizing"
    # end_reason None with status "failed": a replacement refused before any
    # session existed (e.g. busy while the old slot was still cleaning).
    if end_reason is not None and end_reason not in REMOTE_DJ_RECONNECT_RETRYABLE_END_REASONS:
        return "stop", "session_end_unclassified"      # any other stop is ambiguous -> never retry
    if slot == "cleaning":
        return "wait", "previous_session_cleanup"
    if slot != "available":
        return "wait", "slot_not_available"
    return "retry", "ok"


@require_http_methods(["GET"])
def api_remote_dj_reconnect_policy(request):
    """Fresh automatic-reconnect decision for this browser's lost Remote DJ
    attempt(s): ``?attempts=<lost>[,<replacement>...]`` (at most 4). Returns
    ``{"decision": "retry"|"wait"|"stop", "reason": <code>}`` and never any
    token, key, SDP, address or other user's identity. See the comment above
    _remote_dj_reconnect_decision for the contract."""
    raw = request.GET.get("attempts", "")
    attempt_ids = [part for part in raw.split(",") if part][:REMOTE_DJ_RECONNECT_MAX_ATTEMPT_IDS + 1]
    decision, reason = _remote_dj_reconnect_decision(request.user, attempt_ids)
    response = JsonResponse({"decision": decision, "reason": reason})
    response["Cache-Control"] = "no-store"
    return response


@require_http_methods(["GET"])
def api_waveform(request, track_id):
    """The Track's waveform cache for display. Any readable cache is shown (a legacy one too), but
    its marker fields are never authoritative: ``cue_in_seconds``/``next_start``/``markers`` are the
    Track's current markers from the database, and ``trust`` says whether the waveform is verified
    for the current audio (r0123 Package B). The source witness (path, inode) is not exposed.
    ``album`` is the Track's library album title for the Console's Up Next card, sent with the
    error responses too: a Track without a waveform still has an album."""
    from django.conf import settings as django_settings

    from library.services import cue_markers, waveform_cache
    track = get_object_or_404(Track.objects.select_related("album"), pk=track_id)
    album = track.album.title if track.album else ""
    wave_dir = Path(getattr(django_settings, "WAVEFORMS_DIR", "/srv/isadoraair/waveforms"))
    wave_file = wave_dir / f"{track_id}.json"

    if not wave_file.is_file():
        return JsonResponse({"error": "Waveform not found", "album": album}, status=404)

    try:
        data = json.loads(wave_file.read_text(encoding="utf-8"))
    except Exception:
        return JsonResponse({"error": "Failed to read waveform", "album": album}, status=500)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Failed to read waveform", "album": album}, status=500)

    data.pop("source", None)
    verdict = waveform_cache.validate(track, wave_file)
    current_revision = waveform_cache.measured_revision_of(verdict)
    row = cue_markers.snapshot(track.pk)
    data.update({
        "album": album,
        "cue_in_seconds": track.cue_in_seconds, "next_start": track.next_start_seconds,
        "markers": {name: getattr(track, name) for name in cue_markers.MARKERS},
        "marker_revision": track.cue_marker_revision,
        "trust": {"status": verdict.status, "reason": verdict.reason, "trusted": verdict.trusted,
                  "range_verified": verdict.range_verified, "markers_current": verdict.markers_current, "audio_revision": current_revision},
        "cue_marker_review": cue_markers.review(row, current_revision) if row else {},
    })
    return JsonResponse(data)


@require_http_methods(["GET"])
def api_album_art(request, track_id):
    from library.services.album_art import resolve_album_art

    track = get_object_or_404(
        Track.objects.select_related("artist", "album", "category", "category__kind"), pk=track_id
    )
    result = resolve_album_art(track)
    return JsonResponse(result)


@ensure_csrf_cookie
def library_import_page(request):
    from library.models import UploadConfig

    categories = Category.objects.select_related("kind").order_by("kind__sort_order", "name")
    upload_cfg = UploadConfig.load()
    return render(request, "library/import.html", {
        "categories": categories,
        "max_batch_size_mb": upload_cfg.max_batch_size_mb,
        "can_view_upload_history": _reports_permission_check(request) is None,
    })


def _unique_destination(dest_dir, filename):
    """If dest_dir/filename already exists, auto-suffix (song.mp3 ->
    song (1).mp3, song (2).mp3, ...) rather than overwriting real content
    or rejecting the upload outright -- friendliest default for a live
    broadcast library."""
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    n = 1
    while True:
        candidate = dest_dir / f"{stem} ({n}){suffix}"
        if not candidate.exists():
            return candidate
        n += 1


@require_http_methods(["POST"])
def api_library_upload(request):
    from django.conf import settings as django_settings
    from django.utils.text import get_valid_filename

    from library.management.commands.import_songs import SUPPORTED_EXT, parse_tags
    from library.middleware import user_is_contributor
    from library.models import UploadConfig

    # Roadmap 2.5E: this endpoint previously had no capability check at
    # all -- Contributor's category-auto-pin rule below is a RESOURCE
    # restriction (which category), not an authority check (whether the
    # caller may upload in the first place). Contributor and Station
    # Administrator already hold library.upload (authz.0002/0007), so
    # this changes nothing for either; it closes the gap for any future
    # Group whose GroupAccess happens to reach this URL without also
    # being deliberately granted upload authority.
    result = authorize(request.user, "library.upload")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.upload")

    is_contributor = user_is_contributor(request.user)

    if is_contributor:
        # Contributors' category is always their username-matched
        # category, regardless of what the client posts. This is BOTH
        # a UX shortcut (the /library/import/ page auto-fills the
        # dropdown for them, so no user action needed) AND a security
        # enforcement (a Contributor can't drop tracks into someone
        # else's category by tampering with the form). Case-insensitive
        # match on Category.code, per the design decision -- the
        # Category must exist ahead of time (the operator creates it
        # when adding the Contributor to the group; there's no auto-
        # creation), and its code must equal the Contributor's
        # lowercased username.
        target_username = (request.user.username or "").lower()
        category = Category.objects.filter(code__iexact=target_username).first()
        if category is None:
            return JsonResponse({
                "error": f"No category is configured for your account. "
                         f"Ask the station operator to create a Category "
                         f"with code '{target_username}'.",
            }, status=403)
    else:
        category_id = request.POST.get("category_id")
        if not category_id:
            return JsonResponse({"error": "category_id required"}, status=400)
        category = get_object_or_404(Category, pk=category_id)

    uploaded_files = request.FILES.getlist("files")
    if not uploaded_files:
        return JsonResponse({"error": "No files uploaded"}, status=400)

    # Media Upload History (r0189): the page lists every selected file first and names each file of a batch by its
    # place in that list. A request without that (an older open page, a script) is its own upload of just these files.
    try:
        session, positions = _upload_entries(request, uploaded_files)
    except upload_history.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    upload_history.activity(session)

    # Checked before any file is written to disk -- all files in one
    # drag-and-drop/browse action count as a single batch, not per-track
    # (nginx's own client_max_body_size ceiling works the same way; this
    # is a separate, admin-configurable limit underneath it).
    upload_cfg = UploadConfig.load()
    max_batch_bytes = upload_cfg.max_batch_size_mb * 1024 * 1024
    total_bytes = sum(f.size for f in uploaded_files)
    if total_bytes > max_batch_bytes:
        too_large = (f"Batch too large: {total_bytes / (1024 * 1024):.1f}MB "
                     f"exceeds the {upload_cfg.max_batch_size_mb}MB limit "
                     f"(Config > Upload Configuration in admin).")
        upload_history.fail_unsent(session, positions, UploadItem.Result.FAILED, too_large)
        upload_history.settle(session)
        return JsonResponse({"error": too_large}, status=413)

    library_root = Path(getattr(django_settings, "LIBRARY_ROOT", "/srv/isadoraair/music"))
    dest_dir = library_root / category.code
    dest_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for position, uploaded in zip(positions, uploaded_files):
        written = []
        try:
            # One transaction per file: the Track and its history entry exist together or not at all, and a repeated
            # request waits for the first one and then finds its answer.
            with transaction.atomic():
                item = upload_history.lock_item(session, position, uploaded.name)
                results.append(_import_upload(request, uploaded, item, category, dest_dir, written))
        except upload_history.Refused as exc:
            results.append({"filename": uploaded.name, "ok": False, "error": str(exc)})
        except Exception as exc:                 # one file's fault neither ends the batch nor loses its record
            logger.exception("Upload of %r failed", uploaded.name)
            for path in written:
                if not Track.objects.filter(filepath=str(path)).exists():
                    path.unlink(missing_ok=True)
            message = f"Import failed: {type(exc).__name__}"
            upload_history.fail_unsent(session, [position], UploadItem.Result.FAILED, message)
            results.append({"filename": uploaded.name, "ok": False, "error": message})
    upload_history.settle(session)

    fresh = [result for result in results if not result.pop("repeated", False)]
    if any(result.get("ok") for result in fresh):
        from library.services import analysis_jobs
        analysis_jobs.wake()
    if is_contributor and fresh:
        _notify_contributor_upload(request.user, category, fresh)

    return JsonResponse({"results": results, "upload_session": str(session.key)})


def _upload_entries(request, uploaded_files):
    """(session, place of each file in its list)."""
    key = request.POST.get("upload_session")
    if not key:
        session = upload_history.register(request.user, [(f.name, f.size) for f in uploaded_files])
        return session, list(range(len(uploaded_files)))
    session = upload_history.session_of(key, request.user)
    try:
        positions = [int(value) for value in request.POST.getlist("positions")]
    except ValueError:
        positions = []
    if len(positions) != len(uploaded_files) or len(set(positions)) != len(positions) or any(p < 0 for p in positions):
        raise upload_history.Refused("The files do not match the list this upload was started with.", 409)
    return session, positions


def _import_upload(request, uploaded, item, category, dest_dir, written):
    """Import one file and record what came of it. ``written`` receives the file this creates, so that a failure after
    it can take it away again. The result is what the upload page is told."""
    from django.utils.text import get_valid_filename

    from library.management.commands.import_songs import SUPPORTED_EXT, parse_tags

    if item.result == UploadItem.Result.IMPORTED:            # this file was already taken from an earlier request
        return {"filename": uploaded.name, "ok": True, "track_id": item.track_id, "title": item.title,
                "artist": item.artist_name, "saved_as": "", "analyzed": False, "repeated": True}

    def refused(result, message):
        upload_history.not_imported(item, result, message)
        return {"filename": uploaded.name, "ok": False, "error": message}

    # get_valid_filename strips path separators and anything else
    # unsafe for a filesystem name -- the client-supplied name is
    # untrusted input, this is the only thing standing between it and
    # a path-traversal attempt.
    safe_name = get_valid_filename(uploaded.name)
    ext = Path(safe_name).suffix.lower()
    if ext not in SUPPORTED_EXT:
        return refused(UploadItem.Result.REJECTED, f"Unsupported file type: {ext or '(none)'}")

    digest, size = hashlib.sha256(), 0
    try:
        while True:
            dest_path = _unique_destination(dest_dir, safe_name)
            try:
                f = open(dest_path, "xb")        # another upload of the same name may have taken it just now
            except FileExistsError:
                continue
            written.append(dest_path)
            with f:
                for chunk in uploaded.chunks():
                    digest.update(chunk)
                    size += len(chunk)
                    f.write(chunk)
            break
    except OSError as exc:
        for path in written:
            path.unlink(missing_ok=True)
        return refused(UploadItem.Result.FAILED, f"Failed to write file: {exc}")

    tags, info = parse_tags(dest_path)

    def clean(val):
        return val.replace("\x00", "").strip() if val else val

    # Fallback metadata comes from the ORIGINAL client filename
    # (uploaded.name), not dest_path.stem -- dest_path went through
    # get_valid_filename() for on-disk safety, which replaces
    # spaces with underscores; using it as a metadata fallback
    # would land literal underscores in the DB (e.g.
    # "Pink_Floyd_-_Time" instead of "Pink Floyd" / "Time"). The
    # saved file's actual name is unaffected either way -- this
    # only changes what fills the title/artist fields when tags
    # are missing.
    title, artist_name = resolve_fallback_metadata(
        Path(uploaded.name).stem, clean(tags.get("title")), clean(tags.get("artist")),
    )
    album_title = clean(tags.get("album")) or ""
    album_artist_name = clean(tags.get("album_artist")) or ""
    genre_name = clean(tags.get("genre")) or ""

    artist_obj, _ = Artist.get_or_create_ci(artist_name)

    album_obj = None
    if album_title:
        album_obj, _ = Album.objects.get_or_create(
            title=album_title, album_artist=album_artist_name,
            defaults={"year": tags.get("year")},
        )

    genre_obj = None
    if genre_name:
        genre_obj, _ = Genre.objects.get_or_create(name=genre_name)

    sha256 = digest.hexdigest()
    duplicate_of, duplicate_source = upload_history.existing_copy(sha256, item)
    if duplicate_source is None and (namesake := _same_as_namesake(dest_dir / safe_name, dest_path, sha256, size)):
        duplicate_of, duplicate_source = namesake
    track = Track.objects.create(
        filepath=str(dest_path),
        filename=dest_path.name,
        format=ext.lstrip("."),
        title=title,
        artist=artist_obj,
        album=album_obj,
        genre=genre_obj,
        year=tags.get("year"),
        track_number=tags.get("track_number"),
        disc_number=tags.get("disc_number"),
        duration_seconds=info.get("duration_seconds"),
        sample_rate=info.get("sample_rate"),
        channels=info.get("channels"),
        bit_depth=info.get("bit_depth"),
        isrc=tags.get("isrc") or "",
        category=category,
        uploaded_by=request.user if request.user.is_authenticated else None,
    )
    upload_history.imported(item, track, sha256=sha256, size=size, duplicate_of=duplicate_of,
                            duplicate_source=duplicate_source)

    # Analysis (waveform + cue points, now a mono AND a stereo ffmpeg
    # decode pass per track) deliberately does NOT run inline here
    # anymore -- a big batch's cumulative analysis time was blowing
    # past gunicorn's default 30s worker timeout, killing the upload
    # request outright (files already written/tracks already created
    # survive since there's no wrapping transaction, but the response
    # never comes back and remaining files in the batch never get
    # processed). A freshly-created Track naturally has
    # next_start_seconds=None, which is exactly what the
    # isadoraair-analyze.timer's periodic `analyze_tracks` run (no
    # --force) already selects on -- no new flag or field needed; the
    # wake below only makes that pass start now.
    return {
        "filename": uploaded.name,
        "ok": True,
        "track_id": track.id,
        "title": track.title,
        "artist": artist_obj.name,
        "saved_as": dest_path.name,
        "analyzed": False,
    }


def _same_as_namesake(namesake, saved, sha256, size):
    """``(track_id, witness)`` of the file whose name this upload had to make way for, if the two hold the very same
    bytes, else None. Reads that one file, and only when the sizes agree."""
    from library.services import audio_identity

    if namesake == saved:
        return None
    witness = audio_identity.stat_source(namesake)
    try:
        if namesake.stat().st_size != size:
            return None
        with open(namesake, "rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != sha256:
                return None
    except OSError:
        return None
    track_id = Track.objects.filter(filepath=str(namesake)).values_list("pk", flat=True).first()
    return (track_id, witness) if track_id else None


@require_http_methods(["POST"])
def api_library_upload_session(request):
    """List every selected file before the first one is sent (r0189). Creates no Track and writes no file."""
    result = authorize(request.user, "library.upload")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.upload")
    try:
        data = json.loads(request.body or b"{}")
        files = [(str(entry["name"]), int(entry["size"]) if entry.get("size") is not None else None)
                 for entry in data["files"]]
        key = uuid.UUID(str(data["key"]))
        if not files or any(size is not None and not 0 <= size < 2 ** 62 for _, size in files):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "A list of files is required."}, status=400)
    try:
        session = upload_history.register(request.user, files, key=key)
    except upload_history.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    return JsonResponse({"upload_session": str(session.key)})


@require_http_methods(["POST"])
def api_library_upload_session_stop(request, key):
    """The page gave up: whatever has not arrived is recorded as not uploaded."""
    result = authorize(request.user, "library.upload")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.upload")
    try:
        session = upload_history.session_of(key, request.user)
        data = json.loads(request.body or b"{}")
        reason = str(data.get("reason") or "")
    except upload_history.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    except (ValueError, AttributeError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    return JsonResponse({"not_uploaded": upload_history.give_up(session, reason)})


def _notify_contributor_upload(user, category, results):
    """Email the station operator about a successful Contributor
    upload batch. Delivery is best-effort: an SMTP failure logs a
    console line and returns without raising -- an upload succeeding
    on disk + in the DB must not be walked back just because the
    notification email couldn't send. Uses the same notification-
    recipient list the /monitoring/ alerts use (NotificationConfig)
    so there's a single place to change the reviewing address."""
    from django.conf import settings
    from django.core.mail import send_mail
    from monitoring.models import NotificationConfig

    ok_results = [r for r in results if r.get("ok")]
    if not ok_results:
        return

    recipients = NotificationConfig.load().recipient_list()
    if not recipients:
        return

    subject = f"[IsadoraAir] {user.username} uploaded {len(ok_results)} track(s)"
    lines = [
        f"Contributor: {user.username}",
        f"Category:    {category.code} ({category.name})",
        f"Uploaded:    {len(ok_results)} track(s)",
        "",
        "Tracks:",
    ]
    for r in ok_results:
        lines.append(f"  - {r.get('artist','?')} — {r.get('title','?')}   [track id {r.get('track_id')}]")
    lines.append("")
    lines.append("These land with ready2air=False; review in the library and mark ready when approved.")

    try:
        send_mail(
            subject, "\n".join(lines),
            settings.DEFAULT_FROM_EMAIL, recipients,
            fail_silently=False,
        )
    except Exception as exc:
        print(f"  [notify] Contributor-upload email failed for {user.username}: {exc}")


@require_http_methods(["GET"])
def api_cd_detect(request):
    """Read whatever CD is in /dev/sr0 and try to identify it via
    MusicBrainz. Returns the disc info + editable album/track
    metadata for the frontend to render. A 404 means the tray is
    empty or unreadable; a 200 with mb_matched=False means the
    disc was read but MusicBrainz has no match (frontend falls
    back to manual entry). Never blocks the whipper subprocess --
    this is a read-only probe."""
    from library.cd_ripping import detect_disc, DiscNotFoundError
    from library.models import CDRipConfig
    try:
        return JsonResponse(detect_disc(CDRipConfig.load().device))
    except DiscNotFoundError as exc:
        return JsonResponse({"error": str(exc)}, status=404)
    except Exception as exc:
        # Log full traceback so we can see WHICH field the MB parser
        # tripped on -- the top-level `exc` message alone (e.g.
        # KeyError('name')) doesn't say where.
        import traceback
        traceback.print_exc()
        return JsonResponse(
            {"error": f"CD detect failed: {type(exc).__name__}: {exc}"},
            status=500,
        )


@require_http_methods(["POST"])
def api_cd_eject(request):
    """Open the CD tray. Idempotent -- calling it with the tray
    already open is a no-op success. Refuses if a rip is in flight
    so the operator can't yank the disc mid-rip."""
    from library.cd_ripping import eject
    from library.models import CDRipConfig, CDRipJob
    if CDRipJob.objects.filter(state__in=["pending", "running"]).exists():
        return JsonResponse(
            {"error": "A rip is in progress -- cancel it before ejecting."},
            status=409,
        )
    try:
        eject(CDRipConfig.load().device)
        return JsonResponse({"ok": True})
    except Exception as exc:
        return JsonResponse({"error": str(exc)}, status=500)


@require_http_methods(["POST"])
def api_cd_rip_start(request):
    """Kick off a rip. Body is JSON: {category_id, disc_id,
    mb_release_id (optional), album_meta}. Fails 409 if a rip is
    already running -- one drive, one at a time."""
    from library.cd_ripping import spawn_rip_child
    from library.models import CDRipJob
    if CDRipJob.objects.filter(state__in=["pending", "running"]).exists():
        return JsonResponse(
            {"error": "A rip is already in progress."},
            status=409,
        )
    try:
        body = json.loads(request.body.decode("utf-8"))
    except Exception:
        return JsonResponse({"error": "Invalid JSON body."}, status=400)
    category_id = body.get("category_id")
    if not category_id:
        return JsonResponse({"error": "category_id required"}, status=400)
    category = get_object_or_404(Category, pk=category_id)
    album_meta = body.get("album_meta") or {}
    tracks = album_meta.get("tracks") or []
    if not tracks:
        return JsonResponse({"error": "album_meta.tracks is empty"}, status=400)

    from library.models import CDRipConfig
    cd_cfg = CDRipConfig.load()
    staging_root = Path(cd_cfg.staging_root)
    staging_root.mkdir(parents=True, exist_ok=True)

    job = CDRipJob.objects.create(
        state="pending",
        disc_id=body.get("disc_id", ""),
        mb_release_id=body.get("mb_release_id", ""),
        device=body.get("device", cd_cfg.device),
        category=category,
        album_meta=album_meta,
        progress_total_tracks=len(tracks),
        status_message="Queued.",
    )
    job.staging_dir = str(staging_root / f"job-{job.id}")
    job.save(update_fields=["staging_dir"])
    upload_history.cd_rip_started(job, request.user)

    try:
        pid = spawn_rip_child(job.id)
    except Exception as exc:
        job.state = "error"
        job.error_message = f"Failed to spawn rip child: {exc}"
        job.finished_at = timezone.now()
        job.save()
        upload_history.cd_rip_ended(job.pk, "The rip could not be started.")
        return JsonResponse({"error": str(exc)}, status=500)

    return JsonResponse({"ok": True, "job_id": job.id, "pid": pid})


@require_http_methods(["GET"])
def api_cd_rip_status(request):
    """Return the current rip job (whichever is most recent, whether
    running or terminal), including progress + created track links.
    Returns 204 if no job has ever run so the frontend can render an
    idle state."""
    from library.models import CDRipJob
    job = CDRipJob.objects.order_by("-created_at").first()
    if job is None:
        return JsonResponse({"state": "idle"})
    payload = {
        "id": job.id,
        "state": job.state,
        "disc_id": job.disc_id,
        "category": {"id": job.category_id, "code": job.category.code},
        "album_title": (job.album_meta or {}).get("album_title", ""),
        "album_artist": (job.album_meta or {}).get("album_artist", ""),
        "progress_current_track": job.progress_current_track,
        "progress_total_tracks": job.progress_total_tracks,
        "status_message": job.status_message,
        "error_message": job.error_message,
        "created_track_ids": job.created_track_ids,
        "accurate_rip_matches": job.accurate_rip_matches,
        "created_at": job.created_at.isoformat(),
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }
    return JsonResponse(payload)


@require_http_methods(["POST"])
def api_cd_rip_cancel(request):
    """Cancel the currently-running rip by killing the whipper
    subprocess. Best-effort -- if whipper has moved on to
    post-processing, this may not stop cleanly."""
    from library.models import CDRipJob
    import os, signal
    job = CDRipJob.objects.filter(state__in=["pending", "running"]).first()
    if job is None:
        return JsonResponse({"ok": True, "message": "No active rip."})
    if job.whipper_pid:
        try:
            # Kill the whole process group (child was started with
            # start_new_session=True, so it has its own pgid).
            os.killpg(os.getpgid(job.whipper_pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception as exc:
            return JsonResponse({"error": f"Kill failed: {exc}"}, status=500)
    job.state = "cancelled"
    job.status_message = "Cancelled by operator."
    job.finished_at = timezone.now()
    job.save(update_fields=["state", "status_message", "finished_at"])
    upload_history.cd_rip_ended(job.pk, "Cancelled by operator.")
    return JsonResponse({"ok": True})


# Browser-native <audio> support varies by codec -- mp3/wav/ogg/m4a play
# in every modern browser, flac is now broadly supported too, but aiff,
# mp2, and alac may not play in some/most browsers even though the
# server serves them correctly (ALAC in particular has poor native
# browser support outside Safari, even though GStreamer's avdec_alac
# decodes it fine for real on-air playback -- confirmed live). Not
# something fixable without a much bigger on-the-fly transcoding
# feature, so this just serves the real file as-is.
_AUDIO_CONTENT_TYPES = {
    "mp3": "audio/mpeg",
    "mp2": "audio/mpeg",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "alac": "audio/mp4",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "aiff": "audio/aiff",
    "aif": "audio/aiff",
}


_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


def _open_track_source_file(track):
    """Open the authoritative Track source file or raise a path-safe 404.

    Playback and download must agree on what constitutes a usable source.
    Returning the already-open stream also avoids a validate-then-open race
    and lets FileResponse stream without loading the file into memory.
    """
    if not track.filepath:
        raise Http404("Track audio is unavailable.")

    fp = Path(track.filepath)
    source = None
    try:
        if not fp.is_file():
            raise Http404("Track audio is unavailable.")
        source = fp.open("rb")
        size = os.fstat(source.fileno()).st_size
    except Http404:
        raise
    except (OSError, ValueError):
        if source is not None:
            source.close()
        raise Http404("Track audio is unavailable.") from None
    return fp, source, size


def _leading_id3_size(source):
    """Some FLAC files in this library have a non-standard ID3v2 tag
    bolted onto the front (a common mistake from MP3-oriented tagging
    tools) -- a real FLAC file must start with the literal bytes "fLaC",
    no exceptions, so this breaks browsers' strict native FLAC decoders
    even though GStreamer's decodebin (confirmed live, same element
    engine.py uses for real on-air playback) and mutagen/ffprobe are all
    lenient enough to find the audio data anyway. Affects ~12,000 of the
    ~26,000 FLAC files in this library (confirmed via a real scan) --
    not an on-air problem, purely a browser-preview one, so this skips
    the bogus tag when SERVING the file rather than touching any real
    file on disk. Returns the number of bytes to skip (0 if the file
    already starts correctly)."""
    original_position = source.tell()
    try:
        source.seek(0)
        header = source.read(10)
    finally:
        source.seek(original_position)
    if header[:3] != b"ID3":
        return 0
    # ID3v2 size is "syncsafe": 4 bytes, each only using its low 7 bits.
    size = ((header[6] & 0x7F) << 21) | ((header[7] & 0x7F) << 14) | ((header[8] & 0x7F) << 7) | (header[9] & 0x7F)
    return 10 + size


@require_http_methods(["GET"])
def api_track_audio(request, pk):
    track = get_object_or_404(Track, pk=pk)
    try:
        _fp, source, real_size = _open_track_source_file(track)
    except Http404:
        # Preserve this endpoint's established missing-file response shape;
        # the dedicated download endpoint may use Django's ordinary 404.
        return JsonResponse({"error": "File not found on disk"}, status=404)

    content_type = _AUDIO_CONTENT_TYPES.get(track.format, "application/octet-stream")
    # Everything below is relative to this offset, not the real file --
    # 0 for the ~14,000 FLAC files (and every non-FLAC format) that don't
    # have the bogus leading tag.
    try:
        skip = _leading_id3_size(source) if track.format == "flac" else 0
    except (OSError, ValueError):
        source.close()
        return JsonResponse({"error": "File not found on disk"}, status=404)
    file_size = real_size - skip
    # Media review: the audition is of the file the page describes, or there is none. Checked on the open file, for each part.
    revision = request.GET.get("revision")
    if revision is not None:
        from library.services import audio_identity, media_review
        if revision != media_review.revision_token(audio_identity.stat_source_fd(source.fileno(), track.filepath)):
            source.close()
            return JsonResponse({"error": "The file changed since this page showed it."}, status=409)

    return _ranged_audio(request, source, skip, file_size, content_type)


def _ranged_audio(request, source, skip, file_size, content_type):
    """Answer with the open file from ``skip`` on, or the part of it the browser asked for. Closes it."""
    from django.http import HttpResponse

    # Django's own FileResponse does NOT implement HTTP Range support
    # (confirmed by reading django/http/response.py directly -- no Range
    # handling exists there) despite that being an easy assumption to
    # make. Without this, the browser's <audio> element can still play
    # from the start, but seeking/scrubbing doesn't work properly and
    # larger files take longer to become playable at all.
    range_match = _RANGE_RE.match(request.META.get("HTTP_RANGE", ""))
    if range_match:
        start_str, end_str = range_match.groups()
        start = int(start_str) if start_str else 0
        end = int(end_str) if end_str else file_size - 1
        end = min(end, file_size - 1)
        length = end - start + 1

        try:
            source.seek(skip + start)
            chunk = source.read(length)
        except (OSError, ValueError):
            return JsonResponse({"error": "File not found on disk"}, status=404)
        finally:
            source.close()

        response = HttpResponse(chunk, status=206, content_type=content_type)
        response["Content-Length"] = str(length)
        response["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        response["Accept-Ranges"] = "bytes"
        return response

    try:
        source.seek(skip)
    except (OSError, ValueError):
        source.close()
        return JsonResponse({"error": "File not found on disk"}, status=404)
    response = FileResponse(source, content_type=content_type)
    response["Content-Length"] = str(file_size)
    response["Accept-Ranges"] = "bytes"
    return response


@require_http_methods(["GET"])
def api_track_remediation_audio(request, pk, operation):
    """Listen to a prepared repair or replacement before it is applied. The Track's own file has another address."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.models import MediaRemediation
    from library.services import media_remediation
    op = get_object_or_404(MediaRemediation, pk=operation, track_id=pk, state=MediaRemediation.State.READY)
    try:
        source = open(media_remediation.candidate_of(op), "rb")
    except OSError:
        return JsonResponse({"error": "The prepared file is no longer there."}, status=404)
    kind = Path(op.candidate).suffix.lstrip(".")
    return _ranged_audio(request, source, 0, os.fstat(source.fileno()).st_size,
                         _AUDIO_CONTENT_TYPES.get(kind, "application/octet-stream"))


@require_http_methods(["GET"])
def api_refused_deliveries(request):
    """Recurring deliveries that were not published, and the files kept of them (docs/DELIVERY_ADMISSION.md)."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import deliveries
    return JsonResponse(deliveries.listing())


@require_http_methods(["POST"])
def api_refused_delivery_delete(request, pk):
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.services import deliveries
    if not deliveries.discard(pk, user=request.user):
        return JsonResponse({"error": "The kept file could not be deleted. It still uses space; check the server."}, status=500)
    return JsonResponse(deliveries.listing())


@require_http_methods(["GET"])
def api_refused_delivery_audio(request, pk, number):
    """Listen to a kept refused file, or download it."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    from library.models import RecurringDelivery
    from library.services import deliveries
    record = get_object_or_404(RecurringDelivery, pk=pk, state=RecurringDelivery.State.REFUSED)
    try:
        path = deliveries.kept_file(record, number)
        source = open(path, "rb") if path else None
    except OSError:
        source = None
    if source is None:
        return JsonResponse({"error": "This file is no longer kept."}, status=404)
    kind = _AUDIO_CONTENT_TYPES.get(path.suffix.lstrip(".").lower(), "application/octet-stream")
    if "download" in request.GET:
        return FileResponse(source, as_attachment=True, filename=path.name, content_type=kind)
    return _ranged_audio(request, source, 0, os.fstat(source.fileno()).st_size, kind)


@require_http_methods(["GET"])
def api_track_download(request, pk):
    """Stream a Track's original source file as an authorized download."""
    from library.middleware import user_is_library_read_only

    if user_is_library_read_only(request.user):
        return JsonResponse({"error": "Read-only for this account."}, status=403)

    track = get_object_or_404(Track, pk=pk)
    fp, source, _size = _open_track_source_file(track)
    content_type = _AUDIO_CONTENT_TYPES.get(
        track.format, "application/octet-stream"
    )
    return FileResponse(
        source,
        as_attachment=True,
        filename=fp.name,
        content_type=content_type,
    )


@require_http_methods(["POST"])
def api_track_blocked_slot_toggle(request, pk):
    """Roadmap 2.5A: requires library.manage_tracks -- previously
    reachable (and, per the template, previously actually presented in
    the UI) to any Contributor/remote_dj account with zero server-side
    check. See PROJECT_NOTES.md's "Roadmap 2.5" section."""
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")

    track = get_object_or_404(Track, pk=pk)
    try:
        slot = int(json.loads(request.body)["slot"])
    except (KeyError, ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid slot"}, status=400)
    if not (0 <= slot <= 167):
        return JsonResponse({"error": "slot out of range"}, status=400)

    blocked = set(track.blocked_slots)
    if slot in blocked:
        blocked.discard(slot)
        now_blocked = False
    else:
        blocked.add(slot)
        now_blocked = True
    track.blocked_slots = sorted(blocked)
    track.save(update_fields=["blocked_slots"])
    return JsonResponse({"slot": slot, "blocked": now_blocked})


@require_http_methods(["POST"])
def api_track_blocked_slot_toggle_row(request, pk):
    """Flips an entire day-of-week row as a unit -- same master-toggle
    convention as a "select all" checkbox header: if any hour in the row
    is currently blocked, the click clears the whole row; if the row is
    fully open, the click blocks the whole row. A single read-modify-
    write, not 24 individual toggle calls, so the row updates atomically
    in one request.

    Roadmap 2.5A: requires library.manage_tracks (see
    api_track_blocked_slot_toggle's comment)."""
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")

    track = get_object_or_404(Track, pk=pk)
    try:
        day_of_week = int(json.loads(request.body)["day_of_week"])
    except (KeyError, ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid day_of_week"}, status=400)
    if not (0 <= day_of_week <= 6):
        return JsonResponse({"error": "day_of_week out of range"}, status=400)

    row_slots = [day_of_week * 24 + hour for hour in range(24)]
    blocked = set(track.blocked_slots)
    now_blocked = not any(s in blocked for s in row_slots)

    if now_blocked:
        blocked.update(row_slots)
    else:
        blocked.difference_update(row_slots)
    track.blocked_slots = sorted(blocked)
    track.save(update_fields=["blocked_slots"])
    return JsonResponse({"day_of_week": day_of_week, "slots": row_slots, "blocked": now_blocked})


@require_http_methods(["POST"])
def api_track_blocked_slot_toggle_column(request, pk):
    """Flips an entire hour-of-day column (all 7 days at that hour) as a
    unit -- same master-toggle convention as toggle_row above, just
    sliced the other way across the grid.

    Roadmap 2.5A: requires library.manage_tracks (see
    api_track_blocked_slot_toggle's comment)."""
    result = authorize(request.user, "library.manage_tracks")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="library.manage_tracks")

    track = get_object_or_404(Track, pk=pk)
    try:
        hour = int(json.loads(request.body)["hour"])
    except (KeyError, ValueError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid hour"}, status=400)
    if not (0 <= hour <= 23):
        return JsonResponse({"error": "hour out of range"}, status=400)

    column_slots = [dow * 24 + hour for dow in range(7)]
    blocked = set(track.blocked_slots)
    now_blocked = not any(s in blocked for s in column_slots)

    if now_blocked:
        blocked.update(column_slots)
    else:
        blocked.difference_update(column_slots)
    track.blocked_slots = sorted(blocked)
    track.save(update_fields=["blocked_slots"])
    return JsonResponse({"hour": hour, "slots": column_slots, "blocked": now_blocked})


# ---------------------------------------------------------------------
# Royalty reports (SoundExchange NCE etc.)
# ---------------------------------------------------------------------
def _reports_permission_check(request):
    """Reports carry statutory-license implications -- keep the surface
    tight. Staff or superuser only. If we later add a Treasurer group
    with its own GroupAccess row that gates /reports/, this check will
    still succeed for them (staff/superuser bypasses the group middleware
    but the group middleware ALSO gates /reports/ for non-privileged
    users). Returns HttpResponseForbidden or None."""
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and (user.is_staff or user.is_superuser)):
        return HttpResponseForbidden("Reports are staff-only.")
    return None


@ensure_csrf_cookie
def reports_page(request):
    denied = _reports_permission_check(request)
    if denied:
        return denied

    from datetime import timedelta
    from library.models import IcecastSample, RoyaltyReport
    from library.services.royalty_reports import GENERATORS

    reports = RoyaltyReport.objects.select_related("generated_by").order_by(
        "-period_start", "-generated_at"
    )[:200]

    # Default the month picker to last month -- most reports are
    # generated 1-2 weeks into the following month.
    today = timezone.localdate()
    if today.month == 1:
        default_month = f"{today.year - 1}-12"
    else:
        default_month = f"{today.year}-{today.month - 1:02d}"

    # Sampler health: healthy if we've had a sample within the last
    # 5 minutes (timer fires every minute; 5 min is enough slack for
    # a missed fire without crying wolf). Stale = last 5-60 min.
    # Dead = >1h. Also counts samples in the last hour so the operator
    # sees the actual cadence, not just the last-time.
    now = timezone.now()
    latest = IcecastSample.objects.order_by("-sampled_at").first()
    last_hour_count = IcecastSample.objects.filter(
        sampled_at__gte=now - timedelta(hours=1)
    ).count()
    if latest is None:
        sampler_status = "dead"
        sampler_msg = "No samples ever. Is isadoraair-sample-icecast.timer enabled?"
    else:
        age_minutes = (now - latest.sampled_at).total_seconds() / 60.0
        if age_minutes <= 5:
            sampler_status = "healthy"
            sampler_msg = (
                f"{last_hour_count} sample(s) in the last hour, "
                f"last at {timezone.localtime(latest.sampled_at):%H:%M:%S} "
                f"(total listeners then: {latest.listeners_total})"
            )
        elif age_minutes <= 60:
            sampler_status = "stale"
            sampler_msg = (
                f"Last sample {age_minutes:.0f} min ago -- sampler timer may have "
                f"missed a fire. Check `systemctl status isadoraair-sample-icecast.timer`."
            )
        else:
            sampler_status = "dead"
            sampler_msg = (
                f"Last sample {age_minutes/60:.1f}h ago. "
                f"isadoraair-sample-icecast.timer is likely stopped."
            )

    from .forms import HiddenTrackDetectionForm

    return render(request, "library/reports.html", {
        "split_notice": split_notice(request),
        "reports": reports,
        "default_month": default_month,
        "format_choices": [(k, GENERATORS[k].__doc__.strip().split(chr(10))[0] if GENERATORS[k].__doc__ else k)
                            for k in GENERATORS.keys()],
        "format_display": dict(RoyaltyReport.FORMAT_CHOICES),
        "sampler_status": sampler_status,
        "sampler_msg": sampler_msg,
        # Hidden Track Detection tab (see api_hidden_track_scan below).
        # Unbound form here just supplies field defaults/help text for
        # the initial page render -- the actual scan is a separate POST
        # the page's own JS fires and renders results from, matching
        # the royalty-report "Generate" button's existing pattern.
        "hidden_track_form": HiddenTrackDetectionForm(),
        "hidden_track_categories": Category.objects.order_by("name").values("code", "name"),
        # Listener Stats tab (see api_reports_listener_stats below) --
        # defaults to the current calendar month, station-local, same
        # "today" used for default_month above.
        "listener_stats_default_start": today.replace(day=1).isoformat(),
        "listener_stats_default_end": today.isoformat(),
    })


@csrf_exempt
@require_http_methods(["POST"])
def api_reports_generate(request):
    denied = _reports_permission_check(request)
    if denied:
        return denied

    import calendar
    from django.core.files.base import ContentFile
    from django.http import HttpResponseForbidden
    from django.urls import reverse
    from library.models import RoyaltyReport
    from library.services.royalty_reports import GENERATORS, compute_stats, generate

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    month = body.get("month", "")
    fmt = body.get("format", "")
    if fmt not in GENERATORS:
        return JsonResponse({"error": f"Unknown format: {fmt!r}"}, status=400)
    try:
        year, mo = month.split("-")
        year, mo = int(year), int(mo)
        period_start = date_type(year, mo, 1)
        period_end = date_type(year, mo, calendar.monthrange(year, mo)[1])
    except (ValueError, IndexError):
        return JsonResponse({"error": "month must be YYYY-MM"}, status=400)

    # ATH override (optional). Only meaningful for the NCE format,
    # but pass through -- generate() ignores it for the others.
    ath_override = body.get("ath_override")
    if ath_override is not None:
        try:
            ath_override = float(ath_override)
            if ath_override < 0:
                raise ValueError("negative")
        except (TypeError, ValueError):
            return JsonResponse({"error": "ath_override must be a non-negative number"}, status=400)

    content, ext = generate(period_start, period_end, fmt, ath_override=ath_override)
    stats = compute_stats(period_start, period_end)

    from library.services.royalty_reports import compute_ath
    ath_computed = compute_ath(period_start, period_end)
    ath_used = ath_override if ath_override is not None else ath_computed

    rr = RoyaltyReport(
        period_start=period_start,
        period_end=period_end,
        format=fmt,
        generated_by=request.user,
        total_plays=stats["total_plays"],
        unique_tracks=stats["unique_tracks"],
        unique_artists=stats["unique_artists"],
        plays_with_isrc=stats["plays_with_isrc"],
        ath_computed=ath_computed,
        ath_override=ath_override,
        ath_used=ath_used,
    )
    fname = f"{period_start:%Y-%m}-{fmt}.{ext}"
    rr.file.save(fname, ContentFile(content.encode("utf-8")), save=False)
    rr.save()

    return JsonResponse({
        "ok": True,
        "id": rr.id,
        "download_url": reverse("library:reports-download", args=[rr.id]),
        "total_plays": stats["total_plays"],
        "unique_tracks": stats["unique_tracks"],
        "plays_with_isrc": stats["plays_with_isrc"],
    })


def reports_download(request, pk):
    """Serves a persisted report file through Django (not directly by
    nginx) so the access check is enforced. Files live outside the
    web-served MEDIA_ROOT tree entirely (REPORTS_ROOT, default
    /var/lib/isadoraair/reports/) -- there is no direct static URL
    that could be leaked, so this view is the only path in."""
    denied = _reports_permission_check(request)
    if denied:
        return denied

    from django.http import FileResponse
    from library.models import RoyaltyReport

    rr = get_object_or_404(RoyaltyReport, pk=pk)
    if not rr.file:
        return HttpResponseNotFound("Report file no longer exists on disk.")

    fname = f"{rr.period_start:%Y-%m}-{rr.format}.{rr.file.name.rsplit('.', 1)[-1]}"
    return FileResponse(rr.file.open("rb"), as_attachment=True, filename=fname)


@require_http_methods(["GET"])
def api_reports_listener_stats(request):
    """Bucketed listener-count time series for the /reports/ Listener
    Stats tab -- per-stream lines plus an aggregate line, over an
    operator-chosen date range (defaults to the current calendar
    month, station-local, matching listener_stats_default_start/_end
    in reports_page above).

    Read-only, GET (unlike the other /api/reports/ endpoints, which
    mutate or generate a file) -- query params `start`/`end`
    (YYYY-MM-DD, inclusive), both optional. All aggregation happens in
    compute_listener_series; this view is just param parsing +
    permission check + JSON shaping."""
    denied = _reports_permission_check(request)
    if denied:
        return denied

    from library.services.royalty_reports import compute_listener_series

    today = timezone.localdate()
    start_raw = request.GET.get("start", "").strip()
    end_raw = request.GET.get("end", "").strip()
    try:
        period_start = date_type.fromisoformat(start_raw) if start_raw else today.replace(day=1)
        period_end = date_type.fromisoformat(end_raw) if end_raw else today
    except ValueError:
        return JsonResponse({"error": "start/end must be YYYY-MM-DD"}, status=400)
    if period_start > period_end:
        return JsonResponse({"error": "start must not be after end"}, status=400)

    series = compute_listener_series(period_start, period_end)
    return JsonResponse({
        "ok": True,
        "start": period_start.isoformat(),
        "end": period_end.isoformat(),
        **series,
    })


# ---------------------------------------------------------------------
# Hidden Track Detection -- Phase 1 (diagnostic only, no persistence).
# See library/services/hidden_track_detection.py's module docstring
# for the full algorithm/schema notes. This view is strictly a thin
# adapter: validate the form, build a filtered queryset FROM TRACK
# ROWS ONLY (never a caller-supplied filesystem path), call the
# service for ONE BOUNDED BATCH, return JSON. No DB writes, no audio
# decode, no subprocess.
#
# Batched, not a single synchronous full-library call: a real-library
# measurement (read-only, this station's actual ~29.6k-track
# ready2air/music-kind scope) took 49.1s wall-clock end to end --
# comfortably over gunicorn's own 30s default worker timeout (deploy/
# isadoraair-gunicorn.service sets no --timeout override), and by a
# wide enough margin that no reasonable per-request budget would make
# one request safe. The browser instead calls this endpoint repeatedly
# with an increasing `cursor` (see scan_for_hidden_tracks_batch) until
# `is_last_batch` comes back true, accumulating results client-side.
# Every batch call independently re-validates the form and re-checks
# permissions/CSRF -- there is no server-side scan state between
# calls, matching the "no persistence" contract this feature keeps
# throughout (no scan-run model, no candidate cache).
# ---------------------------------------------------------------------
@require_http_methods(["POST"])
def api_hidden_track_scan(request):
    """Same staff/superuser gate as every other /reports/ action (see
    _reports_permission_check) -- Track ID filtering below still only
    ever narrows within that same staff-only visibility, so a Track ID
    filter can't be used to see a track a staff user couldn't already
    view directly at /track/<pk>/. CSRF protection is NOT exempted
    here (unlike api_reports_generate above, an existing, unrelated
    choice this view deliberately does not copy) -- the frontend sends
    the standard X-CSRFToken header, same convention as
    autofillRelatedArtists() in library.html."""
    denied = _reports_permission_check(request)
    if denied:
        return denied

    from .forms import HiddenTrackDetectionForm
    from .services.hidden_track_detection import DetectionSettings, scan_for_hidden_tracks_batch

    form = HiddenTrackDetectionForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"ok": False, "errors": form.errors.get_json_data()}, status=400)

    # `cursor`: the highest track pk already processed by a PRIOR batch
    # in this same scan, or absent/blank for the first call. Not a
    # form field (it's protocol state driven by the browser's own
    # batch loop, not an operator-editable setting) -- validated by
    # hand instead. Never anything but a pk__gt boundary WITHIN the
    # filtered queryset built below, so it can't be used to select an
    # arbitrary/unauthorized track: a bogus value just yields a
    # different (still fully filtered, still permission-scoped) slice
    # of the SAME authorized queryset, never something outside it.
    cursor_raw = (request.POST.get("cursor") or "").strip()
    cursor = None
    if cursor_raw:
        try:
            cursor = int(cursor_raw)
        except ValueError:
            return JsonResponse(
                {"ok": False, "errors": {"cursor": [{"message": "cursor must be an integer.", "code": "invalid"}]}},
                status=400,
            )

    data = form.cleaned_data
    qs = Track.objects.all()

    track_id = data.get("track_id")
    if track_id:
        # Individual-track mode overrides the other filters entirely --
        # a focused single-row scan for debugging one suspect track.
        qs = qs.filter(id=track_id)
    else:
        ready2air = data.get("ready2air") or "yes"
        if ready2air == "yes":
            qs = qs.filter(ready2air=True)
        elif ready2air == "no":
            qs = qs.filter(ready2air=False)
        # "all" -> no ready2air filter.

        category_code = (data.get("category") or "").strip()
        if category_code:
            try:
                category = Category.objects.get(code=category_code)
            except Category.DoesNotExist:
                return JsonResponse(
                    {"ok": False, "errors": {"category": [{"message": f"No category with code {category_code!r}.", "code": "invalid"}]}},
                    status=400,
                )
            # Primary OR additional category, same convention as
            # track_filters.filter_tracks and log_builder's pool
            # queries -- .distinct() guards the M2M-join double-count.
            qs = qs.filter(Q(category=category) | Q(additional_categories=category)).distinct()
        else:
            # Default: "all music-appropriate categories" -- same
            # Category.kind.code == "music" gate log_builder's holiday
            # pool uses, not a hardcoded category list.
            qs = qs.filter(
                Q(category__kind__code="music") | Q(additional_categories__kind__code="music")
            ).distinct()

    # The COUNT for the browser's "X of Y processed". It takes longer than the
    # batch's own query, so only the first batch asks; the browser keeps it.
    total_eligible = qs.count() if cursor is None else None

    settings_obj = DetectionSettings(**form.settings_kwargs())
    results, summary, next_cursor, is_last_batch = scan_for_hidden_tracks_batch(
        qs, settings_obj, cursor=cursor,
    )

    for r in results + summary["attention"]:
        r["track_url"] = reverse("library:track-detail", args=[r["track_id"]])
    if authorize(request.user, "library.manage_tracks"):        # only a FLAC can be split
        flac = set(Track.objects.filter(pk__in=[r["track_id"] for r in results], format="flac").values_list("pk", flat=True))
        for r in results:
            if r["track_id"] in flac:
                r["split_url"] = reverse("library:track-split", args=[r["track_id"]])

    return JsonResponse({
        "ok": True,
        "results": results,
        "summary": summary,
        "settings": form.settings_kwargs(),
        "total_eligible": total_eligible,
        "next_cursor": next_cursor,
        "is_last_batch": is_last_batch,
    })
