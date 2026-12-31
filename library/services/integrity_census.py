"""The integrity census (docs/INTEGRITY_EVIDENCE.md): integrity checks over many Tracks, asked for by an operator.

It is not a second checker. The background analyzer runs it, one file at a time and after everything else that waits;
the check is ``media_integrity.inspect`` and its answer is stored by ``integrity_checks.record``, as for a single Track. This
module keeps the place, the limits and the numbers.

A run of kind ``refresh`` goes the same way with the same limits and safeguards, but each step is ``waveform_refresh.refresh``
(docs/WAVEFORM_REFRESH.md). There is one open run of either kind. What follows is about the census proper.

It reads. It holds no Track, withdraws no Ready to Air, repairs nothing and moves no cue point. An answer that already
exists about exactly the present file, by today's rules and decoder, is used and not made again; so another census of the same
Tracks looks only at what is changed, new or was left without an answer."""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from library.models import IntegrityCensus, Track, TrackIntegrityCheck, TrackPlaybackCheck
from library.services import (analysis_jobs, analyzer_admission, audio_identity, integrity_checks, integrity_evidence,
                              library_audit, media_analysis, media_integrity, media_remediation, upload_history, waveform_cache, waveform_refresh)

log = logging.getLogger(__name__)
S, K = IntegrityCensus.State, IntegrityCensus.Kind

DEFAULT_FILES, DEFAULT_MINUTES = 200, 60
MAX_FILES, MAX_MINUTES = 5000, 24 * 60
MAX_TRACKS = 200_000
#: One file's limit; the analyzer does nothing else meanwhile, and an update waits for it.
TIMEOUT_SECONDS = integrity_checks.TIMEOUT_SECONDS
MAX_ATTEMPTS = 2                                         # a file that ended the analyzer is started once more
#: After a file the disk rests as long as the file took, but not longer than this.
REST_SECONDS = 20.0
#: Tracks passed over in one step because their answer is still good.
STEP = 200
REFRESH_STEP = 25                                        # here the waveform file of each is read
#: Between giving way and looking again, so that something that cannot be served yet does not keep a processor busy.
YIELD_SECONDS = 0.2
UNANSWERED_KEPT = 200
IONICE = "/usr/bin/ionice"

#: What became of each Track, in the order shown.
OUTCOMES = {
    "complete": "Complete", "no_loss_found": "No loss found", "last_frame": "Last MP3 frame incomplete",
    "incomplete_or_damaged": "Damaged or cut short", "unproven": "Not proven", "not_assessed": "Format not assessed",
    "unanswered": "Without an answer", "missing": "File missing", "gone": "Track deleted",
}
REFRESHED = {
    "refreshed": "Waveform refreshed", "differs": "Refreshed, but something does not fit the Track", "current": "Nothing to refresh",
    "kept": "Length contradicts the Track; earlier waveform kept", "refused": "Audio does not decode; see Media review",
    "not_refreshable": "Not refreshed here", "unanswered": "Could not be done", "missing": "File missing", "gone": "Track deleted",
}


OPEN = "There is an open census or waveform refresh already. Cancel it first, or let it finish."


class Refused(Exception):
    pass


# ------------------------------------------------------------------ what an operator does

def _limits(max_files, max_minutes) -> dict:
    out = {}
    for name, value, default, most in (("max_files", max_files, DEFAULT_FILES, MAX_FILES),
                                       ("max_minutes", max_minutes, DEFAULT_MINUTES, MAX_MINUTES)):
        value = default if value is None else value
        if type(value) is not int or not 1 <= value <= most:
            raise Refused(f"The limit must be a whole number from 1 to {most:,}.")
        out[name] = value
    return out


def _audit(census, action, user) -> None:
    refresh = census.kind == K.REFRESH
    library_audit.record(f"{'waveform_refresh' if refresh else 'integrity_census'}.{action}", user=user, outcome="completed",
                         title=f"{K(census.kind).label} {census.pk}: {action}",
                         detail={"census": census.pk, "scope": census.scope, "tracks": census.total, "position": census.position,
                                 "max_files": census.max_files, "max_minutes": census.max_minutes})


def start(user, *, filters, track_ids=None, max_files=None, max_minutes=None, kind=K.CHECK) -> IntegrityCensus:
    """``track_ids``: these Tracks. Otherwise all that ``filters`` list in the integrity evidence."""
    limits = _limits(max_files, max_minutes)
    if track_ids is not None:
        ids = list(Track.objects.filter(pk__in=track_ids[:MAX_TRACKS]).order_by("pk").values_list("pk", flat=True))
        scope = {"selected": len(ids)}
    else:
        ids = integrity_evidence.matching(**filters)
        scope = {name: value for name, value in filters.items() if value}
    if not ids:
        raise Refused("No Track matches. Run a reconciliation scan first if there was none.")
    if len(ids) > MAX_TRACKS:
        raise Refused(f"More than {MAX_TRACKS:,} Tracks. Choose a Category.")
    now = timezone.now()
    with transaction.atomic():
        if IntegrityCensus.objects.select_for_update().filter(slot=1).exists():
            raise Refused(OPEN)
        census, created = IntegrityCensus.objects.get_or_create(slot=1, defaults=dict(
            requested_by=user, requested_by_name=user.get_username()[:150], created_at=now, updated_at=now, scope=scope,
            track_ids=ids, total=len(ids), kind=kind, **limits))
        if not created:                                  # another request was first
            raise Refused(OPEN)
        _audit(census, "start", user)
        analysis_jobs.wake()
    return census


def _change(pk, user, action, states, **values) -> None:
    with transaction.atomic():
        census = IntegrityCensus.objects.select_for_update().defer("track_ids").filter(pk=pk if type(pk) is int else 0).first()
        if census is None or census.state not in states:
            raise Refused(f"The {'refresh' if census is not None and census.kind == K.REFRESH else 'census'} has changed meanwhile. Reload the page.")
        for name, value in values.items():
            setattr(census, name, value)
        census.updated_at = timezone.now()
        census.save(update_fields=[*values, "updated_at"])
        _audit(census, action, user)


def pause(pk, user) -> None:
    _change(pk, user, "pause", {S.RUNNING}, state=S.PAUSED)


def resume(pk, user, *, max_files=None, max_minutes=None) -> None:
    """Go on where it stopped, with a new allowance."""
    _change(pk, user, "resume", {S.PAUSED}, state=S.RUNNING, pause_reason="", files_used=0, seconds_used=0, attempts=0,
            **_limits(max_files, max_minutes))
    analysis_jobs.wake()


def cancel(pk, user) -> None:
    """Every answer it has is kept. The file being read is read to its end, and that answer is kept, too."""
    _change(pk, user, "cancel", {S.RUNNING, S.PAUSED}, state=S.CANCELLED, slot=None, finished_at=timezone.now())


def status() -> dict:
    census = IntegrityCensus.objects.defer("track_ids").order_by("-pk").first()
    limits = {"default_files": DEFAULT_FILES, "default_minutes": DEFAULT_MINUTES, "max_files": MAX_FILES, "max_minutes": MAX_MINUTES}
    if census is None:
        return {"census": None, "limits": limits}
    outcomes = REFRESHED if census.kind == K.REFRESH else OUTCOMES
    done = sum(census.counts.get(code, 0) for code in outcomes)
    answered = done - sum(census.counts.get(code, 0) for code in ("unanswered", "missing", "gone", "kept", "refused", "not_refreshable"))
    scope = dict(census.scope)
    if scope.get("category"):
        from library.models import Category
        scope["category"] = Category.objects.filter(pk=scope["category"]).values_list("code", flat=True).first() or "deleted Category"
    if scope.get("condition"):
        scope["condition"] = integrity_evidence.CONDITIONS[scope["condition"]][1]
    if scope.get("standing"):
        scope["standing"] = integrity_evidence.STANDINGS[scope["standing"]]
    return {"limits": limits, "census": {
        "id": census.pk, "kind": census.kind, "state": census.state, "label": census.get_state_display(), "by": census.requested_by_name,
        "created_at": census.created_at.isoformat(), "updated_at": census.updated_at.isoformat(),
        "finished_at": census.finished_at.isoformat() if census.finished_at else None, "scope": scope,
        "total": census.total, "position": census.position, "answered": answered, "reused": census.counts.get("reused", 0),
        "outcomes": [{"code": code, "label": label, "count": census.counts.get(code, 0)} for code, label in outcomes.items()
                     if census.counts.get(code)],
        "unanswered": census.unanswered, "max_files": census.max_files, "max_minutes": census.max_minutes,
        "files_used": census.files_used, "minutes_used": round(census.seconds_used / 60, 1),
        "held": analyzer_admission.held(), "pause_reason": census.pause_reason}}


# ------------------------------------------------------------------ the analyzer's part

def pending() -> bool:
    return IntegrityCensus.objects.filter(state=S.RUNNING).exists()


def run_next() -> bool:
    """Go on with the census: pass over Tracks whose answer is still good, and read at most one file. False if there is
    nothing to do. Only for the holder of the analysis worker's lock."""
    census = IntegrityCensus.objects.defer("track_ids").filter(state=S.RUNNING).first()
    if census is None:
        return False
    if census.position >= census.total:
        _save(census, state=S.DONE, slot=None, finished_at=timezone.now())
        return True
    if census.files_used >= census.max_files or census.seconds_used >= census.max_minutes * 60:
        _save(census, state=S.PAUSED)
        return False
    refresh = census.kind == K.REFRESH
    here, step = census.position, REFRESH_STEP if refresh else STEP
    ids = IntegrityCensus.objects.filter(pk=census.pk).values_list(f"track_ids__{here}_{here + step}", flat=True).first() or []
    counts, passed, noted = dict(census.counts), 0, census.unanswered
    for pk in ids:
        outcome, track, why = _refreshed(pk) if refresh else _known(pk)
        if outcome is None:
            break
        if refresh and why:
            noted = _noted(noted, pk, why)
        _count(counts, outcome, reused=track is not None and outcome != "missing" and not (refresh and why))
        passed += 1
    else:
        track = None
    if passed:
        _save(census, position=here + passed, counts=counts, attempts=0, **({"unanswered": noted} if noted is not census.unanswered else {}))
    if track is None or passed == len(ids):
        if here + passed >= census.total:
            _save(census, state=S.DONE, slot=None, finished_at=timezone.now())
        return True
    if passed:                                           # what else waits by now is looked at first (analysis_worker)
        return True
    if census.attempts >= MAX_ATTEMPTS:
        _count(counts, "unanswered")
        _save(census, position=here + 1, counts=counts, attempts=0,
              unanswered=_noted(noted, track.pk, "the analyzer stopped each time it read this file"))
        return True
    with ThreadPoolExecutor(1, "integrity-census") as thread:
        problem = thread.submit(_lower_priority).result()
        if problem:
            log.warning("integrity census: paused, %s", problem)
            _save(census, state=S.PAUSED, pause_reason=f"{problem} Nothing was read, so that the program on air is not disturbed."[:200])
            return False
        claim = _claim(census)
        if not claim:
            time.sleep(YIELD_SECONDS)
            return True
        began, clock = timezone.now(), time.monotonic()
        if refresh:
            outcome, reason = _refresh(track, thread)
        else:
            report = _quietly(track.filepath, thread)
    if not refresh:
        outcome, reason = _record(track, report, began)
    _count(counts, outcome)
    _rest(time.monotonic() - clock)
    with transaction.atomic():
        # Only to the allowance it was admitted under: continuing a paused census resets ``attempts`` and starts another.
        IntegrityCensus.objects.filter(pk=census.pk, attempts=claim).update(seconds_used=F("seconds_used") + time.monotonic() - clock)
        _save(census, position=here + 1, counts=counts, attempts=0, **({"unanswered": _noted(noted, track.pk, reason)} if reason else {}))
    return True


def _claim(census) -> int:
    """The last look before a file is opened: 0 if an update holds the analyzer, something else waits for it, or the census
    was paused or cancelled. Otherwise the number of this attempt; the file is then charged to the allowance, also if
    reading it is interrupted."""
    if analyzer_admission.held() or _wanted():
        return 0
    claimed = IntegrityCensus.objects.filter(pk=census.pk, state=S.RUNNING, position=census.position, attempts=census.attempts,
                                             files_used=census.files_used).update(
        attempts=census.attempts + 1, files_used=census.files_used + 1, updated_at=timezone.now())
    return census.attempts + 1 if claimed else 0


def _record(track, report, began) -> tuple[str, str]:
    """``(outcome, why there is no answer)``. The answer is kept only if the Track still has exactly the file that was read."""
    if report.status != media_integrity.INSPECTED:
        return "unanswered", integrity_checks._kept(report)["reason"] or report.status.replace("_", " ")
    with transaction.atomic():
        now = Track.objects.select_for_update(of=("self",), no_key=True).only("filepath").filter(pk=track.pk).first()
        if now is None:
            return "gone", ""
        if not audio_identity.same_witness(report.witness, audio_identity.stat_source(now.filepath)):
            return "unanswered", "the Track's file was replaced while it was read"
        integrity_checks.record(track.pk, report, began)     # an operator's own request, or a later answer, stays
    return _outcome(report.completeness, bool(report.terminal_frame and report.terminal_frame["isolated"])), ""


def _save(census, **values) -> None:
    """``state`` and ``slot`` only while it still runs: an operator may have paused or cancelled it meanwhile."""
    rows = IntegrityCensus.objects.filter(pk=census.pk)
    if "state" in values:
        rows = rows.filter(state=S.RUNNING)
    rows.update(updated_at=timezone.now(), **values)


def _count(counts, outcome, *, reused=False) -> None:
    counts[outcome] = counts.get(outcome, 0) + 1
    if reused:
        counts["reused"] = counts.get("reused", 0) + 1


def _noted(kept, track_id, reason) -> list:
    return [*kept, {"track": track_id, "reason": reason[:200]}][:UNANSWERED_KEPT]


def _outcome(completeness, only_last_frame) -> str:
    return "last_frame" if completeness == media_integrity.INCOMPLETE and only_last_frame else completeness


def _known(pk) -> tuple:
    """``(outcome, Track, status of its file)``; no outcome if the file must be read."""
    track = Track.objects.select_related("integrity_check").only("filepath", "integrity_check").filter(pk=pk).first()
    if track is None:
        return "gone", None, None
    witness = audio_identity.stat_source(track.filepath)
    if witness is None:
        return "missing", track, None
    check = getattr(track, "integrity_check", None)
    if check is None or check.state != TrackIntegrityCheck.State.DONE:
        return None, track, witness
    kept = check.report
    if kept.get("status") == media_integrity.INSPECTED and kept.get("inspector") == media_integrity.INSPECTOR \
            and kept.get("decoder") == audio_identity.decoder_version() and audio_identity.same_witness(check.source, witness):
        return _outcome(kept["completeness"], kept.get("only_last_frame")), track, witness
    return None, track, witness


def _refreshed(pk) -> tuple:
    """As ``_known``, for a refresh: ``(outcome, Track, why it is passed over)``; no outcome if the file must be measured."""
    track = Track.objects.select_related("analysis_job", "integrity_check").filter(pk=pk).first()
    if track is None:
        return "gone", None, ""
    witness = audio_identity.stat_source(track.filepath)
    if witness is None:
        return "missing", track, ""
    if why := waveform_refresh.why_not(track):
        return "not_refreshable", track, why
    if waveform_refresh.is_current(track, waveform_cache.validate(track)):
        return "current", track, ""
    if integrity_checks.known_refusal(pk, witness):
        return "refused", track, "Its audio could not be verified when it was last checked."
    return None, track, ""


def _refresh(track, thread) -> tuple[str, str]:
    """``(outcome, what to tell)``. Only the decoding is done in the thread whose priority was lowered."""
    def measure(path, **options):
        return thread.submit(media_analysis.measure, path, timeout=TIMEOUT_SECONDS, **options).result()
    try:
        found = waveform_refresh.refresh(track.pk, measure=measure, finish=waveform_refresh.settle_job)
    except Exception as exc:
        if not connection.is_usable():
            raise
        log.exception("waveform refresh: Track %s", track.pk)
        return "unanswered", analysis_jobs.operator_text(f"{type(exc).__name__}: {exc}")
    text = " ".join(found.differences) or analysis_jobs.operator_text(found.reason)
    if found.state == waveform_refresh.REFRESHED:
        upload_history.qualify_safely(track.pk, getattr(found.outcome.promotion, "payload", None))
        return ("differs" if found.differences else "refreshed"), text
    if found.state == waveform_refresh.KEPT:
        return "kept", text
    if found.code == "track_gone":
        return "gone", ""
    if found.code == "missing_file":
        return "missing", ""
    if found.code == "not_refreshable":
        return "not_refreshable", text
    refused = found.state == waveform_refresh.FAILED and analysis_jobs.CLASSES.get(found.code) == "source"
    return ("refused" if refused else "unanswered"), text


def _lower_priority() -> str:
    """Give the calling thread, and the decoders it starts, the lowest processor and disk priority; the analyzer keeps its
    own. Returns what could not be done, or "". What the system says afterwards counts, not that nothing complained."""
    thread = threading.get_native_id()
    try:
        os.setpriority(os.PRIO_PROCESS, thread, 19)
        if os.getpriority(os.PRIO_PROCESS, thread) != 19:
            return "The low processor priority was not granted."
    except OSError as exc:
        return f"The low processor priority could not be set ({exc.strerror or 'refused'})."
    try:
        asked = subprocess.run([IONICE, "-c3", "-p", str(thread)], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        said = subprocess.run([IONICE, "-p", str(thread)], stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"The low disk priority could not be set ({type(exc).__name__})."
    if asked.returncode or said.returncode or not said.stdout.startswith(b"idle"):
        return "The low disk priority was not granted."
    return ""


def _quietly(path, thread):
    """``inspect`` in the thread whose priority was lowered."""
    try:
        return thread.submit(media_integrity.inspect, path, timeout=TIMEOUT_SECONDS).result()
    except Exception:
        log.exception("integrity census: the inspection failed")
        return media_integrity.Report(str(path), reason="the inspection itself failed")


def _rest(seconds) -> None:
    """Leave the disk alone for a while, unless something else waits for the analyzer."""
    until = time.monotonic() + min(seconds, REST_SECONDS)
    while (left := until - time.monotonic()) > 0:
        if analyzer_admission.held() or _wanted():
            return
        time.sleep(min(left, 1.0))


def _wanted() -> bool:
    """Whether anything goes before the census, as the worker orders it, or the census no longer runs."""
    return (analysis_jobs.WAKE_PATH.exists() or analysis_jobs.due().exists() or media_remediation.pending()
            or TrackIntegrityCheck.objects.filter(state="pending").exists() or TrackPlaybackCheck.objects.filter(state="pending").exists()
            or not pending())
