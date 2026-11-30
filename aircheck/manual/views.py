"""Authenticated application API for the independent recorder."""

import json
from uuid import UUID

from django.db import DatabaseError
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from aircheck.manual import protocol
from aircheck.models import ManualAircheckConfig, ManualCommandReceipt
from authz.evaluator import authorize, forbidden_response

CAPABILITY = "aircheck.control"


def operator_denial(request, *, fresh=False):
    if not request.user.is_authenticated:
        return JsonResponse({"reason": "Sign in to use Manual Aircheck."}, status=401)
    try:
        result = authorize(request.user, CAPABILITY, bypass_cache=fresh)
    except ValueError:
        return JsonResponse({"reason": "Manual Aircheck capability is unavailable."}, status=403)
    except DatabaseError:
        return JsonResponse({"reason": "Manual Aircheck authority is unavailable.", "uncertain": True}, status=503)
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
    if not config or not config["enabled"]:
        return {"state": "disabled", "available": False, "enabled": False, "requested": config}
    try:
        data = protocol.request({"action": "status"}, timeout=.55)
    except (OSError, ValueError):
        return {"state": "unavailable", "available": False, "enabled": True, "requested": config}
    if data.get("namespace") != "manual-aircheck":
        return {"state": "unavailable", "available": False, "enabled": True, "requested": config}
    durable = data.get("durable") or {}
    current = {key: data.get(key) for key in ("state", "ready", "recording_id", "leg_id", "intent_active",
                                              "preset", "first_output_mono_ns", "authority_uncertain")}
    current.update(available=True, enabled=True, requested=config, intent=durable.get("intent"),
                   timeline=durable.get("timeline"), pending_finalization=bool(durable.get("pending_finalization")),
                   latest=summary(durable["recent_legs"][0]) if durable.get("recent_legs") else None,
                   last_published=summary(durable["last_published"]) if durable.get("last_published") else None)
    if diagnostics:
        current.update({key: data.get(key) for key in ("capture_ready", "capture_state", "geometry", "source_generation",
                                                       "storage_issue", "reserve_ok", "encoder_issue",
                                                       "configuration_issue", "unavailable", "cancellation_witness_issue")})
        jobs = durable.get("recent_legs", [])
        current["latest_issue"] = next((job["problem"] for job in jobs if job.get("problem")), None)
    return current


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
        if not isinstance(fields, dict) or set(fields) - {"action", "command_id", "recording_id"}:
            raise ValueError
        action = fields["action"]
        if action not in ("start", "stop") or (action == "stop") != (fields.get("recording_id") is not None):
            raise ValueError
        command_id = str(UUID(fields["command_id"]))
        target = str(UUID(fields["recording_id"])) if action == "stop" else None
    except (ValueError, TypeError, KeyError, AttributeError):
        return JsonResponse({"accepted": False, "reason": "Use Start or Stop with a valid command and recording UUID."}, status=400)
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
