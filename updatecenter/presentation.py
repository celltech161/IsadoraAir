"""What the Update Center page says about a job and about held background work, in an operator's words.

Everything here is read from the protected updater or from files the application may read. An older updater does not send
the newer facts; the page then shows what it showed before, and offers nothing that updater cannot do."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from django.utils.dateparse import parse_datetime

from isadoraair import backup_assurance

from .models import UpdateJobState

NEEDS_ATTENTION = "Needs Attention"
PAYLOAD_NEEDED = "Succeeded, recovery payload refresh needed"
STOPPED_STATUS = {"CANCELLED_BEFORE_CHANGES": "Cancelled before changes", "ANALYZER_BUSY": "Analyzer Busy",
                  "BACKUP_BUSY": "Backup Busy", "RESTORED_FROM_ARCHIVE": "Ended by a restore"}
PHASE_TEXT = {
    "before_changes": "It stopped before anything was changed.",
    "during_changes": "It stopped while the release was being applied.",
    "after_changes": "The release was applied; a check after it failed.",
}
STEP_TEXT = {
    "trusted_source_fetched": "Fetch releases", "trusted_plan_validated": "Verify release history",
    "waiting_for_analyzer": "Hold the analyzer", "analyzer_quiet": "Wait for the analyzer", "changes_started": "Begin",
    "current_schema_validated": "Check the database", "target_staged": "Stage the release",
    "target_schema_validated": "Check the new schema", "migration_preflight_passed": "Migration preflight",
    "checkpoint_created": "Database checkpoint", "database_verified": "Migrate and verify", "source_advanced": "Install the code",
    "static_collected": "Static files", "systemd_reconciled": "Service definitions", "services_restarted": "Restart services",
    "postflight_complete": "Final checks", "restoring_analyzer": "Prepare restoring", "staging_cleaned": "Restore analyzer, clean up",
}
UNRESOLVED = frozenset({"attention", "held", "unknown"})
RECOVERY_MANIFEST = Path("/var/lib/isadoraair/runtime-recovery/current/protected-updater/restore-manifest.json")
PRODUCT_DESCRIPTOR = Path(__file__).resolve().parent.parent / "deploy/updater_runtime/protected-runtime-descriptor.json"


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def only_payload(analyzer_now) -> bool:
    """Backups wait for the recovery payload and nothing else is outstanding. A unit that did not come back is named first
    in the updater's text ("... did not start again."); then, and whenever this is not certain, it stays Needs Attention."""
    now = _dict(analyzer_now)
    return (now.get("phase") == "attention" and now.get("waits_for_payload") is True
            and "did not start again" not in str(now.get("detail") or ""))


def describe(job, root_job=None, analyzer_now=None) -> dict:
    """Status line of one job. ``root_job``: the updater's own record; without it, what the audit row holds."""
    root = _dict(root_job)
    if "timings" not in root:
        root = {}                                        # an older updater: the page as it was
    analyzer, wait = _dict(root.get("analyzer")), _dict(root.get("analyzer_wait"))
    detail, tone = "", "neutral"
    if job.state == UpdateJobState.SUCCEEDED:
        status, tone = job.get_state_display(), "good"
        unresolved = analyzer.get("phase") in UNRESOLVED or (not root and job.progress_detail.startswith(NEEDS_ATTENTION))
        now = _dict(analyzer_now)
        if unresolved and now.get("phase") in {"none", "resumed"}:
            detail = "Background work needed attention after this update and has been restored since."
        elif unresolved and now.get("job_id") not in {None, str(job.id)}:
            detail = "Background work needed attention after this update. A later update has taken over from there."
        elif unresolved and only_payload(now):
            status, tone = PAYLOAD_NEEDED, "warning"
            detail = "The release is installed, and the analyzer is back. " + str(now.get("detail") or "")
        elif unresolved:
            status, tone = NEEDS_ATTENTION, "warning"
            detail = ("The release is installed. Background work is not fully back. " + str(analyzer.get("detail") or "")).strip()
        elif analyzer.get("detail"):
            detail = str(analyzer["detail"])
    elif job.state in UpdateJobState.TERMINAL:
        status, tone = STOPPED_STATUS.get(job.failure_classification, job.get_state_display()), "bad"
        if job.failure_classification in STOPPED_STATUS:
            tone = "warning"
        detail = PHASE_TEXT.get(root.get("failure_phase"), "")
        if analyzer.get("phase") in UNRESOLVED:
            status += " — Analyzer Held" if analyzer["phase"] == "held" else " — Analyzer needs attention"
            detail = f"{detail} {analyzer.get('detail', '')}".strip()
    else:
        reached = root.get("milestones") or []
        step = root.get("current_step")
        if step == "restoring_analyzer":
            status = "Restoring analyzer"
        elif "changes_started" in reached:
            status = "Applying update"
        elif step == "analyzer_quiet":
            status = "Analyzer quiesced"
        elif "waiting_for_analyzer" in reached:
            status = "Waiting for backup" if wait.get("work") == "backup" else "Waiting for analyzer"
            waited, limit = int(wait.get("waited") or 0), int(wait.get("limit") or 0)
            if wait.get("reason"):
                detail = (f"Waiting because {wait['reason']}. {waited // 60} min {waited % 60:02d} s of at most "
                          f"{limit // 60} min. Nothing has been changed yet.")
        else:
            status = "Preparing update" if root else job.get_state_display()
        if root.get("cancel_requested"):
            status, detail = "Cancelling", "The cancellation was accepted. Nothing will be changed."
    return {
        "status": status, "detail": detail[:1000], "tone": tone, "cancellable": root.get("cancellable") is True,
        "timings": [{"step": STEP_TEXT.get(item["step"], item["step"].replace("_", " ").capitalize()), "seconds": item["seconds"]}
                    for item in root.get("timings") or [] if isinstance(item, dict) and {"step", "seconds"} <= set(item)],
    }


def held_notice(readiness: dict, active_job) -> dict | None:
    """Background work that is held, or did not come back, while no update is running."""
    analyzer = _dict(readiness.get("analyzer"))
    if active_job is not None or analyzer.get("phase") not in UNRESOLVED | {"holding", "quiet", "resuming"}:
        return None
    attention = analyzer["phase"] == "attention"
    return {
        "title": "Backups wait for the recovery payload" if analyzer.get("waits_for_payload") else
                 "Background work needs attention" if attention else "Analyzer Held",
        "detail": str(analyzer.get("detail") or "An update was interrupted, and what it left is still being checked.")[:500],
        "consequence": ("The installed release and the database are fine. This is about the units named here only." if attention else
                        "New audio is not analyzed while the hold is in place. It is released only when the installed "
                        "release and the database are known to agree."
                        + (" Backups wait as well." if "start_backup" in readiness.get("abilities", ()) else "")),
        "can_recheck": "recheck_analyzer_hold" in readiness.get("abilities", ()),
    }


def recovery_payload_notice(manifest: Path = RECOVERY_MANIFEST, descriptor: Path = PRODUCT_DESCRIPTOR) -> dict | None:
    """Whether the disaster-recovery payload holds another updater generation than this release. A hint only: the backup's
    own validation decides, and it refuses a stale payload. One that is missing or cannot be read is not mentioned here;
    if backups wait for it, the updater says so (held_notice)."""
    try:
        active = json.loads(manifest.read_text(encoding="utf-8"))["active"]
        payload, held = int(active["generation"]), str(active["descriptor_sha256"])
        raw = descriptor.read_bytes()
        expected = int(json.loads(raw)["generation"])
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    if (payload, held) == (expected, hashlib.sha256(raw).hexdigest()):
        return None
    return {"payload_generation": payload, "installed_generation": expected}


def backup_status(readiness: dict, active_job) -> dict | None:
    """Three separate facts: the last backup that arrived at its destination, the last attempt, and the last time an
    archive was fetched back and checked. The first never stands for the last."""
    state = readiness.get("backup")
    if "start_backup" not in readiness.get("abilities", ()) or state == "unavailable":
        return None
    result = {"state": {"running": "Running", "idle": "Idle"}.get(state, "Unknown"), "problem": "", "running": state == "running",
              "can_start": state == "idle" and active_job is None
              and _dict(readiness.get("analyzer")).get("phase") in {"none", "resumed", "attention"}
              and not _dict(readiness.get("analyzer")).get("waits_for_payload")
              and recovery_payload_notice() is None}
    for name, read in (("attempt", backup_assurance.read_last_attempt), ("success", backup_assurance.read_last_success),
                       ("check", backup_assurance.read_roundtrip_last_success),
                       ("check_attempt", backup_assurance.read_roundtrip_last_attempt)):
        try:
            record = read()
        except (backup_assurance.AssuranceError, OSError):
            record, result["problem"] = None, "A backup record cannot be read."
        if record is not None:
            record = {**record, "when": parse_datetime(record.get("completed_at") or record.get("started_at") or "")}
        result[name] = record
    success, check = result["success"], result["check"]
    result["checked_is_latest"] = bool(success and check and check["remote_filename"] == success["remote_filename"])
    if state == "idle" and result["attempt"] and result["attempt"]["outcome"] == "running":
        result["attempt"]["outcome"] = "interrupted"
    return result
