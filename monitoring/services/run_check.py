"""Default "/run" tmpfs capacity MonitorCheck, provisioned by Monitoring.

``/run`` is the tmpfs that holds the encoder state, the Liquidsoap scripts and the
independent recorder's socket directory, so a default capacity check on it
belongs to Monitoring itself.  Until 2.1-A this was seeded as a side effect of the
Legacy Aircheck recovery timer (``aircheck.services.recovery``), which is retired;
the idempotent responsibility moved here unchanged and runs once when the
monitoring service starts.  Existing rows -- the canonical one or an operator's
own equivalent -- are never altered or renamed.
"""
RUN_TMPFS_MONITOR_CHECK_NAME = "Disk: /run (runtime tmpfs)"
RUN_TMPFS_MONITOR_CHECK_DEFAULTS = {
    "kind": "disk",
    "sort_order": 70,
    "disk_path": "/run",
    "warning_threshold": 60.0,
    "critical_threshold": 75.0,
}


def ensure_run_tmpfs_monitor_check():
    """Idempotently provision the default ``/run`` capacity MonitorCheck.

    A single kind="disk", disk_path="/run" query covers both "the canonical named
    row exists" and "an operator already has an equivalent /run disk check under
    another name": either way nothing is created.  No field of an existing row is
    ever touched; only the genuine absence of any /run disk check is filled.

    Never raises -- a dashboard check must not prevent monitoring from starting.
    Returns True if a row was created."""
    from monitoring.models import MonitorCheck, emit_event

    try:
        if MonitorCheck.objects.filter(kind="disk", disk_path="/run").exists():
            return False
        _, created = MonitorCheck.objects.get_or_create(
            name=RUN_TMPFS_MONITOR_CHECK_NAME,
            defaults=RUN_TMPFS_MONITOR_CHECK_DEFAULTS,
        )
        return created
    except Exception as exc:
        emit_event(
            category="monitor", level="warning",
            title="Monitoring could not provision the default /run capacity check",
            detail={"error": str(exc)[:300]},
            dedupe_key="monitor|run-check-provision-failed",
        )
        return False
