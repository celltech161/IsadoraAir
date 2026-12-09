"""The scheduled-recording coordinator.

One thread inside the recorder service (``manual-scheduler``), with its own
database connection. Each tick it:

1. materializes the occurrences due soon (every ``REFRESH`` seconds);
2. settles coverage: links Starts that were accepted, closes coverage whose
   recording closed, and decides whether an interrupted occurrence may get a
   new recording;
3. establishes each occurrence's boundaries -- program evidence for
   follow-program occurrences, the window for follow-clock ones;
4. finalizes ended occurrences from the recorder's own capture evidence;
5. acts through the recorder's existing scheduler commands: at most one open
   recording ever exists (the recorder enforces it); overlapping occurrences
   ride on one recording (combined) when a successor is due before Stop.

Both timing modes apply the station's pre-roll and post-roll handles. Follow
Program anchors them to actual air: the opening Start (never a resumed
remainder or a rollover) reaches back by the pre-roll, and Stop lands at the
actual end plus the greater of the post-roll and the closing safety margin.
The wanted coverage window stays the program itself; ``outcome["handles"]``
reports how much of each handle was actually captured.

It never calls the playback engine and never blocks playout: the engine
already writes everything read here. Every command carries a durable ID
derived from the occurrence (uuid5), stored *before* it is sent, so a resend
after any interruption is answered from the recorder's receipt instead of
starting a second recording. A failure in this thread is caught, reported
and retried with backoff; it cannot stop the recorder or its manual controls.
"""
from __future__ import annotations

import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from aircheck.manual import protocol
from aircheck.manual.config import HOLD_BACK_SECONDS, RING_SECONDS
from aircheck.models import (ManualAircheckConfig, ManualCommandReceipt, ManualRecording, ManualRecordingLeg,
                             RecordingCoverage, RecordingOccurrence)
from aircheck.scheduling import evidence
from aircheck.scheduling.resolve import recording_name, resolve
from aircheck.scheduling.timeline import UTC, program_runs, station_zone

logger = logging.getLogger(__name__)

TICK_SECONDS = 1.0
REFRESH_SECONDS = 30
ARM_PROGRAM = timedelta(minutes=30)        # program airings can start early; watch for them this soon
ARM_CLOCK = timedelta(minutes=2)
LOOKBACK = timedelta(hours=26)             # a 24 h window plus margin (Release B requirement 4)
FOLLOWING = timedelta(hours=8)             # how far past the arming horizon "the next program" is resolved
TOLERANCE = timedelta(seconds=2)           # completeness over sample-exactness
MAX_STARTS = 6                             # Starts per occurrence, including restarts after interruptions
MAX_UNCERTAIN_SENDS = 20
RETRY_SECONDS = (5, 10, 20, 40, 60, 120)
UNREACHABLE_ALERT = timedelta(seconds=30)
ALERT_SPACING = timedelta(minutes=15)
# Corrections D1.2: after a closing boundary, a recording waits this long at most for a successor whose
# pre-roll would reach back into it. The recorder hands audio to its encoder HOLD_BACK_SECONDS late, so a
# Stop placed at the boundary still cuts exactly; one tick of observation latency is kept in reserve.
HANDOFF_SECONDS = max(0, HOLD_BACK_SECONDS - 1)

# Why a recording closed, and whether the occurrence may be recorded again.
OPERATOR_REASONS = {"operator_stop", "operator_cancel"}
FINAL_REASONS = {"disabled", "duration_limit", "continuation_limit", "scheduled_occurrence_ended",
                 "scheduled_occurrence_cancelled", "scheduled_occurrence_unknown"}


def end_margin():
    """Latency compensation added to an actual-air end (calibration constant, Release B requirement 11)."""
    return timedelta(milliseconds=getattr(settings, "AIRCHECK_SCHEDULE_END_MARGIN_MS", 500))


def ns(moment):
    return int(moment.timestamp() * 1_000_000_000) if moment is not None else None


def from_ns(value):
    from datetime import datetime

    return datetime.fromtimestamp(value / 1_000_000_000, tz=UTC) if isinstance(value, int) else None


def inside_clock_window(occurrence, now):
    return (occurrence.nominal_start - timedelta(seconds=occurrence.pre_roll)
            <= now < occurrence.nominal_end + timedelta(seconds=occurrence.post_roll))


def command_id(occurrence_id, action, attempt):
    return uuid.uuid5(uuid.UUID(str(occurrence_id)), f"{action}:{attempt}")


class SocketTransport:
    """Scheduler commands over the recorder's own authenticated socket.

    The command path is exactly the one an operator's command takes (same
    authentication, receipts, configuration reconcile and admission), so the
    scheduler gains no private way around the recorder's rules.
    """

    def __init__(self, address, timeout=5.0):
        self.address, self.timeout = str(address), timeout

    def command(self, action, command, target, actor, placement):
        envelope = protocol.signed_command(action, command, target, actor, placement)
        return protocol.request(envelope, timeout=self.timeout, address=self.address)


@dataclass
class Bound:
    start: object = None
    end: object = None
    airing: bool = False
    reason: str = ""
    not_aired: bool = False
    member_through: object = None

    @property
    def due(self):
        return self.start is not None

    @property
    def ended(self):
        return self.end is not None


class Coordinator:
    def __init__(self, transport, *, zone=None, now=None):
        self.transport = transport
        self.capture_progress = None
        self.zone = zone or station_zone()
        self.now = now or timezone.now
        self.next_refresh = 0.0
        self.progress = time.monotonic()
        self.fault = None
        self.ticks = 0
        self.unreachable_since = None
        self.last_alert = {}
        self.lock = threading.Lock()

    # ------------------------------------------------------------------ thread
    def loop(self, stop):
        delay = TICK_SECONDS
        while not stop.wait(delay):
            try:
                with self.lock:
                    self.tick()
                self.fault, delay = None, TICK_SECONDS
            except Exception as exc:              # noqa: BLE001 -- isolation: report, back off, retry
                self.fault = f"{type(exc).__name__}: {exc}"[:500]
                logger.exception("Scheduled recording coordinator tick failed")
                delay = min(30.0, delay * 2)
                self.alert("scheduler-stalled", "Scheduled recording coordinator is retrying after an error",
                           {"error": self.fault})
            finally:
                close_old_connections()
                self.progress = time.monotonic()
                self.ticks += 1

    def snapshot(self):
        return {"tick_age_seconds": round(time.monotonic() - self.progress, 1), "fault": self.fault,
                "ticks": self.ticks,
                "recorder_unreachable_since": self.unreachable_since.isoformat() if self.unreachable_since else None}

    def alert(self, kind, title, detail, *, key=None, level="warning"):
        now = self.now()
        key = key or f"aircheck|{kind}"
        last = self.last_alert.get(key)
        if last and now - last < ALERT_SPACING:
            return
        self.last_alert[key] = now
        try:
            from monitoring.models import emit_event

            emit_event("aircheck", title, level=level, detail=detail, dedupe_key=key)
        except Exception:                          # noqa: BLE001 -- never let alerting break recording
            logger.warning("Could not record scheduled-recording event %s", key)

    # -------------------------------------------------------------- one tick
    def tick(self):
        now = self.now()
        config = ManualAircheckConfig.objects.filter(pk=1).values("enabled", "pre_roll", "post_roll").first() or {}
        if time.monotonic() >= self.next_refresh:
            self.refresh(now, config)
            self.next_refresh = time.monotonic() + REFRESH_SECONDS
        self.settle(now)
        occurrences = {o.pk: o for o in RecordingOccurrence.objects.filter(
            state__in=RecordingOccurrence.ACTIVE_STATES).order_by("nominal_start", "key")}
        coverage = list(RecordingCoverage.objects.filter(ended_at__isnull=True).select_related("recording"))
        bounds = {pk: self.bound(occurrence, now) for pk, occurrence in occurrences.items()}
        recording_open = ManualRecording.objects.filter(open=True).exists()
        self.finish(occurrences, coverage, bounds, now, enabled=bool(config.get("enabled")),
                    recording_open=recording_open)
        if not config.get("enabled"):
            return
        live = {c.occurrence_id for c in coverage}
        # Due and not covered. Ended ones are kept: an open recording may have captured them.
        uncovered = sorted((o for o in occurrences.values()
                            if o.state in RecordingOccurrence.ACTIVE_STATES and o.pk not in live
                            and not o.outcome.get("final_reason") and bounds[o.pk].due and not bounds[o.pk].not_aired
                            and self.rollover_eligible(o, bounds[o.pk], now)
                            and (o.retry_after is None or o.retry_after <= now) and o.attempts < MAX_STARTS),
                           key=lambda o: (self.want_start(o, bounds[o.pk]), o.key))
        root = ManualRecording.objects.filter(open=True).first()
        if root is None:
            startable = [o for o in uncovered if o.evidence.get("duration_deadline_utc_ns") is not None
                         or (not bounds[o.pk].ended and (o.mode != "clock" or now >= o.nominal_start))]
            if startable:
                self.start(startable[0], bounds[startable[0].pk], now)
        elif root.authority.startswith(protocol.SCHEDULER_PREFIX):
            self.manage(root, occurrences, coverage, bounds, uncovered, now)
        else:
            for occurrence in uncovered:
                self.cover_manually(occurrence, root, bounds[occurrence.pk], now)
            self.conclude_carried(root, occurrences, coverage, bounds, now)

    # ----------------------------------------------------------- materialize
    def refresh(self, now, config):
        horizon = now + ARM_PROGRAM
        runs = program_runs(now - LOOKBACK, horizon + FOLLOWING, zone=self.zone)
        candidates = [c for c in resolve(now - LOOKBACK, horizon, zone=self.zone, all_runs=runs) if c.recorded]
        following = {}
        for index, run in enumerate(runs):
            later = runs[index + 1] if index + 1 < len(runs) else None
            following[run.key] = ([later.kind, later.content_id, later.start.isoformat(), later.end.isoformat()]
                                  if later is not None and later.start == run.end else None)
        keys = set()
        existing = {o.key: o for o in RecordingOccurrence.objects.filter(key__in=[c.key for c in candidates])}
        for candidate in candidates:
            arm = ARM_PROGRAM if candidate.mode == "program" else ARM_CLOCK
            if candidate.nominal_start > now + arm or candidate.nominal_end <= candidate.rule.created_at:
                continue
            keys.add(candidate.key)
            fields = {"mode": candidate.mode, "content_kind": candidate.content_kind,
                      "content_id": candidate.content_id, "label": candidate.label[:160],
                      "provenance": candidate.provenance, "nominal_start": candidate.nominal_start,
                      "nominal_end": candidate.nominal_end, "rule": candidate.rule, "rule_ids": candidate.rule_ids,
                      "library": candidate.library,
                      # Release D: both timing modes carry the station's handles.
                      "pre_roll": config.get("pre_roll", 0), "post_roll": config.get("post_roll", 0)}
            row = existing.get(candidate.key)
            if row is None:
                outcome = {"notes": candidate.notes} if candidate.notes else {}
                if candidate.nominal_start < now - timedelta(minutes=1):
                    outcome["first_seen_after_start"] = now.isoformat()
                RecordingOccurrence.objects.get_or_create(
                    key=candidate.key,
                    defaults=dict(fields, id=candidate.id, evidence={"next": following.get(candidate.schedule_key or candidate.key),
                                                                     "name": candidate.identity},
                                  outcome=outcome))
            elif row.state in ("scheduled", "superseded"):
                outcome = dict(row.outcome)
                if row.state == "superseded":
                    if now >= candidate.nominal_end:
                        continue
                    outcome.pop("reason", None)
                RecordingOccurrence.objects.filter(pk=row.pk, state=row.state).update(
                    **fields, state="scheduled", outcome=outcome, updated_at=now,
                    evidence=dict(row.evidence, next=following.get(candidate.schedule_key or candidate.key),
                                  name=candidate.identity))
            elif row.state in RecordingOccurrence.ACTIVE_STATES:
                # Once begun, timing and preferences are fixed; the program's
                # extent and successor can still be learned.
                handles = {}
                if self.never_admitted(row):
                    # Corrections D1.2: a late program waiting for air has no Start, coverage or other
                    # timing decision yet, so it takes the station's current handles like a scheduled one.
                    handles = {"pre_roll": fields["pre_roll"], "post_roll": fields["post_roll"]}
                RecordingOccurrence.objects.filter(pk=row.pk, state=row.state).update(
                    nominal_end=candidate.nominal_end, rule_ids=candidate.rule_ids, **handles,
                    evidence=dict(row.evidence, next=following.get(candidate.schedule_key or candidate.key)), updated_at=now)
        stale = RecordingOccurrence.objects.filter(state="scheduled", nominal_start__gt=now - LOOKBACK).exclude(
            key__in=keys).exclude(nominal_start__gt=now + ARM_PROGRAM)
        for row in stale:
            if not RecordingCoverage.objects.filter(occurrence=row).exists():
                RecordingOccurrence.objects.filter(pk=row.pk, state="scheduled").update(
                    state="superseded", outcome=dict(row.outcome, reason="schedule_or_rules_changed"), updated_at=now)

    @staticmethod
    def never_admitted(occurrence):
        """Waiting for air with no durable timing authority: no Start sent, no coverage, no resume/allowance."""
        evidence = occurrence.evidence or {}
        return (occurrence.state == "waiting" and occurrence.attempts == 0 and occurrence.actual_start is None
                and "resume_utc_ns" not in evidence and "duration_deadline_utc_ns" not in evidence
                and not RecordingCoverage.objects.filter(occurrence=occurrence).exists())

    # ------------------------------------------------------------ boundaries
    def next_run(self, occurrence):
        value = (occurrence.evidence or {}).get("next")
        if not value:
            return None
        return value[0], value[1], parse_datetime(value[2]), parse_datetime(value[3])

    def bound(self, occurrence, now):
        if occurrence.mode == "clock":
            start, end = occurrence.nominal_start, occurrence.nominal_end
            in_window = inside_clock_window(occurrence, now)
            return Bound(start=start if in_window or now >= start else None, end=end if now >= end else None,
                         airing=in_window, reason="clock")
        found = evidence.program_boundaries(occurrence, self.next_run(occurrence), now, zone=self.zone)
        bound = Bound(start=found.start, end=found.end, airing=found.member_airing, reason=found.reason,
                      not_aired=found.not_aired, member_through=found.member_through)
        changes = {}
        if found.start and occurrence.actual_start != found.start:
            changes["actual_start"] = found.start
        if found.end:
            details = dict(occurrence.evidence, end_reason=found.reason, first_item=found.first_item,
                           next_start=found.next_start.isoformat() if found.next_start else None)
            if found.confirmed_end is not None:
                details["confirmed_air_end"] = found.confirmed_end.isoformat()
            else:
                details.pop("confirmed_air_end", None)
            if occurrence.actual_end != found.end:
                changes["actual_end"] = found.end
            if details != occurrence.evidence:
                changes["evidence"] = details
        if occurrence.state == "scheduled" and not found.start and now >= occurrence.nominal_start:
            changes["state"] = "waiting"
        if changes:
            if RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                    **changes, updated_at=now):
                for name, value in changes.items():
                    setattr(occurrence, name, value)
        return bound

    def want_start(self, occurrence, bound):
        """The instant a new recording for this occurrence should begin from."""
        resume = (occurrence.evidence or {}).get("resume_utc_ns")
        start = (self.want_start_bound(occurrence, bound) if occurrence.evidence.get("duration_deadline_utc_ns")
                 else bound.start)
        if isinstance(resume, int) and from_ns(resume) > start:
            start = from_ns(resume)
        return start

    def want_end(self, occurrence, bound):
        if occurrence.mode == "clock":
            return bound.end
        return bound.end + end_margin() if bound.end else None

    def program_close(self, occurrence, bound):
        """(anchor, post-roll seconds) closing a Follow Program recording.

        Release D: the actual-air end plus the greater of the configured
        post-roll and the closing safety margin. A post-roll of at least the
        margin is sent as the Stop's handle; a shorter one (zero included)
        keeps the Release B behaviour of the margin added to the anchor.
        """
        if bound.end is None:
            return None, 0
        if timedelta(seconds=occurrence.post_roll) >= end_margin():
            return bound.end, occurrence.post_roll
        return bound.end + end_margin(), 0

    def opening_pre_roll(self, occurrence):
        """Pre-roll for a Start: once per occurrence, never for a resumed remainder or a rollover."""
        if occurrence.mode == "clock":
            return occurrence.pre_roll if occurrence.evidence.get("duration_deadline_utc_ns") is None else 0
        evidence = occurrence.evidence or {}
        if evidence.get("resume_utc_ns") is not None or evidence.get("duration_deadline_utc_ns") is not None:
            return 0
        return occurrence.pre_roll

    def rollover_eligible(self, occurrence, bound, now):
        deadline = occurrence.evidence.get("duration_deadline_utc_ns")
        if deadline is None:
            return True
        # Drain can finish after the allowance's last sample is captured.
        # While the program is still eligible, a placed Start can save that
        # historical remainder. The recorder refuses if none of it remains.
        return bound.airing and occurrence.evidence["resume_utc_ns"] <= ns(now) < deadline + RING_SECONDS * 10**9

    # -------------------------------------------------------------- settling
    def settle(self, now):
        for cov in RecordingCoverage.objects.filter(ended_at__isnull=True).select_related("recording", "occurrence"):
            if cov.recording_id is None:
                self.resolve_start(cov, now)
            elif not cov.recording.open and not (cov.role == "opened" and cov.recording.state == "waiting"):
                self.close_coverage(cov, now)

    def resolve_start(self, cov, now):
        """A Start whose reply was lost: its durable receipt decides, else it is re-sent unchanged."""
        response = ManualCommandReceipt.objects.filter(pk=cov.start_command).values_list("response", flat=True).first()
        if response is None:
            if cov.occurrence.state == "cancelled":
                self.end_coverage(cov, now, "operator_cancelled")
                return
            deadline = cov.occurrence.evidence.get("duration_deadline_utc_ns")
            if deadline is not None:
                bound = self.bound(cov.occurrence, now)
                if not self.rollover_eligible(cov.occurrence, bound, now):
                    if bound.ended or bound.not_aired or ns(now) >= deadline:
                        self.end_coverage(cov, now, "rollover_no_longer_eligible")
                    return
            if cov.requested.get("sends", 0) >= MAX_UNCERTAIN_SENDS:
                self.end_coverage(cov, now, "start_unconfirmed")
                self.after_refusal(cov.occurrence, "start_unconfirmed", now)
                return
            response = self.send_start(cov)
        if response is not None:
            self.apply_start(cov, response, now)

    def close_coverage(self, cov, now):
        root = cov.recording
        reason = root.cancelled.get("reason") or "closed"
        actor = root.cancelled.get("authority") or ""
        scheduled_stop = actor.startswith(protocol.SCHEDULER_PREFIX)
        ended = (root.cancelled.get("requested") or {}).get("utc_ns")
        occurrence = cov.occurrence
        with transaction.atomic():
            self.end_coverage(cov, now, "scheduled_end" if scheduled_stop and reason in OPERATOR_REASONS else reason)
            if occurrence.state not in RecordingOccurrence.ACTIVE_STATES:
                return
            outcome = dict(occurrence.outcome)
            if cov.role != "manual" and (reason == "continuation_cancelled_by_witness"
                                         or reason in OPERATOR_REASONS and not scheduled_stop):
                # An operator ended a scheduled recording: only this occurrence (and
                # any combined with it) is suppressed, never future instances.
                RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                    state="cancelled", cancelled_at=now,
                    outcome=dict(outcome, reason=("operator_stopped_recording" if reason in OPERATOR_REASONS else reason),
                                 by=actor), updated_at=now)
                return
            if cov.role == "manual" or (scheduled_stop and reason in OPERATOR_REASONS):
                resume = ended if isinstance(ended, int) else ns(now)
                if occurrence.evidence.get("duration_deadline_utc_ns") is not None:
                    resume = max(resume, occurrence.evidence["resume_utc_ns"])
                RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                    evidence=dict(occurrence.evidence, resume_utc_ns=resume), updated_at=now)
                return
            outcome.setdefault("interruptions", []).append({"reason": reason, "at": now.isoformat(),
                                                            "recording": str(root.pk)})
            next_evidence = dict(occurrence.evidence, resume_utc_ns=max(ns(now), occurrence.evidence.get("resume_utc_ns", 0)))
            rollover = self.rollover_after_limit(cov, ended or ns(now)) if reason == "duration_limit" else None
            if rollover is not None:
                next_evidence.update(rollover)
            elif reason in FINAL_REASONS:
                outcome["final_reason"] = reason
            fields = {"outcome": outcome, "updated_at": now, "evidence": next_evidence}
            RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(**fields)

    def rollover_after_limit(self, cov, fallback_utc_ns):
        """Carry forward the later occurrence's original allowance and the actual PCM cut."""
        if cov.role != "associated":
            return None
        occurrence, root = cov.occurrence, cov.recording
        limit = root.applied.get("max_seconds")
        if limit is None:
            return None
        deadline = occurrence.evidence.get("duration_deadline_utc_ns")
        if deadline is None:
            # Corrections D1.3: the joined occurrence's allowance starts with the leading handle it was
            # credited from the shared recording, not at its unpadded air start. Fixed once, here; a later
            # rollover carries this deadline forward unchanged.
            opened_at = self.want_start_bound(occurrence, Bound()) - self.credited_lead(occurrence, root)
            deadline = ns(opened_at) + limit * 10**9
        result = root.legs.filter(pk=root.current_leg_id).values_list("result", flat=True).first() or {}
        cut = result.get("end_sample_utc_ns") or fallback_utc_ns
        if occurrence.evidence.get("resume_utc_ns", 0) < cut < deadline:
            return {"resume_utc_ns": cut, "duration_deadline_utc_ns": deadline}
        return None

    def credited_lead(self, occurrence, root):
        """The leading handle a joined Follow Program occurrence received from a shared recording.

        The captured part when the recording's first sample is known (a recording that began after the
        padded opening clips it); the full requested pre-roll when the timing cannot be verified, so the
        allowance is never longer than the limit contract permits."""
        if occurrence.mode == "clock":
            return timedelta()                      # want_start_bound already includes the clock pre-roll
        requested = timedelta(seconds=occurrence.pre_roll)
        start = occurrence.actual_start
        first = (root.legs.filter(ordinal=0).values_list("result", flat=True).first() or {}).get(
            "first_sample_utc_ns")
        if start is None or not isinstance(first, int):
            return requested
        return min(requested, max(timedelta(), start - from_ns(first)))

    def end_coverage(self, cov, now, reason):
        RecordingCoverage.objects.filter(pk=cov.pk, ended_at__isnull=True).update(ended_at=now, end_reason=reason[:64])
        cov.ended_at, cov.end_reason = now, reason

    # ---------------------------------------------------------------- finish
    def finish(self, occurrences, coverage, bounds, now, *, enabled, recording_open=False):
        live = {c.occurrence_id for c in coverage}
        for occurrence in occurrences.values():
            if occurrence.pk in live:
                continue
            if recording_open and enabled and not RecordingCoverage.objects.filter(occurrence=occurrence).exists():
                continue      # the open recording may hold it; it is associated first, then concluded
            bound = bounds[occurrence.pk]
            final = occurrence.outcome.get("final_reason")
            deadline = occurrence.evidence.get("duration_deadline_utc_ns")
            expired = deadline is not None and ns(now) >= deadline and not self.rollover_eligible(occurrence, bound, now)
            ended = bound.ended and not (deadline is not None and bound.airing)
            if not (ended or bound.not_aired or final or expired or occurrence.attempts >= MAX_STARTS):
                continue
            if expired and not (ended or final):
                occurrence.outcome = dict(occurrence.outcome, final_reason="duration_limit")
            if bound.not_aired and not RecordingCoverage.objects.filter(occurrence=occurrence).exists():
                self.conclude(occurrence, "missed", {"reason": "not_aired"}, now)
                continue
            self.finalize(occurrence, bound, now, enabled=enabled)

    def finalize(self, occurrence, bound, now, *, enabled):
        covers = list(RecordingCoverage.objects.filter(occurrence=occurrence).select_related("recording"))
        if any(c.recording_id is None and c.ended_at is None for c in covers):
            return
        roots = [c.recording_id for c in covers if c.recording_id]
        if not roots:
            reason = occurrence.outcome.get("final_reason") or occurrence.outcome.get("last_refusal")
            if not enabled:
                reason = "recorder_disabled"
            self.conclude(occurrence, "missed", {"reason": reason or "not_recorded"}, now)
            return
        legs = list(ManualRecordingLeg.objects.filter(recording_id__in=roots).values(
            "recording_id", "ordinal", "state", "result"))
        if any(leg["state"] == "writing" and not leg["result"] for leg in legs) or \
                ManualRecording.objects.filter(pk__in=roots, open=True).exists():
            if occurrence.state != "ending":
                RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                    state="ending", updated_at=now)
            return
        start = self.want_start_bound(occurrence, bound)
        end = self.want_end(occurrence, bound) if bound.end else None
        if end is None:
            end = occurrence.actual_end or occurrence.nominal_end
        if occurrence.mode == "clock" and (not bound.end or occurrence.evidence.get("duration_deadline_utc_ns")):
            end += timedelta(seconds=occurrence.post_roll)
        intervals, unverified = [], False
        for leg in legs:
            result = leg["result"] or {}
            first, last = from_ns(result.get("first_sample_utc_ns")), from_ns(result.get("end_sample_utc_ns"))
            if first is None or last is None:
                unverified = True
                continue
            intervals.append((first, last))
        report = coverage_report(intervals, start, end)
        outcome = dict(occurrence.outcome, captured=report, roles=sorted({c.role for c in covers}),
                       recordings=[str(r) for r in roots])
        if occurrence.mode == "program" and not unverified:
            outcome["handles"] = handle_report(
                occurrence, start, bound.end or occurrence.actual_end, intervals,
                inferred_end=(occurrence.evidence or {}).get("end_reason") == "end_not_observed")
        if unverified:
            outcome["capture_timing_unverified"] = True
        if (occurrence.evidence or {}).get("end_reason") == "end_not_observed":
            # Recorded to the grace limit; the program's real end is unknown, so say so.
            outcome["notes"] = sorted(set(outcome.get("notes") or []) | {"end_not_observed"})
        if any(leg["ordinal"] > 0 for leg in legs) or \
                sum(c.role == "opened" and c.recording_id is not None for c in covers) > 1:
            outcome["recovered"] = True
        if any(c.role == "associated" for c in covers) or \
                RecordingCoverage.objects.filter(recording_id__in=roots).exclude(occurrence=occurrence).exists():
            outcome["combined"] = True
        if any(r.cancelled.get("reason") == "duration_limit" for r in ManualRecording.objects.filter(pk__in=roots)):
            outcome["limit_reached"] = True
        complete = not unverified and report["complete"]
        if not unverified and not report["covered_seconds"]:
            self.conclude(occurrence, "missed", dict(outcome, reason="not_captured"), now)
            return
        self.conclude(occurrence, "completed" if complete else "partial", outcome, now)

    def want_start_bound(self, occurrence, bound):
        start = bound.start or occurrence.actual_start or occurrence.nominal_start
        return start - (timedelta(seconds=occurrence.pre_roll) if occurrence.mode == "clock" else timedelta())

    def conclude(self, occurrence, state, outcome, now):
        outcome = dict(occurrence.outcome, **outcome)
        changed = RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
            state=state, outcome=outcome, updated_at=now)
        if not changed:
            return
        if state in ("missed", "partial"):
            when = occurrence.nominal_start.astimezone(self.zone).strftime("%a %b %-d %-I:%M %p")
            reason = outcome.get("reason") or outcome.get("final_reason") or ("interrupted" if outcome.get(
                "interruptions") else "incomplete")
            self.alert(f"scheduled-{state}", f"Scheduled recording {state}: {occurrence.label} ({when})",
                       {"occurrence": str(occurrence.pk), "reason": reason}, key=f"aircheck|scheduled-{state}|{occurrence.pk}")

    # --------------------------------------------------------------- actions
    def start(self, occurrence, bound, now):
        at = self.want_start(occurrence, bound)
        attempt = occurrence.attempts
        placement = {"hold_back": True, "name": recording_name(occurrence, self.zone),
                     "pre_roll": self.opening_pre_roll(occurrence), "post_roll": occurrence.post_roll}
        deadline = occurrence.evidence.get("duration_deadline_utc_ns")
        if deadline is not None:
            placement["pre_roll"] = 0
            placement["rollover"] = {"cut_utc_ns": occurrence.evidence["resume_utc_ns"],
                                     "deadline_utc_ns": deadline}
        if (occurrence.outcome or {}).get("placement_refused") != attempt and now - at < timedelta(hours=24):
            placement["at_utc_ns"] = ns(at)
        with transaction.atomic():
            if not RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                    attempts=attempt + 1, state="active", updated_at=now):
                return
            occurrence.attempts, occurrence.state = attempt + 1, "active"
            # One command ID per coverage row: a retry after a refusal is a new command,
            # while a resend of this one is answered from the recorder's receipt.
            sequence = RecordingCoverage.objects.filter(occurrence=occurrence).count()
            cov = RecordingCoverage.objects.create(
                occurrence=occurrence, role="opened", start_command=command_id(occurrence.pk, "start", sequence),
                requested={"placement": placement, "sends": 0, "wanted_utc_ns": ns(at)}, begun_at=now)
        response = self.send_start(cov)
        if response is not None:
            self.apply_start(cov, response, now)

    def send_start(self, cov):
        cov.requested = dict(cov.requested, sends=cov.requested.get("sends", 0) + 1)
        RecordingCoverage.objects.filter(pk=cov.pk).update(requested=cov.requested)
        try:
            reply = self.transport.command("start", str(cov.start_command), None,
                                           protocol.scheduler_actor(cov.occurrence_id), cov.requested["placement"])
        except (OSError, ValueError) as exc:
            self.unreachable(str(exc))
            return None
        self.unreachable_since = None
        if reply.get("uncertain") or type(reply.get("accepted")) is not bool:
            return None
        return reply

    def unreachable(self, problem):
        now = self.now()
        self.unreachable_since = self.unreachable_since or now
        if now - self.unreachable_since >= UNREACHABLE_ALERT:
            self.alert("scheduler-unavailable", "Scheduled recording cannot reach the recorder",
                       {"problem": problem[:300], "since": self.unreachable_since.isoformat()})

    def apply_start(self, cov, response, now):
        occurrence = RecordingOccurrence.objects.get(pk=cov.occurrence_id)
        if response.get("accepted"):
            root = response.get("recording_id")
            RecordingCoverage.objects.filter(pk=cov.pk).update(recording_id=root)
            return
        reason = str(response.get("reason") or "refused")
        self.end_coverage(cov, now, reason)
        if reason == "duration_limit" and occurrence.evidence.get("duration_deadline_utc_ns"):
            RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                outcome=dict(occurrence.outcome, final_reason=reason), updated_at=now)
            return
        if reason == "manual_recording_busy":
            # Another recording opened first; it will be covered or followed.
            RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                attempts=max(0, occurrence.attempts - 1), updated_at=now)
            return
        if reason.startswith(("placement_", "capture_")):
            # The requested instant could not be placed: the next attempt starts at arrival.
            RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                outcome=dict(occurrence.outcome, placement_refused=occurrence.attempts, last_refusal=reason),
                updated_at=now)
            return
        self.after_refusal(occurrence, reason, now)

    def after_refusal(self, occurrence, reason, now):
        delay = RETRY_SECONDS[min(occurrence.attempts, len(RETRY_SECONDS)) - 1] if occurrence.attempts else RETRY_SECONDS[0]
        RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
            retry_after=now + timedelta(seconds=delay), outcome=dict(occurrence.outcome, last_refusal=reason),
            updated_at=now)
        if reason in ("disabled",) or reason.startswith("manual_configuration"):
            return
        self.alert("scheduled-refused", f"Scheduled recording could not start: {occurrence.label}",
                   {"occurrence": str(occurrence.pk), "reason": reason},
                   key=f"aircheck|scheduled-refused|{occurrence.pk}")

    def stop(self, root, at, post_roll, now, *, reason):
        # The opening coverage owns the command history even if that occurrence
        # has been cancelled and a combined occurrence is now holding the root.
        cov = RecordingCoverage.objects.filter(recording=root, role="opened").order_by("begun_at").first()
        if cov is None:
            self.stop_orphan(root)
            return
        state = cov.requested
        if state.get("stop_terminal_refusal"):
            return
        command = cov.stop_command
        placement = state.get("stop_placement")
        if command is None:
            command = command_id(cov.occurrence_id, "stop", f"{root.pk}:0")
            placement = {"post_roll": post_roll}
            if at is not None:
                placement["at_utc_ns"] = ns(at)
            state = dict(state, stop_placement=placement, stop_reason=reason)
            RecordingCoverage.objects.filter(pk=cov.pk).update(stop_command=command, requested=state)
        for _ in range(2):
            try:
                reply = self.transport.command("stop", str(command), str(root.pk),
                                               protocol.scheduler_actor(cov.occurrence_id), placement)
            except (OSError, ValueError) as exc:
                self.unreachable(str(exc))
                return
            self.unreachable_since = None
            if reply.get("accepted") is not False or reply.get("uncertain"):
                return
            refusal = str(reply.get("reason"))
            if "at_utc_ns" not in placement or not refusal.startswith(("placement_", "capture_")):
                RecordingCoverage.objects.filter(pk=cov.pk).update(
                    requested=dict(state, stop_terminal_refusal=refusal))
                return
            # Record a new, immediate command before sending it. Retries with
            # uncertain replies must use the same command ID and placement.
            attempt = state.get("stop_attempt", 0) + 1
            command = command_id(cov.occurrence_id, "stop", f"{root.pk}:{attempt}")
            # D1.1: the boundary's handle is carried once. An immediate Stop keeps only what is left of it
            # (none once the closing boundary has passed), never a fresh post-roll from now.
            target = from_ns(placement["at_utc_ns"]) + timedelta(seconds=placement["post_roll"])
            remaining = max(0, math.ceil((target - now).total_seconds()))
            placement = {"post_roll": min(placement["post_roll"], remaining)}
            state = dict(state, stop_attempt=attempt, stop_placement=placement, stop_refused=refusal)
            RecordingCoverage.objects.filter(pk=cov.pk).update(stop_command=command, requested=state)

    def manage(self, root, occurrences, coverage, bounds, pending, now):
        mine = [c for c in coverage if c.recording_id == root.pk]
        held = [occurrences[c.occurrence_id] for c in mine if c.occurrence_id in occurrences]
        if not mine:
            owner = root.authority[len(protocol.SCHEDULER_PREFIX):]
            occurrence = occurrences.get(uuid.UUID(owner)) if owner else None
            if occurrence is not None and not RecordingCoverage.objects.filter(occurrence=occurrence,
                                                                             recording=root).exists():
                # Its Start was accepted after this coordinator stopped waiting for the reply.
                RecordingCoverage.objects.create(occurrence=occurrence, recording=root, role="opened",
                                                 begun_at=now, requested={"adopted": True})
                return
        if root.state == "waiting":
            return                                   # the recorder's continuation, gated by eligibility
        outside_start = [o for o in held if o.mode == "clock" and not bounds[o.pk].airing and now < o.nominal_start]
        for occurrence in outside_start:
            cov = next(c for c in mine if c.occurrence_id == occurrence.pk)
            with transaction.atomic():
                RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                    outcome=dict(occurrence.outcome, final_reason="scheduled_occurrence_ended"), updated_at=now)
                self.end_coverage(cov, now, "clock_before_window")
        held = [o for o in held if o not in outside_start]
        # A ring probe cannot reserve the opening through encoder drain and
        # staging. Keep recording when another eligible occurrence has begun,
        # for both sequential and overlapping handoffs.
        for candidate in pending:
            bound = bounds[candidate.pk]
            still_due = not bound.ended or (candidate.mode == "clock" and bound.airing)
            reason = "handoff_opening_priority" if still_due else "within_open_recording"
            if self.combine(candidate, root, held, now, reason=reason) and still_due:
                held.append(candidate)
        if not held:
            if outside_start:
                self.stop(root, None, 0, now, reason="clock_before_window")
            else:
                # Use the durable cancellation time if the existing encoder hold-back can still place it.
                cancelled = RecordingOccurrence.objects.filter(
                    pk__in=[cov.occurrence_id for cov in mine], state="cancelled",
                    cancelled_at__lte=now).order_by("-cancelled_at").values_list("cancelled_at", flat=True).first()
                self.stop(root, cancelled, 0, now, reason="occurrences_closed")
            return
        stops = [(o, *self.stop_boundary(o, bounds[o.pk])) for o in held]
        if all(end is not None for _, end, _, _ in stops):
            occurrence, end, post_roll, reason = max(stops, key=lambda entry: entry[1] + timedelta(seconds=entry[2]))
            close = end + timedelta(seconds=post_roll)
            if now < close:
                return
            if reason == "duration_limit" and root.authority == protocol.scheduler_actor(occurrence.pk):
                return  # the opening occurrence's allowance is enforced by the recorder's sample limit
            if reason != "duration_limit" and now < close + self.handoff_wait(root, close, held, occurrences, bounds):
                return  # D1.2: a successor that airs now still joins this recording; the cut stays exact
            if reason == "end_not_observed":
                # D1.1: the inferred grace boundary already includes the handle. It is placed once, as the
                # cut itself, never re-applied as a fresh post-roll from the moment the Stop is sent.
                self.stop(root, close, 0, now, reason=reason)
            else:
                self.stop(root, end, post_roll, now, reason=reason)

    def handoff_wait(self, root, close, held, occurrences, bounds):
        """Corrections D1.2: how long past a closing boundary to keep recording for a successor.

        Only an armed Follow Program occurrence that has not aired, has no coverage and has a pre-roll can
        still need audio from before its own start. The wait is bounded by HANDOFF_SECONDS (the recorder can
        still cut exactly at the boundary), by the successor's pre-roll and by the open file's own sample
        limit (a file that would reach its limit while waiting is cut at the boundary instead, so the limit
        never adds audio after the close); nothing is associated until the successor's actual air is
        observed (it then joins through the ordinary combine step)."""
        held_ids = {o.pk for o in held}
        prospective = [o for o in occurrences.values()
                       if o.pk not in held_ids and o.mode == "program" and o.state in ("scheduled", "waiting")
                       and o.pre_roll > 0 and not bounds[o.pk].due and not bounds[o.pk].not_aired
                       and not o.outcome.get("final_reason")]
        if not prospective:
            return timedelta()
        wait = timedelta(seconds=min(HANDOFF_SECONDS, max(o.pre_roll for o in prospective)))
        limit_at = self.file_limit_at(root)
        if limit_at is False or (limit_at is not None and limit_at <= close + wait + timedelta(seconds=TICK_SECONDS)):
            return timedelta()
        return wait

    @staticmethod
    def file_limit_at(root):
        """When the open file reaches its sample limit: None without a limit, False when it cannot be dated."""
        manifest = root.legs.filter(pk=root.current_leg_id).values_list("manifest", flat=True).first() or {}
        span = manifest.get("span") or {}
        if "limit_seconds" not in span:
            return False
        if span["limit_seconds"] is None:
            return None
        first, offset = manifest.get("first_sample_utc_ns"), span.get("offset_ns")
        if not isinstance(first, int) or not isinstance(offset, int):
            return False
        return from_ns(first + max(0, span["limit_seconds"] * 10**9 - offset))

    def stop_boundary(self, occurrence, bound):
        if occurrence.mode == "clock":
            end, post_roll = self.want_end(occurrence, bound), occurrence.post_roll
        else:
            end, post_roll = self.program_close(occurrence, bound)
        deadline = from_ns(occurrence.evidence.get("duration_deadline_utc_ns"))
        if deadline is not None and (end is None or deadline < end + timedelta(seconds=post_roll)):
            return deadline, 0, "duration_limit"
        reason = "end_not_observed" if bound.reason == "end_not_observed" else "scheduled_end"
        return end, post_roll, reason

    def stop_orphan(self, root):
        command = uuid.uuid5(root.pk, "stop:orphan")
        try:
            self.transport.command("stop", str(command), str(root.pk), root.authority, {"post_roll": 0})
        except (OSError, ValueError) as exc:
            self.unreachable(str(exc))

    @staticmethod
    def still_open(root):
        """Corrections D7: lock ``root`` and confirm it is still the same open recording. Called inside the
        recorder's serialized authority, so coverage never attaches to a root an operator Stop has just
        closed, and an ordinary owner's Stop sees every coverage row attached before it."""
        return bool(list(ManualRecording.objects.select_for_update(of=("self",)).filter(pk=root.pk, open=True)
                         .values_list("pk", flat=True)))

    def combine(self, occurrence, root, held, now, *, reason):
        from aircheck.manual.authority import write_authority

        # D7: attach under the same durable serialization as an operator Stop (Authority.stop).
        with write_authority(durable=False):
            if not self.still_open(root):
                return False
            if not RecordingOccurrence.objects.filter(pk=occurrence.pk, state=occurrence.state).update(
                    state="active", updated_at=now,
                    outcome=dict(occurrence.outcome, combined_with=[str(o.pk) for o in held], combined_reason=reason)):
                return False
            RecordingCoverage.objects.get_or_create(occurrence=occurrence, recording=root,
                                                    defaults={"role": "associated", "begun_at": now,
                                                              "requested": {"association": reason}})
        return True

    def cover_manually(self, occurrence, root, bound, now):
        from aircheck.manual.authority import write_authority

        # Owner Stop and attachment serialize on the same root. A reopened obligation
        # reuses the original association, including its beginning and prior conclusions.
        with write_authority(durable=False):
            if not self.still_open(root):
                return
            row = RecordingOccurrence.objects.get(pk=occurrence.pk)
            if (row.state not in RecordingOccurrence.ACTIVE_STATES or row.outcome.get("final_reason")
                    or row.attempts >= MAX_STARTS):
                return
            coverage = RecordingCoverage.objects.filter(occurrence=row, recording=root).first()
            if coverage is not None and not self.renewed_obligation(coverage, row, bound, now):
                return
            if not RecordingOccurrence.objects.filter(pk=row.pk, state=row.state).update(
                    state="active", updated_at=now, outcome=dict(row.outcome, manual_coverage=True)):
                return
            if coverage is None:
                RecordingCoverage.objects.create(occurrence=row, recording=root, role="manual", begun_at=now)
            else:
                requested = dict(coverage.requested)
                prior = requested.pop("concluded", {"at": coverage.ended_at.isoformat()})
                requested["previous_conclusions"] = [
                    *requested.get("previous_conclusions", []), dict(prior, reopened_at=now.isoformat())]
                RecordingCoverage.objects.filter(pk=coverage.pk).update(
                    ended_at=None, end_reason="", requested=requested)

    def renewed_obligation(self, coverage, occurrence, bound, now):
        if coverage.role != "manual" or coverage.end_reason != "carried_obligation_ended" or not coverage.ended_at:
            return False
        deadline = occurrence.evidence.get("duration_deadline_utc_ns")
        if deadline is not None and ns(now) >= deadline:
            return False
        last = coverage.requested.get("concluded") or {}
        old_close = last.get("close_utc_ns", ns(coverage.ended_at))
        old_member = last.get("member_through_utc_ns")
        if old_member is None:
            old_member = old_close
        if occurrence.mode == "clock":
            close = ns(occurrence.nominal_end + timedelta(seconds=occurrence.post_roll))
            return min(close, deadline) > old_close if deadline is not None else close > old_close
        member_advanced = bound.member_through is not None and ns(bound.member_through) > old_member
        if bound.airing:
            return member_advanced
        end, post_roll, reason = self.stop_boundary(occurrence, bound)
        return (end is not None and ns(end + timedelta(seconds=post_roll)) > old_close
                and (reason != "end_not_observed" or member_advanced))

    def conclude_carried(self, root, occurrences, coverage, bounds, now):
        """End each carried obligation at the scheduler's existing close, backed by accepted PCM."""
        from aircheck.manual.authority import write_authority

        if self.capture_progress is None or root.state != "active":
            return
        mine = [c for c in coverage if c.recording_id == root.pk and c.role == "manual" and c.ended_at is None
                and c.occurrence_id in occurrences]
        held = [occurrences[c.occurrence_id] for c in mine]
        concluded = []
        for cov, occurrence in zip(mine, held):
            bound = bounds[occurrence.pk]
            if occurrence.state not in ("active", "ending"):
                continue
            end, post_roll, reason = self.stop_boundary(occurrence, bound)
            if end is None or (bound.airing and reason != "duration_limit"):
                continue
            close = end + timedelta(seconds=post_roll)
            if now < close:
                continue
            if reason != "duration_limit" and now < close + self.handoff_wait(root, close, held, occurrences, bounds):
                continue
            concluded.append((cov, reason, ns(close), ns(bound.member_through)))
        if not concluded:
            return
        with write_authority(durable=False):
            # Commands serialize on this lock too. Hold the recorder's runtime lock
            # only for the PCM snapshot, never across a database query or commit.
            leg_id = ManualRecording.objects.select_for_update(of=("self",)).filter(
                pk=root.pk, owner=root.owner, open=True, state="active").values_list("current_leg_id", flat=True).first()
            if leg_id is None or leg_id != root.current_leg_id:
                return
            leg = ManualRecordingLeg.objects.filter(
                pk=leg_id, recording=root, owner=root.owner, state="writing", result={}
            ).only("manifest", "predecessor_id").first()
            if leg is None:
                return
            progress = self.capture_progress(root.pk, leg_id, leg.manifest, {close for _, _, close, _ in concluded})
            if progress is None:
                return
            for cov, reason, close, member_through in concluded:
                if progress.through_utc_ns < close:
                    continue
                if close in progress.closing_samples:
                    disposition = "captured_close"
                elif close >= progress.first_utc_ns:
                    continue   # PCM reached this UTC, but the cut itself could not be placed on the sample axis
                elif leg.predecessor_id:
                    # The admitted continuation follows an already-settled interruption.
                    # A close before its first PCM cannot be captured by this leg.
                    disposition = "before_continuation"
                else:
                    disposition = "before_capture"
                proof = {"boundary": reason, "at": now.isoformat(), "close_utc_ns": close,
                         "member_through_utc_ns": member_through, "disposition": disposition,
                         "leg": str(leg_id), "generation": leg.manifest["capture_generation"],
                         "accepted_through_utc_ns": progress.through_utc_ns,
                         "accepted_end_sample": progress.next_sample,
                         "close_sample": progress.closing_samples.get(close)}
                if RecordingCoverage.objects.filter(pk=cov.pk, ended_at__isnull=True,
                                                    occurrence__state__in=("active", "ending")).update(
                        ended_at=now, end_reason="carried_obligation_ended",
                        requested=dict(cov.requested, concluded=proof)):
                    cov.ended_at, cov.end_reason = now, "carried_obligation_ended"

    # ------------------------------------------------------ continuation gate
    def continuation_gate(self, root):
        """May the recorder continue this interrupted scheduled recording now?

        None: yes. "wait": not yet decidable (the recorder's own window still
        bounds the wait). Any other string: refuse, with that reason. Only the
        recording's occurrences decide, never the recorder's own recovery.
        """
        try:
            now = self.now()
            covers = list(RecordingCoverage.objects.filter(recording=root, ended_at__isnull=True)
                          .select_related("occurrence"))
            held = [c.occurrence for c in covers]
            if not held:
                owner = root.authority[len(protocol.SCHEDULER_PREFIX):]
                held = list(RecordingOccurrence.objects.filter(pk=owner))
            if not held:
                return "scheduled_occurrence_unknown"
            verdicts = []
            for occurrence in held:
                if occurrence.state == "cancelled":
                    verdicts.append(False)
                elif (occurrence.state not in RecordingOccurrence.ACTIVE_STATES or occurrence.outcome.get("final_reason")
                      or ns(now) >= occurrence.evidence.get("duration_deadline_utc_ns", 2**63)):
                    verdicts.append(False)
                elif occurrence.mode == "clock":
                    verdicts.append(inside_clock_window(occurrence, now))
                else:
                    verdicts.append(evidence.airing_now(occurrence, self.next_run(occurrence), now, zone=self.zone))
            if any(v is True for v in verdicts):
                return None
            if any(v is None for v in verdicts):
                return "wait"
            if all(o.state == "cancelled" for o in held):
                return "scheduled_occurrence_cancelled"
            return "scheduled_occurrence_ended"
        except Exception:                             # noqa: BLE001 -- undecidable is never a resume
            logger.exception("Scheduled continuation eligibility could not be decided")
            return "wait"


def coverage_report(intervals, start, end):
    """How much of [start, end] the captured intervals cover, truthfully, within TOLERANCE."""
    clipped = sorted((max(a, start), min(b, end)) for a, b in intervals if b > start and a < end)
    gaps, cursor = [], start
    for a, b in clipped:
        if a - cursor > TOLERANCE:
            gaps.append([cursor.isoformat(), a.isoformat()])
        cursor = max(cursor, b)
    if end - cursor > TOLERANCE:
        gaps.append([cursor.isoformat(), end.isoformat()])
    covered = sum(((b - a).total_seconds() for a, b in _merge(clipped)), 0.0)
    return {"wanted_start": start.isoformat(), "wanted_end": end.isoformat(),
            "first_captured": clipped[0][0].isoformat() if clipped else None,
            "last_captured": max(b for _, b in clipped).isoformat() if clipped else None,
            "covered_seconds": round(covered, 3), "wanted_seconds": round((end - start).total_seconds(), 3),
            "gaps": gaps, "complete": bool(clipped) and not gaps}


def handle_report(occurrence, start, end, intervals, *, inferred_end=False):
    """Release D: requested and actually captured Follow Program handles, in seconds.

    The program's own wanted window (and so completed/partial) is unchanged;
    this only says how much of each handle the finalized legs hold. Corrections
    D1.1: when the end was never observed (an inferred grace boundary) no
    closing handle after an actual end is claimed.
    """
    merged = _merge(intervals)

    def held(a, b):
        return round(sum(max(0.0, (min(b, y) - max(a, x)).total_seconds()) for x, y in merged), 3)

    pre = timedelta(seconds=occurrence.pre_roll)
    report = {"requested_pre_seconds": float(occurrence.pre_roll),
              "captured_pre_seconds": held(start - pre, start)}
    if end is not None:
        post = max(timedelta(seconds=occurrence.post_roll), end_margin())
        report.update(requested_post_seconds=round(post.total_seconds(), 3),
                      captured_post_seconds=None if inferred_end else held(end, end + post))
        if inferred_end:
            report["post_anchor"] = "end_not_observed"
    return report


def _merge(intervals):
    merged = []
    for a, b in sorted(intervals):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged
