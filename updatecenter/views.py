"""Managed Update Center UI and durable protected-backend reconciliation."""
import logging
from pathlib import Path

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.http import HttpResponseForbidden, JsonResponse
from django.template.loader import render_to_string
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from isadoraair.version_info import get_checkout_identity
from isadoraair.env_config import ENV_FILE_PATH
from isadoraair.maintenance_lock import (
    MaintenanceLockError,
    database_maintenance_lock,
    database_rotation_is_pending,
)

from library.services import engine_restart_safety

from . import manifest as manifest_mod, planner, release_chain
from .backend_client import BackendError, BackendRejectedError, PROTOCOL_VERSION, UpdaterClient
from .job_service import JobSubmissionError, create_job, reconcile_job, submit_job
from . import presentation
from .models import MigrationPlanApproval, UpdateJob, UpdateJobState
from .schema_health import SchemaHealthStatus


logger = logging.getLogger(__name__)

CHECKOUT_ROOT = Path(__file__).resolve().parent.parent
RELEASES_DIRNAME = release_chain.RELEASES_DIRNAME_DEFAULT
SERVICE_RESTART_LABELS = {
    "isadoraair-gunicorn": "Web interface",
    "isadoraair-engine": "Audio engine",
    "isadoraair-monitoring": "Monitoring",
    "isadoraair-encoders": "Stream encoders",
    "isadoraair-rbds": "RBDS",
}


def _permission_check(request):
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and (user.is_staff or user.is_superuser)):
        return HttpResponseForbidden("The Update Center is staff-only.")
    return None


def _backend_readiness(client: UpdaterClient | None = None) -> dict:
    backend = client or UpdaterClient()
    result = {
        "reachable": False,
        "protocol_compatible": False,
        "protected_runtime_valid": False,
        "config_valid": False,
        "trusted_repository_ready": False,
        "execution_armed": False,
        "ready": False,
        "abilities": (),
        "analyzer": None,
        "detail": "Protected updater is unavailable.",
    }
    try:
        ping = backend.ping()
    except BackendError as exc:
        result["detail"] = str(exc)[:500]
        return result
    result.update({
        "reachable": True,
        "protocol_compatible": ping.get("protocol_version") == PROTOCOL_VERSION,
        "protected_runtime_valid": ping.get("protected_runtime_valid") is True,
        "config_valid": ping.get("config_valid") is True,
        "trusted_repository_ready": ping.get("trusted_repository_ready") is True,
        "execution_armed": ping.get("update_execution_enabled") is True,
        # Absent from an older updater, which then is offered nothing new.
        "abilities": tuple(item for item in ping.get("abilities") or () if isinstance(item, str)),
        "analyzer": ping.get("analyzer"),
        "backup": ping.get("backup"),
    })
    result["ready"] = all(result[key] for key in (
        "reachable", "protocol_compatible", "protected_runtime_valid",
        "config_valid", "trusted_repository_ready", "execution_armed",
    ))
    if result["ready"]:
        result["detail"] = "Protected updater is reachable, compatible, ready, and armed."
    elif not result["protocol_compatible"]:
        result["detail"] = "Protected updater protocol is incompatible; manual helper upgrade required."
    elif not result["execution_armed"]:
        result["detail"] = "Protected updater is reachable but root execution is disarmed."
    else:
        result["detail"] = "Protected updater failed one or more protected readiness checks."
    return result


def _execution_blockers(request, plan, readiness: dict, active_job) -> list[str]:
    blockers = []
    if not request.user.is_superuser:
        blockers.append("Only a superuser may start an update.")
    if plan is None:
        blockers.append("No valid update plan is available.")
        return blockers
    if plan.safety_status != planner.SafetyStatus.READY_TO_PLAN:
        blockers.append(f"Planner safety state is {plan.safety_status}.")
    if plan.schema_health_status != SchemaHealthStatus.SCHEMA_CURRENT:
        blockers.append("The current Django schema is not healthy.")
    if not plan.target_release_id or not plan.target_commit:
        blockers.append("No complete newer target is available.")
    if active_job is not None:
        blockers.append(f"Update job {active_job.id} still owns the active lock.")
    if plan.python_requirements_changed:
        blockers.append("Python requirements changes require manual handling.")
    if plan.apt_packages_new:
        blockers.append("OS package prerequisites require manual handling.")
    if plan.migrations and plan.migrations.compatibility == "destructive":
        blockers.append("This migration transition requires a manual gate.")
    if plan.systemd_units_removed_or_renamed:
        blockers.append("Removed or renamed systemd units require manual handling.")
    if plan.nginx_changed:
        blockers.append("nginx changes require manual handling.")
    if plan.runtime_components_changed:
        blockers.append("Native/runtime component changes require manual handling.")
    if plan.manual_bootstrap_required:
        blockers.append("This release explicitly requires manual privileged bootstrap.")
    if plan.minimum_updater_protocol_version > manifest_mod.UPDATER_PROTOCOL_VERSION:
        blockers.append("The protected updater must be upgraded manually first.")
    if not readiness["ready"]:
        blockers.append(readiness["detail"])
    return blockers


def _refresh_job(job: UpdateJob, client: UpdaterClient | None = None) -> tuple[UpdateJob, str | None]:
    if job.state in UpdateJobState.TERMINAL:
        return job, None
    backend = client or UpdaterClient()
    try:
        reconcile_job(job, client=backend)
    except (BackendError, JobSubmissionError) as exc:
        return job, str(exc)[:500]
    return job, None


def _root_facts(job: UpdateJob) -> dict | None:
    """The updater's own record of a job: from the reconciliation just made, else asked for. None: not available."""
    facts = getattr(job, "root_facts", None)
    if facts is None:
        try:
            facts = UpdaterClient().get_job_status(job.id).get("job")
        except BackendError:
            return None
    return facts if isinstance(facts, dict) and facts.get("job_id") == str(job.id) else None


def _operator_service_restart_labels(plan) -> tuple[str, ...]:
    """Translate planner identities for the primary operator summary only."""
    if plan is None:
        return ()
    return tuple(
        SERVICE_RESTART_LABELS.get(service, service)
        for service in getattr(plan, "services_requiring_restart", ())
    )


def _build_context(request):
    checkout = get_checkout_identity()
    try:
        plan = planner.build_plan(CHECKOUT_ROOT, RELEASES_DIRNAME)
        plan_error = None
    except Exception as exc:
        plan = None
        plan_error = str(exc)

    active_job = UpdateJob.objects.filter(active_lock=1).first()
    reconciliation_error = None
    if active_job is not None:
        active_job, reconciliation_error = _refresh_job(active_job)
        if active_job.active_lock is None:
            active_job = None
    shown_job = active_job or UpdateJob.objects.first()
    readiness = _backend_readiness()
    blockers = _execution_blockers(request, plan, readiness, active_job)
    # Roadmap 1.20 (revised): only a plan that restarts the engine consults the
    # engine's status. Presentation only -- start_update re-assesses on POST.
    engine_restart = None
    if plan is not None and engine_restart_safety.plan_restarts_engine(plan):
        engine_restart = engine_restart_safety.assess_engine_restart()
    facts = _root_facts(shown_job) if shown_job is not None and "timings" in readiness.get("abilities", ()) else None
    return {
        "job_view": presentation.describe(shown_job, facts, readiness.get("analyzer")) if shown_job is not None else None,
        "analyzer_notice": presentation.held_notice(readiness, active_job),
        "backup": presentation.backup_status(readiness, active_job),
        "recovery_payload_notice": presentation.recovery_payload_notice(),
        "engine_restart": engine_restart,
        "checkout": checkout,
        "plan": plan,
        "plan_error": plan_error,
        "backend_readiness": readiness,
        "operator_service_restarts": _operator_service_restart_labels(plan),
        "execution_blockers": blockers,
        "update_eligible": not blockers,
        "active_job": active_job,
        "shown_job": shown_job,
        "shown_job_terminal": bool(
            shown_job and shown_job.state in UpdateJobState.TERMINAL
        ),
        "reconciliation_error": reconciliation_error,
    }


@ensure_csrf_cookie
@require_http_methods(["GET"])
def updates_dashboard(request):
    denied = _permission_check(request)
    if denied:
        return denied
    return render(request, "updatecenter/updates.html", _build_context(request))


@require_http_methods(["POST"])
def check_for_updates(request):
    denied = _permission_check(request)
    if denied:
        return denied
    planner.fetch_updates(CHECKOUT_ROOT)
    return redirect("updatecenter:dashboard")


def _record_override_outcome(request, admission, target, outcome, detail=None):
    if admission is not None:
        engine_restart_safety.record_restart_outcome(
            request.user, admission, entry_point="update_center", target=target,
            outcome=outcome, detail=detail,
        )


@require_http_methods(["POST"])
def start_update(request):
    denied = _permission_check(request)
    if denied:
        return denied
    if not request.user.is_superuser:
        return HttpResponseForbidden("Only a superuser may start an update.")

    fresh_plan = planner.build_plan(CHECKOUT_ROOT, RELEASES_DIRNAME)
    readiness = _backend_readiness()
    active_job = UpdateJob.objects.filter(active_lock=1).first()
    blockers = _execution_blockers(request, fresh_plan, readiness, active_job)
    posted_release = request.POST.get("confirmed_target_release_id", "")
    posted_fingerprint = request.POST.get("confirmed_plan_fingerprint", "")
    if (posted_release != (fresh_plan.target_release_id or "")
            or posted_fingerprint != fresh_plan.fingerprint):
        messages.error(request, "The update plan changed. Review the refreshed plan before confirming again.")
        return redirect("updatecenter:dashboard")
    if blockers:
        messages.error(request, "Update is not eligible: " + " ".join(blockers))
        return redirect("updatecenter:dashboard")

    # Roadmap 1.20 (revised): the engine restart safeguard, decided against the
    # FRESH trusted plan (already matched to the confirmed release + fingerprint
    # above) and a fresh engine-status read, immediately before any job is
    # created. A Gunicorn-only plan never reaches this and reads no engine state.
    admission = None
    safety_target = None
    if engine_restart_safety.plan_restarts_engine(fresh_plan):
        safety_target = {
            "release": fresh_plan.target_release_id,
            "plan_fingerprint": fresh_plan.fingerprint,
            "services_requiring_restart": list(fresh_plan.services_requiring_restart),
        }
        admission = engine_restart_safety.admit_engine_restart(
            request.user,
            entry_point="update_center",
            target=safety_target,
            # The override value names the release being installed: it cannot
            # be carried over from a page for a different target.
            override_requested=(
                request.POST.get("engine_restart_override") == fresh_plan.target_release_id
            ),
            reason=request.POST.get("engine_restart_override_reason", ""),
        )
        if not admission.allowed:
            messages.error(request, admission.message)
            return redirect("updatecenter:dashboard")

    try:
        # Shared with backup; exclusive to credential rotation. Holding this
        # through durable root submission closes the admission race: a job
        # admitted first remains visible as active root state, while a rotation
        # which acquired the lock first prevents a new supported submission.
        with database_maintenance_lock(ENV_FILE_PATH, shared=True, timeout=5.0):
            if database_rotation_is_pending(ENV_FILE_PATH):
                raise MaintenanceLockError("database credential recovery is pending")
            job = create_job(plan=fresh_plan, user=request.user)
            outcome = submit_job(job)
    except MaintenanceLockError:
        _record_override_outcome(request, admission, safety_target, "not_submitted_maintenance_lock")
        messages.error(request, "Database credential maintenance is active; retry after it completes.")
        return redirect("updatecenter:dashboard")
    except JobSubmissionError as exc:
        _record_override_outcome(request, admission, safety_target, "broker_rejected",
                                 {"error": str(exc)[:200]})
        messages.error(request, f"Protected updater rejected the job: {str(exc)[:300]}")
        return redirect("updatecenter:dashboard")
    _record_override_outcome(
        request, admission, safety_target,
        "submission_uncertain" if outcome.get("submission_uncertain") else "submitted",
        {"job_id": str(job.id)},
    )
    if outcome.get("submission_uncertain"):
        messages.warning(
            request,
            "Update submission status is temporarily unknown. The active lock is retained "
            "and this page will reconcile the same job ID when the helper returns.",
        )
    return redirect("updatecenter:dashboard")


@require_http_methods(["POST"])
def cancel_update(request, job_id):
    denied = _permission_check(request)
    if denied:
        return denied
    if not request.user.is_superuser:
        return HttpResponseForbidden("Only a superuser may cancel an update.")
    job = get_object_or_404(UpdateJob, pk=job_id)
    try:
        UpdaterClient().cancel_update(job.id)
    except BackendRejectedError as exc:
        messages.error(request, f"The update was not cancelled: {str(exc)[:300]}.")
    except BackendError:
        messages.warning(request, "The updater did not answer. The update may or may not have been cancelled; its state is shown below.")
    else:
        messages.success(request, "The update was cancelled before anything was changed.")
    return redirect("updatecenter:dashboard")


@require_http_methods(["POST"])
def recheck_analyzer_hold(request):
    denied = _permission_check(request)
    if denied:
        return denied
    if not request.user.is_superuser:
        return HttpResponseForbidden("Only a superuser may recheck held background work.")
    try:
        record = UpdaterClient().recheck_analyzer_hold()
    except BackendError as exc:
        messages.error(request, f"The check could not be made: {str(exc)[:300]}")
        return redirect("updatecenter:dashboard")
    code = record.get("result_code")
    if code in {"ANALYZER_RESUMED", "ANALYZER_NONE"}:
        messages.success(request, "Background work is no longer held.")
    elif record["state"] in {"accepted", "running"}:
        messages.info(request, "The check is running. Reload this page in a moment.")
    else:
        messages.warning(request, f"The check changed nothing: {record.get('result_detail') or code}")
    return redirect("updatecenter:dashboard")


BACKUP_ANSWERS = {
    "BACKUP_STARTED": (messages.success, "The backup was started. The Backup panel shows when it has ended."),
    "BACKUP_ALREADY_RUNNING": (messages.info, "A backup is already running. Nothing was started."),
    "UPDATE_ACTIVE": (messages.warning, "An update is running, so no backup was started."),
    "BACKUP_HELD": (messages.warning, "Backups are held until the last update is resolved. Nothing was started."),
    "BACKUP_NEEDS_PAYLOAD": (messages.warning, "The recovery payload has to be refreshed first (see the notice on this page). "
                                               "Nothing was started."),
    "BACKUP_UNAVAILABLE": (messages.error, "This station has no backup service."),
}


@require_http_methods(["POST"])
def start_backup(request):
    denied = _permission_check(request)
    if denied:
        return denied
    if not request.user.is_superuser:
        return HttpResponseForbidden("Only a superuser may start a backup.")
    try:
        record = UpdaterClient().start_backup()
    except BackendError as exc:
        messages.error(request, f"The backup could not be started: {str(exc)[:300]}")
        logger.warning("backup requested by %s: refused (%s)", request.user.get_username(), type(exc).__name__)
        return redirect("updatecenter:dashboard")
    code = record.get("result_code") or record["state"]
    logger.info("backup requested by %s: %s (operation %s)", request.user.get_username(), code, record.get("operation_id"))
    show, text = BACKUP_ANSWERS.get(code, (messages.info, "The request was accepted. Reload this page in a moment."))
    show(request, text)
    return redirect("updatecenter:dashboard")


@require_http_methods(["GET"])
def backup_status(request):
    """The Backup panel's facts, as the page shows them. Reads only; the panel asks for them while it is open."""
    denied = _permission_check(request)
    if denied:
        return denied
    backup = presentation.backup_status(_backend_readiness(), UpdateJob.objects.filter(active_lock=1).first())
    if backup is None:                                   # the updater does not answer: what is shown stays
        return JsonResponse({"running": False, "can_start": False, "html": None})
    return JsonResponse({"running": backup["running"], "can_start": backup["can_start"],
                         "html": render_to_string("updatecenter/_backup_rows.html", {"backup": backup})})


@require_http_methods(["GET"])
def job_status(request, job_id):
    denied = _permission_check(request)
    if denied:
        return denied
    job = get_object_or_404(UpdateJob, pk=job_id)
    reconciliation_error = None
    if job.state not in UpdateJobState.TERMINAL:
        job, reconciliation_error = _refresh_job(job)

    log_tail = job.completed_log_snapshot if job.state in UpdateJobState.TERMINAL else ""
    if (request.user.is_superuser
            and job.state not in UpdateJobState.TERMINAL
            and reconciliation_error is None):
        try:
            log_tail = UpdaterClient().get_job_log(job.id, max_bytes=32768)
        except BackendError as exc:
            reconciliation_error = reconciliation_error or str(exc)[:500]
    shown = presentation.describe(job, getattr(job, "root_facts", None))
    return JsonResponse({
        "status": shown["status"],
        "status_detail": shown["detail"],
        "cancellable": shown["cancellable"] and request.user.is_superuser,
        "timings": shown["timings"],
        "job_id": str(job.id),
        "state": job.state,
        "current_step": job.current_step,
        "progress_detail": job.progress_detail,
        "failure_classification": job.failure_classification,
        "failure_detail": job.failure_detail[:4000],
        "requires_manual_intervention": job.requires_manual_intervention,
        "has_migration_plan_review": bool(job.migration_plan_review),
        "migration_recovery": job.migration_recovery,
        "created_at": job.created_at.isoformat(),
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "terminal": job.state in UpdateJobState.TERMINAL,
        "backend_temporarily_unavailable": reconciliation_error is not None,
        "backend_detail": reconciliation_error or "",
        "log_tail": log_tail[-32768:],
    })


@require_http_methods(["GET"])
def migration_plan_review(request, job_id):
    """Operator review surface for a job the mechanical migration
    classifier stopped with MIGRATION_OPERATION_MANUAL. Staff may view
    it (matches the rest of the Update Center); only a superuser sees
    the approval form -- same boundary start_update already enforces,
    per docs/UPDATE_CENTER.md's existing "superuser for especially
    sensitive operations" convention."""
    denied = _permission_check(request)
    if denied:
        return denied
    job = get_object_or_404(UpdateJob, pk=job_id)
    # Root remains authoritative even for a terminal Job A. The database
    # field is only a UI mirror and must not manufacture approval evidence.
    try:
        response = UpdaterClient().get_job_status(job.id)
        root_job = response.get("job")
        if isinstance(root_job, dict) and isinstance(root_job.get("migration_plan_review"), dict):
            job.migration_plan_review = root_job["migration_plan_review"]
    except BackendError:
        if job.state not in UpdateJobState.TERMINAL:
            job, _reconciliation_error = _refresh_job(job)
    review = job.migration_plan_review
    if not review:
        messages.info(request, "This job has no reviewed-migration-approval evidence to show.")
        return redirect("updatecenter:dashboard")
    existing_approval = MigrationPlanApproval.objects.filter(
        target_release_id=review.get("release_id"),
        migration_plan_digest=review.get("migration_plan_digest"),
    ).first()
    return render(request, "updatecenter/migration_plan_review.html", {
        "job": job,
        "review": review,
        "existing_approval": existing_approval,
    })


@require_http_methods(["POST"])
def approve_migration_plan(request, job_id):
    denied = _permission_check(request)
    if denied:
        return denied
    if not request.user.is_superuser:
        return HttpResponseForbidden("Only a superuser may approve a reviewed migration plan.")
    job = get_object_or_404(UpdateJob, pk=job_id)
    review = job.migration_plan_review
    if not review or not review.get("migration_plan_digest") or not review.get("release_id"):
        messages.error(request, "This job has no reviewed-migration-approval evidence to approve.")
        return redirect("updatecenter:dashboard")
    posted_digest = request.POST.get("confirmed_migration_plan_digest", "")
    if posted_digest != review["migration_plan_digest"]:
        messages.error(
            request,
            "The migration plan under review changed since this page was loaded. "
            "Reload the review page before approving.",
        )
        return redirect("updatecenter:migration-plan-review", job_id=job.id)
    reason = request.POST.get("reason", "").strip()
    if not reason:
        messages.error(request, "A written reason is required to approve a reviewed migration plan.")
        return redirect("updatecenter:migration-plan-review", job_id=job.id)
    try:
        UpdaterClient().approve_migration_plan(
            job_id=job.id,
            confirmed_migration_plan_digest=posted_digest,
            approved_by_username=request.user.get_username(),
            reason=reason,
        )
    except BackendError as exc:
        messages.error(request, f"Protected updater rejected the approval: {exc}")
        return redirect("updatecenter:migration-plan-review", job_id=job.id)
    # updatecenter.0003 remains an audit/compatibility mirror after bootstrap;
    # this write has no authorization effect. Root accepted first.
    try:
        with transaction.atomic():
            MigrationPlanApproval.objects.get_or_create(
                target_release_id=review["release_id"],
                migration_plan_digest=review["migration_plan_digest"],
                defaults=dict(
                    target_commit=review.get("target_commit", ""),
                    manual_operations_snapshot=review.get("manual_operations", []),
                    source_job=job,
                    approved_by=request.user,
                    approved_by_username=request.user.get_username(),
                    reason=reason,
                ),
            )
    except (IntegrityError, TypeError):
        # Root approval is already durable and authoritative. Failure to write
        # the optional application audit mirror must not misreport rejection.
        pass
    messages.success(
        request,
        "Reviewed migration plan approved. Start a new update job to apply it -- this does not "
        "resume or modify the stopped job, which remains a permanent record.",
    )
    return redirect("updatecenter:migration-plan-review", job_id=job.id)
