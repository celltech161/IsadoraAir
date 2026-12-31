"""Admission of a file that lies in the Library already: the import command and the registration of unregistered files
(docs/MEDIA_ANALYSIS.md).

``read`` decodes the file once (``media_analysis.measure``) and reads its tags; ``analyze`` uses that decode for the Track the
caller has just made or updated, in the caller's transaction, so that the background analyzer has nothing left to do.
``current`` says that a Track's file needs no decode at all, because its waveform was measured on exactly this file.

D4-P only. Where the Category uses legacy analysis, for WAV and AIFF (the analysis converts them) and while an update holds the
analyzer, ``applies`` is false and the caller goes on as before: one strict decode, then the background analyzer.

Nothing here makes a Track ready for air, and nothing here takes readiness, a hold or an approval away."""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from django.utils import timezone

from library.models import Track
from library.services import (analysis_backend, analyzer_admission, audio_identity, integrity_checks, library_audit,
                              media_analysis, media_remediation, upload_history, waveform_cache)

#: What ``analyze`` did.
NEW, SAME, REPLACED, UNKNOWN, LEFT = "new", "same", "replaced", "unknown", "left"

SAID = {
    REPLACED: "its audio is not the audio this Track had; the cue points were calculated again. Listen to it",
    UNKNOWN: "nothing on record tells whether this is still the same audio; its cue points were kept. Listen to it",
}


@dataclass
class Read:
    """``problem``: why the file is not accepted, or empty. ``about_file``: the problem is in its contents."""
    tags: dict = field(default_factory=dict)
    info: dict = field(default_factory=dict)
    problem: str = ""
    about_file: bool = False
    source: dict | None = None
    measured: media_analysis.Measured | None = None
    began: object = None


def applies(path, category) -> bool:
    from library.management.commands.analyze_tracks import TRANSCODE_TO_FLAC_EXTS
    return (Path(path).suffix.lower() not in TRANSCODE_TO_FLAC_EXTS
            and analysis_backend.resolve(getattr(category, "analysis_backend", None)) == "d4p" and not analyzer_admission.held())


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


def read(path, track=None) -> Read:
    """``track``: the Track of this file, if it has one."""
    began = timezone.now()
    try:
        info = os.stat(path)
    except OSError as exc:
        return Read(problem=f"cannot be opened ({exc.strerror})")
    if not stat.S_ISREG(info.st_mode):
        return Read(problem="not a regular file")
    source = audio_identity.stat_source(path)
    known = current(track, source)
    # As in the background analyzer: a file already found damaged is not inspected again, only decoded.
    looked = track is not None and integrity_checks.known_refusal(track.pk, source)
    measured = None if known else media_analysis.measure(path, ranged=not looked)
    if measured is not None and not measured:
        problem, about = measured.reason, measured.refused
        if measured.code == "source_changed":
            problem = "changed during validation" if audio_identity.stat_source(path) else "disappeared during validation"
        elif measured.code == "missing_file":
            problem = "disappeared during validation"
        return Read(problem=problem, about_file=about, source=measured.source or source, measured=measured, began=began)
    source = measured.source if measured else source
    tags, facts = _tags(path, measured and measured.prepared.identity)
    if not audio_identity.same_witness(source, audio_identity.stat_source(path)):
        return Read(problem="changed during validation", source=source)
    return Read(tags, facts, source=source, measured=measured, began=began)


def _same_sound(a, b) -> bool:
    """The decoded audio is identical, whether the whole file or only its audio was verified."""
    return (audio_identity.well_formed(a) and audio_identity.well_formed(b)
            and all(a[name] == b[name] for name in ("sha256", "sample_rate", "frames")))


def relation(track, measured) -> str:
    """What the measured file is to the Track, whose own row and waveform are still the earlier ones."""
    job = getattr(track, "analysis_job", None)
    if track.next_start_seconds is None and not (job and (job.result or {}).get("no_next_start")):
        return NEW
    earlier = (waveform_cache.validate(track).payload or {}).get("audio_identity")
    now = measured.prepared.identity
    if _same_sound(earlier, now):
        return SAME
    if audio_identity.well_formed(earlier) and (earlier.get("decoder") == now.get("decoder")
                                                or earlier["frames"] != now["frames"]):
        return REPLACED
    if track.duration_seconds is not None and waveform_cache._duration_mismatch(track.duration_seconds, measured.length):
        return LEFT
    return UNKNOWN


def analyze(track_id, reading, how) -> str:
    """Give the Track what ``read`` measured, inside the caller's transaction (which must have made sure that the file is the
    one that was read). ``how``: ``relation`` of the earlier Track, or NEW. Returns an explanation if nothing was applied; the
    background analyzer, or the next import, then does it."""
    if how == LEFT:
        return ("its length does not fit this Track, and nothing on record tells whether it is the same audio; its cue points and "
                "waveform were kept. Listen to it, then use Reanalyze Track or Replace audio")
    keep = how in (SAME, UNKNOWN)

    def check(track):
        if media_remediation._open(track.pk):
            raise media_analysis.NotApplied("a repair, replacement or split of this Track is not finished")

    def finish(track, outcome):
        if not keep:
            media_analysis.finish_job(track, outcome)
    try:
        media_analysis.apply(track_id, reading.measured, media_replaced=how == REPLACED, keep_markers=keep,
                             update_track_metadata=not keep, check=check, then=finish)
    except media_analysis.NotApplied as exc:
        return f"its analysis was not saved ({exc})"
    integrity_checks.record(track_id, reading.measured.report, reading.began)
    if how in SAID:
        track = Track.objects.only("title").get(pk=track_id)
        library_audit.record("media_import.replaced", user=None, level="warning", outcome=how,
                             title=f"The file of Track {track_id} was replaced outside the Library",
                             detail={"track_id": track_id, "title": track.title, "message": SAID[how]})
    return ""


def settle(track_id) -> None:
    """After the caller's commit: the condition of the import in Media Upload History."""
    upload_history.qualify_safely(track_id)
