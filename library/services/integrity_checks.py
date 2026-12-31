"""Media integrity checks from Track Detail and after a failed analysis (docs/MEDIA_INTEGRITY.md): one row per Track
(``TrackIntegrityCheck``), run by the background analysis worker with the read-only ``media_integrity.inspect``.

A check only reports. It changes no media, Track, readiness, waveform or marker, repairs nothing, and decides nothing:
analysis neither waits for it nor uses its answer. A healthy Track is never checked unless an operator asks."""
from __future__ import annotations

import uuid
from datetime import datetime

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from library.models import Track, TrackIntegrityCheck
from library.services import audio_identity, media_integrity as integrity

S = TrackIntegrityCheck.State
OPERATOR, AUTOMATIC = 0, 30                              # on the analysis jobs' scale; the lowest runs first
#: Final analysis failures (analysis_jobs' codes) that a look at the file can explain.
EXPLAINABLE = {"undecodable", "unreadable", "no_audio", "inconsistent_length", "waveform_failed"}
#: One file's limit. The analyzer does nothing else meanwhile.
TIMEOUT_SECONDS = 600
MAX_ATTEMPTS = 2                                         # an interrupted check is started once more

_FINDINGS = {
    "audio_truncated": "The audio ends before the file says it should.",
    "audio_damaged": "Part of the audio is damaged.",
    "partial_final_frame": "The last audio frame is incomplete.",
    "frames_missing": "Audio frames are missing.",
    "decoded_length_differs": "The decoded length differs from the length stated in the file.",
    "flac_integrity_failed": "The FLAC checksum test failed.",
    "extra_partial_frame": "An incomplete extra frame follows the audio.",
    "more_frames_than_declared": "The file holds more audio than it states.",
    "frame_count_inconsistent": "The stated frame count is too high, but all stated bytes are there.",
    "frame_count_off_by_one": "The stated frame count is off by one, which is harmless.",
    "no_streaminfo_md5": "The FLAC has no checksum of its whole audio, which is allowed.",
    "unidentified_bytes": "Some bytes in the file could not be identified.",
    "metadata_between_frames": "There are tags in the middle of the audio.",
    "flac_structure": "The FLAC structure is not as it should be.",
    "mp4_structure": "The MP4 structure is not as it should be.",
    "unsupported_or_ambiguous": "The file could not be read as a supported audio format.",
    "padding": "There is empty padding, which is harmless.",
    "valid_historical_metadata": "There are old-style tags, which are harmless.",
    "foreign_metadata": "There are tags of another format around the FLAC.",
    "malformed_metadata_bounded": "A tag is malformed.",
    "malformed_id3v2": "The ID3 tag is malformed.",
    "malformed_apev2": "The APE tag is malformed.",
    "malformed_lyrics3": "The Lyrics3 tag is malformed.",
    "artwork_unreadable": "The embedded artwork cannot be read.",
    "artwork_defect_readable": "The embedded artwork is malformed but readable.",
}


# ------------------------------------------------------------------ asking

def adverse_code(report) -> str:
    """The finding of Media review an answer stands for, or "" if it found nothing wrong."""
    if report.get("status") != integrity.INSPECTED:
        return ""
    if report.get("completeness") == integrity.INCOMPLETE:
        return "last_frame" if report.get("only_last_frame") else "damaged"
    return "unproven" if report.get("completeness") == integrity.UNPROVEN else ""


def standing(report) -> dict:
    """What was found before and no check has answered since: code (as in Media review) -> ``source``, ``at``, ``detail``."""
    return (report or {}).get("standing") or {}


def _carried(row, new) -> dict:
    """``new``, still carrying what a check has yet to answer: why an import asked for one (``request_for_import``), a
    command's failed decode (``request_after_refusal``) and the adverse answer ``new`` takes the place of. A check that
    fails says nothing about the file, so it settles nothing."""
    if new.get("status") == integrity.INSPECTED:
        return new
    old, kept = row.report or {}, dict(standing(row.report))
    code = adverse_code(old)
    if code:
        kept[code] = {"source": row.source, "at": row.finished_at.isoformat(), "detail": ""}
    kept.update(standing(new))
    return {**({"screen": old["screen"]} if "screen" in old else {}), **new, **({"standing": kept} if kept else {})}


def _settles(source, report, began, row) -> bool:
    """Whether an answer about ``source``, from a look that ``began`` then, also answers a decode a command saw fail. One
    that failed after ``began`` may have been of a newer file; only the same adverse answer about the same file covers it."""
    refused = standing(row.report).get("refused")
    return (refused is None or datetime.fromisoformat(refused["at"]) <= began
            or audio_identity.same_witness(source, refused["source"]) and _explains(report))


def _explains(report) -> bool:
    """Whether an answer agrees that the file does not decode as it should."""
    return report.get("status") == integrity.INSPECTED and (not report.get("strict") or bool(adverse_code(report)))


def _ask(track_id, *, priority, automatic, user=None, report=None) -> None:
    values = dict(state=S.PENDING, priority=priority, automatic=automatic, requested_by=user,
                  requested_at=timezone.now(), attempts=0, attempt_token=None, started_at=None, finished_at=None,
                  source=None, report=report or {})
    with transaction.atomic():
        _, created = TrackIntegrityCheck.objects.get_or_create(track_id=track_id, defaults=values)
        if created:
            return
        # Locked, so that no answer can be stored between looking at the row and changing it (``record``).
        row = TrackIntegrityCheck.objects.select_for_update(of=("self",)).filter(track_id=track_id).first()
        if row is None:
            return
        rows = TrackIntegrityCheck.objects.filter(pk=row.pk)
        kept = _carried(row, values["report"])
        if row.state == S.RUNNING:                       # one that runs is the answer, if it can be (``_settles``)
            if standing(report):
                rows.update(report=kept)
        elif row.state == S.DONE or row.automatic and not automatic:
            # an operator's request is never left an automatic one
            rows.update(**{**values, "report": kept})
        else:                                            # one that waits only moves up
            rows.update(priority=min(row.priority, priority), report=kept)


def request_by_operator(track, user) -> None:
    from library.services import analysis_jobs
    with transaction.atomic():
        _ask(track.pk, priority=OPERATOR, automatic=False, user=user)
        analysis_jobs.wake()


def request_after_failure(job) -> None:
    """An analysis was given up. Look at the file once; an answer about the same file is not asked for again."""
    if job.error_code not in EXPLAINABLE or job.source is None:
        return
    done = TrackIntegrityCheck.objects.filter(track_id=job.track_id, state=S.DONE).first()
    if done and done.report.get("status") == integrity.INSPECTED and _same(done.source, job.source):
        return
    _ask(job.track_id, automatic=True, priority=OPERATOR if job.origin == job.Origin.OPERATOR else AUTOMATIC)


def request_after_refusal(track_id, source, *, problem="") -> bool:
    """A command could not analyze the file of an existing Track and has nothing to show it with: the Track keeps its state,
    and its file is looked at once. ``problem``: why its audio did not decode, if that was the reason; Media review lists
    the Track for it from now on, until a check that could be made answers it.

    Not asked again if there is an answer about exactly this file which agrees. One that found nothing wrong does not
    hide a failure seen after it."""
    from library.services import analysis_jobs
    if source is None:
        return False
    with transaction.atomic():
        done = TrackIntegrityCheck.objects.select_for_update(of=("self",)).filter(track_id=track_id, state=S.DONE).first()
        if done and done.report.get("status") == integrity.INSPECTED and audio_identity.same_witness(done.source, source) \
                and (not problem or _explains(done.report)):
            return False
        refused = {"source": source, "at": timezone.now().isoformat(), "detail": analysis_jobs.operator_text(problem)}
        _ask(track_id, priority=AUTOMATIC, automatic=True, report={"standing": {"refused": refused}} if problem else None)
        analysis_jobs.wake()
    return True


def request_for_import(track_id, screen) -> None:
    """A newly imported file that decodes, but whose own structure says that audio may be missing, or could not be read
    (Media Upload History): look at it once, like after a failure, behind all waiting analysis. ``screen``: what was seen
    and of which file, kept with the check until one answers, so that a check that cannot be made does not read as a
    clean file."""
    with transaction.atomic():
        _ask(track_id, priority=AUTOMATIC, automatic=True, report={"screen": screen})


def record(track_id, report, began) -> bool:
    """Keep the answer an analysis already has (range_analysis) as the Track's check, instead of asking for it again.
    ``began``: when that analysis started. An operator's request that waits or runs is left to be answered by its own
    look at the file, and an answer from after ``began`` is newer than this one."""
    if report is None or report.status != integrity.INSPECTED:
        return False
    values = dict(state=S.DONE, automatic=True, requested_by=None, requested_at=began, started_at=began,
                  finished_at=timezone.now(), attempts=1, attempt_token=None, source=report.witness, report=_kept(report))
    with transaction.atomic():
        _, created = TrackIntegrityCheck.objects.get_or_create(track_id=track_id, defaults=values)
        if created:
            return True
        row = TrackIntegrityCheck.objects.select_for_update(of=("self",)).filter(track_id=track_id).first()
        if row is None or row.state == S.RUNNING or row.state == S.PENDING and not row.automatic \
                or row.state == S.DONE and row.finished_at and row.finished_at > began \
                or not _settles(report.witness, values["report"], began, row):
            return False
        TrackIntegrityCheck.objects.filter(pk=row.pk).update(**values)
        return True


def known_refusal(track_id, source) -> bool:
    """Whether exactly this file was already looked at by today's rules and decoder, and its audio could not be verified
    in any way. Then a background analysis need not look again. The opposite answer is never used: it is always
    established again. An operator's request for an analysis does not ask this at all."""
    check = TrackIntegrityCheck.objects.filter(track_id=track_id, state=S.DONE).first()
    if check is None:
        return False
    kept = check.report
    return (kept.get("status") == integrity.INSPECTED and kept.get("method") == integrity.NO_METHOD
            and kept.get("inspector") == integrity.INSPECTOR and kept.get("decoder") == audio_identity.decoder_version()
            and audio_identity.same_witness(check.source, source))


def _same(a, b) -> bool:
    return bool(a and b) and audio_identity.same_content_witness(a, b)


# ------------------------------------------------------------------ the worker

def recover() -> None:
    """Only for the holder of the analysis worker's lock: nobody is running these any more. Also removes the rows of
    Tracks deleted by a service that does not know this table."""
    TrackIntegrityCheck.objects.filter(~Exists(Track.objects.filter(pk=OuterRef("track_id")))).delete()
    stopped = TrackIntegrityCheck.objects.filter(state=S.RUNNING)
    stopped.filter(attempts__lt=MAX_ATTEMPTS).update(state=S.PENDING, attempt_token=None)
    for row in stopped:
        TrackIntegrityCheck.objects.filter(pk=row.pk).update(
            state=S.DONE, attempt_token=None, finished_at=timezone.now(), report=_carried(row, {
                "status": integrity.OPERATIONAL_FAILURE, "reason": "the analyzer stopped each time it checked this file"}))


def pending() -> bool:
    return TrackIntegrityCheck.objects.filter(state=S.PENDING).exists()


def run_next(next_analysis=None) -> bool:
    """Run one check, if one is due before ``next_analysis`` (the priority of the next analysis job, or None)."""
    with transaction.atomic():
        due = TrackIntegrityCheck.objects.filter(state=S.PENDING)
        if next_analysis is not None:
            due = due.filter(priority__lt=next_analysis)
        check = due.select_for_update(skip_locked=True, of=("self",)).order_by("priority", "requested_at", "id").first()
        if check is None:
            return False
        path = Track.objects.filter(pk=check.track_id).values_list("filepath", flat=True).first()
        if path is None:
            check.delete()
            return True
        check.state, check.attempt_token, check.started_at = S.RUNNING, uuid.uuid4(), timezone.now()
        check.attempts += 1
        check.save(update_fields=["state", "attempt_token", "started_at", "attempts"])
    report = integrity.inspect(path, timeout=TIMEOUT_SECONDS)
    kept = _kept(report)
    with transaction.atomic():                           # read again: a command may have added what it saw meanwhile
        row = TrackIntegrityCheck.objects.select_for_update(of=("self",)).filter(
            pk=check.pk, state=S.RUNNING, attempt_token=check.attempt_token).first()
        if row is not None and not _settles(report.witness, kept, check.started_at, row):
            TrackIntegrityCheck.objects.filter(pk=row.pk).update(state=S.PENDING, attempt_token=None, attempts=0)
        elif row is not None:
            TrackIntegrityCheck.objects.filter(pk=row.pk).update(
                state=S.DONE, attempt_token=None, finished_at=timezone.now(), source=report.witness, report=_carried(row, kept))
    return True


def _kept(report) -> dict:
    """What is shown later: no path, tag content or byte map."""
    from library.services.analysis_jobs import operator_text
    return {
        "status": report.status, "reason": operator_text(report.reason), "kind": report.kind,
        "completeness": report.completeness, "method": report.method, "strict": bool(report.strict.get("verified")),
        "findings": [{"code": f["code"], "area": f["area"], "detail": operator_text(f["detail"])}
                     for f in report.findings[:20]],
        "only_last_frame": bool(report.terminal_frame and report.terminal_frame["isolated"]),
        "repairable": bool(report.repair.get("eligible")), "repair": report.repair.get("operation") or "",
        # As decoded, for a comparison with the Track's details. Of the file or of its audio range, as in ``method``.
        "audio": {"rate": report.identity["sample_rate"],
                  "seconds": round(report.identity["frames"] / report.identity["sample_rate"], 3)} if report.identity else None,
        "inspector": integrity.INSPECTOR, "decoder": audio_identity.decoder_version(),
    }


# ------------------------------------------------------------------ what an operator sees

_COMPLETENESS = {
    integrity.COMPLETE: ("Complete: an independent count of the audio agrees with what is here.", "ok"),
    integrity.NO_LOSS_FOUND: ("No loss found. The file does not state its length, so a missing end cannot be ruled "
                              "out.", "ok"),
    integrity.INCOMPLETE: ("Damaged or cut short.", "error"),
    integrity.UNPROVEN: ("Not proven: something in the file could not be identified or read.", "warn"),
    integrity.NOT_ASSESSED: ("Not assessed for this format.", ""),
}
_ONLY_LAST_FRAME = ("The last audio frame is incomplete. No other damage was found, but the recording may have been "
                    "cut.", "warn")
_VERIFICATION = {
    integrity.STRICT_FILE: ("The whole file was decoded and its audio identified.", "ok"),
    integrity.STRICT_RANGE: ("The audio alone was decoded and identified, without the data around it.", "ok"),
    integrity.NO_METHOD: ("None: the audio could not be verified.", "warn"),
}


def describe(report) -> tuple[str, list, list]:
    """``(problem, answers, notes)`` in plain words. The three answers are separate findings and none is derived from
    another: a file can decode without errors and still be cut short. Tone is ok, warn, error or empty."""
    if report.get("status") != integrity.INSPECTED:
        why = {integrity.SOURCE_CHANGED: "the file changed during the check",
               integrity.TIME_LIMIT: "the check took too long"}.get(report.get("status"), report.get("reason") or "unknown")
        before = " What was found in it before still counts." if standing(report) else ""
        return f"The file could not be checked: {why}.{before}", [], []
    strict = ("Passed: the whole file decodes without errors.", "ok") if report["strict"] else (
        "Refused: the file as it is does not decode without errors.", "warn")
    answers = [{"label": label, "text": text, "tone": tone} for label, (text, tone) in (
        ("Audio completeness", _ONLY_LAST_FRAME if report["only_last_frame"] else _COMPLETENESS[report["completeness"]]),
        ("Strict decoding", strict), ("Verification method", _VERIFICATION[report["method"]]))]
    notes = [_FINDINGS.get(f["code"], f["code"]) + (f" ({f['detail']})" if f["detail"] else "")
             for f in report["findings"]]
    if report["repairable"]:
        notes.append("A lossless repair is possible for this file.")
    return "", answers, notes


def status(track) -> dict:
    """The last or current check of a Track, for Track Detail. One query and one file status; no audio is read."""
    check = TrackIntegrityCheck.objects.filter(track_id=track.pk).first()
    if check is None:
        return {"state": "none"}
    data = {"state": check.state, "automatic": check.automatic}
    if check.state == S.DONE:
        problem, answers, notes = describe(check.report)
        data |= {"problem": problem, "answers": answers, "notes": notes, "finished_at": check.finished_at.isoformat(),
                 "file_unchanged": check.source is None or audio_identity.same_witness(
                     check.source, audio_identity.stat_source(track.filepath))}
    return data
