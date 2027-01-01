import json
import time
from datetime import timedelta
from functools import cache
from pathlib import Path

from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from django.utils import timezone as django_tz

from authz.evaluator import authorize, forbidden_response

from .models import ListenerPeak, MonitorCheck, SystemEvent, emit_event
from .services import self_health
from .services.release_status import get_release_status
from updatecenter.backend_client import BackendError, UpdaterClient
from library.services import engine_restart_safety, selection_warnings
from library.views import _path_reachable_for

STATE_PATH = Path("/run/isadoraair/monitoring_state.json")
LISTENER_STATE_PATH = Path("/run/isadoraair/listeners.json")
STATE_STALE_SECONDS = 30  # 3x the poller's 10s cadence


@ensure_csrf_cookie
def monitoring_dashboard(request):
    return render(request, "monitoring/dashboard.html", {})


@require_http_methods(["GET"])
def api_monitoring_status(request):
    # P1 1.11 -- missing/malformed state is pre-existing behavior,
    # UNCHANGED: still an immediate stale=True with no "checkout" key
    # at all (see monitoring/tests/test_release_status.py's own
    # regression guard for this exact early-return shape). The one
    # addition is routing the (necessarily empty) checks list through
    # self_health.apply_self_health_override -- heartbeat_age_seconds=
    # None there means "no usable timestamp exists at all," a DIFFERENT
    # (and, if anything, more severe) case than "a real but old
    # timestamp," which apply_self_health_override's own reason=
    # "no_heartbeat_recorded" vs "heartbeat_stale_process_alive" split
    # exists to distinguish. This can turn `checks` from `[]` into a
    # single synthesized Monitoring Service card ONLY if such a check
    # is actually configured+enabled -- see
    # self_health._synthesize_from_config's own docstring for why it
    # never invents an unconfigured card.
    if not STATE_PATH.is_file():
        return JsonResponse({
            "checks": self_health.apply_self_health_override([], None),
            "timestamp": 0, "stale": True,
        })
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return JsonResponse({
            "checks": self_health.apply_self_health_override([], None),
            "timestamp": 0, "stale": True,
        })
    data.pop("_cooldowns", None)  # internal bookkeeping, not for the browser
    timestamp = data.get("timestamp", 0)
    data["stale"] = (time.time() - timestamp) > STATE_STALE_SECONDS

    # P1 1.11 -- independent Monitoring-service self-health. ONLY
    # consulted on the (rare) stale path -- see self_health.
    # apply_self_health_override's own docstring for why the one
    # systemctl subprocess call this makes must stay off a healthy
    # station's ordinary 5-second poll. A dead/wedged poller's own
    # last self-report for ITS OWN card must never be trusted once the
    # overall state is already known to be stale; every OTHER check's
    # card is unaffected (their own status/detail still simply reflect
    # whatever the poller last actually observed, which is exactly
    # what the pre-existing page-level stale banner already warns
    # about).
    if data["stale"]:
        heartbeat_age = (time.time() - timestamp) if timestamp else None
        data["checks"] = self_health.apply_self_health_override(data.get("checks", []), heartbeat_age)

    # 1.7 release/version-skew visibility. `data` here IS the monitoring
    # poller's own state dict (it already carries its own runtime_commit,
    # written by MonitorManager._write_state) -- pass it through so
    # get_release_status doesn't need to read monitoring_state.json a
    # second time. Never raises: any git/file-read failure inside
    # resolves to "unknown" fields, never a 500 for the whole dashboard.
    try:
        checkout, version_lookup = get_release_status(monitoring_state=data)
    except Exception:
        checkout, version_lookup = {"commit": None, "short_commit": None, "dirty": None, "release_id": None}, {}
    data["checkout"] = checkout
    for check in data.get("checks", []):
        unit = check.get("systemd_unit")
        if unit and unit in version_lookup:
            check["version"] = version_lookup[unit]

    return JsonResponse(data)


@require_http_methods(["POST"])
def api_restart_check(request, check_id):
    """Request a bounded asynchronous restart for one MonitorCheck card.

    The database unit is only a requested identifier, never root authority:
    the protected broker independently requires exact membership in its
    root-owned station allowlist. The broker admits at most one maintenance
    worker and acknowledges promptly, so Gunicorn never owns a potentially
    long systemd stop/start operation.

    Roadmap 2.5A: this actually restarts a real systemd unit through the
    root-owned protected broker -- it must never be reachable by anything
    less than an explicitly capable account. Previously guarded only by
    GroupAccess reachability (remote_dj's seeded /monitoring/ prefix,
    granted purely for dashboard viewing, happened to also reach this
    endpoint with zero other check). See PROJECT_NOTES.md's "Roadmap 2.5"
    section.
    """
    result = authorize(request.user, "monitoring.restart_service")
    if not result:
        return forbidden_response(result, user=request.user, capability_slug="monitoring.restart_service")

    check = get_object_or_404(MonitorCheck, pk=check_id, kind="systemd")
    if not check.systemd_unit:
        return JsonResponse({"error": "No systemd unit configured for this check"}, status=400)
    # Roadmap 1.20 (revised): ONLY the engine's own unit is gated; every other
    # service's restart behaviour is unchanged. Assessed immediately before the
    # broker request so the judgment is the engine state at this moment.
    admission = None
    safety_target = {"unit": check.systemd_unit, "check_id": check.pk}
    if engine_restart_safety.is_engine_service(check.systemd_unit):
        # The override must name THIS unit: a form field/value cannot be reused
        # for another service or carried over from an earlier request.
        override_requested = request.POST.get("override") == check.systemd_unit
        admission = engine_restart_safety.admit_engine_restart(
            request.user,
            entry_point="monitoring",
            target=safety_target,
            override_requested=override_requested,
            reason=request.POST.get("reason", ""),
        )
        if not admission.allowed:
            status = 403 if admission.code == engine_restart_safety.OVERRIDE_FORBIDDEN else 409
            return JsonResponse({
                "ok": False,
                "error": admission.message,
                "restart_safety": admission.assessment.as_public_dict(),
                "decision": admission.code,
                # UX hint only; the server re-decides on every request.
                "override_available": bool(request.user.is_superuser),
            }, status=status)
    try:
        result = UpdaterClient().restart_operator_service(check.systemd_unit)
    except BackendError as exc:
        emit_event(
            category="monitoring",
            level="error",
            title="Protected service restart request rejected",
            detail={"check_id": check.pk, "unit": check.systemd_unit, "error": str(exc)[:500]},
            dedupe_key=f"monitoring|protected_restart_failed|{check.pk}",
        )
        if admission is not None:
            engine_restart_safety.record_restart_outcome(
                request.user, admission, entry_point="monitoring", target=safety_target,
                outcome="broker_rejected", detail={"error": str(exc)[:200]},
            )
        return JsonResponse(
            {"ok": False, "error": "Protected restart broker unavailable or request rejected"},
            status=503,
        )
    if admission is not None:
        engine_restart_safety.record_restart_outcome(
            request.user, admission, entry_point="monitoring", target=safety_target,
            outcome="submitted",
            detail={"operation_id": str(result.get("operation_id"))[:36], "state": str(result.get("state"))[:32]},
        )
    return JsonResponse({
        "ok": True,
        "unit": check.systemd_unit,
        "operation_id": result.get("operation_id"),
        "state": result.get("state"),
    }, status=202)


@require_http_methods(["GET"])
def api_listener_status(request):
    """Return the current Shoutcast listener state written by the
    monitor tick to `LISTENER_STATE_PATH`. On a missing/stale/malformed
    file the dashboard just sees `stale=true` and can gray the widget
    out without a JS error path."""
    if not LISTENER_STATE_PATH.is_file():
        return JsonResponse({
            "led": "red", "current_total": 0, "peak_total": 0,
            "peak_since_at": None, "peak_reached_at": None,
            "tlh_hours": 0.0, "tlh_since_at": None,
            "encoders": [], "timestamp": 0, "stale": True,
        })
    try:
        data = json.loads(LISTENER_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return JsonResponse({
            "led": "red", "current_total": 0, "peak_total": 0,
            "peak_since_at": None, "peak_reached_at": None,
            "tlh_hours": 0.0, "tlh_since_at": None,
            "encoders": [], "timestamp": 0, "stale": True,
        })
    data["stale"] = (time.time() - data.get("timestamp", 0)) > STATE_STALE_SECONDS
    return JsonResponse(data)


@require_http_methods(["POST"])
def api_listener_peak_reset(request):
    """Double-click on the dashboard widget's peak count POSTs here.
    Reset the peak to the CURRENT live total (not zero) so the next
    monitor tick doesn't immediately raise the number and make the
    reset feel laggy -- the operator's mental model is "start tracking
    peak fresh from RIGHT NOW", not "zero out and race the tick."

    Reads current_total from LISTENER_STATE_PATH rather than re-polling
    Shoutcast because we're already in the request/response path and
    an extra sync HTTP GET here would double our exposure to network
    hiccups. Stale state is fine -- it's at most 10 seconds old."""
    result = authorize(request.user, "monitoring.reset_listener_counters")
    if not result:
        return forbidden_response(
            result,
            user=request.user,
            capability_slug="monitoring.reset_listener_counters",
        )

    current_total = 0
    if LISTENER_STATE_PATH.is_file():
        try:
            data = json.loads(LISTENER_STATE_PATH.read_text(encoding="utf-8"))
            current_total = int(data.get("current_total", 0))
        except (OSError, ValueError):
            pass
    peak = ListenerPeak.load()
    peak.peak_total = current_total
    peak.peak_since_at = django_tz.now()
    # Clear peak_reached_at -- there's no "since I hit this number" for a
    # freshly-reset window until we actually see the current_total value
    # get exceeded (or matched, on the next tick).
    peak.peak_reached_at = None
    peak.save(update_fields=["peak_total", "peak_since_at", "peak_reached_at"])
    return JsonResponse({
        "ok": True,
        "peak_total": peak.peak_total,
        "peak_since_at": peak.peak_since_at.isoformat(),
    })


@require_http_methods(["POST"])
def api_listener_tlh_reset(request):
    """Double-click on the dashboard widget's TLH count POSTs here, for
    a manual mid-cycle reset -- MonitorManager also resets TLH
    automatically at midnight on the 1st of each month (see
    _maybe_reset_tlh_for_new_month in monitoring/services/monitor.py),
    this endpoint just lets the operator start a fresh window early.
    Unlike peak (reset to the current live total), TLH is a cumulative
    SUM with no "current value" to reset to -- resetting means starting
    the running total fresh at 0.0 hours from right now."""
    result = authorize(request.user, "monitoring.reset_listener_counters")
    if not result:
        return forbidden_response(
            result,
            user=request.user,
            capability_slug="monitoring.reset_listener_counters",
        )

    tlh = ListenerPeak.load()
    tlh.tlh_hours = 0.0
    tlh.tlh_since_at = django_tz.now()
    tlh.save(update_fields=["tlh_hours", "tlh_since_at"])
    return JsonResponse({
        "ok": True,
        "tlh_hours": tlh.tlh_hours,
        "tlh_since_at": tlh.tlh_since_at.isoformat(),
    })


# Windows the operator can pick in the Recent Events dropdown, mapped to
# the "created_at >= now() - N" cutoff used in the query. Kept small and
# capped -- the whole point of this feed is a glanceable summary, not a
# deep-dive log viewer (that lives in the Django admin, one link away).
_EVENT_WINDOWS = {
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
}
_EVENT_LEVELS = {"info", "warning", "error", "critical"}
# Levels shown when the operator picks "warning+" or "error+" -- cheaper
# to enumerate here than to build a min-level comparator in SQL over the
# CharField.
_EVENT_LEVEL_FILTERS = {
    "all": ("info", "warning", "error", "critical"),
    "warning+": ("warning", "error", "critical"),
    "error+": ("error", "critical"),
}
_EVENT_LIMIT = 100
_RECENT_EVENTS_HIDDEN_DEDUPE_PREFIX = "library|cue-markers|"


@require_http_methods(["GET"])
def api_recent_events(request):
    """Recent Events feed for /monitoring/. Query params (all optional):
      * window: 1h / 24h / 7d (default 24h)
      * level:  all / warning+ / error+ (default all)
      * category: exact category slug filter (e.g. "engine", "monitor")

    Returns at most _EVENT_LIMIT rows, newest first. Deliberately no
    pagination -- if the operator needs more, they go to the admin.
    """
    window_key = request.GET.get("window", "24h")
    window = _EVENT_WINDOWS.get(window_key, _EVENT_WINDOWS["24h"])
    level_key = request.GET.get("level", "all")
    levels = _EVENT_LEVEL_FILTERS.get(level_key, _EVENT_LEVEL_FILTERS["all"])
    category = request.GET.get("category", "").strip()

    cutoff = django_tz.now() - window
    # Cue-marker authority events remain durable and visible in Django
    # Admin, but are routine Library audit activity rather than station
    # health. Exclude their stable producer-owned key before every feed
    # filter and before the result limit so they cannot crowd out genuine
    # operational events (including other Library warnings/errors).
    visible = SystemEvent.objects.exclude(
        dedupe_key__startswith=_RECENT_EVENTS_HIDDEN_DEDUPE_PREFIX,
    ).filter(created_at__gte=cutoff)
    qs = visible.filter(level__in=levels)
    if category:
        qs = qs.filter(category=category)

    events = list(qs.order_by("-created_at")[:_EVENT_LIMIT])
    reachable = cache(lambda path: _path_reachable_for(request.user, path))
    return JsonResponse({
        "events": [
            {
                "id": e.id,
                "created_at": e.created_at.isoformat(),
                "last_repeated_at": e.last_repeated_at.isoformat() if e.last_repeated_at else None,
                "level": e.level,
                "category": e.category,
                "title": e.title,
                "detail": e.detail,
                "summary": selection_warnings.describe(e.title, e.detail, reachable),
                "source": e.source,
                "repeat_count": e.repeat_count,
            }
            for e in events
        ],
        # Distinct category slugs currently seen in the window, so the
        # category filter dropdown can be populated dynamically instead
        # of hard-coding a list that goes stale as subsystems start
        # emitting.
        "categories": sorted(
            visible
            .values_list("category", flat=True)
            .distinct()
        ),
    })


@require_http_methods(["GET"])
def api_recent_logins(request):
    try:
        from axes.models import AccessAttempt
    except ImportError:
        return JsonResponse({"attempts": []})

    attempts = AccessAttempt.objects.order_by("-attempt_time")[:10]
    return JsonResponse({
        "attempts": [
            {
                "username": a.username,
                "ip_address": a.ip_address,
                "attempt_time": a.attempt_time.isoformat(),
                "failures_since_start": a.failures_since_start,
            }
            for a in attempts
        ],
    })
