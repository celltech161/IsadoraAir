"""The background analysis worker: what ``manage.py analyze_tracks`` runs, started by isadoraair-analyze.path or
.timer. One worker, one Track at a time; it ends when nothing is left to do. See docs/ANALYSIS_JOBS.md."""
from __future__ import annotations

import time

from django.db import DatabaseError, connection
from django.utils import timezone

from library.models import (AnalysisConfig, DeletedTrackFile, IntegrityCensus, MediaRemediation, RecurringDelivery, Track, TrackAnalysisJob, TrackIntegrityCheck,
                            TrackPlaybackCheck, UploadItem)
from library.services import (analysis_jobs as jobs, analyzer_admission, audio_identity, cue_out, deliveries, integrity_census,
                              integrity_checks, media_publication, media_remediation, playback_checks, track_deletion, upload_history)

#: After this the worker hands over to a new process, which runs the code installed by then.
MAX_RUN_SECONDS = 600
#: Final failures reported one by one in a single run; the rest are one summary.
MAX_SINGLE_REPORTS = 10


def run(*, stdout, limit=0) -> None:
    if analyzer_admission.held():
        stdout.write(analyzer_admission.HELD)            # the wake file stays: it starts the first run afterwards
        return
    # Before the lock: a wake file left behind by a worker that is refused would start it again without end.
    woken = jobs.consume_wake()
    try:
        with analyzer_admission.admitted():
            media_publication.recover_all()
            try:
                ready = {m._meta.db_table for m in (TrackAnalysisJob, TrackIntegrityCheck, TrackPlaybackCheck, MediaRemediation,
                                                    RecurringDelivery, UploadItem, IntegrityCensus,
                                                    DeletedTrackFile)} <= set(connection.introspection.table_names())
            except DatabaseError:
                ready = False
            if not ready:
                stdout.write("Analysis jobs are not available yet (an update is being installed).")
                return
            _Worker(stdout, limit).drain()
    except (analyzer_admission.Held, analyzer_admission.Busy) as exc:
        # Without a usable lock file (NoLock) the command fails instead. The wake file stays gone: it would start the
        # worker again at once, for ever. The requests are in the database, and the timer comes back to them.
        if woken and isinstance(exc, analyzer_admission.Held):
            jobs._touch()
        stdout.write(str(exc))


class _Worker:
    def __init__(self, stdout, limit):
        self.stdout, self.limit = stdout, limit
        self.names = None                                # the shared artist names, loaded for the first Track
        self.analyzed = self.skipped = self.settled = 0
        self.failed = []
        self.payload = None                              # the waveform the last job installed, if it did

    def drain(self):
        started = time.monotonic()
        jobs.recover_interrupted(report=self.report)
        integrity_checks.recover()
        playback_checks.recover()
        media_remediation.recover()
        deliveries.tidy()
        track_deletion.tidy()
        jobs.intake()
        jobs.sweep()
        self.qualify_uploads()
        self.stdout.write(f"Found {jobs.due().count()} tracks to analyze.")
        try:
            while True:
                # An update waits: only what is under way is finished. Requests stay in the database, and the wake
                # file starts the worker again when the hold is gone.
                if analyzer_admission.held():
                    jobs._touch()
                    self.stdout.write("An update holds the analyzer; the rest waits until it is done.")
                    break
                track_deletion.run_due()                 # files of deleted Tracks that could not be removed at once
                # The wake file goes first: a request that arrives after this look leaves a new one, which
                # starts the next worker.
                woken = jobs.consume_wake()
                jobs.intake()
                if woken:
                    jobs.sweep()
                if self.limit and self.analyzed + self.skipped >= self.limit:
                    break
                if time.monotonic() - started >= MAX_RUN_SECONDS:
                    if jobs.due().exists() or integrity_checks.pending() or playback_checks.pending() \
                            or media_remediation.pending() or integrity_census.pending():
                        jobs._touch()
                    break
                # Only operators ask for these two, and they wait for the answer.
                if media_remediation.run_next() or playback_checks.run_next():
                    self.qualify_uploads()
                    continue
                # An operator's check goes before background analysis; one after a failure waits for all of it.
                if integrity_checks.run_next(jobs.due().order_by("priority").values_list("priority", flat=True).first()):
                    self.qualify_uploads()
                    continue
                job = jobs.claim()
                if job is None:
                    # Last of all, one file at a time: whatever else is asked for goes before the next one.
                    if integrity_census.run_next():
                        self.qualify_uploads()
                        continue
                    break
                self.one(job)
                # Media Upload History: from the envelope just written, while it is still here.
                payload, self.payload = self.payload, None
                upload_history.qualify_safely(job.track_id, payload)
            self.qualify_uploads()
        finally:
            if len(self.failed) > MAX_SINGLE_REPORTS:
                jobs.report_many(self.failed[MAX_SINGLE_REPORTS:])
        self.stdout.write(f"\nDone. Analyzed: {self.analyzed}, skipped: {self.skipped}"
                          + (f", already up to date: {self.settled}" if self.settled else ""))

    def qualify_uploads(self):
        """What happened to other imported Tracks meanwhile: a check an operator asked for, a failure on air."""
        upload_history.reconcile_safely()

    def report(self, job):
        self.failed.append(job)
        if len(self.failed) <= MAX_SINGLE_REPORTS:
            jobs.report_failure(job)

    def one(self, job):
        from library.management.commands import analyze_tracks
        track = Track.objects.select_related("artist", "category").filter(pk=job.track_id).first()
        if track is None:
            TrackAnalysisJob.objects.filter(pk=job.pk).delete()
            return
        media_publication.recover_all(prune=False)       # an interrupted delivery does not wait for the batch
        operator = job.origin == jobs.O.OPERATOR
        settings = AnalysisConfig.load()
        values = jobs.analysis_values(settings, track.category)
        config = jobs.configuration(values, track.category, settings)
        source = audio_identity.stat_source(track.filepath)
        TrackAnalysisJob.objects.filter(pk=job.pk).update(source=source, configuration=config,
                                                          backend=config["backend"])
        if job.refresh_only:
            self.refresh(job, track, source, config)
            return
        settled = None if operator or jobs.is_new_audio(job) else jobs.analyzed_since(track, values, config, job.requested_at)
        if settled:
            self.settled += 1
            jobs.finish_success(job, source=source, config=config, result={
                "outcome": "verified", **self.range_result(settled), "already_analyzed": True,
                "no_next_start": track.next_start_seconds is None})
            self.answer_replacement(job, track, source)
            return

        if self.names is None:
            self.names = analyze_tracks.load_existing_artist_names_casefolded()
        row = (track.pk, track.filepath, track.filename, track.duration_seconds, track.title,
               track.artist.name if track.artist_id else "", track.related_artists)
        # Not again for a file already found damaged or unproven, unless an operator asks.
        look = operator or not integrity_checks.known_refusal(track.pk, source)
        began = timezone.now()
        extra = {"requested_by": job.requested_by, "override": tuple(job.override),
                 "override_confirmed": bool(job.override),
                 "override_revision": job.override_revision} if operator else {}
        if jobs.is_new_audio(job):
            extra["media_replaced"] = True
        try:
            outcome = analyze_tracks.analyze_one_track(
                row, values, analyze_tracks.get_waveforms_dir(), operator,
                existing_artist_names_casefolded=self.names, on_stage=lambda name: jobs.set_stage(job, name),
                cue_out_settings=cue_out.settings_for(track.category, settings), range_fallback=look,
                **extra)
        except Exception as exc:                         # one Track's fault never ends the queue
            if not connection.is_usable():
                raise                                    # the lock went with the connection; the next run recovers
            self.stdout.write(f"  Track {track.pk}: {type(exc).__name__}: {exc}")
            self.refuse(job, "unexpected", f"{type(exc).__name__}: {exc}", source, config)
            return
        # Before the job is finished: a failure asks for a check only if there is no answer about this file yet.
        integrity_checks.record(track.pk, getattr(outcome, "integrity_report", None), began)
        self.payload = getattr(getattr(outcome, "promotion", None), "payload", None)
        source = getattr(outcome, "source", None) or source
        config["backend"] = getattr(outcome, "backend", "") or config["backend"]
        after = Track.objects.filter(pk=track.pk).first()
        if after is None:
            TrackAnalysisJob.objects.filter(pk=job.pk).delete()
        elif not outcome:
            code = getattr(outcome, "code", "") or "unexpected"
            if code == "missing_file":
                source = None
                if after.filepath != track.filepath:     # the Track moved; its file is elsewhere now
                    code = "source_changed"
            reason = getattr(outcome, "waveform_error", "") or getattr(outcome, "reason", "")
            self.refuse(job, code, reason, source, config)
        else:
            markers = getattr(outcome, "markers", None)
            if after.next_start_seconds is None and getattr(markers, "conflict", None):
                self.refuse(job, "source_changed", "the cue points changed while it was analyzed", source, config)
                return
            self.analyzed += 1
            note = ("The cue points changed after this was requested, so protected ones were kept."
                    if getattr(outcome, "override_expired", False) else "")
            jobs.finish_success(job, source=source, config=config, result=self.result(after, outcome, markers, note))
            self.answer_replacement(job, after, source)

    @staticmethod
    def answer_replacement(job, track, source):
        """A complete analysis has succeeded: replaced audio can be approved now, if its waveform is of the present file."""
        from library.services import waveform_cache
        if jobs.replaced_audio(job):
            jobs.new_audio_analyzed(track.pk, source, waveform_cache.measured_audio_revision(track))

    def refresh(self, job, track, source, config):
        """Refresh Waveform: no cue point is calculated and nothing about the Track changes (``waveform_refresh``)."""
        from library.services import waveform_refresh
        jobs.set_stage(job, "analyzing")
        try:
            found = waveform_refresh.refresh(track.pk)
        except Exception as exc:                         # as for any other analysis
            if not connection.is_usable():
                raise
            self.stdout.write(f"  Track {track.pk}: {type(exc).__name__}: {exc}")
            self.refuse(job, "unexpected", f"{type(exc).__name__}: {exc}", source, config)
            return
        after = Track.objects.filter(pk=track.pk).first()
        if after is None:
            TrackAnalysisJob.objects.filter(pk=job.pk).delete()
            return
        source = found.source or source
        if found.code == "on_air":
            jobs.finish_failure(job, "on_air", found.reason, source=source, config=config)
            return
        if found.state in (waveform_refresh.FAILED, waveform_refresh.SKIPPED):
            self.refuse(job, found.code or "operational", found.reason, source, config)
            return
        self.analyzed += 1
        if found.state == waveform_refresh.REFRESHED:
            result = self.result(after, found.outcome, None, "")
            self.payload = getattr(found.outcome.promotion, "payload", None)
        else:
            result = {"outcome": "not_regenerated", "waveform_error": jobs.operator_text(found.reason), "audio_problem": "",
                      "no_next_start": after.next_start_seconds is None, "note": "", "cue_markers": None}
        jobs.finish_success(job, source=source, config=config, result={
            **result, "refresh": found.state, "differences": found.differences})

    def refuse(self, job, code, reason, source, config):
        self.skipped += 1
        jobs.finish_failure(job, code, reason, source=source, config=config, report=self.report)

    @staticmethod
    def range_result(verdict) -> dict:
        if not verdict.range_verified:
            return {}
        evidence = verdict.payload["verification"]
        return {"outcome": "range_verified", "completeness": evidence["completeness"], "findings": evidence["findings"]}

    @staticmethod
    def result(track, outcome, markers, note) -> dict:
        """Verified: a displayable waveform of a strictly identified file. Range verified: of the audio inside a file that
        is refused as a whole. Unverified: displayable only."""
        from library.services import waveform_cache
        verdict = waveform_cache.validate(track)
        installed = getattr(outcome, "waveform_installed", False) and verdict.displayable
        problem = getattr(outcome, "audio_problem", "")
        error = jobs.operator_text(getattr(outcome, "waveform_error", ""))
        if not installed and not error:
            error = "the installed waveform is not displayable"
        verified = installed and not problem and verdict.trusted
        return {"outcome": "verified" if verified else "unverified" if installed else "not_regenerated",
                **(_Worker.range_result(verdict) if installed and not problem else {}),
                "waveform_error": "" if installed else error, "audio_problem": jobs.operator_text(problem),
                "no_next_start": track.next_start_seconds is None, "note": note,
                "cue_markers": {name: value for name, value in markers.to_dict().items()
                                if name in ("ok", "changed", "preserved", "overridden", "conflict", "error")}
                if markers else None}
