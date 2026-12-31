"""Operator review of suspect media (docs/MEDIA_REVIEW.md): the one place that lists it, says what is known about it and
records what an operator decided. Library Reconciliation and Track Detail both use it.

Findings and decisions are separate. A finding is what the analyzer, the integrity check, the FLAC comparison, the playback
check or the engine already recorded; nothing here starts or changes one, and none of them changes a Track. A decision
(``MediaReview``) is made by an operator for one exact file; it never changes a finding. "Needs review" is not stored: it is
a Track with an adverse finding and no valid decision.

Reading decodes and hashes nothing. The list reads the database and the file status of the Tracks on one page, and of the
accepted ones (``changed_since_accepted``)."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import BigIntegerField, BooleanField, DateTimeField, ExpressionWrapper, F, OuterRef, Q, Subquery
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone

from library.models import (LogItem, MediaAdmissionConfig, MediaPlaybackIncident, MediaReview, PlaylistItem, RotationSlot, Track,
                            TrackAnalysisJob, TrackIntegrityCheck, TrackPlaybackCheck)
from library.services import (analysis_jobs, audio_identity, integrity_checks, library_audit, media_holds, media_integrity, native_flac,
                              waveform_cache)

log = logging.getLogger(__name__)
D, NEED = MediaReview.Decision, MediaReview.Need
NEEDS_REVIEW, NONE = "needs_review", "none"

PAGE_SIZE = 25
REASON_MAX_CHARS = 500
#: A larger file, or one that takes longer, is accepted without a content hash; its other evidence still binds it.
HASH_MAX_BYTES, HASH_MAX_SECONDS = 256 * 1024 * 1024, 10.0
#: Accepted files whose status one list request looks at, and for how long.
ACCEPTED_MAX, ACCEPTED_SECONDS = 5000, 1.5
#: A repeated request to verify a file is not one to verify it again.
JUST_VERIFIED = timedelta(seconds=20)

# --------------------------------------------------------------- technical findings

#: Analysis failures that say something about the file; any other only says that no analysis was possible.
REFUSED_CODES = ("undecodable", "unreadable", "no_audio", "inconsistent_length")
#: Findings that stay until a check answers them (``integrity_checks.standing``).
STANDING = ("refused", "damaged", "last_frame", "unproven")
INCIDENTS = (MediaPlaybackIncident.CLASS_CONFIRMED_MEDIA_FAILURE, MediaPlaybackIncident.CLASS_GSTREAMER_COMPATIBILITY)

#: code -> (label, text, tone, adverse)
FINDINGS = {
    "missing": ("File", "The audio file is missing.", "error", True),
    "refused": ("Strict decoding", "Failed.", "warn", True),
    "damaged": ("Audio completeness", "Incomplete or damaged.", "error", True),
    "last_frame": ("Audio completeness", "The last audio frame is incomplete. No other damage was found.", "warn", True),
    "unproven": ("Audio completeness", "Not proven.", "warn", True),
    "flac_mismatch": ("FLAC verification", "The audio does not match the FLAC's own checksum or length.", "error", True),
    "playback_failed": ("On air", "Playback of this file failed on air, and a check of the file confirmed it.", "error", True),
    "decoder_refused": ("On-air decoder", "GStreamer could not play the file.", "error", True),
    "other_audio": ("Replaced file", "The file holds other audio than this Track had.", "error", True),
    "audio_unproven": ("Replaced file", "The file was replaced. Whether it is still the same audio is not known.", "warn", True),
    "range": ("Strict decoding", "The audio decodes without errors, but not the file as a whole: there is other data around the "
              "audio.", "warn", False),
    "unchecked": ("Analysis", "Could not be completed. This says nothing about the audio.", "warn", False),
}
ADVERSE = tuple(code for code, entry in FINDINGS.items() if entry[3])


def _same(a, b) -> bool:
    """For adverse findings of the analyzer and the integrity check: a rename keeps them. Not enough for a decision, a playback
    check or anything good said of the file, which need the complete witness (``audio_identity.same_witness``): a file
    rewritten in place can keep its size and get its modification time back, but not its change time."""
    return bool(a and b) and audio_identity.same_content_witness(a, b)


def _number(name, source):
    return Cast(KeyTextTransform(name, source), BigIntegerField())


def _present(rows, at, size, mtime_ns):
    """Without those about an earlier file, where a later successful analysis shows that there is another one now."""
    analyzed = {name: _number(name, "track__analysis_job__source") for name in ("size", "mtime_ns")}
    return rows.annotate(analyzed_size=analyzed["size"], analyzed_mtime=analyzed["mtime_ns"]).exclude(
        Q(track__analysis_job__state="completed", track__analysis_job__finished_at__gt=F(at))
        & (~Q(analyzed_size=size) | ~Q(analyzed_mtime=mtime_ns)))


def _with_source(rows):
    return _present(rows, "finished_at", _number("size", "source"), _number("mtime_ns", "source"))


def _checks(**report):
    return _with_source(TrackIntegrityCheck.objects.filter(state="done", report__status=media_integrity.INSPECTED, **report))


def _standing(code):
    """Tracks with a finding that no integrity check has answered yet (``integrity_checks.standing``)."""
    entry = KeyTransform(code, KeyTransform("standing", "report"))
    rows = TrackIntegrityCheck.objects.filter(**{"report__standing__has_key": code}).annotate(
        standing_at=Cast(KeyTextTransform("at", entry), DateTimeField()))
    source = KeyTransform("source", entry)
    return _present(rows, "standing_at", _number("size", source), _number("mtime_ns", source))


def _sources() -> dict:
    """code -> the Tracks it applies to, from the database alone. A FLAC mismatch is known only to the waveform file: listed
    are those of the last reconciliation scan that nothing has settled since (``integrity_evidence.flac_mismatches``). A missing file is seen when a page is shown."""
    from library.services import integrity_evidence
    jobs = TrackAnalysisJob.objects.filter(state="failed")
    damaged = _checks(report__completeness=media_integrity.INCOMPLETE)
    incident = _present(MediaPlaybackIncident.objects.filter(track_id__isnull=False, classification__in=INCIDENTS),
                        "detected_at", F("file_size_snapshot"), F("file_mtime_ns_snapshot"))
    sets = {
        "missing": jobs.filter(error_code="missing_file"),
        "refused": jobs.filter(error_code__in=REFUSED_CODES),
        "damaged": damaged.filter(report__only_last_frame=False),
        "last_frame": damaged.filter(report__only_last_frame=True),
        "unproven": _checks(report__completeness=media_integrity.UNPROVEN),
        "playback_failed": incident,
        "decoder_refused": _with_source(TrackPlaybackCheck.objects.filter(state="done", outcome="refused")),
        "unchecked": jobs.exclude(error_code__in=(*REFUSED_CODES, "missing_file")),
    }
    sources = {code: Q(pk__in=rows.order_by().values("track_id")) for code, rows in sets.items()}
    for code in STANDING:
        sources[code] |= Q(pk__in=_standing(code).order_by().values("track_id"))
    # Only an operator's decision or replacement settles these: no analysis can say which recording was meant.
    replaced = TrackAnalysisJob.objects.filter(outstanding__other_audio__isnull=False)
    sources["audio_unproven"] = Q(pk__in=replaced.filter(outstanding__other_audio__how="unknown").order_by().values("track_id"))
    sources["other_audio"] = Q(pk__in=replaced.exclude(outstanding__other_audio__how="unknown").order_by().values("track_id"))
    sources["flac_mismatch"] = Q(pk__in=integrity_evidence.flac_mismatches())
    return sources


def _entry(code, *, detail="", at=None, outdated=False, superseded=False) -> dict:
    """``open``: it counts. One about an earlier file does until a successful analysis of another one supersedes it."""
    label, text, tone, adverse = FINDINGS[code]
    return {"code": code, "label": label, "text": text, "tone": tone, "detail": detail,
            "adverse": adverse and not outdated, "outdated": outdated,
            "open": adverse and not (outdated and superseded), "at": at.isoformat() if at else None}


def findings(track, witness, *, flac=True, incidents=None, waveform=None) -> list:
    """What is known about the file as it is now (``witness``). A finding about an earlier file is marked and not counted.
    ``flac``: also what the waveform file says, which is read for it unless ``waveform`` is its verdict."""
    found = []
    job = getattr(track, "analysis_job", None)

    def superseded(at, size, mtime_ns):                  # as in ``_present``, for the list
        return bool(job and job.state == "completed" and job.source and at and job.finished_at and job.finished_at > at
                    and (job.source.get("size"), job.source.get("mtime_ns")) != (size, mtime_ns))
    if witness is None:
        found.append(_entry("missing"))
    if job is not None and job.state == "failed" and job.error_code != "missing_file":
        code = "refused" if job.error_code in REFUSED_CODES else "unchecked"
        found.append(_entry(code, detail=job.reason, at=job.finished_at,
                            outdated=job.source is not None and not _same(job.source, witness)))
    check = getattr(track, "integrity_check", None)
    if check is not None and check.state == "done":
        report, old = check.report, check.source is not None and not _same(check.source, witness)
        code = None
        if report.get("status") != media_integrity.INSPECTED:
            code = "unchecked"
        elif report.get("completeness") == media_integrity.INCOMPLETE:
            code = "last_frame" if report.get("only_last_frame") else "damaged"
        elif report.get("completeness") == media_integrity.UNPROVEN:
            code = "unproven"
        if code:
            source = check.source or {}
            found.append(_entry(code, at=check.finished_at, outdated=old, superseded=superseded(
                check.finished_at, source.get("size"), source.get("mtime_ns"))))
    for code, entry in integrity_checks.standing(check.report if check is not None else None).items():
        if code not in {f["code"] for f in found}:
            source, at = entry["source"] or {}, datetime.fromisoformat(entry["at"])
            found.append(_entry(code, detail=entry["detail"], at=at, outdated=not _same(source, witness),
                                superseded=superseded(at, source.get("size"), source.get("mtime_ns"))))
    played = getattr(track, "playback_check", None)
    if played is not None and played.state == "done" and played.outcome == "refused":
        source = played.source or {}
        found.append(_entry("decoder_refused", detail=played.detail, at=played.finished_at,
                            outdated=not audio_identity.same_witness(played.source, witness), superseded=superseded(
                                played.finished_at, source.get("size"), source.get("mtime_ns"))))
    if incidents is None:
        incidents = track.media_playback_incidents.filter(classification__in=INCIDENTS)[:1]
    for incident in incidents:
        old = witness is None or (incident.file_size_snapshot, incident.file_mtime_ns_snapshot) != (
            witness["size"], witness["mtime_ns"])
        found.append(_entry("playback_failed", at=incident.detected_at, outdated=old, superseded=superseded(
            incident.detected_at, incident.file_size_snapshot, incident.file_mtime_ns_snapshot)))
    waveform = waveform or (waveform_cache.validate(track) if flac else None)
    if flac and native_flac.is_flac(track):
        from library.services import integrity_evidence
        live = [f"{answer['label']}: {answer['text']}" for answer in _flac_answers(track, waveform) if answer["tone"] == "warn"]
        known = integrity_evidence.flac_findings(track, waveform)
        now = {code for code, old in known if not old}
        # What an earlier scan found and no comparison has settled since, if the waveform file does not say it itself.
        wrong = live + [f"Found earlier: {integrity_evidence.CONDITIONS[code][1]}." for code in sorted({code for code, _old in known})
                  if code not in integrity_evidence._flac_codes(native_flac.current(track, waveform))]
        if wrong:
            found.append(_entry("flac_mismatch", detail=" ".join(wrong), outdated=not (live or now)) | {"short": "flac_short" in now})
    note = ((job.outstanding or {}) if job is not None else {}).get("other_audio")
    if note:
        from library.services import media_import
        same = audio_identity.same_witness(note["source"], witness) or bool(note["revision"]) \
            and waveform_cache.measured_audio_revision(track) == note["revision"]
        found.append(_entry("audio_unproven" if note["how"] == media_import.UNKNOWN else "other_audio", outdated=not same,
                            detail=media_import.SAID[note["how"]] + ".", at=datetime.fromisoformat(note["at"])))
    if waveform is not None and (waveform.range_verified or _in_range(check, witness)):
        if not any(f["code"] in ("damaged", "last_frame", "unproven") and not f["outdated"] for f in found):
            # An incomplete last frame stays a finding when all audio in front of it has been analyzed.
            found.append(_entry("last_frame" if waveform.incomplete_end else "range"))
    return found


def _in_range(check, witness) -> bool:
    """Whether an integrity check verified the audio of this file, but not the file as a whole."""
    return bool(check and check.state == "done" and check.report.get("status") == media_integrity.INSPECTED
                and check.report.get("method") == media_integrity.STRICT_RANGE
                and audio_identity.same_witness(check.source, witness))


def _flac_answers(track, waveform=None):
    table = native_flac.current(track, waveform)
    return native_flac.describe(table) if table is not None else ()


# --------------------------------------------------------------- the condition in one word

ANALYZING, EXCELLENT, DAMAGED, UNKNOWN = "analyzing", "excellent", "damaged", "unknown"
CONDITIONS = {EXCELLENT: "Excellent", NEEDS_REVIEW: "Needs Review", DAMAGED: "Damaged", ANALYZING: "Analyzing",
              UNKNOWN: "Unknown"}
_REPAIR = "Audition and hold for repair or replacement if necessary."
#: The first of these that is known about the present file is shown: code -> (condition, summary, what to do).
_SAID = {
    "missing": (DAMAGED, "The audio file is missing.", "Restore or replace the file."),
    "empty": (DAMAGED, "The audio file is empty.", "Replace the file."),
    "decoder_refused": (DAMAGED, "GStreamer, which plays audio on air, cannot play this file.",
                        "Hold the Track until its file is repaired or replaced."),
    "damaged": (DAMAGED, "Audio is missing or damaged within the recording.", _REPAIR),
    "flac_short": (DAMAGED, "Audio is missing: the FLAC holds less than it states.", _REPAIR),
    "playback_failed": (DAMAGED, "Playback of this file failed on air, and a check of the file confirmed it.", _REPAIR),
    "other_audio": (NEEDS_REVIEW, "The file was replaced and holds other audio than this Track had.",
                    "Listen to the Track, then accept, hold or replace it."),
    "audio_unproven": (NEEDS_REVIEW, "The file was replaced, and whether it is still the same audio is not known.",
                       "Listen to the Track, then accept or hold it."),
    "last_frame": (NEEDS_REVIEW, "The final MP3 frame is incomplete.", "Audition the ending and accept or hold the Track."),
    "flac_mismatch": (NEEDS_REVIEW, "The audio does not match the FLAC's own checksum or length.",
                      "Audition the Track and accept or hold it."),
    "unproven": (NEEDS_REVIEW, "Part of the file could not be identified or read, so missing audio cannot be ruled out.",
                 "Audition the Track and accept or hold it."),
    "refused": (NEEDS_REVIEW, "The file does not decode without errors. How much of the audio is affected is not known.",
                "Click the status to verify it, then audition the Track."),
}
_FOREIGN = {"foreign_metadata", "valid_historical_metadata", "malformed_metadata_bounded", "malformed_id3v2", "malformed_apev2",
            "malformed_lyrics3", "metadata_between_frames"}


def verifying(track) -> bool:
    """Whether an analysis or a check of the Track waits or runs. From the rows already loaded."""
    job = getattr(track, "analysis_job", None)
    rows = (job, getattr(track, "integrity_check", None), getattr(track, "playback_check", None))
    return any(row is not None and row.state in ("pending", "running") for row in rows) \
        or track.analysis_requested_at is not None or job is None and track.next_start_seconds is None


def condition(track, witness, *, found=None, waveform=None) -> dict:
    """The technical findings in one word, for the status on Track Detail, with one sentence and one advice. It adds no
    judgement of its own and knows nothing of an operator's decision. "Excellent" means that exactly this file passed the
    strict decoder and nothing adverse is known, not that the recording was complete when the file was made."""
    def said(status, summary="", action=""):
        return {"status": status, "label": CONDITIONS[status], "summary": summary, "action": action}
    if witness is None or witness["size"] == 0:
        return said(*_SAID["empty" if witness else "missing"])
    if verifying(track):
        return said(ANALYZING)
    waveform = waveform or waveform_cache.validate(track)
    found = findings(track, witness, waveform=waveform) if found is None else found
    played, check = getattr(track, "playback_check", None), getattr(track, "integrity_check", None)
    plays = played is not None and played.state == "done" and played.outcome == "played" \
        and audio_identity.same_witness(played.source, witness)
    strict = check is not None and check.state == "done" and check.report.get("status") == media_integrity.INSPECTED \
        and check.report.get("strict") is True and audio_identity.same_witness(check.source, witness)

    def answered(finding):                                   # by a later strict pass of exactly this file
        return strict and (finding["at"] or "") < check.finished_at.isoformat()
    codes = {f["code"]: f for f in found if not f["outdated"]}
    if "refused" in codes and answered(codes["refused"]) and not audio_identity.same_witness(track.analysis_job.source, witness):
        del codes["refused"]                                 # not known to be about this file, e.g. repaired in place since
    if "flac_mismatch" in codes and codes["flac_mismatch"]["short"]:
        codes["flac_short"] = codes["flac_mismatch"]
    if plays and "playback_failed" in codes and (codes["playback_failed"]["at"] or "") < played.finished_at.isoformat():
        del codes["playback_failed"]                         # the same file has played to its end since
    for code, answer in _SAID.items():
        if code == "last_frame" and code in codes and waveform.incomplete_end:
            return said(NEEDS_REVIEW, "The final MP3 frame is incomplete. The preceding audio was verified and analyzed. The "
                                      "original file was not modified.", "Audition the recording before accepting it.")
        if code in codes:
            return said(*answer)
    if any(f["open"] and f["outdated"] and not answered(f) for f in found):
        return said(NEEDS_REVIEW, "The file was changed or moved since a problem was found in it.",
                    "Click the status to verify the file as it is now.")
    if "range" in codes:
        evidence = (waveform.payload or {}).get("verification") if waveform.range_verified else None
        seen = set(evidence["findings"]) if evidence else {f["code"] for f in check.report.get("findings", ())}
        what = "Foreign metadata detected." if seen & _FOREIGN else "Data that is not audio was found in the file."
        return said(NEEDS_REVIEW, f"{what} The audio range was verified" + (" and plays normally." if plays else "."),
                    "" if plays else "Click the status to check playback too, or audition the Track.")
    screened = check.report.get("screen") if check is not None else None
    if screened and audio_identity.same_witness(screened.get("source"), witness):
        # The file decodes, but an import's look at its structure was never answered: not known to be whole.
        doubt = "Audio may be missing" if screened.get("codes") else "Whether audio is missing was not checked"
        return said(UNKNOWN, f"{doubt}, and the integrity check could not be completed.",
                    "Click the status to check it again, or audition the end of the Track.")
    if waveform.trusted or strict:
        return said(EXCELLENT)
    return said(UNKNOWN)


def verify(track_id, user) -> None:
    """The click on the status: a media integrity check and an on-air playback check of the file as it is now, by the
    background analyzer. What waits or runs is not asked for again, nor what is already known about exactly this file; if
    both are, the operator wants them repeated, unless they have just finished. Changes nothing about the Track."""
    from library.services import analysis_jobs, playback_checks
    decoder = audio_identity.decoder_version()               # asks the program once, so not under the lock
    with transaction.atomic():
        if Track.objects.select_for_update().only("pk").filter(pk=track_id).first() is None:
            raise Refused("The Track no longer exists.", 404)
        track = _load(track_id)
        witness = audio_identity.stat_source(track.filepath)
        if witness is None:
            raise Refused("The audio file is missing, so there is nothing to verify.")
        check, played = getattr(track, "integrity_check", None), getattr(track, "playback_check", None)
        busy = [row is not None and row.state in ("pending", "running") for row in (check, played)]
        inspected = check is not None and check.state == "done" and check.report.get("status") == media_integrity.INSPECTED \
            and check.report.get("inspector") == media_integrity.INSPECTOR \
            and check.report.get("decoder") == decoder \
            and audio_identity.same_witness(check.source, witness)
        answered = played is not None and played.state == "done" and played.outcome in ("played", "refused") \
            and audio_identity.same_witness(played.source, witness)
        if inspected and answered:
            if timezone.now() - max(check.finished_at, played.finished_at) < JUST_VERIFIED:
                return
            inspected = answered = False
        # An automatic check that waits becomes the operator's, which runs first.
        if not inspected and not (busy[0] and not check.automatic):
            integrity_checks.request_by_operator(track, user)
        if not answered and not busy[1]:
            playback_checks.request(track, user)
        analysis_jobs.wake()


def _examined(track, witness) -> bool:
    """Whether an analysis or an integrity check has looked at exactly the file as it is now."""
    same = audio_identity.same_witness
    job, check = getattr(track, "analysis_job", None), getattr(track, "integrity_check", None)
    return bool(job and job.state in ("completed", "failed") and same(job.source, witness)
                or check and check.state == "done" and same(check.source, witness))


# --------------------------------------------------------------- the state

def current(track_id):
    return MediaReview.objects.filter(track_id=track_id, current=True).first()


def still_applies(review, track, witness) -> bool:
    """Whether the decision is about the file as it is now: the untouched file, one whose content was since proven equal
    (``file_moved``), or one with proven equal audio: the waveform file names both the decoded audio and the complete
    witness of the file it came from, and counts only while that is the present file. Reads no audio."""
    if witness is None:
        return False
    if any(audio_identity.same_witness(known, witness) for known in (review.source, review.verified_source)):
        return True
    return bool(review.audio_revision) and waveform_cache.measured_audio_revision(track) == review.audio_revision


def state_of(track, review, found, witness) -> tuple[str, bool]:
    """``(state, stale)``. A hold lasts until an operator ends it, whatever happens to the file."""
    counts = any(f["open"] for f in found)
    if review is not None and review.decision == D.HELD:
        return D.HELD, not still_applies(review, track, witness)
    if review is not None and review.decision == D.ACCEPTED:
        if still_applies(review, track, witness):
            return D.ACCEPTED, False
        # Another file. Without any answer about it, nobody knows yet that it is better.
        return NEEDS_REVIEW if counts or not _examined(track, witness) else NONE, True
    if counts:
        return NEEDS_REVIEW, False
    return (D.RESOLVED if review is not None else NONE), False


def revision_token(witness) -> str:
    """Names the exact file for the audition; the audio endpoint serves no other under it."""
    return hashlib.sha256(json.dumps([witness[k] for k in audio_identity.WITNESS_FIELDS]).encode()).hexdigest()[:32] \
        if witness else ""


def _token(track, review, found, witness) -> str:
    """Names everything a decision is based on: the file, the decision it replaces, Ready to Air, each finding as it was
    shown, and the answers of the checks (a new answer counts even if it says the same)."""
    checks = [[getattr(row, "error_code", ""), getattr(row, "outcome", ""), row.finished_at.isoformat()]
              if row is not None and row.finished_at else None
              for row in (getattr(track, name, None) for name in ("analysis_job", "integrity_check", "playback_check"))]
    return hashlib.sha256(json.dumps([
        review.pk if review else None, revision_token(witness), track.ready2air, checks,
        sorted([f["code"], f["outdated"], f["detail"], f["at"] or ""] for f in found)]).encode()).hexdigest()[:32]


def owner(track) -> str | None:
    """The part of the system that manages this Track's audio and its own recall, if there is one."""
    from library.services.library_reconciliation import _protection_predicates
    path_owner, track_owner = _protection_predicates()
    rel = library_audit.library_relative(track.filepath)
    who = track_owner(track.pk) or (path_owner(track.filepath, rel) if track.filepath else None)
    if who is None:
        from library.services import wx_alert_playout
        if track.filepath == str(wx_alert_playout.audio_path()):
            who = "Weather/AMBER alerts"
    return who


def _load(pk):
    return Track.objects.select_related("artist", "category", "analysis_job", "integrity_check",
                                        "playback_check").filter(pk=pk).first()


def _name(review) -> str:
    return review.reviewer_name or "a former user"


def _decision(review) -> dict:
    return {"decision": review.decision, "label": review.get_decision_display(), "need": review.need,
            "need_label": review.get_need_display() if review.need else "", "reviewer": _name(review),
            "at": review.created_at.isoformat(), "reason": review.reason,
            "findings": [f"{f['label']}: {f['text']}" for f in review.findings if f.get("adverse")],
            "ready_before": review.ready_before, "ready_after": review.ready_after}


def upcoming(track_id, limit=10) -> dict:
    """Where the Track is already planned: rows of hours that are built, playlists and fixed slots. A hold passes over them."""
    rows = LogItem.objects.filter(track_id=track_id, played_at__isnull=True, playback_claimed_at__isnull=True,
                                  scheduled_time__gte=timezone.now()).order_by("scheduled_time")
    times = list(rows.values_list("scheduled_time", flat=True)[:limit + 1])
    return {"times": [t.isoformat() for t in times[:limit]], "more": len(times) > limit,
            "playlists": list(PlaylistItem.objects.filter(track_id=track_id).order_by("playlist__name")
                              .values_list("playlist__name", flat=True).distinct()[:limit]),
            "rotations": list(RotationSlot.objects.filter(track_id=track_id).order_by("rotation__name")
                              .values_list("rotation__name", flat=True).distinct()[:limit])}


def describe(track_id) -> dict | None:
    """Everything the review panel shows about one Track. Reads the database, the file's status and the waveform file."""
    from library.services import media_remediation
    track = _load(track_id)
    if track is None:
        return None
    witness = audio_identity.stat_source(track.filepath)
    waveform = waveform_cache.validate(track)
    review, found = current(track.pk), findings(track, witness, waveform=waveform)
    state, stale = state_of(track, review, found, witness)
    played = getattr(track, "playback_check", None)
    managed = owner(track)
    acceptable = any(f["adverse"] or f["code"] == "range" for f in found)
    owed = analysis_owed(track, witness)
    return {
        "track_id": track.pk, "title": track.title, "artist": track.artist.name if track.artist_id else "",
        "format": track.format, "duration_seconds": track.duration_seconds, "ready2air": track.ready2air,
        "state": state, "stale": stale, "condition": condition(track, witness, found=found, waveform=waveform), "token": _token(track, review, found, witness),
        "audio_revision": revision_token(witness), "file_present": witness is not None, "findings": found,
        "integrity": integrity_checks.status(track), "playback": {
            "state": played.state if played else "none", "outcome": played.outcome if played else "",
            "detail": played.detail if played else "",
            "finished_at": played.finished_at.isoformat() if played and played.finished_at else None,
            "file_unchanged": bool(played) and audio_identity.same_witness(played.source, witness)},
        "managed_by": managed, "current": _decision(review) if review else None,
        "history": [_decision(r) for r in MediaReview.objects.filter(track_id=track.pk).order_by("-id")[:10]],
        "can_accept": managed is None and (acceptable or state == D.HELD) and _unusable(track, found, witness) is None and owed is None,
        "cannot_accept": _unusable(track, found, witness),
        "analysis_owed": owed or "", "can_analyze": owed is not None and managed is None and not analysis_waits(track),
        "needs_acceptance": _unapproved(track, review, witness),
        "can_hold": managed is None and state != D.HELD, "can_release": managed is None and state == D.HELD,
        "can_compare": state != D.HELD and stale and bool(review.file_sha256) and witness is not None
        and witness["size"] == review.source["size"],
        "held_but_ready": state == D.HELD and track.ready2air, "upcoming": upcoming(track.pk),
        "remediation": media_remediation.describe(track, witness, review, refreshing=verifying(track)),
    }


def contributor_view(track_id) -> dict:
    """The state alone, for the Contributor who uploaded the Track."""
    data = describe(track_id)
    return {key: data[key] for key in ("track_id", "state", "stale", "ready2air")}


def _unusable(track, found, witness) -> str | None:
    """Why no operator can accept this file: it is not there, or it cannot be played."""
    if witness is None:
        return "The audio file is missing."
    if witness["size"] == 0:
        return "The audio file is empty."
    if any(f["code"] == "decoder_refused" and not f["outdated"] for f in found):
        return "The on-air decoder cannot play this file."
    job, played = getattr(track, "analysis_job", None), getattr(track, "playback_check", None)
    plays = played is not None and played.outcome == "played" and audio_identity.same_witness(
        played.source, witness)
    if job is not None and job.state == "failed" and job.error_code == "no_audio" and _same(job.source, witness) and not plays:
        return "No usable audio was found in the file. Run the on-air playback check; if it plays, it can be accepted."
    return None


def analysis_owed(track, witness) -> str | None:
    """Why the audio that replaced the Track's cannot be approved yet, or None. An operator approves a recording, and its
    cue points with it: they must come from a complete analysis of exactly this audio, and that must have succeeded."""
    job = getattr(track, "analysis_job", None)
    note = analysis_jobs.replaced_audio(job)
    if note is None or witness is None:
        return None
    if analysis_waits(track):
        why = "has not finished" if not job.error_code else f"has not succeeded yet and is tried again ({job.reason})"
    elif job.state == "failed" and not job.refresh_only:
        why = f"did not succeed ({job.reason})"
    elif analysis_jobs.FULL in job.outstanding:
        why = "did not succeed"
    elif note["analyze"]:
        why = "is missing"
    elif waveform_cache.measured_audio_revision(track) != note["revision"]:
        why = "is of an earlier file: it was changed or replaced since"
    else:
        return None
    return f"The file holds other audio than this Track had, and its complete analysis {why}."


def analysis_waits(track) -> bool:
    """Whether a complete analysis of the Track waits or runs."""
    job = getattr(track, "analysis_job", None)
    return track.analysis_requested_at is not None or bool(
        job and not job.refresh_only and job.state in ("pending", "running", "retry"))


def _unapproved(track, review, witness) -> bool:
    """Whether the Track's audio was replaced, and no operator has accepted what it is now. A finished analysis does not say
    that somebody has listened."""
    return analysis_jobs.replaced_audio(getattr(track, "analysis_job", None)) is not None and not (
        review is not None and review.decision == D.ACCEPTED and still_applies(review, track, witness))


# --------------------------------------------------------------- decisions

class Refused(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


CHANGED = ("This Track's file, findings or review changed since the page showed them. Nothing was recorded. Look at the "
           "current state and decide again.")


def decide(track_id, action, *, user, token, reason="", need="", ready=None) -> dict:
    """Record one decision: ``accept``, ``hold`` or ``release``. ``token`` is the one ``describe`` gave: if the file, the
    findings or the decision changed since, it is refused. ``ready``: the operator's explicit choice to switch Ready to Air
    on. Without it, accepting and releasing leave Ready to Air as it is; a hold always switches it off."""
    if action not in ("accept", "hold", "release"):
        raise Refused("Unknown action", 400)
    if not isinstance(reason, str) or len(reason) > REASON_MAX_CHARS:
        raise Refused(f"The reason is limited to {REASON_MAX_CHARS} characters.", 400)
    if action == "hold" and need not in NEED.values:
        raise Refused("Choose whether the file needs repair or replacement.", 400)
    if ready not in (None, True, False) or action == "hold" and ready:
        raise Refused("Invalid Ready to Air choice.", 400)
    track = _load(track_id)
    if track is None:
        raise Refused("The Track no longer exists.", 404)
    # Before any lock: it can take seconds. The file is checked against it again under the lock.
    witness = audio_identity.stat_source(track.filepath)
    digest = _sha256(track.filepath, witness) if action == "accept" and witness else ""

    def check(track, review, found, witness, state):
        if _token(track, review, found, witness) != token:
            raise Refused(CHANGED)
        if action == "release" and state != D.HELD:
            raise Refused("This Track is not held.")
        if action == "hold" and state == D.HELD and not track.ready2air:
            raise Refused("This Track is already held.")
        if action == "accept":
            why = _unusable(track, found, witness)
            if why:
                raise Refused(why)
            why = analysis_owed(track, witness)
            if why:
                raise Refused(f"{why} It can be accepted when the analysis has succeeded.")
            if state != D.HELD and not any(f["adverse"] or f["code"] == "range" for f in found):
                raise Refused("There is no finding to accept.")
        if ready and witness is None:
            raise Refused("The audio file is missing, so Ready to Air cannot be switched on. Release the hold without "
                          "switching Ready to Air on.")
        if ready and action == "release" and _unapproved(track, review, witness):
            raise Refused("The file holds other audio than this Track had, and nobody has accepted it. Accept it as-is instead, or "
                          "release the hold without switching Ready to Air on.")
        if not ready or action != "release" or not MediaAdmissionConfig.requires_review():
            return
        why = _unusable(track, found, witness)
        if why:
            raise Refused(f"{why} Release the hold without switching Ready to Air on, or replace the file.")
        # A Track that was on the air before its hold may go back as it was, with the file it had. One that never was, or
        # that has another file now, needs its review first.
        if not (review.ready_before and still_applies(review, track, witness)) and any(f["open"] for f in found):
            raise Refused("This station requires a review before such a file is approved. Accept it as-is instead, or release "
                          "the hold without switching Ready to Air on.")
    decision = {"accept": D.ACCEPTED, "hold": D.HELD, "release": D.RESOLVED}[action]
    return _record(track.pk, decision, user=user, expected=witness, check=check, reason=reason.strip(),
                   need=need if action == "hold" else "", digest=digest, ready=False if action == "hold" else ready or None)


def confirm_same_file(track_id, *, user, token) -> dict:
    """An accepted file was replaced by another with possibly the same content, a restored backup for instance. Read it, and
    if every byte is equal let the acceptance continue."""
    track, review = _load(track_id), current(track_id)
    if track is None or review is None or review.decision != D.ACCEPTED or not review.file_sha256:
        raise Refused("There is no accepted content to compare with.")
    witness = audio_identity.stat_source(track.filepath)
    if witness is None or _sha256(track.filepath, witness) != review.file_sha256:
        raise Refused("The file is not the one that was accepted. Review it again.")

    def check(track, now, found, witness, state):
        if _token(track, now, found, witness) != token:
            raise Refused(CHANGED)
    return _record(track.pk, D.ACCEPTED, user=user, expected=witness, check=check, digest=review.file_sha256, ready=None,
                   reason=f"Same file content as accepted by {_name(review)} on {review.created_at:%Y-%m-%d}.", need="")


def file_moved(track_id) -> None:
    """After the Library moved a Track's file (``media_relocation``), which changes the path and the change time: let an
    acceptance continue if every byte is still the accepted one. Reads the file once, within the limits of ``_sha256``, and
    only for an accepted Track; otherwise the acceptance is stale and can be compared on the page."""
    try:
        review, track = current(track_id), _load(track_id)
        if track is None or review is None or review.decision != D.ACCEPTED or not review.file_sha256:
            return
        witness = audio_identity.stat_source(track.filepath)
        if witness is None or still_applies(review, track, witness) \
                or _sha256(track.filepath, witness) != review.file_sha256:
            return
        MediaReview.objects.filter(pk=review.pk, current=True).update(verified_source=witness)
    except Exception:                                    # the move stands whatever happens here
        log.exception("media review of track %s not carried over a file move", track_id)


def _record(track_id, decision, *, user, expected, check, reason, need, digest, ready) -> dict:
    with transaction.atomic():
        # The Track's row lock orders decisions, approvals and replacements of the file.
        if Track.objects.select_for_update().only("pk").filter(pk=track_id).first() is None:
            raise Refused("The Track no longer exists.", 404)
        track, review = _load(track_id), current(track_id)
        witness = audio_identity.stat_source(track.filepath)
        if witness != expected:
            raise Refused(CHANGED)
        managed = owner(track)                           # it may have been taken over since the page was shown
        if managed:
            raise Refused(f"This audio is managed by another part of the system ({managed}), which has its own recall.")
        found = findings(track, witness)
        state, _stale = state_of(track, review, found, witness)
        check(track, review, found, witness, state)
        before = track.ready2air
        after = before if ready is None else ready
        MediaReview.objects.filter(track_id=track_id, current=True).update(current=False)
        row = MediaReview.objects.create(
            track_id=track_id, decision=decision, need=need, reviewer=user, reviewer_name=user.get_username()[:150],
            created_at=timezone.now(), reason=reason, findings=[f for f in found if not f["outdated"]], source=witness,
            file_sha256=digest, audio_revision=waveform_cache.measured_audio_revision(track) or "",
            ready_before=before, ready_after=after)
        if after != before:
            Track.objects.filter(pk=track_id).update(ready2air=after, updated_at=timezone.now())
        library_audit.record(
            f"media_review.{decision}", user=user, outcome="completed",
            title=f"Media review: Track {track_id} {row.get_decision_display()}"[:200],
            detail={"track_id": track_id, "review_id": row.pk, "need": need, "reason": reason,
                    "findings": [f["code"] for f in row.findings if f["adverse"]],
                    "ready_to_air": {"before": before, "after": after}})
    return describe(track_id)


def _sha256(path, witness) -> str:
    """The content hash of exactly this file, or "" if it is too large, takes too long or changes meanwhile."""
    if witness["size"] > HASH_MAX_BYTES:
        return ""
    deadline, digest = time.monotonic() + HASH_MAX_SECONDS, hashlib.sha256()
    try:
        with open(os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW), "rb", buffering=0) as source:
            if not audio_identity.same_witness(witness, audio_identity.stat_source_fd(source.fileno(), path)):
                return ""
            while block := source.read(1 << 20):
                digest.update(block)
                if time.monotonic() > deadline:
                    return ""
            same = audio_identity.same_witness(witness, audio_identity.stat_source_fd(source.fileno(), path))
    except OSError:
        return ""
    return digest.hexdigest() if same else ""


# --------------------------------------------------------------- approval (Ready to Air)

def held_among(track_ids) -> set:
    return media_holds.held_among(track_ids)


HELD_REFUSAL = "On hold for repair or replacement. Release the hold in Media review first."


def approval_refusal(track_id, *, new_source=False, approved=False) -> str | None:
    """Why an operator's ordinary edit cannot switch Ready to Air on: another operator's hold, replaced audio that has not been
    analyzed completely or that nobody has accepted, and, only if the station requires
    review (``MediaAdmissionConfig``), a file that needs one or cannot be played at all. Ask it while holding the Track's
    row lock, and only for the step from off to on: a Track that is Ready to Air is never asked. An analysis that has not
    finished, or a check without an answer, is otherwise no reason; ``approval_warnings`` names it. ``new_source``: the same edit gave
    the Track this file, so only what is known about this one counts, and not what was found in the one before. ``approved``: the Track was Ready to Air already, so
    only a file that cannot be played ends that."""
    if held_among([track_id]):
        return HELD_REFUSAL
    required = MediaAdmissionConfig.requires_review()
    track = _load(track_id) if required or TrackAnalysisJob.objects.filter(
        track_id=track_id, outstanding__other_audio__isnull=False).exists() else None
    if track is None:
        return None
    witness = audio_identity.stat_source(track.filepath)
    if owed := analysis_owed(track, witness):
        return f"{owed} It can be approved in Media Review when the analysis has succeeded."
    if _unapproved(track, current(track_id), witness):
        return "The file holds other audio than this Track had. Listen to it, then accept it in Media Review."
    if not required:
        return None
    found = findings(track, witness)
    unusable = _unusable(track, found, witness)
    if unusable:
        return f"{unusable} It cannot be approved. Replace the file first."
    if approved:
        return None
    if new_source:
        review = current(track_id)
        if review is not None and review.decision == D.ACCEPTED and still_applies(review, track, witness):
            return None
        found = [f for f in found if not f["outdated"]]
        if not any(f["open"] for f in found):
            return None
    elif state_of(track, current(track_id), found, witness)[0] != NEEDS_REVIEW:
        return None
    why = " ".join(dict.fromkeys(f"{f['label']}: {f['text']}" for f in found if f["open"]))
    return f"This station requires a media review first. {why} Listen to it, then accept it as-is or hold it."


def approval_warnings(track_ids) -> list:
    """What an operator who approves these Tracks should know. Nothing is refused for it here (``approval_refusal``)."""
    ids = list(track_ids)
    tracks = Track.objects.filter(pk__in=ids)
    accepted = MediaReview.objects.filter(current=True, decision=D.ACCEPTED, track_id__in=ids)
    changed = changed_since_accepted(ids)[0] if accepted.exists() else set()
    suspect = tracks.filter(_any(ADVERSE) & ~Q(pk__in=accepted.values("track_id")) | Q(pk__in=changed))
    waiting = tracks.filter(analysis_job__state__in=("pending", "running", "retry")).exclude(_any(ADVERSE))
    out = []
    for rows, text in ((suspect, "Media review is needed"), (waiting, "The analysis has not finished")):
        sample = [f"#{pk}" for pk in rows.order_by("pk").values_list("pk", flat=True)[:21]]
        if sample:
            more = f" and {rows.count() - 20} more" if len(sample) > 20 else ""
            out.append(f"{text}: {', '.join(sample[:20])}{more}. Ready to Air can be switched on all the same.")
    return out


# --------------------------------------------------------------- the list

STATES = {NEEDS_REVIEW: "Needs review", D.HELD.value: "Held", D.ACCEPTED.value: "Accepted as-is", D.RESOLVED.value: "Resolved",
          "unchecked": "Could not be checked"}
SORTS = {"next_air": "Next on air", "plays": "Most played", "last_played": "Last played", "found": "Newest finding",
         "title": "Title"}


def _any(codes) -> Q:
    sources, out = _sources(), Q()
    for code in codes:
        if code in sources:
            out |= sources[code]
    return out


def _current(decision):
    return MediaReview.objects.filter(current=True, decision=decision).values("track_id")


def changed_since_accepted(track_ids=None) -> tuple[set, bool]:
    """``(Tracks, complete)``: accepted ones that need review again because the file is another now. One file status each,
    within limits; the waveform file is read only where the status differs."""
    rows = MediaReview.objects.filter(current=True, decision=D.ACCEPTED).select_related("track").order_by("-id")
    if track_ids is not None:
        rows = rows.filter(track_id__in=track_ids)
    changed, deadline = set(), time.monotonic() + ACCEPTED_SECONDS
    for number, review in enumerate(rows[:ACCEPTED_MAX + 1]):
        if number == ACCEPTED_MAX or time.monotonic() > deadline:
            return changed, False
        witness = audio_identity.stat_source(review.track.filepath)
        if any(audio_identity.same_witness(known, witness) for known in (review.source, review.verified_source)):
            continue
        track = _load(review.track_id)
        if track is not None and state_of(track, review, findings(track, witness), witness)[0] == NEEDS_REVIEW:
            changed.add(track.pk)
    return changed, True


#: The findings for which ``condition`` says Damaged, as far as the database knows them: a FLAC holding less than it
#: states is known only to its waveform file. A Track listed for one of them may since have played to its end, so whatever
#: acts on "Damaged" asks ``describe`` for each Track (library.services.bulk_remediation).
CONFIRMED_DAMAGE = ("missing", "damaged", "playback_failed", "decoder_refused")
CONFIRMED = "confirmed_damaged"


def _selection(state, category, ready, format, q):
    """(rows of one review state with the filters other than the finding, sources, {state: Q}, accepted all compared)."""
    sources = _sources()
    adverse, (changed, complete) = _any(ADVERSE), changed_since_accepted()
    held, accepted, resolved = (Q(pk__in=_current(d)) for d in (D.HELD, D.ACCEPTED, D.RESOLVED))
    states = {
        NEEDS_REVIEW: adverse & ~held & ~accepted | Q(pk__in=changed), D.HELD.value: held,
        D.ACCEPTED.value: accepted & ~Q(pk__in=changed), D.RESOLVED.value: resolved & ~adverse,
        "unchecked": sources["unchecked"] & ~adverse & ~held & ~accepted,
    }
    rows = Track.objects.all().filter(states[state])
    if category:
        rows = rows.filter(category_id=category)
    if ready:
        rows = rows.filter(ready2air=ready == "yes")
    if format:
        rows = rows.filter(format=format)
    if q:
        text = Q(title__icontains=q) | Q(artist__name__icontains=q) | Q(filename__icontains=q)
        rows = rows.filter(text | Q(pk=int(q)) if q.isdecimal() and len(q) < 10 else text)
    return rows, sources, states, complete


def _by_finding(rows, sources, finding):
    if finding == "not_inspected":
        return rows.exclude(integrity_check__state="done")
    if finding == CONFIRMED:
        where = Q()
        for code in CONFIRMED_DAMAGE:
            where |= sources[code]
        return rows.filter(where)
    return rows.filter(sources[finding]) if finding else rows


def matching(*, state=NEEDS_REVIEW, finding="", category=None, ready="", format="", q=""):
    """Every Track that ``listing`` would list for these filters, on all its pages."""
    rows, sources, _states, _complete = _selection(state, category, ready, format, q)
    return _by_finding(rows, sources, finding)


def listing(*, state=NEEDS_REVIEW, finding="", category=None, ready="", format="", q="", sort="next_air", page=1) -> dict:
    """One page of media under review. A bounded number of queries whatever the size of the Library; no audio is read."""
    rows, sources, states, complete = _selection(state, category, ready, format, q)
    base = Track.objects.all()
    counts = {name: base.filter(where).count() for name, where in states.items()}
    found = {code: rows.filter(sources[code]).count() for code in sources}
    found["not_inspected"] = rows.exclude(integrity_check__state="done").count()
    found[CONFIRMED] = _by_finding(rows, sources, CONFIRMED).count()
    rows = _by_finding(rows, sources, finding)
    total = rows.count()
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(1, page), pages)
    item = (LogItem.objects.filter(track_id=OuterRef("pk"), played_at__isnull=True, playback_claimed_at__isnull=True,
                                   scheduled_time__gte=timezone.now()).order_by("scheduled_time").values("scheduled_time")[:1])
    order = {"next_air": (F("next_air").asc(nulls_last=True), "-play_count", "pk"), "plays": ("-play_count", "pk"),
             "last_played": (F("last_played_at").desc(nulls_last=True), "pk"),
             "found": (F("found_at").desc(nulls_last=True), "pk"), "title": ("title", "pk")}[sort]
    rows = rows.annotate(next_air=Subquery(item), flac_listed=ExpressionWrapper(sources["flac_mismatch"], BooleanField()), found_at=Coalesce("analysis_job__finished_at", "integrity_check__finished_at"))
    tracks = list(rows.select_related("artist", "category", "analysis_job", "integrity_check", "playback_check")
                  .order_by(*order)[(page - 1) * PAGE_SIZE:page * PAGE_SIZE])
    reviews = {r.track_id: r for r in MediaReview.objects.filter(current=True, track_id__in=[t.pk for t in tracks])}
    incidents = {}
    for incident in MediaPlaybackIncident.objects.filter(track_id__in=[t.pk for t in tracks], classification__in=INCIDENTS):
        incidents.setdefault(incident.track_id, incident)
    return {"counts": counts, "findings": found, "total": total, "page": page, "pages": pages, "state": state,
            "accepted_all_compared": complete, "tracks": [_row(t, reviews.get(t.pk), incidents.get(t.pk)) for t in tracks]}


def _row(track, review, incident) -> dict:
    witness = audio_identity.stat_source(track.filepath)
    found = findings(track, witness, flac=track.flac_listed, incidents=[incident] if incident else [])
    check = getattr(track, "integrity_check", None)
    return {"id": track.pk, "title": track.title, "artist": track.artist.name if track.artist_id else "",
            "category": track.category.code if track.category_id else "", "format": track.format,
            "duration_seconds": track.duration_seconds, "ready2air": track.ready2air, "play_count": track.play_count,
            "last_played_at": track.last_played_at.isoformat() if track.last_played_at else None,
            "next_air": track.next_air.isoformat() if track.next_air else None,
            "findings": [{k: f[k] for k in ("code", "label", "text", "tone", "outdated")} for f in found],
            "inspected": check is not None and check.state == "done", "review": _decision(review) if review else None}
