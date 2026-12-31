"""Durable background analysis jobs: one row per Track (``TrackAnalysisJob``), docs/ANALYSIS_JOBS.md.

PostgreSQL holds every request; the wake file only shortens the wait. ``Track.analysis_requested_at`` remains the
request any producer may write: ``intake`` turns it into a job. ``library.services.analysis_worker`` is the only
code that claims and finishes jobs. Media, waveform and markers are protected by ``analyze_one_track`` itself (file
witness, Track row lock, marker revision); a job only records what was asked for and what came of it.

Synchronous producers (Weather, Active Messages, syndicated publication, Aircheck ...) do not use jobs."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from django.db import transaction
from django.db.models import Case, Exists, F, Func, JSONField, OuterRef, Q, Value, When
from django.db.models.functions import Least
from django.utils import timezone

from library.models import AnalysisConfig, Track, TrackAnalysisJob
from library.services import analysis_backend, audio_identity, cue_markers, cue_out, integrity_checks, waveform_cache

logger = logging.getLogger(__name__)
S, O = TrackAnalysisJob.State, TrackAnalysisJob.Origin

#: Watched by isadoraair-analyze.path (PathExists=). Removed before the queue is read, never after.
WAKE_PATH = Path("/run/isadoraair/analysis.wake")
OPERATOR, NEW_TRACK, BULK = 0, 10, 20                    # priorities; the lowest runs first
OVERRIDABLE = ("cue_in_seconds", "next_start_seconds")
REASON_MAX_CHARS = 300
#: A failed or changed file is only looked at again by itself once nothing has written to it for this long.
QUIET_SECONDS = 300

#: error code -> class.
CLASSES = {
    "undecodable": "source", "no_audio": "source", "inconsistent_length": "source", "conversion_blocked": "source",
    "not_convertible": "source",
    "unsupported_settings": "source", "marker_refused": "source", "not_refreshable": "source", "waveform_failed": "ambiguous",
    "unreadable": "ambiguous", "missing_file": "missing", "source_changed": "changed",
    "publication_pending": "waiting", "on_air": "waiting", "not_admitted": "waiting", "interrupted": "interrupted",
}                                                        # any other code: operational
#: class -> seconds before each further attempt; one more failure of that class is final.
RETRIES = {
    "source": (), "ambiguous": (60,), "missing": (60, 300, 900), "changed": (0, 0, 0, 300, 300, 300),
    "operational": (60, 300, 900, 3600), "interrupted": (0, 0),
}
WAITING_SECONDS = 60
HINTS = {
    "undecodable": "The audio does not decode cleanly. Repair or replace the file, then click Reanalyze Track. "
                   "Integrity under File Info on the Track's page shows what is wrong with it.",
    "unreadable": "Check that the file is a complete audio file, then click Reanalyze Track.",
    "no_audio": "The file has no usable audio.",
    "waveform_failed": "The audio was not shown to be damaged, but its waveform could not be measured. Click Reanalyze "
                       "Track to try again.",
    "inconsistent_length": "The decoded lengths disagree, which suggests damage. Replace the file, then click "
                           "Reanalyze Track.",
    "conversion_blocked": "Remove or rename the other file, then click Reanalyze Track.",
    "not_convertible": "The original file was kept. Replace it with a 16-bit or 24-bit FLAC in mono or stereo that you have made and "
                       "listened to.",
    "missing_file": "Restore the file or correct its location, then click Reanalyze Track.",
    "source_changed": "The file kept changing. Once it is final, click Reanalyze Track.",
    "unsupported_settings": "Check the analysis settings.",
    "marker_refused": "The cue points could not be changed as requested.",
    "interrupted": "The analyzer stopped each time it worked on this Track.",
}
_ABSOLUTE_PATH = re.compile(r"(?<![\w.])/[^\r\n<>]*")


def operator_text(value) -> str:
    """One bounded, single-line, path-redacted reason. An unquoted path may contain spaces, so the rest of its
    line goes with it."""
    return " ".join(_ABSOLUTE_PATH.sub("[path]", str(value or "")).split())[:REASON_MAX_CHARS]


# ------------------------------------------------------------------ waking the worker

def wake() -> None:
    """Start the worker once the current transaction has committed. Losing this only costs time: the request is
    in the database, and the timer finds it."""
    transaction.on_commit(_touch, robust=True)


def _touch() -> bool:
    try:
        os.close(os.open(WAKE_PATH, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644))
        return True
    except OSError as exc:
        logger.warning("analysis: could not wake the analyzer (%s); its timer will find the work", exc.strerror)
        return False


def consume_wake() -> bool:
    try:
        WAKE_PATH.unlink()
        return True
    except OSError:
        return False


# ------------------------------------------------------------------ requests

def _request_values(*, priority, origin, requested_at, user=None, override=(), override_revision=None, refresh_only=False) -> dict:
    """An update that asks again. An attempt already running finishes first; whatever waits starts afresh. A complete analysis
    answers one that is still owed; a refresh does not."""
    waiting = Q(state__in=(S.PENDING, S.RETRY))
    return {
        **({} if refresh_only else {"outstanding": Func(
            F("outstanding"), template=f"%(expressions)s - '{FULL}'", output_field=JSONField())}),
        "request_serial": F("request_serial") + 1,
        "state": Case(When(state=S.RUNNING, then=Value(S.RUNNING)), default=Value(S.PENDING)),
        "priority": Case(When(waiting, then=Least(F("priority"), Value(priority))), default=Value(priority)),
        "origin": origin, "requested_at": requested_at, "requested_by": user,
        "override": list(override), "override_revision": override_revision,
        "attempts": Case(When(state=S.RUNNING, then=F("attempts")), default=Value(0)),
        "failures": {}, "next_attempt_at": None, "refresh_only": refresh_only,
    }


def request_by_operator(track, user, *, override=()) -> TrackAnalysisJob:
    """An authorized operator's Reanalyze Track: first in the queue, with a full retry allowance."""
    now = timezone.now()
    asked = dict(priority=OPERATOR, origin=O.OPERATOR, requested_at=now, override=override,
                 override_revision=track.cue_marker_revision if override else None)
    with transaction.atomic():
        TrackAnalysisJob.objects.bulk_create(
            [TrackAnalysisJob(track_id=track.pk, origin=O.OPERATOR, requested_at=now, request_serial=0)],
            ignore_conflicts=True)
        TrackAnalysisJob.objects.filter(track_id=track.pk).update(**_request_values(user=user, **asked))
        wake()
    return TrackAnalysisJob.objects.get(track_id=track.pk)


def request_refresh(track, user, *, automatic=False) -> TrackAnalysisJob:
    """An authorized operator's Refresh Waveform (``waveform_refresh``). It never takes the place of a complete analysis, which
    brings a new waveform, too, and whose cue points somebody asked for. One that waits stays one and moves up. One that runs is
    left alone: if it fails, it is that analysis which is tried again. One that has failed for good is noted (``FULL``) and
    is there again when the refresh is done. ``automatic``: nobody asked for it, so it waits behind everything else."""
    now, priority, origin = timezone.now(), BULK if automatic else OPERATOR, O.CHANGE if automatic else O.OPERATOR
    with transaction.atomic():
        TrackAnalysisJob.objects.bulk_create(
            [TrackAnalysisJob(track_id=track.pk, origin=origin, priority=priority, requested_at=now, request_serial=0,
                              refresh_only=True)],
            ignore_conflicts=True)
        job = TrackAnalysisJob.objects.select_for_update(of=("self",)).get(track_id=track.pk)
        if automatic and job.state in (S.PENDING, S.RETRY):
            return job                                   # what waits already brings the new waveform
        if job.state in (S.PENDING, S.RETRY) and not job.refresh_only:
            TrackAnalysisJob.objects.filter(pk=job.pk).update(
                priority=OPERATOR, state=S.PENDING, next_attempt_at=None, request_serial=F("request_serial") + 1)
        elif job.state != S.RUNNING or job.refresh_only:
            owed = {}
            if job.state == S.FAILED and not job.refresh_only:
                owed = {"outstanding": {**(job.outstanding or {}), FULL: _failed_analysis(job)}}
            TrackAnalysisJob.objects.filter(pk=job.pk).update(**_request_values(
                user=user, priority=priority, origin=origin, requested_at=now, refresh_only=True), **owed)
        wake()
    return TrackAnalysisJob.objects.get(track_id=track.pk)


#: Keys of ``TrackAnalysisJob.outstanding``.
FULL, OTHER_AUDIO = "full", "other_audio"
_FAILED_FIELDS = ("priority", "origin", "requested_by_id", "override", "override_revision", "attempts", "failures", "source",
                  "configuration", "backend", "error_class", "error_code", "reason", "reported_episode")


def _failed_analysis(job) -> dict:
    return {**{name: getattr(job, name) for name in _FAILED_FIELDS}, "finished_at": job.finished_at.isoformat() if job.finished_at else None}


def _still_owed(row) -> bool:
    """A refresh has ended, and the complete analysis that had failed before it is as it was: failed, for the same reason and
    file, with whatever was asked for. ``result`` keeps what the refresh found."""
    owed = (row.outstanding or {}).get(FULL)
    if not row.refresh_only or not owed or row.state not in (S.COMPLETED, S.FAILED):
        return False
    if row.state == S.FAILED:
        row.result = {"refresh": "failed", "waveform_error": row.reason, "differences": []}
    for name in _FAILED_FIELDS:
        setattr(row, name, owed[name])
    row.state, row.refresh_only = S.FAILED, False
    row.finished_at = datetime.fromisoformat(owed["finished_at"]) if owed["finished_at"] else row.finished_at
    row.outstanding = {k: v for k, v in row.outstanding.items() if k != FULL} or None
    return True


def intake() -> int:
    """Turn every ``Track.analysis_requested_at`` into a job. A Track that still needs its first Next Start goes
    before a category-wide reanalysis. A request written meanwhile keeps its own timestamp and stays."""
    taken = 0
    while True:
        with transaction.atomic():
            rows = list(Track.objects.filter(analysis_requested_at__isnull=False).order_by("analysis_requested_at", "id")
                        .values_list("pk", "analysis_requested_at", "next_start_seconds")[:500])
            if not rows:
                return taken
            TrackAnalysisJob.objects.bulk_create(
                [TrackAnalysisJob(track_id=pk, origin=O.REQUEST, requested_at=at, request_serial=0)
                 for pk, at, _ in rows], ignore_conflicts=True)
            groups = {}
            for pk, at, next_start in rows:
                groups.setdefault((at, NEW_TRACK if next_start is None else BULK), []).append(pk)
            for (at, priority), pks in groups.items():
                # An operator's own request that is still waiting keeps its name, override and place.
                jobs = TrackAnalysisJob.objects.filter(track_id__in=pks)
                jobs.exclude(origin=O.OPERATOR, state=S.PENDING, refresh_only=False).update(
                    **_request_values(priority=priority, origin=O.REQUEST, requested_at=at))
                Track.objects.filter(pk__in=pks, analysis_requested_at=at).update(analysis_requested_at=None)
            taken += len(rows)


# ------------------------------------------------------------------ settings and files

def analysis_values(config: AnalysisConfig, category) -> tuple:
    """``analyze_one_track``'s settings for a Track of this category."""
    from library.management.commands.analyze_tracks import apply_category_thresholds
    base = (config.analysis_sample_rate, config.analysis_window_seconds, config.waveform_points,
            config.next_start_threshold_db, config.cue_in_threshold_db, config.cue_in_min_seconds)
    if category is None:
        return base
    return apply_category_thresholds(base, category.next_start_threshold_db_override,
                                     category.cue_in_threshold_db_override)


def configuration(values, category, config=None) -> dict:
    """``config``: the AnalysisConfig, when the caller has it already."""
    names = ("sample_rate", "window_seconds", "waveform_points", "next_start_db", "cue_in_db", "cue_in_min_seconds")
    return {"backend": analysis_backend.resolve(category.analysis_backend if category else None, config),
            **{name: float(value) for name, value in zip(names, values)},
            **cue_out.job_settings(cue_out.settings_for(category, config))}


def _same_file(a, b) -> bool:
    return (a is None and b is None) or audio_identity.same_content_witness(a, b)


def _quiet(source) -> bool:
    return source is None or time.time_ns() - max(source["mtime_ns"], source["ctime_ns"]) >= QUIET_SECONDS * 10**9


def analyzed_since(track, values, config, requested_at):
    """The waveform's verdict if another analysis (a synchronous publication, for instance) already did this work, else
    None: a measurable waveform of the current file, begun after the request, with these settings. Decodes nothing.
    The caller records what the verdict says; a range-verified waveform is not a verified file.

    The waveform does not say which thresholds its cue points came from. Its envelope is exactly what the
    detector reads, so detecting again gives what a new analysis would calculate. The work is done only if
    that would write nothing: each cue point already has the value, or is protected, or none is found."""
    from library.management.commands.analyze_tracks import repick_from_payload
    verdict = waveform_cache.validate(track)
    if not verdict.measurable:
        return None
    payload, analysis = verdict.payload, verdict.payload["analysis"]
    if payload["generation"]["started_ns"] < requested_at.timestamp() * 1e9:
        return None
    window = config["window_seconds"]
    if config["backend"] == "d4p":          # the settings name the window for long audio; D4-P shortens it by one rule
        from library.services import stereo_analysis
        window = stereo_analysis.effective_window(
            config["sample_rate"], window, stereo_analysis.audio_seconds(payload["audio_identity"]))
    if (float(analysis["sample_rate"]), float(analysis["window_seconds"]), float(analysis["waveform_points"])) != (
            config["sample_rate"], window, config["waveform_points"]):
        return None
    if ("envelope_method" in analysis) != (config["backend"] == "d4p"):
        return None
    try:
        next_start, cue_in = repick_from_payload(payload, *values[3:])
    except LookupError:
        return None
    row = cue_markers.snapshot(track.pk)
    # The job's own settings, as the analysis would use them. The tail table must answer them, or the work is not done.
    settings = (config.get("cue_out", cue_out.OFF), config.get("cue_out_db"))
    if config.get("cue_out_detector", cue_out.VERSION) != cue_out.VERSION:
        return None
    identity = payload["audio_identity"]
    proposed = cue_out.calculation(payload.get("tail"), identity, settings)
    if not proposed and config["backend"] == "d4p":
        return None
    if row is not None and cue_markers.protection_of(cue_markers.CUE_OUT, row) not in cue_markers.PROTECTED:
        revision = waveform_cache.measured_revision_of(verdict)
        left = cue_markers.calculated_cue_out(row, row, proposed, media_replaced=False, duration=payload["analysis_duration"],
                                              audio_revision=revision)
        if not cue_markers._same(left, row[cue_markers.CUE_OUT]) or (
                left is not None and cue_markers.restates_cue_out(row, proposed, revision)):
            return None
    done = row is not None and all(
        value is None or cue_markers._same(row[name], value)
        or cue_markers.protection_of(name, row) in cue_markers.PROTECTED
        for name, value in (("next_start_seconds", next_start), ("cue_in_seconds", cue_in)))
    return verdict if done else None


# ------------------------------------------------------------------ work found without a request

def sweep() -> None:
    """Remove rows of deleted Tracks, add Tracks that were never analyzed, and reopen finished jobs whose file or
    settings changed. Reads file status, never audio."""
    TrackAnalysisJob.objects.filter(~Exists(Track.objects.filter(pk=OuterRef("track_id")))).delete()
    new = Track.objects.filter(filepath__isnull=False, next_start_seconds__isnull=True, analysis_job__isnull=True)
    while rows := list(new.order_by("id").values_list("pk", "created_at")[:1000]):
        TrackAnalysisJob.objects.bulk_create(
            [TrackAnalysisJob(track_id=pk, priority=NEW_TRACK, origin=O.IMPORT, requested_at=created or timezone.now())
             for pk, created in rows], ignore_conflicts=True)
    config = AnalysisConfig.load()
    finished = TrackAnalysisJob.objects.filter(
        Q(state=S.FAILED) | Q(state=S.COMPLETED, track__next_start_seconds__isnull=True)
    ).select_related("track__category")
    for job in finished.iterator(chunk_size=500):
        if _needs_another_look(job, config):
            TrackAnalysisJob.objects.filter(pk=job.pk, state=job.state, request_serial=job.request_serial).update(
                **_request_values(priority=BULK, origin=O.CHANGE, requested_at=timezone.now()))


def _needs_another_look(job, config) -> bool:
    if job.state == S.COMPLETED and not job.result.get("no_next_start"):
        return True                                      # its Next Start was cleared since
    category = job.track.category
    current = audio_identity.stat_source(job.track.filepath)
    if not _same_file(job.source, current):
        return _quiet(current)
    # Another Cue Out setting is no reason: it changes markers only when an operator asks, and mends no failure.
    return cue_out.without_job_settings(job.configuration) != cue_out.without_job_settings(
        configuration(analysis_values(config, category), category, config))


# ------------------------------------------------------------------ attempts (the worker only)

def due():
    return TrackAnalysisJob.objects.filter(
        Q(state=S.PENDING) | Q(state=S.RETRY, next_attempt_at__lte=timezone.now()))


def claim() -> TrackAnalysisJob | None:
    with transaction.atomic():
        job = (due().select_for_update(skip_locked=True, of=("self",))
               .order_by("priority", "requested_at", "id").first())
        if job is None:
            return None
        job.state, job.attempt_token, job.attempt_serial = S.RUNNING, uuid.uuid4(), job.request_serial
        job.attempts += 1
        job.started_at, job.finished_at, job.next_attempt_at, job.stage = timezone.now(), None, None, ""
        # Bound from its first moment: were it interrupted without a binding, or with an older one, the sweep
        # would take that for a changed file and start its retry allowance again, for ever.
        track = Track.objects.select_related("category").filter(pk=job.track_id).first()
        if track is not None:
            job.source = audio_identity.stat_source(track.filepath)
            config = AnalysisConfig.load()
            job.configuration = configuration(analysis_values(config, track.category), track.category, config)
            job.backend = job.configuration["backend"]
        job.save(update_fields=["state", "attempt_token", "attempt_serial", "attempts", "started_at", "finished_at",
                                "next_attempt_at", "stage", "source", "configuration", "backend"])
        return job


def set_stage(job, stage) -> None:
    TrackAnalysisJob.objects.filter(pk=job.pk, attempt_token=job.attempt_token, state=S.RUNNING).update(stage=stage)


def _finish(job, **values) -> TrackAnalysisJob | None:
    """Record an attempt's outcome, once, for its own claim. A request made meanwhile then has its turn. The
    returned row still names an earlier reported failure in ``reported_episode``."""
    with transaction.atomic():
        row = (TrackAnalysisJob.objects.select_for_update(of=("self",))
               .filter(pk=job.pk, state=S.RUNNING, attempt_token=job.attempt_token).first())
        if row is None:
            return None
        for name, value in {"finished_at": timezone.now(), "stage": "", "attempt_token": None, **values}.items():
            setattr(row, name, value)
        if row.request_serial != row.attempt_serial:
            row.state, row.attempts, row.failures, row.next_attempt_at = S.PENDING, 0, {}, None
        row.owed = _still_owed(row)
        row.save()
        return row


def finish_success(job, *, source, config, result) -> None:
    before = job.reported_episode
    row = _finish(job, state=S.COMPLETED, source=source, configuration=config, backend=config["backend"],
                  result=result, error_class="", error_code="", reason="", failures={}, reported_episode="")
    if row is not None and before and not row.owed:
        _emit(row, "info", "Track analysis recovered",
              {"result": "No Next Start was found." if result.get("no_next_start") else "Analyzed."})


def finish_failure(job, code, reason, *, source, config, report=None) -> str:
    """Retry later, or give up; returns the resulting state. ``report(row)`` announces a new final failure."""
    kind = CLASSES.get(code, "operational")
    now, reason = timezone.now(), operator_text(reason) or "analysis failed"
    values = {"source": source, "configuration": config, "backend": config.get("backend", ""),
              "error_class": kind, "error_code": code[:24], "reason": reason}
    if kind == "waiting":                                # nothing was decoded; not one of its attempts
        row = _finish(job, state=S.RETRY, next_attempt_at=now + timedelta(seconds=WAITING_SECONDS),
                      attempts=job.attempts - 1, **values)
        return row.state if row else ""
    failures = {**job.failures, kind: job.failures.get(kind, 0) + 1}
    delays, count = RETRIES[kind], failures[kind]
    if count <= len(delays):
        row = _finish(job, state=S.RETRY, next_attempt_at=now + timedelta(seconds=delays[count - 1]),
                      failures=failures, **values)
        return row.state if row else ""
    episode = _episode(job.track_id, source, code, config)
    with transaction.atomic():                           # whoever sees the failure also sees that it is looked into
        row = _finish(job, state=S.FAILED, failures=failures, **values)
        if row is not None and row.state == S.FAILED:
            integrity_checks.request_after_failure(row)
    if row is None:
        return ""
    if row.state == S.FAILED and not row.owed and row.reported_episode != episode:
        TrackAnalysisJob.objects.filter(pk=row.pk).update(reported_episode=episode)
        (report or report_failure)(row)
    return row.state


def finish_published(track, *, source, config, result) -> None:
    """A repair or replacement brought the Track's file together with its finished analysis (``media_remediation``), in the
    current transaction. That is the answer to whatever was asked or found about the earlier file."""
    now = timezone.now()
    values = dict(state=S.COMPLETED, requested_at=now, finished_at=now, started_at=None, next_attempt_at=None, stage="",
                  attempt_token=None, attempts=1, failures={}, source=source, configuration=config, backend=config["backend"],
                  result=result, error_class="", error_code="", reason="", reported_episode="", override=[],
                  override_revision=None, refresh_only=False, outstanding=None)
    TrackAnalysisJob.objects.update_or_create(track_id=track.pk, defaults=values,
                                              create_defaults={**values, "origin": O.OPERATOR})


def finish_imported(track, began, **answer) -> bool:
    """A command analyzed the Track's file completely, as if the background analyzer had (``media_import``). That answers what
    was found or asked automatically before ``began``. What an operator asked for is left to the analyzer: it can hold a
    confirmed choice that this analysis knew nothing of. So is anything asked later."""
    job = TrackAnalysisJob.objects.select_for_update(of=("self",)).filter(track_id=track.pk).first()
    if job is not None and job.state in (S.PENDING, S.RETRY, S.RUNNING) and (
            job.origin == O.OPERATOR and not job.refresh_only or job.state == S.RUNNING or job.requested_at > began):
        return False
    kept = (job.outstanding or {}).get(OTHER_AUDIO) if job else None
    finish_published(track, **answer)
    if kept:
        TrackAnalysisJob.objects.filter(track_id=track.pk).update(outstanding={OTHER_AUDIO: kept})
    return True


def note_other_audio(track_id, how, *, source, revision, was_ready, analyze) -> None:
    """The Track's file was replaced outside the Library, and its audio is not, or not provably, the audio the Track had
    (``media_import``). Media Review lists the Track until an operator accepts or replaces the file. ``analyze``: the new audio
    still has to be analyzed, as new audio: no approval of an earlier cue point holds for it."""
    note = {"how": how, "source": source, "revision": revision or "", "was_ready": was_ready, "analyze": analyze,
            "at": timezone.now().isoformat()}
    now = timezone.now()
    with transaction.atomic():
        TrackAnalysisJob.objects.bulk_create([TrackAnalysisJob(
            track_id=track_id, origin=O.CHANGE, requested_at=now, finished_at=now, state=S.COMPLETED, request_serial=0)], ignore_conflicts=True)
        job = TrackAnalysisJob.objects.select_for_update(of=("self",)).get(track_id=track_id)
        TrackAnalysisJob.objects.filter(pk=job.pk).update(outstanding={**(job.outstanding or {}), OTHER_AUDIO: note})
        if analyze:
            Track.objects.filter(pk=track_id).update(analysis_requested_at=now)
            wake()


def replaced_audio(job) -> dict | None:
    """The note that the Track's file holds other audio than the Track had (not that it only may)."""
    note = ((job.outstanding or {}) if job is not None else {}).get(OTHER_AUDIO)
    return note if note and note["how"] != "unknown" else None


def is_new_audio(job) -> bool:
    """Whether the Track's audio was replaced and has not been analyzed since. The file may be another again by now: no
    approval of an earlier cue point holds for that one either, unless it names its audio."""
    note = replaced_audio(job)
    return bool(note and note["analyze"])


def new_audio_analyzed(track_id, source, revision) -> None:
    """``revision``: of the installed waveform, if that is of the present file. Without one the analysis is still owed."""
    with transaction.atomic():
        job = TrackAnalysisJob.objects.select_for_update(of=("self",)).filter(track_id=track_id).first()
        note = replaced_audio(job)
        if note and revision:
            TrackAnalysisJob.objects.filter(pk=job.pk).update(outstanding={
                **job.outstanding, OTHER_AUDIO: {**note, "analyze": False, "source": source, "revision": revision}})


def recover_interrupted(report=None) -> int:
    """Only for the holder of the worker lock: nobody is running these any more."""
    jobs = list(TrackAnalysisJob.objects.filter(state=S.RUNNING))
    for job in jobs:
        finish_failure(job, "interrupted", "the analyzer stopped before it finished", source=job.source,
                       config=job.configuration, report=report)
    return len(jobs)


# ------------------------------------------------------------------ Recent Events

def _episode(track_id, source, code, config) -> str:
    file = [source[name] for name in audio_identity.CONTENT_FIELDS] if source else None
    return hashlib.sha256(json.dumps([track_id, file, code, config.get("backend")]).encode()).hexdigest()


def _emit(job, level, title, detail) -> None:
    from monitoring.models import emit_event
    track = Track.objects.filter(pk=job.track_id).values("title", "artist__name").first() or {}
    emit_event(category="library", level=level, title=title, dedupe_key=f"library|analysis-job|{level}|{job.track_id}",
               detail={"track_id": job.track_id, "track": f"{track.get('artist__name') or ''} - {track.get('title', '')}",
                       "backend": job.backend, **detail})


def report_failure(job) -> None:
    kept = Track.objects.filter(pk=job.track_id).exclude(next_start_seconds=None, waveform_path="").exists()
    _emit(job, "warning", "Track analysis failed", {
        "reason": job.reason, "what_to_do": HINTS.get(job.error_code, "Click Reanalyze Track to try again."),
        "attempts": job.attempts, "earlier_analysis_kept": kept})


def report_many(jobs) -> None:
    from monitoring.models import emit_event
    ids = [job.track_id for job in jobs]
    emit_event(category="library", level="warning", title="More Tracks could not be analyzed",
               dedupe_key=f"library|analysis-job|many|{ids[0]}",
               detail={"count": len(ids), "track_ids": ids[:200], "what_to_do": "Open a Track to see its reason."})


# ------------------------------------------------------------------ what an operator sees

def status(track) -> dict:
    """The state of a Track's analysis for Track Detail and later import screens (two queries)."""
    job = TrackAnalysisJob.objects.select_related("requested_by").filter(track_id=track.pk).first()
    kept = bool(track.waveform_path or track.next_start_seconds is not None)
    if job is None:
        waiting = track.analysis_requested_at is not None or track.next_start_seconds is None
        return {"track_id": track.pk, "state": "pending" if waiting else "none", "analysis_kept": kept,
                "never_analyzed": waiting and not kept,
                "requested_at": track.analysis_requested_at and track.analysis_requested_at.isoformat()}
    now = timezone.now()
    state = job.state
    if track.analysis_requested_at is not None and state != S.RUNNING:
        state = S.PENDING
    end = now if job.state == S.RUNNING else job.finished_at
    data = {
        "track_id": track.pk, "state": state, "analysis_kept": kept, "origin": job.origin,
        "requested_at": job.requested_at.isoformat(),
        "requested_by": job.requested_by.get_username() if job.requested_by else "",
        "attempts": job.attempts, "stage": job.stage, "backend": job.backend, "refresh_only": job.refresh_only,
        "started_at": job.started_at and job.started_at.isoformat(),
        "finished_at": job.finished_at and job.finished_at.isoformat(),
        "elapsed_seconds": round(max(0.0, (end - job.started_at).total_seconds()), 1)
        if job.started_at and end else None,
        "finished_seconds_ago": round((now - job.finished_at).total_seconds(), 1) if job.finished_at else None,
        "result": job.result if state == S.COMPLETED else {},
    }
    if state == S.FAILED and job.result.get("refresh") and not job.refresh_only:
        data["result"] = job.result                      # of a refresh made after this failure
    if state in (S.RETRY, S.FAILED):
        data |= {"reason": job.reason, "error_class": job.error_class, "error_code": job.error_code,
                 "what_to_do": HINTS.get(job.error_code, "") if state == S.FAILED else ""}
    if state == S.RETRY:
        data |= {"next_attempt_at": job.next_attempt_at.isoformat(),
                 "retry_in_seconds": max(0, round((job.next_attempt_at - now).total_seconds()))}
    return data
