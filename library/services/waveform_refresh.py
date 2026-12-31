"""Refresh Waveform (docs/WAVEFORM_REFRESH.md): measure a Track's file again and replace what the station knows about its audio,
and nothing else about the Track.

It is not Reanalyze Track, which calculates cue points. A refresh writes the waveform file with its audio identity, status of
the file, provenance and a FLAC's comparison with its own checksum. All eight cue points, their protection, Ready to Air, holds,
details and the audio file stay as they are. If the audio does not fit the Track, that is said and not corrected; if its
length contradicts the Track's, even the earlier waveform is kept.

One Track is a job of the background analyzer (``analysis_jobs``, ``refresh_only``); many are a run of ``integrity_census``."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from library.models import AnalysisConfig, Track
from library.services import audio_identity, cue_markers, integrity_checks, media_analysis, native_flac, waveform_cache

REFRESHED, KEPT, SKIPPED, FAILED = "refreshed", "kept", "skipped", "failed"
#: A cue point this far behind the end of the audio is reported.
BEYOND_SECONDS = 0.05
NAMES = cue_markers.LABELS


@dataclass
class Outcome:
    """``state``: refreshed; kept (measured, but not replaced); skipped (not measured); failed. ``differences``: what does not
    fit the Track, in plain words."""
    state: str
    reason: str = ""
    code: str = ""
    differences: list = field(default_factory=list)
    ranged: bool = False
    source: dict | None = None
    outcome: object = None


def _clock(seconds) -> str:
    return f"{int(seconds // 60)}:{seconds % 60:06.3f}"


def why_not(track) -> str:
    """Why this Track's waveform cannot be refreshed; empty if it can. Database and file status only."""
    from library.management.commands.analyze_tracks import TRANSCODE_TO_FLAC_EXTS
    from library.services import media_remediation, media_review
    if Path(track.filepath or "").suffix.lower() in TRANSCODE_TO_FLAC_EXTS:
        return "This file is converted to FLAC when it is analyzed. Use Reanalyze Track."
    job = getattr(track, "analysis_job", None)
    if track.next_start_seconds is None and not (job and (job.result or {}).get("no_next_start")):
        return "This Track has not had its first complete analysis. Use Reanalyze Track, which also calculates its cue points."
    managed = media_review.owner(track)
    if managed:
        return f"This audio is managed by another part of the system ({managed})."
    if media_remediation._open(track.pk):
        return "A repair, replacement or split of this Track is not finished."
    return ""


def is_current(track, verdict=None) -> bool:
    """Whether a refresh could tell nothing new: the waveform was measured on exactly the present file, its cue points are the
    Track's, and a FLAC has been compared with its own checksum as far as it can be."""
    verdict = verdict or waveform_cache.validate(track)
    if not verdict.measurable or not verdict.markers_current:
        return False
    if not native_flac.is_flac(track) or verdict.range_verified:
        return True
    table = native_flac.current(track, verdict)
    return table is not None and table["checksum"] != native_flac.FAILED


def _length(track, length) -> str:
    if track.duration_seconds is None or not waveform_cache._duration_mismatch(track.duration_seconds, length):
        return ""
    return (f"The audio is {_clock(length)} long, but the Track says {_clock(track.duration_seconds)}. The earlier waveform and "
            "all details were kept. Listen to the Track. If this is the right recording, Reanalyze Track corrects its length.")


def _differences(track, prepared, earlier) -> list:
    out, length = [], prepared.times[-1]
    beyond = [NAMES[name] for name in cue_markers.MARKERS
              if (value := getattr(track, name)) is not None and value > length + BEYOND_SECONDS]
    if beyond:
        out.append(f"Behind the end of the audio: {', '.join(beyond)}.")
    known = earlier.payload.get("audio_identity") if earlier.payload else None
    if known and not all(known[name] == prepared.identity[name] for name in ("sha256", "sample_rate", "frames")):
        same = known["sample_rate"] == prepared.identity["sample_rate"] and known["frames"] == prepared.identity["frames"] \
            and known.get("decoder") != prepared.identity.get("decoder")
        out.append("The audio decodes differently since the decoder was updated." if same else
                   "The audio is not the audio the earlier waveform was made from.")
    revision = audio_identity.measured_revision(prepared.identity)
    other = [NAMES[name] for name in cue_markers.MARKERS
             if isinstance(entry := (track.cue_marker_state or {}).get(name), dict)
             and entry.get("audio_revision") not in (None, revision) and entry.get("protection") == cue_markers.LOCKED]
    if other:
        out.append(f"Approved for other audio: {', '.join(other)}. Check them by listening.")
    return out


def refresh(track_id, *, measure=media_analysis.measure, loaded=None, finish=None) -> Outcome:
    """``measure(path, config=...)`` may run the decode elsewhere (``integrity_census``). ``finish(track, outcome, result)``: more work for
    the transaction that publishes. Only for the holder of the analyzer's lock."""
    from django.utils import timezone
    from library.services import media_remediation
    loaded = loaded or media_remediation.loaded
    track = Track.objects.select_related("analysis_job", "category").filter(pk=track_id).first()
    if track is None:
        return Outcome(SKIPPED, "the Track was deleted", "track_gone")
    reason = why_not(track)
    if reason:
        return Outcome(SKIPPED, reason, "not_refreshable")
    if busy := loaded(track):
        return Outcome(SKIPPED, busy, "on_air")
    began = timezone.now()
    measured = measure(track.filepath, config=AnalysisConfig.load())       # read here: ``measure`` may be in another thread
    integrity_checks.record(track.pk, measured.report, began)
    if not measured:
        return Outcome(FAILED, measured.reason, measured.code, source=measured.source)
    result = Outcome(REFRESHED, source=measured.source, ranged=not measured.strict)

    def last_look(now):
        """Under the Track's lock: nothing that matters may have begun meanwhile, and the length must fit."""
        if reason := why_not(now):
            raise media_analysis.NotApplied(reason, "not_refreshable")
        if busy := loaded(now):
            raise media_analysis.NotApplied(busy, "on_air")
        if wrong := _length(now, measured.length):
            raise media_analysis.NotApplied(wrong, "contradicts")
        result.differences = _differences(now, measured.prepared, waveform_cache.validate(now))
    try:
        result.outcome = media_analysis.apply(
            track.pk, measured, keep_markers=True, update_track_metadata=False, check=last_look,
            then=finish and (lambda now, outcome: finish(now, outcome, result)))
    except media_analysis.NotApplied as exc:
        if exc.code == "contradicts":
            return Outcome(KEPT, str(exc), exc.code, [str(exc)], result.ranged, measured.source)
        return Outcome(SKIPPED if exc.code in ("on_air", "not_refreshable") else FAILED, str(exc), exc.code, source=measured.source)
    return result


def settle_job(track, _outcome, result) -> None:
    """For a run over many Tracks, which has no job of its own: an earlier failed refresh of the Track is answered. A failed
    complete analysis is not, because nobody has calculated its cue points; the Track's page says what the refresh did."""
    from django.utils import timezone
    from library.models import TrackAnalysisJob
    if track.next_start_seconds is None:
        return
    job = TrackAnalysisJob.objects.select_for_update(of=("self",)).filter(track_id=track.pk, state="failed").first()
    from library.services.analysis_worker import _Worker
    if job is not None and not job.refresh_only:
        TrackAnalysisJob.objects.filter(pk=job.pk).update(
            result={**_Worker.result(track, _outcome, None, ""), "refresh": REFRESHED, "differences": result.differences})
    elif job is not None:
        TrackAnalysisJob.objects.filter(pk=job.pk).update(
            state="completed", finished_at=timezone.now(), source=result.source, backend="d4p", error_class="", error_code="",
            reason="", failures={}, reported_episode="", refresh_only=True,
            result={**_Worker.result(track, _outcome, None, ""), "refresh": REFRESHED, "differences": result.differences})
