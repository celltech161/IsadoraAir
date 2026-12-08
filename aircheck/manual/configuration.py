"""Station configuration validation and application for the manual recorder."""

import os
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError

from aircheck.manual import storage
from aircheck.manual.config import Config, Preset, RATES
from aircheck.models import ManualAircheckConfig, ManualRecording
from hardware.models import AudioPipeline


def requested_configuration():
    return ManualAircheckConfig.objects.select_related("library_category").filter(pk=1).first() or ManualAircheckConfig()


def native_rate():
    return AudioPipeline.objects.filter(pk=1).values_list("sample_rate", flat=True).first()


def validate_configuration(config):
    errors = {}
    for field in ("staging_directory", "destination"):
        path = getattr(config, field)
        if not os.path.isabs(path) or os.path.normpath(path) != path or path == "/" or "\x00" in path:
            errors[field] = "Use an absolute, normalized persistent directory."
        elif (any(Path(path).resolve().is_relative_to(prefix) for prefix in storage.VOLATILE_PREFIXES)
              or (os.path.exists(path) and (not os.path.isdir(path) or storage.volatile_reason(path)))):
            errors[field] = "Use a directory on persistent storage."
    for field in ("staging_mount", "destination_mount"):
        value = getattr(config, field)
        if value != value.strip() or any(ord(c) < 32 for c in value) or value in ("UUID=", "PARTUUID="):
            errors[field] = "Use the configured mount source or a complete UUID= or PARTUUID= identity."
    if config.enabled and not config.staging_mount:
        errors["staging_mount"] = "Set the verified persistent mount identity before enabling."
    if config.register_library:
        if not config.library_category_id:
            errors["library_category"] = "Select the existing Library category for this destination."
        else:
            root = Path(settings.LIBRARY_ROOT).resolve()
            dest = Path(config.destination).resolve()
            if not dest.is_relative_to(root) or not dest.relative_to(root).parts \
                    or dest.relative_to(root).parts[0] != config.library_category.code:
                errors["destination"] = "Place the destination under the selected Category directory in the Library."
    if errors:
        raise ValidationError(errors)


def storage_settings(config):
    return (config.staging_directory, config.staging_mount, config.destination,
            config.destination_mount or config.staging_mount)


def recording_settings(config, rate):
    return Config(rate, Preset(config.preset), config.pre_roll, config.post_roll, enabled=config.enabled,
                  max_duration_minutes=config.max_duration_minutes)


class LiveConfiguration:
    """Apply settings at the recorder boundary and fence stale new admissions."""

    def __init__(self, config, rate):
        self.bound = storage_settings(config)
        self.rate = rate
        self.config = config

    def storage_problem(self, requested, rate):
        if storage_settings(requested) != self.bound or rate != self.rate:
            return "Recorder service reconciliation required for changed storage or station rate."

    def guard(self, *, continuing):
        requested = requested_configuration()
        if not requested.enabled:
            return "disabled"
        problem = self.storage_problem(requested, native_rate())
        if problem:
            return problem
        if not continuing and (recording_settings(requested, self.rate) != recording_settings(self.config, self.rate)
                               or requested.register_library != self.config.register_library
                               or requested.library_category_id != self.config.library_category_id):
            return "manual_configuration_reconciling"

    def reconcile(self, recorder):
        try:
            requested = requested_configuration()
            problem = self.storage_problem(requested, native_rate())
            # A fast re-enable cannot undo a durable disable of the previous root.
            incumbent = recorder.authority.incumbent
            disabled = incumbent and ManualRecording.objects.filter(
                pk=incumbent[0], open=False, cancelled__reason="disabled").exists()
            if disabled:
                recorder.apply_durable_disable(incumbent[0])
            recorder.set_configuration_issue(problem if requested.enabled else None)
            updated = recording_settings(requested, self.rate)
            if updated != recorder.config:
                resolved = recorder.verifier.resolve(updated)
                if resolved is None:
                    # Verification continues off this thread. The previous settings stay
                    # applied and guard() refuses new Starts until the new ones are.
                    return
                recorder.configure(updated, durable_disable=False, resolved=resolved)
            self.config = requested
            recorder.authority.register_library = requested.register_library
            recorder.authority.library_category_id = requested.library_category_id
        except DatabaseError as exc:
            recorder.authority_fault(exc)


def retry_state(leg):
    """The stage a failed leg had reached, from its durable disposition."""
    if leg.publication:
        return "publishing"
    if leg.recovered:
        return "recovery"
    # Source closure and source reconciliation both record a result. Without one,
    # an interrupted source was never reconciled, so it goes back through that
    # check instead of being treated as a normally completed recording.
    return "pending" if leg.result else "writing"


def apply_admin_action(leg_ids, action, *, user=None):
    """Queue eligible legs for the worker. 2.1-B Release D corrections: an intentionally deleted recording
    (a deletion marker) is never queued for registration (D5.3), a recovered recording is registered only with
    a review of exactly its publication -- ``review_recovered`` records the administrator's (D5.4) -- and
    ``retry_library`` never bypasses that review."""
    from django.utils import timezone

    from aircheck.manual.authority import write_authority
    from aircheck.models import ManualRecordingLeg
    from aircheck.scheduling.files import review_record, reviewed

    changed = 0
    with write_authority():
        rows = ManualRecordingLeg.objects.filter(pk__in=leg_ids, claim__isnull=True).order_by("pk")[:100]
        for leg in rows:
            deleted = bool((leg.publication or {}).get("deletion"))
            if action == "retry_finalization" and leg.state in ("quarantined", "missing"):
                fields = {"state": retry_state(leg)}
            elif (action == "retry_library" and leg.state == "published" and leg.library_state == "failed"
                  and not deleted and reviewed(leg)):
                fields = {"library_state": "pending"}
            elif (action == "review_recovered" and leg.state == "published" and leg.recovered and not deleted
                  and leg.library_state in ("review", "disabled", "failed") and user is not None):
                fields = {"library_state": "pending",
                          "publication": dict(leg.publication, review=review_record(leg, user.get_username()))}
            else:
                continue
            changed += ManualRecordingLeg.objects.filter(pk=leg.pk, claim__isnull=True).update(
                **fields, attempts=0, due=timezone.now(), problem="")
    return changed
