"""Authenticated application API for the independent recorder."""

import json
from datetime import timedelta
from uuid import UUID

from django.db import DatabaseError
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from aircheck.manual import protocol
from aircheck.models import ManualAircheckConfig, ManualCommandReceipt, ManualRecording
from authz.evaluator import authorize, forbidden_response

CAPABILITY = "aircheck.control"


def operator_denial(request, *, fresh=False):
    if not request.user.is_authenticated:
        return JsonResponse({"reason": "Sign in to use Aircheck."}, status=401)
    try:
        result = authorize(request.user, CAPABILITY, bypass_cache=fresh)
    except ValueError:
        return JsonResponse({"reason": "Aircheck capability is unavailable."}, status=403)
    except DatabaseError:
        return JsonResponse({"reason": "Aircheck authority is unavailable.", "uncertain": True}, status=503)
    if not result:
        return forbidden_response(result, user=request.user, capability_slug=CAPABILITY)


def receipt(command_id, actor):
    return ManualCommandReceipt.objects.filter(pk=command_id, authority=actor).values_list("response", flat=True).first()


def summary(job):
    publication = job.get("publication") or {}
    return {key: job.get(key) for key in ("id", "recording_id", "ordinal", "state", "recovered", "library_state")} | {
        "name": publication.get("name"), "duration_seconds": publication.get("duration_seconds"),
    }


def status_snapshot(*, diagnostics=False):
    try:
        config = ManualAircheckConfig.objects.filter(pk=1).values("enabled", "preset", "pre_roll", "post_roll").first()
    except DatabaseError:
        return {"state": "unavailable", "available": False, "enabled": None, "authority_uncertain": True}
    attention = {"scheduled_attention": scheduled_attention()} if diagnostics else {}
    if not config or not config["enabled"]:
        return {"state": "disabled", "available": False, "enabled": False, "requested": config, **attention}
    try:
        data = protocol.request({"action": "status"}, timeout=.55)
    except (OSError, ValueError):
        return {"state": "unavailable", "available": False, "enabled": True, "requested": config, **attention}
    if data.get("namespace") != "manual-aircheck":
        return {"state": "unavailable", "available": False, "enabled": True, "requested": config, **attention}
    durable = data.get("durable") or {}
    current = {key: data.get(key) for key in ("state", "ready", "recording_id", "leg_id", "intent_active",
                                              "preset", "first_output_mono_ns", "authority_uncertain")}
    current.update(scheduled=scheduled_snapshot(), scheduler=data.get("scheduler"))
    current.update(available=True, enabled=True, requested=config, intent=durable.get("intent"),
                   timeline=durable.get("timeline"), pending_finalization=bool(durable.get("pending_finalization")),
                   latest=summary(durable["recent_legs"][0]) if durable.get("recent_legs") else None,
                   last_published=summary(durable["last_published"]) if durable.get("last_published") else None)
    if diagnostics:
        current.update(attention)
        current.update({key: data.get(key) for key in ("capture_ready", "capture_state", "geometry", "source_generation",
                                                       "storage_issue", "reserve_ok", "encoder_issue",
                                                       "configuration_issue", "unavailable", "cancellation_witness_issue")})
        jobs = durable.get("recent_legs", [])
        current["latest_issue"] = next((job["problem"] for job in jobs if job.get("problem")), None)
    return current


def scheduled_attention():
    """Release B: scheduled recordings an engineer should look at (last 24 hours).

    A summary, not an alarm: each missed or partial occurrence also raises one
    deduplicated Monitoring event when it concludes."""
    from aircheck.models import RecordingOccurrence

    try:
        since = timezone.now() - timedelta(hours=24)
        rows = list(RecordingOccurrence.objects.filter(state__in=("missed", "partial", "failed"), nominal_end__gte=since)
                    .order_by("-nominal_end").values("label", "state", "nominal_start", "outcome")[:20])
        upcoming = RecordingOccurrence.objects.filter(state__in=("waiting", "active", "ending")).count()
    except DatabaseError:
        return None
    counts = {state: sum(1 for r in rows if r["state"] == state) for state in ("missed", "partial", "failed")}
    latest = rows[0] if rows else None
    return {**counts, "in_progress": upcoming,
            "latest": {"label": latest["label"], "state": latest["state"],
                       "start": latest["nominal_start"].isoformat(),
                       "reason": (latest["outcome"] or {}).get("reason")} if latest else None}


def scheduled_snapshot():
    """Release B: the scheduled occurrences being recorded now, for the Console badge."""
    from aircheck.models import RecordingCoverage

    try:
        rows = (RecordingCoverage.objects.filter(ended_at__isnull=True, recording__isnull=False,
                                                 occurrence__state__in=("active", "ending"))
                .select_related("occurrence").order_by("begun_at"))
        return [{"label": c.occurrence.label, "role": c.role, "mode": c.occurrence.mode,
                 "recording_id": str(c.recording_id)} for c in rows[:4]]
    except DatabaseError:
        return None


@require_GET
@never_cache
def status(request):
    if response := operator_denial(request):
        return response
    data = status_snapshot()
    if query := request.GET.get("receipt"):
        try:
            key = UUID(query)
            data["receipt"] = receipt(key, protocol.actor_for(request.user))
        except ValueError:
            return JsonResponse({"reason": "Invalid recording command UUID."}, status=400)
        except DatabaseError:
            data["receipt_unavailable"] = True
    return JsonResponse(data)


@require_POST
@csrf_protect
@never_cache
def command(request):
    if response := operator_denial(request, fresh=True):
        return response
    try:
        body = request.body
        if len(body) > 2048:
            raise ValueError
        fields = json.loads(body)
        if not isinstance(fields, dict) or set(fields) - {"action", "command_id", "recording_id", "cancel_scheduled"}:
            raise ValueError
        action = fields["action"]
        if action not in ("start", "stop") or (action == "stop") != (fields.get("recording_id") is not None):
            raise ValueError
        command_id = str(UUID(fields["command_id"]))
        target = str(UUID(fields["recording_id"])) if action == "stop" else None
        confirmed = fields.get("cancel_scheduled", False)
        if type(confirmed) is not bool:
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        return JsonResponse({"accepted": False, "reason": "Use Start or Stop with a valid command and recording UUID."}, status=400)
    if action == "stop":
        # Release B: stopping a scheduled recording cancels its occurrence(s), so it
        # needs an explicit confirmation; the occurrences are suppressed first, so
        # the scheduler can never restart what the operator stopped.
        try:
            from aircheck.scheduling.views import CANCEL_CONFIRMATION, cancel_occurrences, scheduled_hold

            held = scheduled_hold(target)
            if held and not confirmed:
                return JsonResponse({"accepted": False, "reason": "scheduled_active", "confirm": CANCEL_CONFIRMATION,
                                     "occurrences": [o.label for o in held]}, status=409)
            if held:
                cancel_occurrences([o.pk for o in held], request.user, "operator_stopped_recording")
        except DatabaseError:
            try:
                authority = (ManualRecording.objects.filter(Q(pk=target) | Q(current_leg_id=target), open=True)
                             .values_list("authority", flat=True).first())
            except DatabaseError:
                authority = None
            if not authority or authority.startswith(protocol.SCHEDULER_PREFIX):
                return JsonResponse({"accepted": False, "uncertain": True,
                                     "reason": "Scheduled recording status is unavailable."}, status=503)
    outcome = {"command_id": command_id, "accepted": False, "uncertain": True}
    try:
        reply = protocol.request(protocol.signed_command(action, command_id, target, protocol.actor_for(request.user)),
                                 timeout=2.5)
        if reply.get("command_id") == command_id and type(reply.get("accepted")) is bool:
            outcome = reply
        elif reply.get("accepted") is False:
            # The service rejected the message before it became an accepted command.
            outcome = {"command_id": command_id, "accepted": False,
                       "reason": reply.get("reason", "Manual recording command was rejected.")}
    except (OSError, ValueError):
        pass
    return JsonResponse(outcome, status=202 if outcome.get("uncertain") else 200)


@require_GET
@never_cache
def monitoring_status(request):
    # This endpoint is also behind the existing Monitoring GroupAccess prefix.
    if not request.user.is_authenticated:
        return JsonResponse({}, status=401)
    return JsonResponse(status_snapshot(diagnostics=True))
