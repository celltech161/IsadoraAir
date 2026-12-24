"""Playback checks for media review (docs/MEDIA_REVIEW.md): one row per Track (``TrackPlaybackCheck``), asked for by an
operator and run by the background analysis worker with the engine's isolated GStreamer validator.

The answer is about the on-air decoder only. A damaged file often plays, so a file that plays is not thereby complete."""
from __future__ import annotations

import uuid

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from library.models import Track, TrackPlaybackCheck
from library.services import audio_identity, media_health

#: GStreamer errors that are about the file itself. Any other (memory, files, elements, negotiation, a general "failed")
#: may come from this system, so it is no answer about the file.
MEDIA_ERRORS = frozenset(("stream.type-not-found", "stream.wrong-type", "stream.decode", "stream.demux", "stream.format",
                          "stream.decrypt", "stream.decrypt-nokey", "no-audio"))
NO_DECODER = frozenset(("stream.codec-not-found", "core.missing-plugin"))
S, R = TrackPlaybackCheck.State, TrackPlaybackCheck.Outcome
MAX_ATTEMPTS = 2                                         # an interrupted check is started once more


def request(track, user) -> None:
    from library.services import analysis_jobs
    values = dict(state=S.PENDING, outcome="", detail="", requested_at=timezone.now(), requested_by=user, attempts=0,
                  attempt_token=None, finished_at=None, source=None)
    with transaction.atomic():
        _, created = TrackPlaybackCheck.objects.get_or_create(track_id=track.pk, defaults=values)
        if not created:                                  # one that waits or runs is the answer
            TrackPlaybackCheck.objects.filter(track_id=track.pk, state=S.DONE).update(**values)
        analysis_jobs.wake()


def recover() -> None:
    """Only for the holder of the analysis worker's lock: nobody is running these any more."""
    TrackPlaybackCheck.objects.filter(~Exists(Track.objects.filter(pk=OuterRef("track_id")))).delete()
    stopped = TrackPlaybackCheck.objects.filter(state=S.RUNNING)
    stopped.filter(attempts__lt=MAX_ATTEMPTS).update(state=S.PENDING, attempt_token=None)
    stopped.update(state=S.DONE, outcome=R.INCONCLUSIVE, attempt_token=None, finished_at=timezone.now(),
                   detail="the check was interrupted each time")


def pending() -> bool:
    return TrackPlaybackCheck.objects.filter(state=S.PENDING).exists()


def run_next() -> bool:
    with transaction.atomic():
        check = (TrackPlaybackCheck.objects.select_for_update(skip_locked=True, of=("self",))
                 .filter(state=S.PENDING).order_by("requested_at", "id").first())
        if check is None:
            return False
        path = Track.objects.filter(pk=check.track_id).values_list("filepath", flat=True).first()
        if path is None:
            check.delete()
            return True
        check.state, check.attempt_token, check.attempts = S.RUNNING, uuid.uuid4(), check.attempts + 1
        check.save(update_fields=["state", "attempt_token", "attempts"])
    source, outcome, detail = play(path)
    TrackPlaybackCheck.objects.filter(pk=check.pk, state=S.RUNNING, attempt_token=check.attempt_token).update(
        state=S.DONE, outcome=outcome, detail=detail, source=source, attempt_token=None, finished_at=timezone.now())
    return True


def play(path):
    """``(witness, outcome, detail)``. Refused only if the decoder twice reported an error of the file itself; a timeout, a
    fault of this host or an error of unknown origin says nothing about the file."""
    from library.services.analysis_jobs import operator_text
    source = audio_identity.stat_source(path)
    if source is None:
        return None, R.INCONCLUSIVE, "the file is missing or is not a regular file"
    outcome, detail = _once(path)
    if outcome == R.REFUSED:
        outcome, detail = _once(path)
    if not audio_identity.same_witness(source, audio_identity.stat_source(path)):
        return None, R.INCONCLUSIVE, "the file changed during the check"
    return source, outcome, operator_text(detail)


def _once(path):
    result = media_health._gstreamer_decode(path, None)
    probe = result.get("probe") or {}
    if result["status"] == "ok" and probe.get("status") == "eos":
        return R.PLAYED, ""
    if "timeout" in (result["status"], probe.get("status")):
        return R.INCONCLUSIVE, "it took too long"
    kind, error = probe.get("error_kind", ""), probe.get("error", "")
    if result["status"] == "ok" and probe.get("status") == "error":
        if kind in MEDIA_ERRORS:
            return R.REFUSED, error
        if kind in NO_DECODER:
            return R.INCONCLUSIVE, "GStreamer on this system has no decoder for this format"
        return R.INCONCLUSIVE, f"GStreamer stopped, but did not name the file as the cause: {error or 'no reason given'}"
    return R.INCONCLUSIVE, "the check could not be run on this system"
