"""Admission of a file that lies in the Library already, for the import command (docs/MEDIA_ANALYSIS.md).

``read`` decodes the file once (``media_analysis.measure``) and reads its tags; ``analyze`` uses that decode for the Track the
caller has just made or updated, in the caller's transaction, so that the background analyzer has nothing left to do. Both are
the analyzer's work and need its lock. ``read_only`` is the same admission without it: the strict decode alone, for WAV and AIFF (the analysis converts them), for a dry run and while an update or another analyzer has the
lock. It never analyzes, whatever happens to the file meanwhile; ``defer`` leaves that to the background analyzer.

Admission is strict either way: the whole file must decode. That the audio inside a file could be verified is another
question; the background analyzer uses it for Tracks that exist, and it never admits a file here.

Nothing here makes a Track ready for air. Readiness is taken away in one case only: the file of an existing Track holds other
audio than the one it was approved for (``review``)."""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from django.utils import timezone

from library.models import Track, TrackAnalysisJob
from library.services import (analysis_jobs, analyzer_admission, audio_identity, isrc, library_audit,
                              media_analysis, media_remediation, upload_history, waveform_cache)

#: What ``analyze`` did.
NEW, SAME, REPLACED, UNKNOWN, LEFT = "new", "same", "replaced", "unknown", "left"

#: The file of a Track that was replaced outside the Library: what the operator is told, by the command and in Media Review.
SAID = {
    REPLACED: "The file holds other audio than this Track had. Its cue points are calculated again, and it is no longer Ready to "
              "Air. Listen to it, then accept it in Media Review",
    LEFT: "The file is not as long as this Track's audio was, so it counts as other audio. Its cue points are calculated again, and "
          "it is no longer Ready to Air. Listen to it, then accept it in Media Review",
    UNKNOWN: "The file was replaced, and nothing on record tells whether it is still the same audio. Its cue points and Ready to Air "
             "were kept. Listen to it, then accept it in Media Review",
}
#: Other audio (proven, or nothing is on record and the length is clearly another), so an approval of the earlier audio says
#: nothing about it.
OTHER = (REPLACED, LEFT)


@dataclass
class Read:
    """``problem``: why the file is not accepted, or empty. ``about_file``: the problem is in its contents."""
    tags: dict = field(default_factory=dict)
    info: dict = field(default_factory=dict)
    problem: str = ""
    about_file: bool = False
    source: dict | None = None
    measured: media_analysis.Measured | None = None
    identity: dict | None = None         # of the whole decoded file; None if it was not decoded
    began: object = None

    @property
    def length(self) -> float:
        return self.measured.length if self.measured else self.identity["frames"] / self.identity["sample_rate"]


def applies(path) -> bool:
    from library.management.commands.analyze_tracks import TRANSCODE_TO_FLAC_EXTS
    return Path(path).suffix.lower() not in TRANSCODE_TO_FLAC_EXTS


def current(track, source) -> bool:
    """The Track's waveform is that of the whole of exactly this file, change time included. No audio is read."""
    if track is None or source is None or track.next_start_seconds is None:
        return False
    verdict = waveform_cache.validate(track)
    return (bool(verdict.payload) and verdict.measurable and not verdict.range_verified
            and audio_identity.same_witness(verdict.payload.get("source"), source))


def _tags(path, identity=None):
    from library.management.commands.import_songs import parse_tags
    tags, info = parse_tags(path)
    if identity:                                         # a file whose tags cannot be read still has audio
        info = {**info, "sample_rate": info.get("sample_rate") or identity["sample_rate"],
                "duration_seconds": info.get("duration_seconds") or round(identity["frames"] / identity["sample_rate"], 3)}
    return tags, info


def _known(path, track, source, began) -> Read | None:
    """The answer without a decode, if the Track's analysis is that of this file, before and after its tags were read."""
    if not current(track, source):
        return None
    tags, facts = _tags(path)
    if not audio_identity.same_witness(source, audio_identity.stat_source(path)) or not current(track, source):
        return None
    return Read(tags, facts, source=source, began=began)


def read(path, track=None) -> Read:
    """``track``: the Track of this file, if it has one. Only for the holder of the analyzer's lock."""
    analyzer_admission.require()
    from library.management.commands.import_songs import NOT_DECODABLE, NOT_DECODED
    began, info = timezone.now(), None
    try:
        info = os.stat(path)
    except OSError as exc:
        return Read(problem=f"cannot be opened ({exc.strerror})")
    if not stat.S_ISREG(info.st_mode):
        return Read(problem="not a regular file")
    source = audio_identity.stat_source(path)
    if known := _known(path, track, source, began):
        return known
    measured = media_analysis.measure(path, ranged=False)
    if not measured:
        problem = ""
        if measured.code == "source_changed":
            problem = "changed during validation" if audio_identity.stat_source(path) else "disappeared during validation"
        elif measured.code == "missing_file":
            problem = "disappeared during validation"
        elif measured.certain:
            problem = f"{NOT_DECODABLE if measured.refused else NOT_DECODED} ({measured.reason})"
        if problem:
            return Read(problem=problem, about_file=measured.refused, source=measured.source or source, measured=measured, began=began)
        return read_only(path, track)                    # not analyzed, which does not say that it does not decode
    identity = measured.prepared.identity
    tags, facts = _tags(path, identity)
    if not audio_identity.same_witness(measured.source, audio_identity.stat_source(path)):
        return Read(problem="changed during validation", source=source)
    return Read(tags, facts, source=measured.source, measured=measured, identity=identity, began=began)


def read_only(path, track=None) -> Read:
    """``read`` for whoever does not have the analyzer's lock: it must not call ``read`` or ``media_analysis.measure``."""
    from library.management.commands.import_songs import NOT_DECODABLE, read_decodable
    began, found = timezone.now(), {}
    if applies(path):
        if known := _known(path, track, audio_identity.stat_source(path), began):
            return known
    source = audio_identity.stat_source(path)            # as it is now: it may have changed while the tags were read
    tags, info, problem = read_decodable(path, found)
    return Read(tags or {}, info or {}, problem, problem.startswith(NOT_DECODABLE), source, identity=None if problem else found["identity"],
                began=began)


def _same_sound(a, b) -> bool:
    """The decoded audio is identical, whether the whole file or only its audio was verified."""
    return (audio_identity.well_formed(a) and audio_identity.well_formed(b)
            and all(a[name] == b[name] for name in ("sha256", "sample_rate", "frames")))


def relation(track, reading) -> str:
    """What the file is to the Track, whose own row and waveform are still the earlier ones; empty if it was not decoded."""
    now = reading.identity
    if now is None:
        return ""
    if track is None:
        return NEW
    job = getattr(track, "analysis_job", None)
    if track.next_start_seconds is None and not (job and (job.result or {}).get("no_next_start")):
        return NEW
    earlier = (waveform_cache.validate(track).payload or {}).get("audio_identity")
    if _same_sound(earlier, now):
        return SAME
    if audio_identity.well_formed(earlier) and (earlier.get("decoder") == now.get("decoder")
                                                or earlier["frames"] != now["frames"]):
        return REPLACED
    if track.duration_seconds is not None and waveform_cache._duration_mismatch(track.duration_seconds, reading.length):
        return LEFT
    # The Track may have the length of a file that was replaced before, and then nothing speaks for this one.
    return LEFT if analysis_jobs.is_new_audio(job) else UNKNOWN


def analyze(track_id, reading, how, held=None) -> str:
    """Give the Track what ``read`` measured, inside the caller's transaction (``media_analysis.publishing``, which gives
    ``held``), which must have made sure that the file is the one that was read. ``how``: ``relation`` of the earlier Track.
    Returns an explanation if nothing was applied; the background analyzer, or the next import, then does it."""
    keep = how in (SAME, UNKNOWN)

    def check(track):
        if media_remediation._open(track.pk):
            raise media_analysis.NotApplied("a repair, replacement or split of this Track is not finished")

    def finish(track, outcome):
        if not keep:
            media_analysis.finish_job(track, outcome, reading.began)
    try:
        media_analysis.apply(track_id, reading.measured, media_replaced=how in OTHER, keep_markers=keep,
                             update_track_metadata=not keep, check=check, then=finish, held=held)
    except media_analysis.NotApplied as exc:
        return f"its analysis was not saved ({exc})"
    return ""


def noted(track, reading) -> bool:
    """It was said before that this Track's file holds this other audio (``review``): what the Track says since is about it."""
    job = TrackAnalysisJob.objects.filter(track_id=track.pk).first() if track else None
    known = ((job.outstanding if job else None) or {}).get(analysis_jobs.OTHER_AUDIO)
    return bool(known) and known["revision"] == audio_identity.measured_revision(reading.identity)


def same_recording(track, reading, how) -> str:
    """What ``isrc.decide`` may take as proven about the file's audio. ``relation`` answers another question: it also calls audio
    of clearly another length, or after an unfinished replacement, another one, to be on the safe side for the air."""
    if track is None or reading.identity is None or how == SAME or noted(track, reading):
        return isrc.SAME                                 # no earlier code; exactly the analyzed file; or said before
    return isrc.compare(isrc.earlier_waveform(track).get("audio_identity"), reading.identity)


def review(track, reading, how, *, analyzed) -> None:
    """In the caller's transaction: ``track`` is the Track as it was before, or None. If its file holds, or may hold, other audio,
    Media Review lists it from now on. If that is proven, its approval was for something else, and it is not Ready to Air until
    an operator has listened. A deck that plays it is not touched."""
    if track is None or how not in SAID:
        return
    revision = audio_identity.measured_revision(reading.identity)
    job = TrackAnalysisJob.objects.filter(track_id=track.pk).first()
    known = ((job.outstanding if job else None) or {}).get(analysis_jobs.OTHER_AUDIO)
    if known and known["revision"] == revision:
        if analyzed:
            analysis_jobs.new_audio_analyzed(track.pk, reading.source, revision)
        return                                           # said before; an operator may have accepted it since
    withdrawn = how in OTHER and track.ready2air
    if withdrawn:
        Track.objects.filter(pk=track.pk).update(ready2air=False, updated_at=timezone.now())
    analysis_jobs.note_other_audio(
        track.pk, how, source=reading.source, revision=revision, was_ready=track.ready2air,
        analyze=how in OTHER and not analyzed)
    library_audit.record("media_import.replaced", user=None, level="warning", outcome=how,
                         title=f"The file of Track {track.pk} was replaced outside the Library",
                         detail={"track_id": track.pk, "title": track.title, "message": SAID[how],
                                 "ready_to_air": {"before": track.ready2air, "after": track.ready2air and not withdrawn}})


def defer(track, how) -> None:
    """In the caller's transaction: the Track keeps its cue points, but its waveform is not that of the file any more, and it could
    not be measured here. The background analyzer does it, as Refresh Waveform would. Other audio is analyzed completely
    instead (``review``), and a new Track without being asked for."""
    if how in (SAME, UNKNOWN) and applies(track.filepath) and not waveform_cache.validate(track).measurable:
        analysis_jobs.request_refresh(track, None, automatic=True)


def settle(track_id) -> None:
    """After the caller's commit: the condition of the import in Media Upload History."""
    upload_history.qualify_safely(track_id)
