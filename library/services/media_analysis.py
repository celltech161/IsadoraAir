"""One strict decode of a file, and its use for a Track (docs/MEDIA_ANALYSIS.md).

``measure`` reads a Library file once and answers everything that needs its audio: whether it decodes strictly, the identity
of its audio, its length, waveform, final silence and a FLAC's own checksum; for a file that is refused as a whole, whether the
audio inside it can be verified (``range_analysis``) and what the inspector says about it. ``apply`` gives a Track what was
measured, if the file is still exactly the same one, change time included.

So whoever admits a file (an import, a conversion, a registration, a waveform refresh) decodes it once, and none of them has
to trust what was measured on something else. The answers stay apart: a verified range is never called a verified file, and
nothing here says whether a Track may be aired, whether GStreamer can play it, or whether a recording is complete.

D4-P only. Publications of new audio go through ``media_publication``, which has the same measurement of its own staged copy."""
from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from django.db import transaction

from library.models import AnalysisConfig, Track
from library.services import analysis_jobs, analyzer_admission, audio_identity, cue_out, media_publication, range_analysis, stereo_analysis, waveform_cache


@dataclass
class Measured:
    """``prepared``: what ``analyze_one_track`` takes instead of a decode, or None with ``code`` (``analysis_jobs.CLASSES``) and
    ``reason``. ``report``: the inspector's answer, if the file had to be looked at. ``source``: the file that was read."""
    source: dict | None
    prepared: media_publication.Prepared | None = None
    code: str = ""
    reason: str = ""
    report: object = None
    certain: bool = False                # the strict decoder itself refused the file's contents

    def __bool__(self):
        return self.prepared is not None

    @property
    def strict(self) -> bool:
        """The whole file passed the strict decoder."""
        return bool(self) and self.prepared.verification is None

    @property
    def refused(self) -> bool:
        """The failure is about the contents of the file, not about this computer or the moment."""
        return not self and analysis_jobs.CLASSES.get(self.code) in ("source", "ambiguous")

    @property
    def length(self) -> float:
        return self.prepared.times[-1]


class NotApplied(Exception):
    """Nothing was changed. ``code``: as in ``Measured``."""

    def __init__(self, reason, code="operational"):
        super().__init__(reason)
        self.code = code


def parameters(config=None) -> tuple:
    config = config or AnalysisConfig.load()
    return config.analysis_sample_rate, config.analysis_window_seconds, config.waveform_points


def measure(path, *, config=None, ranged=True, timeout=audio_identity.DEFAULT_TIMEOUT_SECONDS) -> Measured:
    """Decode ``path`` once. ``ranged``: if it is refused as a whole, look at the audio inside it as well."""
    path, wanted = Path(path), parameters(config)
    started_ns, began, witness = time.time_ns(), time.monotonic(), audio_identity.stat_source(path)
    if witness is None:
        return Measured(None, code="missing_file", reason="missing file")
    verification = report = None
    try:
        result = stereo_analysis.analyze(path, witness, *wanted, timeout=timeout)
    except stereo_analysis.AnalysisFailed as exc:
        if not ranged or exc.code not in stereo_analysis.CONTENT_CODES:
            return Measured(witness, code=exc.code, reason=str(exc), certain=exc.refuses_file)
        found = range_analysis.after_refusal(exc, path, witness, *wanted, timeout=timeout - (time.monotonic() - began))
        result, verification, report = found.result, found.verification, found.report
        if result is None:
            return Measured(witness, code=found.code, reason=found.reason, report=report)
    if not audio_identity.same_witness(witness, audio_identity.stat_source(path)):
        return Measured(witness, code="source_changed", reason="the file changed while it was read")
    if not result.times or not waveform_cache.identity_consistent(result.identity, result.times[-1], result.window_seconds):
        return Measured(witness, code="inconsistent_length", reason="strict audio identity and analysis lengths disagree",
                        report=report)
    return Measured(witness, report=report, prepared=media_publication.Prepared(
        path, path, witness, started_ns, "d4p", wanted, result.times, result.envelope_db, result.samples_left,
        result.samples_right, result.identity, window_seconds=result.window_seconds, tail=result.tail,
        native_flac=result.native_flac, verification=verification))


@contextmanager
def publishing():
    """One transaction around ``apply`` and other work. Yields what ``apply`` takes as ``held``: the earlier waveforms, which are
    put back if the transaction as a whole does not commit."""
    held = []
    try:
        with transaction.atomic():
            yield held
    except BaseException:
        for promotion in reversed(held):
            try:
                promotion.undo()
            except (waveform_cache.PromotionRefused, OSError):
                pass                                     # it names audio its Track does not have, and is not trusted
        raise
    for promotion in held:
        _discard(promotion)


def _discard(promotion):
    try:
        promotion.discard()
    except (waveform_cache.PromotionRefused, OSError):
        pass                                             # both are committed; what is left is an unused second name


def apply(track_id, measured, *, media_replaced=False, keep_markers=False, update_track_metadata=True, check=None, then=None,
          held=None):
    """Give the Track the waveform and, unless ``keep_markers``, the calculated cue points of ``measured``: all of it or
    nothing. An earlier waveform stays until the new one is committed. Raises NotApplied.

    ``check(track)``: a last look under the Track's lock; raise NotApplied to refuse. ``then(track, outcome)``: more work for
    the same transaction. A caller with a transaction of its own passes ``held`` (``publishing``), or a rollback after this has
    returned would leave the new waveform. Only for the holder of the analyzer's lock."""
    from library.management.commands import analyze_tracks
    analyzer_admission.require()
    prepared, settings = measured.prepared, AnalysisConfig.load()
    try:
        with transaction.atomic():
            track = Track.objects.select_for_update(of=("self",)).filter(pk=track_id).first()
            if track is None:
                raise NotApplied("the Track was deleted", "track_gone")
            fenced = media_publication.blocked(track.filepath)
            if fenced:
                raise NotApplied(fenced, "publication_pending")
            if track.filepath != str(prepared.dest) \
                    or not audio_identity.same_witness(prepared.witness, audio_identity.stat_source(track.filepath)):
                raise NotApplied("the Track's file changed after it was read", "source_changed")
            if check is not None:
                check(track)
            category = track.category
            outcome = analyze_tracks.analyze_one_track(
                (track.pk, track.filepath, track.filename, track.duration_seconds, track.title,
                 track.artist.name if track.artist_id else "", track.related_artists),
                analysis_jobs.analysis_values(settings, category), analyze_tracks.get_waveforms_dir(), True,
                media_replaced=media_replaced, prepared=prepared, keep_markers=keep_markers,
                update_track_metadata=update_track_metadata, cue_out_settings=cue_out.settings_for(category, settings))
            if not outcome:
                raise NotApplied(outcome.waveform_error or outcome.reason, getattr(outcome, "code", "") or "operational")
            if not audio_identity.same_witness(prepared.witness, outcome.source):
                raise NotApplied("the Track's file changed after it was read", "source_changed")
            if keep_markers and track.analysis_requested_at is not None:
                # Whoever asked for this wants cue points calculated, too, and that has not been done.
                Track.objects.filter(pk=track.pk).update(analysis_requested_at=track.analysis_requested_at)
            if then is not None:
                then(Track.objects.select_related("category").get(pk=track.pk), outcome)
    except BaseException:
        promotion, prepared.promotion = prepared.promotion, None
        if promotion is not None:
            promotion.undo()
        raise
    promotion, prepared.promotion = prepared.promotion, None
    if promotion is not None:
        if held is None:
            _discard(promotion)
        else:
            held.append(promotion)
    return outcome


def finish_job(track, outcome, began) -> None:
    """The Track's analysis is done, as if the background analyzer had made it (``then`` of ``apply``), unless an operator's
    request or a later one still waits (``analysis_jobs.finish_imported``)."""
    from library.services.analysis_worker import _Worker
    settings = AnalysisConfig.load()
    config = {**analysis_jobs.configuration(analysis_jobs.analysis_values(settings, track.category), track.category, settings),
              "backend": "d4p"}
    analysis_jobs.finish_imported(track, began, source=outcome.source, config=config,
                                  result=_Worker.result(track, outcome, outcome.markers, ""))
