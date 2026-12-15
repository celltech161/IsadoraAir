"""Authenticated application API for the independent recorder."""

import json
import logging
from datetime import timedelta
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST

from aircheck.manual import protocol
from aircheck.manual.authority import CONTROL_REFUSALS
from aircheck.models import ManualAircheckConfig, ManualCommandReceipt, ManualRecording
from authz.evaluator import authorize, forbidden_response

CAPABILITY = "aircheck.control"
# Corrections D7: explicit cross-owner control. Staff need a role binding (STAFF_ROLE_REQUIRED_CAPABILITIES).
OVERRIDE = "aircheck.stop_any"
# What an override Stop confirms (server-required, like Release B's scheduled-recording confirmation).
OVERRIDE_CONFIRMATIONS = {
    "another_users_recording": "This recording was started by another user. Stop it with station override?",
    "unknown_recording_owner": "This recording's owner cannot be confirmed. Stop it with station override?",
    "scheduled_coverage_active": ("This recording is carrying scheduled program coverage. Stop it with station "
                                  "override? The scheduled program is not cancelled."),
}
UPDATE_PENDING = ("The recorder is not running the same release as this page. Recording commands are held until "
                  "the update is complete.")

logger = logging.getLogger(__name__)


def operator_denial(request):
    if not request.user.is_authenticated:
        return JsonResponse({"reason": "Sign in to use Aircheck."}, status=401)
    try:
        result = authorize(request.user, CAPABILITY, bypass_cache=True)
    except ValueError:
        return JsonResponse({"reason": "Aircheck capability is unavailable."}, status=403)
    except DatabaseError:
        return JsonResponse({"reason": "Aircheck authority is unavailable.", "uncertain": True}, status=503)
    if not result:
        return forbidden_response(result, user=request.user, capability_slug=CAPABILITY)


def may_override(user):
    """Fresh explicit override authority (aircheck.stop_any); never the generic staff bypass."""
    try:
        return bool(authorize(user, OVERRIDE, bypass_cache=True))
    except ValueError:
        return False                        # capability not seeded yet (mixed-version window): no override


def stop_control(user, target):
    """How ``user`` may stop the open recording named by ``target`` (root or leg ID). Raises DatabaseError.

    Returns {"root", "scope", "refusal", "held"}: scope "own" for the initiating account's own recording with
    no live scheduled coverage, "override" when another rule would refuse it and the user freshly holds
    aircheck.stop_any, else None with the ordinary refusal code. The recorder repeats the ownership and
    coverage decision inside its serialized authority; this is the web's authorization, not a substitute."""
    from aircheck.manual.authority import control_refusal
    from aircheck.scheduling.views import scheduled_hold

    from aircheck.models import RecordingCoverage, RecordingOccurrence

    root = ManualRecording.objects.filter(Q(pk=target) | Q(current_leg_id=target), open=True).first()
    if root is None:
        # Not the open recording (finished, or an old root or leg): the recorder answers "not active".
        return {"root": None, "scope": "own", "refusal": None, "held": [], "carried": []}
    refusal = control_refusal(root, protocol.actor_for(user))
    if refusal is None:
        return {"root": root, "scope": "own", "refusal": None, "held": [], "carried": []}
    held = scheduled_hold(target)
    carried = [] if held else list(RecordingOccurrence.objects.filter(
        coverage__recording=root, coverage__ended_at__isnull=True,
        state__in=RecordingOccurrence.ACTIVE_STATES).distinct())
    decision = {"root": root, "refusal": refusal, "held": held, "carried": carried}
    return dict(decision, scope="override" if may_override(user) else None)


def recorder_compatible():
    """Whether the running recorder speaks this release's command contract (fresh, before any mutation)."""
    try:
        return protocol.recorder_contract(protocol.request({"action": "status"}, timeout=.55)) == protocol.COMMAND_CONTRACT
    except (OSError, ValueError):
        return False


def control_eligibility(user, snapshot):
    """Per-viewer Start/Stop eligibility for the status projection, bound to the current logical root.

    ``root`` is the open recording's ID (the one a Stop would name); ``reason`` explains, without naming the
    recording's owner, why this account cannot stop it. The recorder decides again on every command."""
    intent = (snapshot or {}).get("intent") or {}
    root_id = intent.get("id")
    result = {"root": root_id, "can_start": False, "can_stop": False, "override": False, "reason": ""}
    if not snapshot or not snapshot.get("available"):
        return dict(result, root=None)
    if not root_id:
        return dict(result, can_start=bool(snapshot.get("ready")))
    try:
        decision = stop_control(user, root_id)
    except DatabaseError:
        return dict(result, reason="Recording ownership cannot be confirmed right now.")
    if decision["root"] is None:
        return result
    return dict(result, can_stop=decision["scope"] is not None, override=decision["scope"] == "override",
                reason="" if decision["scope"] else CONTROL_REFUSALS[decision["refusal"]])


def audit_override(user, action, root, refusal, reason="", *, occurrence=None, command_id=None):
    """Record one explicit override: the acting account, override mode, target logical root (and occurrence),
    the rule it overrode and the operator's reason. Written before the command is sent; every override is its
    own event (never coalesced). The recorder also records the signed scope in the cancelled root's evidence."""
    root_id = str(root.pk) if root is not None else None
    detail = {"user_id": user.pk, "username": user.get_username(), "mode": "override", "action": action,
              "root": root_id, "occurrence": str(occurrence.pk) if occurrence is not None else None,
              "overrode": refusal, "reason": str(reason or "")[:200], "command_id": command_id}
    logger.warning("aircheck override %s by user %s on recording %s occurrence %s (overrode %s)", action, user.pk,
                   root_id, detail["occurrence"], refusal)
    from monitoring.models import emit_event   # never raises (its own contract)

    emit_event(category="authz", level="warning",
               title={"stop": "Aircheck recording stopped by station override",
                      "cancel": "Scheduled recording cancelled by station override",
                      "disable": "Aircheck disabled by station override"}[action],
               detail=detail, dedupe_key=f"authz|aircheck_override|{action}|{uuid4()}")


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
        _describe_history(current, durable)
    return current


def _describe_history(current, durable):
    """Separate current issues from acknowledged and deleted history (r0163). Web-side reading only; if it
    cannot be read, the recorder's own report is shown as before."""
    jobs = durable.get("recent_legs", [])
    reported = next((job["problem"] for job in jobs if job.get("problem")), None)
    try:
        from aircheck.manual import acknowledge

        issues = acknowledge.issues([job["id"] for job in jobs])
        published = current.get("last_published")
        if published:
            published.update(acknowledge.publication_state((durable.get("last_published") or {})["id"]))
    except (DatabaseError, KeyError, ValueError, ValidationError):
        logger.warning("aircheck history could not be classified", exc_info=True)
        current.update(latest_issue=reported, issues=None)
        return
    current["issues"] = issues
    current["latest_issue"] = next((item["problem"] for item in issues if not item["acknowledged"]), None)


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
    data["control"] = control_eligibility(request.user, data)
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
    if response := operator_denial(request):
        return response
    try:
        body = request.body
        if len(body) > 2048:
            raise ValueError
        fields = json.loads(body)
        if not isinstance(fields, dict) or set(fields) - {"action", "command_id", "recording_id", "cancel_scheduled",
                                                          "reason"}:
            raise ValueError
        action = fields["action"]
        if action not in ("start", "stop") or (action == "stop") != (fields.get("recording_id") is not None):
            raise ValueError
        command_id = str(UUID(fields["command_id"]))
        target = str(UUID(fields["recording_id"])) if action == "stop" else None
        confirmed = fields.get("cancel_scheduled", False)
        reason = fields.get("reason", "")
        if type(confirmed) is not bool or not isinstance(reason, str):
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        return JsonResponse({"accepted": False, "reason": "Use Start or Stop with a valid command and recording UUID."}, status=400)
    scope = "own"
    if action == "stop":
        # Corrections D7: authorize before any occurrence change or recorder command. The initiating account
        # may stop its own recording unless that would interrupt scheduled coverage; anything else needs the
        # explicit, freshly checked aircheck.stop_any override (superuser remains break-glass).
        try:
            # A retry of a command the recorder already committed is answered from its durable receipt, never
            # re-authorized against whatever recording is open now (its scope may differ, e.g. "own" once the
            # overridden root has closed).
            # Only the same Stop of the same target: anything else under this ID stays the recorder's conflict.
            done = (ManualCommandReceipt.objects.filter(pk=command_id, authority=protocol.actor_for(request.user),
                                                        action="stop", target=target)
                    .values_list("response", flat=True).first())
            if done is not None:
                return JsonResponse(done)
            decision = stop_control(request.user, target)
        except DatabaseError:
            return JsonResponse({"accepted": False, "uncertain": True,
                                 "reason": "Recording ownership cannot be confirmed right now."}, status=503)
        if decision["scope"] is None:
            return JsonResponse({"accepted": False, "reason": decision["refusal"],
                                 "message": CONTROL_REFUSALS[decision["refusal"]]}, status=403)
        scope = decision["scope"]
        held = decision["held"]
        if scope == "override" and not confirmed:
            # Release B: stopping a scheduled recording cancels its occurrence(s), so it needs an explicit
            # confirmation; the occurrences are suppressed first, so the scheduler never restarts them. D7: every
            # other override Stop is confirmed the same way, saying what it overrides. A manual recording that
            # carries scheduled coverage is stopped without cancelling that program.
            from aircheck.scheduling.views import CANCEL_CONFIRMATION

            labels = [o.label for o in held or decision["carried"]]
            return JsonResponse({"accepted": False, "reason": "scheduled_active" if held else "override_confirm",
                                 "confirm": CANCEL_CONFIRMATION if held
                                 else OVERRIDE_CONFIRMATIONS[decision["refusal"]],
                                 "occurrences": labels}, status=409)
        if scope == "override":
            if not recorder_compatible():
                # Mixed versions: never cancel occurrences for a command the recorder cannot run as authorized.
                return JsonResponse({"accepted": False, "reason": protocol.INCOMPATIBLE, "message": UPDATE_PENDING},
                                    status=503)
            audit_override(request.user, "stop", decision["root"], decision["refusal"], reason,
                           command_id=command_id)
        if held:
            from aircheck.scheduling.views import cancel_occurrences

            try:
                cancel_occurrences([o.pk for o in held], request.user, "operator_stopped_recording")
            except DatabaseError:
                return JsonResponse({"accepted": False, "uncertain": True,
                                     "reason": "Scheduled recording status is unavailable."}, status=503)
    outcome = {"command_id": command_id, "accepted": False, "uncertain": True}
    try:
        reply = protocol.request(protocol.signed_command(action, command_id, target, protocol.actor_for(request.user),
                                                         scope=scope), timeout=2.5)
        if reply.get("command_id") == command_id and type(reply.get("accepted")) is bool:
            outcome = reply
        elif reply.get("accepted") is False:
            # The service rejected the message before it became an accepted command.
            outcome = {"command_id": command_id, "accepted": False,
                       "reason": reply.get("reason", "Manual recording command was rejected.")}
            if outcome["reason"] == protocol.INCOMPATIBLE or "authenticated" in str(outcome["reason"]):
                outcome["message"] = UPDATE_PENDING
    except (OSError, ValueError):
        pass
    return JsonResponse(outcome, status=202 if outcome.get("uncertain") else 200)


@require_GET
@never_cache
def monitoring_status(request):
    # This endpoint is also behind the existing Monitoring GroupAccess prefix.
    if not request.user.is_authenticated:
        return JsonResponse({}, status=401)
    data = status_snapshot(diagnostics=True)
    # Reading Monitoring grants nothing: acknowledging needs the Aircheck control capability, checked again then.
    data["can_acknowledge"] = operator_denial(request) is None
    return JsonResponse(data)


def _unique_members(pairs):
    """A JSON object the request means exactly one way: a repeated member name is ambiguous (the decoder
    would silently keep the last), so it is refused."""
    names = [name for name, _value in pairs]
    if len(names) != len(set(names)):
        raise ValueError("duplicate member")
    return dict(pairs)


def _no_constant(name):
    """NaN and Infinity are not JSON; the decoder would accept them."""
    raise ValueError(name)


@require_POST
@csrf_protect
@never_cache
def acknowledge_issue(request):
    """Acknowledge one settled historical recording issue, named by its leg and the revision shown."""
    if response := operator_denial(request):
        return response
    try:
        if len(request.body) > 512:
            raise ValueError
        fields = json.loads(request.body, object_pairs_hook=_unique_members, parse_constant=_no_constant)
        if not isinstance(fields, dict) or set(fields) != {"leg", "revision"}:
            raise ValueError
        leg = str(UUID(fields["leg"]))
        revision = fields["revision"]
        if not isinstance(revision, str) or len(revision) != 64 or revision.strip("0123456789abcdef"):
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        return JsonResponse({"error": "Name the recording and the revision shown."}, status=400)
    from aircheck.manual import acknowledge

    try:
        row = acknowledge.acknowledge(leg, revision, request.user)
    except acknowledge.Refused as refused:
        return JsonResponse({"error": refused.message}, status=refused.status)
    except DatabaseError:
        return JsonResponse({"error": "The recorder's records are busy. Try again."}, status=503)
    logger.info("aircheck issue on leg %s acknowledged by user %s", leg, request.user.pk)
    return JsonResponse({"ok": True, "by": row.acknowledged_by_name, "at": row.acknowledged_at.isoformat()})
