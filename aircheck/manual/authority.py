"""Short durable PostgreSQL transactions for the manual recorder namespace."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as utc
import time
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.db import connection, transaction
from django.utils import timezone

from aircheck.manual import restart
from aircheck.models import (ManualCommandReceipt as Receipt, ManualOrphanStage, ManualRecording as Recording,
                            ManualRecordingLeg as Leg)

LOCK = 0x49534D4149524D32
RUNTIME_LEASE = LOCK + 1
RELEASED_OWNER = UUID(int=0)
TERMINAL_STAGE_REASONS = frozenset({"operator_stop", "operator_cancel", "disabled", "storage_unavailable",
                                    "authority_uncertain", "shutdown"})


class CommandConflict(ValueError):
    pass


def instant(ns):
    return datetime.fromtimestamp(ns / 10**9, utc.utc)


@contextmanager
def write_authority():
    with transaction.atomic(durable=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL synchronous_commit = on")
        cursor.execute("SET LOCAL statement_timeout = '1500ms'")
        cursor.execute("SET LOCAL lock_timeout = '750ms'")
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK])
        yield


def same_command(row, action, target, actor):
    return (row.action, str(row.target) if row.target else None, row.authority) == (action, target, actor)


class Authority:
    def __init__(self, boot_id, *, staging, station_zone, destination, register_library=False, clock=None):
        self.owner = uuid4()
        self.boot_id = boot_id
        self.staging = staging
        self.incumbent = None
        self.clock = clock or (lambda: restart.sample_clock(boot_id))
        self.zone = ZoneInfo(station_zone)
        self.destination = destination
        self.register_library = register_library

    @contextmanager
    def lease(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [RUNTIME_LEASE])
            if not cursor.fetchone()[0]:
                raise OSError("manual recording authority already has a live owner")
            try:
                yield
            finally:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [RUNTIME_LEASE])

    def initialize(self):
        """Reclaim under the service leases, with filesystem reads outside PostgreSQL locks."""
        old = Recording.objects.filter(open=True).exclude(owner=self.owner).first()
        if old is None:
            return
        reason, evidence = self.restart_disposition(old)
        with write_authority():
            root = Recording.objects.filter(pk=old.pk, open=True, owner=old.owner,
                                           current_leg_id=old.current_leg_id, state=old.state).first()
            if root is None:
                return
            if reason:
                self._cancel(root, reason, evidence)
            else:
                reason = self.continuation_refusal(root, evidence)
                if reason:
                    self._cancel(root, reason, {"interruption": evidence})
                else:
                    root.owner, root.state, root.interruption = self.owner, "waiting", evidence
                    root.save(update_fields=["owner", "state", "interruption"])
        if not reason:
            self.incumbent = str(root.pk), str(root.current_leg_id)

    def restart_disposition(self, root):
        leg = Leg.objects.filter(pk=root.current_leg_id, recording=root).first()
        if not leg or root.cancelled:
            return "continuation_cancellation_uncertain", {}
        manifest = leg.manifest
        try:
            if (manifest["stage"]["scope"] != self.staging.binding.scope()
                    or root.applied.get("destination") != self.destination):
                return "continuation_storage_unverified", {}
            marker = self.staging.cancellation(root.pk)
        except (OSError, KeyError) as exc:
            return "continuation_cancellation_uncertain", {"problem": str(exc)}
        if marker:
            reason = ("continuation_cancellation_uncertain" if marker["reason"] == "authority_uncertain"
                      else "continuation_cancelled_by_witness")
            return reason, {"witness": marker}
        if manifest.get("restart_contract") != 1:
            # Older accepted sessions had no restart/cancellation witness protocol.
            if root.state == "waiting" and root.owner == RELEASED_OWNER and root.interruption.get("clean_release"):
                return None, root.interruption
            return "continuation_unwitnessed_authority", {}
        if root.state == "waiting":
            if (root.interruption.get("ordinal") != leg.ordinal
                    or root.interruption.get("capture_generation") != manifest.get("capture_generation")):
                return "continuation_progress_unavailable", {}
            return None, root.interruption
        if root.state != "active" or leg.owner != root.owner or leg.state != "writing":
            return "continuation_progress_unavailable", {}
        try:
            with self.staging.existing(manifest) as stage:
                result = stage.read("result.json")
                if (result and result.get("recording_id") == str(leg.pk)
                        and (result.get("reason") in TERMINAL_STAGE_REASONS or result.get("stop_request"))):
                    return "continuation_cancelled_by_witness", {"terminal_reason": result.get("reason")}
                progress = restart.progress_witness(leg, root, stage)
        except (OSError, KeyError) as exc:
            return "continuation_progress_unavailable", {"problem": str(exc)}
        if not progress:
            return "continuation_progress_unavailable", {}
        return None, dict(progress, capture_generation=manifest["capture_generation"], ordinal=leg.ordinal,
                          reason="unexpected_restart", interruption_exact=False)

    def witness_cancellation(self, reason, *, target=None, evidence=None, fallback=None):
        # This cache only scopes negative evidence. It can never admit work.
        incumbent = self.incumbent or fallback
        if incumbent and (target is None or target in incumbent):
            return self.staging.record_cancellation(incumbent[0], reason, dict(evidence or {}, leg_id=incumbent[1]))
        return False

    def release_waiting(self):
        # Called only after command admission has been fenced and its thread
        # joined, with no live encoder or unresolved authority failure.
        with write_authority():
            root = self.waiting()
            if root:
                reason = self.continuation_refusal(root)
                if reason:
                    self._cancel(root, reason, {})
                else:
                    root.interruption = dict(root.interruption, clean_release=str(self.owner))
                    root.owner = RELEASED_OWNER
                    root.save(update_fields=["owner", "interruption"])

    def lookup(self, command, action, target, actor):
        row = Receipt.objects.filter(pk=command).first()
        if row:
            if not same_command(row, action, target, actor):
                raise CommandConflict("command ID already carries a different manual command or authority")
            return row.response

    def _respond(self, command, action, target, actor, arrival, response):
        response = dict(response, command_id=command)
        Receipt.objects.create(id=command, action=action, target=target, authority=actor,
                               requested=arrival, response=response)
        return response

    def refuse(self, command, action, target, actor, arrival, reason):
        with write_authority():
            return self.lookup(command, action, target, actor) or self._respond(
                command, action, target, actor, arrival, {"accepted": False, "reason": reason})

    def start(self, command, actor, arrival, manifest):
        with write_authority():
            response = self.lookup(command, "start", None, actor)
            if response is not None:
                return response
            if Recording.objects.filter(open=True).exists():
                return self._respond(command, "start", None, actor, arrival,
                                     {"accepted": False, "reason": "manual_recording_busy"})
            recording_id = UUID(manifest["recording_id"])
            when = instant(arrival["utc_ns"])
            name = when.astimezone(self.zone).strftime("manual-aircheck-%Y%m%d-%H%M%S") + f"-{recording_id.hex}"
            applied = {"configuration": manifest["configuration"], "station": manifest["source"]["station"],
                       "destination": self.destination, "register_library": self.register_library,
                       "station_zone": self.zone.key}
            root = Recording.objects.create(id=recording_id, requested_at=when, current_leg_id=recording_id,
                                            owner=self.owner, name=name, authority=actor, applied=applied)
            self._leg(root, manifest, when)
            response = self._respond(command, "start", None, actor, arrival,
                                     {"accepted": True, "recording_id": str(root.pk), "leg_id": str(root.pk),
                                      "acceptance_ns": time.monotonic_ns() - arrival["mono_ns"]})
        self.incumbent = str(root.pk), str(root.pk)
        return response

    def _leg(self, root, manifest, when):
        Leg.objects.create(id=manifest["recording_id"], recording=root, ordinal=manifest["continuation_index"],
                           predecessor_id=manifest["predecessor_id"], started_at=when, owner=self.owner,
                           manifest=manifest)
        ManualOrphanStage.objects.filter(pk=manifest["recording_id"]).delete()

    def _cancel(self, root, reason, evidence):
        if root.open:
            root.open = False
            root.state = "ended"
            root.cancelled = dict(evidence, reason=reason, committed_utc=timezone.now().isoformat())
            root.save(update_fields=["open", "state", "cancelled"])

    def cancel(self, reason):
        with write_authority():
            row = Recording.objects.filter(open=True, owner=self.owner).first()
            if row:
                self._cancel(row, reason, {})
        self.incumbent = None

    def stop(self, command, target, actor, arrival, evidence, *, action="stop"):
        with write_authority():
            reply = self.lookup(command, action, target, actor)
            if reply:
                return reply
            root = Recording.objects.filter(open=True, owner=self.owner).first()
            if root is None or target not in (str(root.pk), str(root.current_leg_id)):
                return self._respond(command, action, target, actor, arrival,
                                     {"accepted": False, "reason": "manual_recording_is_not_active"})
            self._cancel(root, "operator_stop" if action == "stop" else "operator_cancel",
                         dict(evidence, requested=arrival, authority=actor,
                                                     command_id=command, leg_id=str(root.current_leg_id)))
            response = self._respond(command, action, target, actor, arrival,
                                     {"accepted": True, "recording_id": str(root.pk), "leg_id": str(root.current_leg_id),
                                      "acceptance_ns": time.monotonic_ns() - arrival["mono_ns"]})
        self.incumbent = None
        return response

    def source_closed(self, leg_id, result, interruption):
        with write_authority():
            leg = Leg.objects.filter(pk=leg_id, owner=self.owner, state="writing").select_related("recording").first()
            if not leg:
                return
            root = leg.recording
            if root.open and root.current_leg_id == leg.pk and root.owner == self.owner:
                if interruption:
                    root.state = "waiting"
                    root.interruption = interruption
                    root.save(update_fields=["state", "interruption"])
                else:
                    self._cancel(root, result["reason"], {})
            normal = (result.get("state") == "staged" and result.get("encoder_exit") == 0
                      and root.cancelled.get("reason") == "operator_stop"
                      and root.cancelled.get("leg_id") == str(leg.pk))
            leg.result = result
            leg.state = "pending" if normal else "recovery"
            leg.recovered = not normal
            leg.due = timezone.now()
            leg.save(update_fields=["result", "state", "recovered", "due"])
        if not root.open and self.incumbent == (str(root.pk), str(leg.pk)):
            self.incumbent = None

    def waiting(self):
        return Recording.objects.filter(open=True, owner=self.owner, state="waiting").first()

    def continuation_refusal(self, root, evidence=None):
        reason = restart.timing_refusal(root.interruption if evidence is None else evidence, self.clock())
        if reason:
            return reason
        window = timezone.now() - timedelta(hours=24)
        if Leg.objects.filter(ordinal__gt=0, started_at__gte=window).count() >= 10:
            return "continuation_limit"

    def expire(self, root_id):
        with write_authority():
            root = self.waiting()
            if root and root.pk == root_id:
                reason = self.continuation_refusal(root)
                if reason:
                    self._cancel(root, reason, {})
            else:
                return None
        if reason:
            self.incumbent = None
        return reason

    def continue_recording(self, manifest):
        marker = self.staging.cancellation(manifest["root_id"])
        with write_authority():
            root = self.waiting()
            if (not root or str(root.pk) != manifest["root_id"]
                    or str(root.current_leg_id) != manifest["predecessor_id"]
                    or manifest["continuation_index"] != root.interruption["ordinal"] + 1
                    or manifest["capture_generation"] == root.interruption["capture_generation"]):
                return False
            reason = self.continuation_refusal(root)
            if marker or reason:
                self._cancel(root, "continuation_cancelled_by_witness" if marker else reason, {"witness": marker})
                return False
            self._leg(root, manifest, timezone.now())
            root.current_leg_id = manifest["recording_id"]
            root.state = "active"
            root.save(update_fields=["current_leg_id", "state"])
        self.incumbent = str(root.pk), str(root.current_leg_id)
        return True

    def status(self):
        root = Recording.objects.filter(open=True).values("id", "state", "requested_at", "current_leg_id").first()
        if root:
            root = dict(root, id=str(root["id"]), current_leg_id=str(root["current_leg_id"]),
                        requested_at=root["requested_at"].isoformat())
        jobs = Leg.objects.select_related("recording").order_by("-started_at")[:8]
        recent = []
        for job in jobs:
            result = job.result
            recent.append({"id": str(job.pk), "recording_id": str(job.recording_id), "ordinal": job.ordinal,
                           "state": job.state, "claimed": job.claim is not None, "recovered": job.recovered,
                           "problem": job.problem, "library_state": job.library_state, "publication": job.publication,
                           "configuration": job.manifest.get("configuration"),
                           "requested_start_at": job.recording.requested_at.isoformat(),
                           "requested_stop": job.recording.cancelled.get("requested"),
                           "cancellation_reason": job.recording.cancelled.get("reason"),
                           "recording_bounds": {k: result.get(k) for k in (
                               "accepted_first_sample", "accepted_end_sample", "pre_roll_frames", "post_roll_frames")}})
        orphan_ids = list(ManualOrphanStage.objects.order_by("-discovered_at").values_list("id", flat=True)[:8])
        return {"intent": root, "recent_legs": recent, "recent_orphan_ids": orphan_ids}
