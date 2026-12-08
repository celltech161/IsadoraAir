"""Short durable PostgreSQL transactions for the manual recorder namespace."""

from contextlib import contextmanager
import logging
from datetime import datetime, timedelta, timezone as utc
import time
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.db import connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from aircheck.manual import protocol, restart
from aircheck.models import (ManualCommandReceipt as Receipt, ManualOrphanStage, ManualRecording as Recording,
                            ManualRecordingLeg as Leg, RecordingCoverage, RecordingOccurrence)

logger = logging.getLogger(__name__)

LOCK = 0x49534D4149524D32
RUNTIME_LEASE = LOCK + 1
RELEASED_OWNER = UUID(int=0)
DURATION_LIMIT = "duration_limit"
# Only these ends can publish a healthy source as a normal (not recovered) recording.
NORMAL_END_REASONS = frozenset({"operator_stop", DURATION_LIMIT})
TERMINAL_STAGE_REASONS = frozenset({"operator_stop", "operator_cancel", "disabled", "storage_unavailable",
                                    "authority_uncertain", "shutdown", DURATION_LIMIT})
MIN_REMAINDER_NS = 10**9
# The unit's start limit allows three starts in ten minutes. A recording whose
# continuation keeps ending the recorder must give up before that is used up.
# The marker (applied["recovered"]) records a recovery from an unclean exit. It is
# written when that recovery's first continuation attempt begins, before staging
# that can block, not when ownership is taken: holding the recording, for example
# until capture is available again, is not an attempt (r0155 operator decision).
RECOVERY_SPACING_NS = 10 * 60 * 10**9
REPEATED_RESTART = "continuation_repeated_restart"


class CommandConflict(ValueError):
    pass


def instant(ns):
    return datetime.fromtimestamp(ns / 10**9, utc.utc)


@contextmanager
def write_authority(*, durable=True):
    with transaction.atomic(durable=durable), connection.cursor() as cursor:
        cursor.execute("SET LOCAL synchronous_commit = on")
        cursor.execute("SET LOCAL statement_timeout = '1500ms'")
        cursor.execute("SET LOCAL lock_timeout = '750ms'")
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK])
        yield


def same_command(row, action, target, actor, parameters=None, control=None):
    return ((row.action, str(row.target) if row.target else None, row.authority) == (action, target, actor)
            and row.requested.get("parameters") == parameters and row.requested.get("control") == control)


# Corrections D7: why an ordinary (scope "own") Stop or Cancel is refused. The texts are the operator's.
CONTROL_REFUSALS = {
    "scheduled_recording": "Scheduled recording in progress. You are not authorized to stop this recording.",
    "another_users_recording": "Recording initiated by another user. You are not authorized to stop this recording.",
    "unknown_recording_owner": "This recording's owner cannot be confirmed. You are not authorized to stop this recording.",
    "scheduled_coverage_active": ("Your recording is carrying scheduled program coverage. "
                                  "Stopping is currently unavailable."),
}


def control_refusal(root, actor):
    """Why ``actor`` may not stop ``root`` on its own authority, or None. Call with the authority lock held.

    The opener is ManualRecording.authority (the initiating account), never ManualRecording.owner (the
    recorder runtime instance). It does not change on continuation, recovery or runtime takeover."""
    opener = root.authority or ""
    if opener.startswith(protocol.SCHEDULER_PREFIX):
        return "scheduled_recording"
    if not protocol.USER_ACTOR.fullmatch(opener):
        return "unknown_recording_owner"
    if opener != actor:
        return "another_users_recording"
    if RecordingCoverage.objects.filter(recording=root, ended_at__isnull=True,
                                        occurrence__state__in=RecordingOccurrence.ACTIVE_STATES).exists():
        return "scheduled_coverage_active"
    return None


def normal_completion(result, cancelled, leg_id):
    """A closed leg is complete only with healthy terminal evidence and a normal, committed end."""
    return (result.get("state") == "staged" and result.get("encoder_exit") == 0
            and cancelled.get("reason") in NORMAL_END_REASONS and cancelled.get("leg_id") == str(leg_id))


def limit_evidence(result, leg_id):
    return {"leg_id": str(leg_id), "requested": result.get("ended_clock"), "authority": "recorder"}


class Authority:
    def __init__(self, boot_id, *, staging, station_zone, destination, register_library=False, library_category_id=None,
                 clock=None, configuration_guard=None):
        self.owner = uuid4()
        self.boot_id = boot_id
        self.staging = staging
        self.incumbent = None
        self.clock = clock or (lambda: restart.sample_clock(boot_id))
        self.zone = ZoneInfo(station_zone)
        self.destination = destination
        self.register_library = register_library
        self.library_category_id = library_category_id
        self.configuration_guard = configuration_guard or (lambda *, continuing: None)
        # The root this process took over after an unclean exit, until its marker is written.
        self.unclean_takeover = None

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
            guard = self.configuration_guard(continuing=True)
            if guard:
                reason, evidence = guard, {}
            if reason:
                self._cancel(root, reason, evidence)
            else:
                clean = (root.state == "waiting" and root.owner == RELEASED_OWNER
                         and bool(root.interruption.get("clean_release")))
                now = self.clock()
                reason = (self.continuation_refusal(root, evidence)
                          or (None if clean else self.repeated_restart(root, now)))
                if reason:
                    self._cancel(root, reason, {"interruption": evidence})
                else:
                    # Taking ownership leaves the restart marker as it is; the first
                    # continuation attempt of an unclean recovery writes it.
                    root.owner, root.state, root.interruption = self.owner, "waiting", evidence
                    root.save(update_fields=["owner", "state", "interruption"])
                    if not clean:
                        self.unclean_takeover = root.pk
        if not reason:
            self.incumbent = str(root.pk), str(root.current_leg_id)

    def repeated_restart(self, root, now):
        """Refuse a second unclean exit within ten minutes of the first recovery's attempt, in one boot."""
        prior = root.applied.get("recovered")
        if (prior and prior["boot_id"] == now["boot_id"]
                and now["mono_ns"] - prior["mono_ns"] < RECOVERY_SPACING_NS):
            return REPEATED_RESTART

    def begin_attempt(self, root_id):
        """Before staging a continuation: write the marker of an unclean recovery, durably.

        Only the first attempt after an unclean takeover writes it, and a marker
        from this boot still inside the spacing is kept. Clean takeovers and later
        attempts change nothing. False if the intent is no longer ours.
        """
        with write_authority():
            root = self.waiting()
            if root is None or root.pk != root_id:
                return False
            if self.unclean_takeover == root.pk:
                now = self.clock()
                if not self.repeated_restart(root, now):
                    root.applied = dict(root.applied, recovered={key: now[key] for key in ("boot_id", "mono_ns")})
                    root.save(update_fields=["applied"])
        self.unclean_takeover = None
        return True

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
                if (result and result.get("recording_id") == str(leg.pk) and result.get("reason") == DURATION_LIMIT
                        and result.get("state") == "staged" and result.get("encoder_exit") == 0
                        and not result.get("stop_request")):
                    # The limit ended a healthy source; only its database close is missing.
                    return DURATION_LIMIT, limit_evidence(result, leg.pk)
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

    def witness_attempt(self, root_id, leg_id):
        """Negative evidence for one attempted admission, independent of the cache."""
        return self.staging.record_cancellation(root_id, "authority_uncertain", {"leg_id": leg_id})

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

    def lookup(self, command, action, target, actor, parameters=None, control=None):
        row = Receipt.objects.filter(pk=command).first()
        if row:
            if not same_command(row, action, target, actor, parameters, control):
                raise CommandConflict("command ID already carries a different manual command or authority")
            return row.response

    def _respond(self, command, action, target, actor, arrival, response):
        response = dict(response, command_id=command)
        Receipt.objects.create(id=command, action=action, target=target, authority=actor,
                               requested=arrival, response=response)
        return response

    def refuse(self, command, action, target, actor, arrival, reason):
        with write_authority():
            return self.lookup(command, action, target, actor, arrival.get("parameters"),
                               arrival.get("control")) or self._respond(
                command, action, target, actor, arrival, {"accepted": False, "reason": reason})

    def start(self, command, actor, arrival, manifest):
        with write_authority():
            response = self.lookup(command, "start", None, actor, arrival.get("parameters"), arrival.get("control"))
            if response is not None:
                return response
            problem = self.configuration_guard(continuing=False)
            if problem:
                return self._respond(command, "start", None, actor, arrival, {"accepted": False, "reason": problem})
            if Recording.objects.filter(open=True).exists():
                return self._respond(command, "start", None, actor, arrival,
                                     {"accepted": False, "reason": "manual_recording_busy"})
            occurrence = None
            if actor.startswith(protocol.SCHEDULER_PREFIX):
                occurrence = RecordingOccurrence.objects.select_for_update().filter(
                    pk=actor[len(protocol.SCHEDULER_PREFIX):]).first()
                if occurrence and (occurrence.state not in RecordingOccurrence.ACTIVE_STATES
                                   or occurrence.outcome.get("final_reason")):
                    return self._respond(command, "start", None, actor, arrival,
                                         {"accepted": False, "reason": "scheduled_occurrence_cancelled"})
                if occurrence and occurrence.evidence.get("duration_deadline_utc_ns") is not None:
                    rollover = {"cut_utc_ns": occurrence.evidence.get("resume_utc_ns"),
                                "deadline_utc_ns": occurrence.evidence["duration_deadline_utc_ns"]}
                    if (arrival.get("parameters") or {}).get("rollover") != rollover:
                        return self._respond(command, "start", None, actor, arrival,
                                             {"accepted": False, "reason": "scheduled_duration_budget_changed"})
            recording_id = UUID(manifest["recording_id"])
            when = instant(arrival["utc_ns"])
            prefix = manifest.get("name_prefix") or when.astimezone(self.zone).strftime("manual-aircheck-%Y%m%d-%H%M%S")
            name = f"{prefix}-{recording_id.hex}"
            applied = {"configuration": manifest["configuration"], "station": manifest["source"]["station"],
                       "destination": self.destination, "register_library": self.register_library,
                       "library_category_id": self.library_category_id, "station_zone": self.zone.key,
                       "max_seconds": manifest["span"]["limit_seconds"],
                       "hold_back_seconds": manifest["hold_back_seconds"]}
            if occurrence:
                applied["scheduled_library"] = occurrence.library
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

    def stop(self, command, target, actor, arrival, evidence, *, action="stop", effects=None):
        """Commit an operator Stop/Cancel. A user command under the D7 contract (``arrival["control"]``) is
        authorized here, inside the serialized authority and with the root row locked, before ``effects``
        (the cancellation witness and PCM cut) run and before anything is committed; a refusal has no
        effect beyond its receipt. Scheduler coverage attaches under this same lock (Coordinator.attach)."""
        control = arrival.get("control")
        with write_authority():
            reply = self.lookup(command, action, target, actor, arrival.get("parameters"), control)
            if reply:
                return reply
            root = Recording.objects.select_for_update(of=("self",)).filter(open=True, owner=self.owner).first()
            if root is None or target not in (str(root.pk), str(root.current_leg_id)):
                return self._respond(command, action, target, actor, arrival,
                                     {"accepted": False, "reason": "manual_recording_is_not_active"})
            audit = {}
            if control is not None:
                refusal = control_refusal(root, actor)
                if refusal and control.get("scope") != "override":
                    return self._respond(command, action, target, actor, arrival,
                                         {"accepted": False, "reason": refusal,
                                          "message": CONTROL_REFUSALS[refusal]})
                audit = {"control": {"scope": control.get("scope"), "overrode": refusal, "root": str(root.pk)}}
                if refusal:
                    logger.warning("aircheck override %s: actor=%s root=%s overrode=%s command=%s",
                                   action, actor, root.pk, refusal, command)
            if effects is not None:
                evidence = effects(root)
            self._cancel(root, "operator_stop" if action == "stop" else "operator_cancel",
                         dict(evidence, requested=arrival, authority=actor, **audit,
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
                    self._cancel(root, result["reason"], limit_evidence(result, leg.pk)
                                 if result["reason"] == DURATION_LIMIT else {})
            normal = normal_completion(result, root.cancelled, leg.pk)
            leg.result = result
            leg.state = "pending" if normal else "recovery"
            leg.recovered = not normal
            leg.due = timezone.now()
            leg.save(update_fields=["result", "state", "recovered", "due"])
        if not root.open and self.incumbent == (str(root.pk), str(leg.pk)):
            self.incumbent = None

    def opening_authority(self, target):
        """Who opened the open recording named by ``target``, or None if it is not open here."""
        root = Recording.objects.filter(open=True, owner=self.owner).first()
        if root and target in (str(root.pk), str(root.current_leg_id)):
            return root.authority

    def previous_span(self, root):
        manifest = Leg.objects.filter(pk=root.current_leg_id, recording=root).values_list("manifest", flat=True).first()
        return (manifest or {}).get("span")

    def span_after(self, root, witness, now):
        """(limit_ns, elapsed_ns) of a limited recording, or None if it was accepted without a limit."""
        limit = root.applied.get("max_seconds")
        if limit is None:
            return None
        return limit * 10**9, restart.consumed_ns(limit, self.previous_span(root), witness, now)

    def continuation_span(self, root):
        """What the next leg needs to charge the span at its own first sample.

        The offset is not computed here: staging still has to be prepared, and the
        time that takes belongs to the recording. ``established`` is the charge
        already known before staging; the leg is charged at least that, carried
        forward monotonically, so a clock correction during staging cannot add time.
        """
        limit = root.applied.get("max_seconds")
        span = {"limit_seconds": limit, "previous": self.previous_span(root), "witness": root.interruption}
        if limit is not None:
            now = self.clock()
            span["established"] = {"mono_ns": now["mono_ns"],
                                   "offset_ns": restart.consumed_ns(limit, span["previous"], root.interruption, now)}
        return span

    def admitted(self, root, manifest):
        """The manifest as admitted: its first sample also dated by the clock at this commit.

        A clock corrected since the reservation, such as time synchronization stepping
        the RTC forward, can only add to the charge, never remove it. The persisted
        span and the running sample limit then both carry the later dating.
        """
        span, limit = manifest["span"], root.applied.get("max_seconds")
        origin, now = span["origin"], self.clock()
        if limit is None or origin["boot_id"] != now["boot_id"]:
            return manifest
        dated = dict(origin, utc_ns=max(origin["utc_ns"], origin["mono_ns"] + now["utc_ns"] - now["mono_ns"]))
        offset = restart.consumed_ns(limit, self.previous_span(root), root.interruption, dated)
        if offset <= span["offset_ns"]:
            return manifest
        return dict(manifest, span=dict(span, offset_ns=offset, origin=dated))

    def span_refusal(self, root, span):
        """The offset a continuation manifest persists must be at least the proven one, with time left.

        It can be more: the leg also carries forward the charge established before staging.
        """
        limit = root.applied.get("max_seconds")
        if limit is None:
            return None if span.get("limit_seconds") is None else "continuation_duration_unproven"
        origin = span.get("origin")
        if not restart.valid_clock(origin):
            return "continuation_duration_unproven"
        proven = restart.consumed_ns(limit, self.previous_span(root), root.interruption, origin)
        offset = span.get("offset_ns")
        if span.get("limit_seconds") != limit or type(offset) is not int or offset < proven:
            return "continuation_duration_unproven"
        if limit * 10**9 - offset < MIN_REMAINDER_NS:
            return DURATION_LIMIT

    def waiting(self):
        return Recording.objects.filter(open=True, owner=self.owner, state="waiting").first()

    def continuation_refusal(self, root, evidence=None):
        witness = root.interruption if evidence is None else evidence
        now = self.clock()
        reason = restart.timing_refusal(witness, now)
        if reason:
            return reason
        span = self.span_after(root, witness, now)
        if span and span[0] - span[1] < MIN_REMAINDER_NS:
            return DURATION_LIMIT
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

    def decline(self, root_id, reason):
        """End a waiting recording that its scheduler judged ineligible to continue."""
        with write_authority():
            root = self.waiting()
            if root is None or root.pk != root_id:
                return False
            self._cancel(root, reason, {"declined_by": "scheduler"})
        self.incumbent = None
        return True

    def continue_recording(self, manifest):
        marker = self.staging.cancellation(manifest["root_id"])
        with write_authority():
            root = self.waiting()
            if (not root or str(root.pk) != manifest["root_id"]
                    or str(root.current_leg_id) != manifest["predecessor_id"]
                    or manifest["continuation_index"] != root.interruption["ordinal"] + 1
                    or manifest["capture_generation"] == root.interruption["capture_generation"]):
                return False
            if self.configuration_guard(continuing=True):
                return False
            reason = self.continuation_refusal(root) or self.span_refusal(root, manifest.get("span") or {})
            if marker or reason:
                self._cancel(root, "continuation_cancelled_by_witness" if marker else reason, {"witness": marker})
                return False
            manifest = self.admitted(root, manifest)
            span = manifest["span"]
            limit = span["limit_seconds"]
            if limit is not None and limit * 10**9 - span["offset_ns"] < MIN_REMAINDER_NS:
                self._cancel(root, DURATION_LIMIT, {})
                return False
            self._leg(root, manifest, timezone.now())
            root.current_leg_id = manifest["recording_id"]
            root.state = "active"
            root.save(update_fields=["current_leg_id", "state"])
        self.incumbent = str(root.pk), str(root.current_leg_id)
        return manifest

    def status(self, focus_root=None):
        root = Recording.objects.filter(open=True).first()
        intent = ({"id": str(root.pk), "state": root.state, "requested_at": root.requested_at.isoformat(),
                   "current_leg_id": str(root.current_leg_id),
                   "preset": root.applied.get("configuration", {}).get("preset")} if root else None)
        jobs = list(Leg.objects.select_related("recording").order_by("-started_at")[:8])
        # A post-roll/draining leg remains the focused timeline after durable
        # Stop. A newer open root always takes precedence over background work.
        timeline_root = root
        if timeline_root is None and focus_root:
            timeline_root = Recording.objects.filter(pk=focus_root).first()
        if timeline_root is None and jobs:
            timeline_root = jobs[0].recording
        timeline = logical_timeline(timeline_root)
        recent = []
        for job in jobs:
            result = job.result
            recent.append({"id": str(job.pk), "recording_id": str(job.recording_id), "ordinal": job.ordinal,
                           "state": job.state, "claimed": job.claim is not None, "recovered": job.recovered,
                           "problem": job.problem or result.get("error"), "library_state": job.library_state, "publication": job.publication,
                           "configuration": job.manifest.get("configuration"),
                           "requested_start_at": job.recording.requested_at.isoformat(),
                           "requested_stop": job.recording.cancelled.get("requested"),
                           "cancellation_reason": job.recording.cancelled.get("reason"),
                           "recording_bounds": {k: result.get(k) for k in (
                               "accepted_first_sample", "accepted_end_sample", "pre_roll_frames", "post_roll_frames")}})
        orphan_ids = list(ManualOrphanStage.objects.order_by("-discovered_at").values_list("id", flat=True)[:8])
        pending = Leg.objects.filter(state__in=("pending", "recovery", "publishing")).exists()
        published = (Leg.objects.filter(state="published").order_by("-started_at")
                     .values("id", "recording_id", "ordinal", "state", "publication", "recovered", "library_state")
                     .first())
        if published:
            published.update(id=str(published["id"]), recording_id=str(published["recording_id"]))
        return {"intent": intent, "timeline": timeline, "recent_legs": recent,
                "recent_orphan_ids": orphan_ids, "pending_finalization": pending, "last_published": published}


def logical_timeline(root):
    if root is None:
        return None
    end = timezone.now()
    if not root.open:
        requested = (root.cancelled.get("requested") or {}).get("utc_ns")
        if isinstance(requested, int):
            end = instant(requested)
        elif root.cancelled.get("committed_utc"):
            end = parse_datetime(root.cancelled["committed_utc"]) or end
        else:
            return None
    return {"root_id": str(root.pk), "elapsed_seconds": max(0, (end - root.requested_at).total_seconds()),
            "running": root.open, "has_gap": bool(root.interruption)}
