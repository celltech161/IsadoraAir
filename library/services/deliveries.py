"""What becomes of a recurring delivery whose audio has an integrity finding (docs/DELIVERY_ADMISSION.md).

Strict verification stays the ordinary path: a delivery that passes it costs nothing here. Otherwise

* the first candidate is never published if its producer can fetch it again. It is told to (``FETCH_AGAIN``), once;
* a second finding is decided by the station's policy (``MediaAdmissionConfig.deliveries``). Neither policy publishes audio
  that is damaged beyond an incomplete last frame, that the on-air decoder refuses, or that could not be checked;
* a refused file is kept privately for a limited time. It has no Track, so nothing can schedule or play it.

Only a producer that says so takes part (``publish_media --fetch-again``). Every other publisher stays strict.

The evidence is the inspector's (``media_integrity``) and the on-air decoder's (``playback_checks``); no thresholds are added.
A fault of this system is never a finding: it asks for no other copy, and nothing is published."""
from __future__ import annotations

import os
import secrets
import shutil
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from library.models import MediaAdmissionConfig, RecurringDelivery
from library.services import audio_identity, media_integrity as integrity, media_publication as publication

S = RecurringDelivery.State
FOLDER = "deliveries"
FETCH_AGAIN = "fetch_again"
RESERVE_BYTES = 1 << 30                     # free space that keeping a refused file must leave
ABANDONED = timedelta(hours=6)              # a producer that was to fetch again and was never heard of

MINOR, PROMINENT, DAMAGED, UNKNOWN = "minor", "prominent", "damaged", "unknown"


@dataclass
class Finding:
    level: str
    text: str
    codes: list = field(default_factory=list)
    reason: str = ""                        # the decoder's own words
    playback: str = ""                      # played, refused or inconclusive; empty if it was not asked
    playback_detail: str = ""

    def as_dict(self):
        from library.services.analysis_jobs import operator_text
        return {"level": self.level, "text": self.text, "codes": self.codes, "reason": operator_text(self.reason),
                "playback": self.playback, "playback_detail": self.playback_detail}


# ------------------------------------------------------------------ what a report says

_WORDS = {"audio_truncated": "the file ends too early", "audio_damaged": "part of the audio does not decode",
          "decoded_length_differs": "its length is not the stated one", "frames_missing": "audio is missing",
          "flac_integrity_failed": "the FLAC does not decode"}


def judge(report, reason="") -> Finding:
    """The finding of a file that the strict decoder refused. ``report``: the inspector's, or None if it has no answer."""
    if report is None or report.status != integrity.INSPECTED:
        return Finding(UNKNOWN, "The file could not be checked.", [], (report.reason if report else "") or reason)
    codes = sorted(report.codes)
    if report.method == integrity.STRICT_RANGE:             # never for an incomplete last frame
        return Finding(MINOR, "The file has foreign or unusual data around its audio. The audio itself was verified.", codes, reason)
    broken = report.codes & (integrity.AUDIO_FINDINGS - {"partial_final_frame"})
    if "flac_integrity_failed" in report.codes and not report.range_decodes and not report.strict["verified"]:
        broken |= {"flac_integrity_failed"}
    if broken:
        return Finding(DAMAGED, "Audio is missing or damaged: " + ", ".join(_WORDS[code] for code in sorted(broken)) + ".", codes, reason)
    if "partial_final_frame" in report.codes and report.range_decodes:
        return Finding(PROMINENT, "The last MP3 frame is incomplete. No other damage was found, but the end may have been cut.", codes, reason)
    if "flac_integrity_failed" in report.codes:
        return Finding(PROMINENT, "The FLAC's own checksum does not match its audio, although all of it decodes.", codes, reason)
    return Finding(PROMINENT, "The decoder reported errors. How much of the audio they affect is not known.", codes, reason)


def flac_finding(table) -> Finding | None:
    """The same for a FLAC that decodes, from what D4-P compared with its header."""
    from library.services import native_flac
    if not table:
        return None
    if table["samples"] == native_flac.SHORTER:
        return Finding(DAMAGED, f"Audio is missing: {table['decoded_samples']} of {table['stated_samples']} samples are there.",
                       ["decoded_length_differs"])
    if table["checksum"] == native_flac.MISMATCH or table["samples"] == native_flac.LONGER:
        return Finding(PROMINENT, "The FLAC's own checksum or length does not match its audio, although all of it decodes.",
                       ["flac_integrity_failed"])
    return None


def wav_finding(path) -> Finding | None:
    """A WAV that ends before the audio its header announces. ffmpeg reads it without an error, unless the cut splits a
    sample. A length that was never filled in (a recording made into a pipe) says nothing."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(12)
        if head[:4] != b"RIFF" or head[8:] != b"WAVE":
            return None
        block = 1
        while len(chunk := f.read(8)) == 8:
            length, start = int.from_bytes(chunk[4:], "little"), f.tell()
            if chunk[:4] == b"fmt ":
                block = int.from_bytes(f.read(16)[12:14], "little") or 1
            if chunk[:4] == b"data":
                if length >= 0x7FFFF000 or start + length - size < block:
                    return None
                return Finding(DAMAGED, f"Audio is missing: {(size - start) // block} of {length // block} samples are there.",
                               ["decoded_length_differs"])
            f.seek(start + length + length % 2)
    return None


def structural_finding(path) -> Finding | None:
    """The same for any other file that decodes: a download that stopped early may do that without an error."""
    if cut := wav_finding(path):
        return cut
    report = integrity.missing_audio(path)
    return judge(report) if report.codes else None


def inspect_source(path) -> Finding | None:
    """A downloaded source that its producer will edit or convert: that would hide a damaged source behind a clean copy."""
    try:
        if not os.path.getsize(path):
            return Finding(DAMAGED, "The file is empty.")
    except OSError as exc:
        return Finding(UNKNOWN, "The file could not be read.", [], str(exc.strerror or exc))
    if cut := wav_finding(path):
        return cut
    refusal = ""
    if Path(path).suffix.lower() != ".flac":
        try:
            audio_identity.compute(path)
            return structural_finding(path)
        except audio_identity.IdentityUnavailable as exc:
            refusal = str(exc)
            if exc.code not in ("undecodable", "unreadable", "no_audio"):
                return Finding(UNKNOWN, "The file could not be checked.", [], refusal)
    report = integrity.inspect(path)
    if report.status == integrity.INSPECTED and report.strict["verified"] \
            and not report.codes & (integrity.AUDIO_FINDINGS | {"flac_integrity_failed"}):
        return None                          # as D4-P, which passes such a file
    return judge(report, refusal)


# ------------------------------------------------------------------ one delivery

class Admission:
    """The rules for one attempt of one delivery. ``token`` names the record of the first attempt, if there was one."""

    def __init__(self, program="", *, can_fetch=False, token=""):
        self.program, self.can_fetch, self.record = program, can_fetch, None
        if token:
            self.record = RecurringDelivery.objects.filter(folder=token, state__in=RecurringDelivery.OPEN).first()
            if self.record is None:
                raise publication.PublicationFailed("configuration", "the earlier attempt this one refers to is not open")
        self.second = self.record is not None

    @property
    def strict(self):
        """The audio is the producer's own work, made from a source that was checked already."""
        return self.second and self.record.state == S.CHECKED

    # -- while the files are prepared (media_publication._decode)

    def after_refusal(self, exc, staged, dest, parameters, backend, witness, started_ns):
        """In place of a strict analysis: the analysis of the verified range, or none, and always the finding."""
        from library.services import range_analysis, stereo_analysis
        rate, window, points = parameters
        found = None
        if not staged.stat().st_size:
            finding = Finding(DAMAGED, "The file is empty.")
        elif backend == "d4p":
            if exc.code not in {*stereo_analysis.CONTENT_CODES, "inconsistent_length"}:
                raise publication.PublicationFailed("operational", f"the audio could not be checked: {exc}") from exc
            found = range_analysis.after_refusal(exc, staged, witness, rate, window, points,
                                                 timeout=audio_identity.DEFAULT_TIMEOUT_SECONDS)
            if found.result is None and (found.report is None or found.code == "waveform_failed"):
                raise publication.PublicationFailed("operational", f"the audio could not be checked: {found.reason}") from exc
            finding = wav_finding(staged) or judge(found.report, str(exc))
        else:
            finding = wav_finding(staged) or judge(integrity.inspect(staged, witness=witness, refusal=str(exc)), str(exc))
            if finding.level == UNKNOWN:
                raise publication.PublicationFailed("operational", f"the audio could not be checked: {finding.reason}") from exc
        prepared = publication.Prepared(dest, staged, witness, started_ns, backend, parameters, [], [], [], [], {})
        if found is not None and found.result is not None:
            result = found.result
            prepared.times, prepared.envelope_db, prepared.identity = result.times, result.envelope_db, result.identity
            prepared.samples_left, prepared.samples_right = result.samples_left, result.samples_right
            prepared.window_seconds, prepared.tail, prepared.verification = result.window_seconds, result.tail, found.verification
        else:
            prepared.unanalyzed = True
        prepared.finding = finding
        return prepared

    # -- when all of them are

    def decide(self, batch) -> None:
        """Return if ``batch`` may be published, else raise PublicationFailed. Nothing has been replaced."""
        for prepared in batch:
            prepared.finding = prepared.finding or (
                flac_finding(prepared.native_flac) if prepared.staged.suffix.lower() == ".flac"
                else structural_finding(prepared.staged))
        self._decide([(number, prepared.staged, prepared.dest, prepared.finding, prepared.dest.name)
                      for number, prepared in enumerate(batch)])

    def _decide(self, files) -> None:
        found = [entry for entry in files if entry[3] is not None]
        if not found:
            return
        paths = list(dict.fromkeys(entry[2] for entry in files))
        unknown = [entry for entry in found if entry[3].level == UNKNOWN]
        if unknown:
            raise self._refuse(paths, unknown, "operational", unknown[0])
        if self.can_fetch and not self.second:
            self._open(paths, found, S.FETCHING)
            failure = publication.PublicationFailed(FETCH_AGAIN, found[0][3].text, path=found[0][2])
            failure.delivery, failure.items = self.record.folder, [entry[0] for entry in found]
            raise failure
        damaged = [entry for entry in found if entry[3].level == DAMAGED]
        if damaged:
            raise self._refuse(paths, found, "integrity", damaged[0])
        if MediaAdmissionConfig.current_deliveries() == MediaAdmissionConfig.Deliveries.STRICT:
            raise self._refuse(paths, found, "strict_policy", found[0])
        from library.services import playback_checks as playback
        for entry in found:
            _source, entry[3].playback, entry[3].playback_detail = playback.play(entry[1])
            if entry[3].playback == playback.R.REFUSED:
                raise self._refuse(paths, found, "playback", entry)
            if entry[3].playback != playback.R.PLAYED:
                raise self._refuse(paths, found, "operational", entry)
        self._note(paths, found)

    def _refuse(self, paths, found, code, worst):
        """The record of the refusal, and the exception that tells it."""
        finding = worst[3]
        reason = finding.text + {
            "playback": f" The on-air decoder refuses the file: {finding.playback_detail}.",
            "operational": f" Whether it can be played could not be established: {finding.playback_detail or finding.reason}.",
            "strict_policy": " This station requires strict verification of deliveries.",
        }.get(code, "")
        if self.second and code != "operational":
            reason += " A fresh copy was fetched, and has the problem, too."
        self._open(paths, found, S.REFUSED, code=code, reason=reason)
        failure = publication.PublicationFailed(code, reason, path=worst[2], fingerprint=publication._digest(worst[1])
                                                if os.path.isfile(worst[1]) else "")
        # The files that must not be used: a producer that combines many downloads can go on without them.
        failure.items = [entry[0] for entry in found if entry is worst or code == "strict_policy" or entry[3].level == DAMAGED]
        return failure

    def _note(self, paths, found) -> None:
        """Accepted with findings: recorded before the publication, settled by its transaction (``commit``)."""
        self._open(paths, found, S.CHECKED, keep=False)

    def _open(self, paths, found, state, *, code="", reason="", keep=True) -> None:
        evidence = [{"segment": name, **finding.as_dict()} for _number, _path, _dest, finding, name in found]
        now, record = timezone.now(), self.record
        if record is None:
            record = RecurringDelivery(folder=secrets.token_hex(16), program=publication._program(Path(paths[0]), self.program),
                                       paths=[str(path) for path in paths], created_at=now)
        attempt = 2 if self.second else 1
        if self.second:
            record.second_outcome = "unknown" if code == "operational" else "findings"
        record.evidence = {**record.evidence, str(attempt): evidence}
        record.state, record.code, record.reason = state, code, reason[:1000]
        if state == S.REFUSED:
            record.finished_at = now
        if keep:
            _keep(record, [(path, name) for _number, path, _dest, _finding, name in found])
        record.save()
        self.record = record

    # -- what became of it

    def commit(self, results) -> None:
        """Inside the publishing transaction: true if and only if the audio is published."""
        now, paths = timezone.now(), [entry["path"] for entry in results]
        if self.record is not None:
            fresh = RecurringDelivery.objects.select_for_update().get(pk=self.record.pk)
            if fresh.state not in RecurringDelivery.OPEN:
                raise publication.PublicationFailed("configuration", "this delivery was closed meanwhile")
            accepted = fresh.state == S.CHECKED and fresh.second_outcome != "clean"
            fresh.state, fresh.finished_at = S.ACCEPTED if accepted else S.RECOVERED, now
            fresh.second_outcome = fresh.second_outcome or ("" if accepted else "clean")
            fresh.save()
            self.record = fresh
        RecurringDelivery.objects.filter(state=S.REFUSED, superseded_at__isnull=True, paths__overlap=paths).update(superseded_at=now)

    def failed(self, failure) -> None:
        """The publication failed for a reason of its own, which is reported as such."""
        if self.record is not None and failure.published is False:
            waiting = RecurringDelivery.OPEN if self.second else (S.CHECKED,)      # FETCHING, first time: it was told to
            RecurringDelivery.objects.filter(pk=self.record.pk, state__in=waiting).update(
                state=S.REFUSED, code=failure.code[:20], reason=publication._brief(failure), finished_at=timezone.now())

    def published(self) -> None:
        """After it: say so, and drop what was kept of the first candidate. Never raises."""
        record = self.record
        if record is None:
            return
        try:
            _drop(record)
            segments = ", ".join(Path(path).name for path in record.paths)
            if record.state == S.RECOVERED:
                publication._emit("info", f"{record.program}: delivered after a fresh copy was fetched",
                                  {"segments": segments, "first copy": record.first_text()})
                return
            findings = record.evidence.get("2") or record.evidence["1"]
            repeated = RecurringDelivery.objects.filter(
                state=S.ACCEPTED, paths=record.paths, evidence=record.evidence, finished_at__gte=timezone.now() - timedelta(days=1)
            ).exclude(pk=record.pk).exists()
            title = f"{record.program} DELIVERED WITH FINDINGS"
            lines = [f"Segment: {entry['segment']}: {entry['text']}" for entry in findings]
            detail = {"segments": segments, "findings": [entry["text"] for entry in findings]}
            if repeated:                      # the same finding of the same segment within a day
                publication._emit("warning", title, detail)
                return
            publication._send("warning", title, [
                *lines, "New audio published: Yes. It plays in the on-air decoder, but it was not fully verified",
                "A fresh copy was fetched: " + ("Yes, it has the same problem" if record.second_outcome == "findings" else "No"),
                "Action needed: Listen to it, and ask the provider for a clean copy if necessary"], detail)
        except Exception as exc:  # noqa: BLE001 -- it is published
            print(f"  Delivery findings not reported: {type(exc).__name__}: {exc}")


def check(items, program="", *, can_fetch=False, token="") -> str:
    """Judge downloaded sources before their producer edits them: ``[(source, destination), ...]``. Returns the token to
    hand to the publication ("" if there is nothing to remember), or raises PublicationFailed like a publication."""
    admission = Admission(program, can_fetch=can_fetch, token=token)
    files = [(number, Path(source), publication._destination(dest)) for number, (source, dest) in enumerate(items)]
    try:
        admission._decide([(*entry, inspect_source(entry[1]), entry[1].name) for entry in files])
    except publication.PublicationFailed as failure:
        failure.stage = "checking the downloaded source"
        raise
    if admission.second and admission.record.state == S.FETCHING:        # the fresh copy is clean
        RecurringDelivery.objects.filter(pk=admission.record.pk).update(state=S.CHECKED, second_outcome="clean")
    return admission.record.folder if admission.record else ""


def fetch_failed(token, reason, *, state=S.FETCHING):
    """The fresh copy could not be fetched: ``(failure, paths, program)`` to report. The first candidate stays kept."""
    with transaction.atomic():
        record = RecurringDelivery.objects.select_for_update().filter(folder=token, state=state).first()
        if record is None:
            raise publication.PublicationFailed("configuration", "the earlier attempt this one refers to is not open")
        text = f"{record.first_text()} A fresh copy could not be fetched: {publication._brief(reason)}"
        record.state, record.code, record.reason = S.REFUSED, "retrieval", text[:1000]
        record.second_outcome, record.finished_at = "failed", timezone.now()
        record.save()
    failure = publication.PublicationFailed("retrieval", text, path=Path(record.paths[0]), fingerprint=record.first_digest())
    failure.stage = "fetching a fresh copy"
    return failure, [Path(path) for path in record.paths], record.program


# ------------------------------------------------------------------ kept files

def _folder(record) -> Path:
    return publication._root() / publication.CONTROL_DIRNAME / FOLDER / record.folder


def kept_file(record, number) -> Path | None:
    """The kept file itself, or None. Never through a symbolic link."""
    try:
        entry = record.files[number]
    except (IndexError, TypeError):
        return None
    path = _folder(record) / entry["name"]
    return path if path.parent.name == record.folder and audio_identity.stat_source(path) is not None and not path.is_symlink() else None


def _keep(record, files) -> None:
    """Keep these instead of what the record had. Never fails a refusal: without room it only says so."""
    limit = MediaAdmissionConfig.load_or_default()
    allowed, total = limit.keep_megabytes * 1_000_000, 0
    _drop(record)
    try:
        total = sum(os.path.getsize(path) for path, _name in files)
        if not limit.keep_days or total > allowed or shutil.disk_usage(publication._root()).free < 2 * total + RESERVE_BYTES:
            record.not_kept = "There was no room for it." if limit.keep_days else "Keeping refused files is switched off."
            return
        prune(room=total)
        publication._control(FOLDER)
        folder = _folder(record)
        folder.mkdir(mode=0o700, exist_ok=True)
        publication._fsync_dir(folder.parent)
        kept = []
        for number, (path, name) in enumerate(files):
            target = folder / f"{number + 1}-{name}"
            shutil.copyfile(path, target)
            publication._fsync(target)
            kept.append({"name": target.name, "segment": name, "size": target.stat().st_size, "sha256": publication._digest(target)})
        publication._fsync_dir(folder)
        record.files, record.kept_bytes, record.not_kept = kept, total, ""
        record.keep_until = timezone.now() + timedelta(days=limit.keep_days)
    except OSError as exc:
        shutil.rmtree(_folder(record), ignore_errors=True)
        record.files, record.kept_bytes = [], 0
        record.not_kept = f"It could not be kept ({exc.strerror or type(exc).__name__})."


def _drop(record) -> None:
    shutil.rmtree(_folder(record), ignore_errors=True)
    record.files, record.kept_bytes, record.keep_until = [], 0, None
    if record.pk:
        RecurringDelivery.objects.filter(pk=record.pk).update(files=[], kept_bytes=0, keep_until=None)


def discard(pk, *, user) -> None:
    from library.services import library_audit
    record = RecurringDelivery.objects.filter(pk=pk, state=S.REFUSED).first()
    if record is not None:
        _drop(record)
        library_audit.record("recurring_delivery.discarded", user=user, outcome="completed", level="info",
                             title=f"Refused delivery deleted: {record.program}", detail={"delivery": record.pk})


def prune(*, room=0) -> None:
    """Delete kept files past their date, then the oldest until ``room`` more bytes fit the station's limit."""
    kept = RecurringDelivery.objects.exclude(kept_bytes=0)
    for record in kept.filter(keep_until__lte=timezone.now()):
        _drop(record)
    allowed = MediaAdmissionConfig.load_or_default().keep_megabytes * 1_000_000
    rows = list(kept.exclude(state__in=RecurringDelivery.OPEN).order_by("created_at"))
    used = sum(kept.values_list("kept_bytes", flat=True))
    for record in rows:
        if used + room <= allowed:
            break
        used -= record.kept_bytes
        _drop(record)


def tidy() -> None:
    """From the background analyzer: limits, orphans, and producers that never came back with a fresh copy."""
    prune()
    for record in RecurringDelivery.objects.filter(state__in=RecurringDelivery.OPEN, created_at__lte=timezone.now() - ABANDONED):
        waiting = record.state == S.FETCHING
        try:
            failure, paths, program = fetch_failed(record.folder, "its producer stopped before it did", state=record.state)
        except publication.PublicationFailed:
            continue                          # settled meanwhile
        if waiting:
            publication.report_failure(failure, publication.failure_facts(failure, paths, program), paths)
    root = publication._root() / publication.CONTROL_DIRNAME / FOLDER
    for folder in root.glob("*"):
        try:
            old = timezone.now().timestamp() - folder.stat().st_mtime > publication.STAGING_ABANDONED_SECONDS
        except OSError:
            continue
        if old and not RecurringDelivery.objects.filter(folder=folder.name).exclude(kept_bytes=0).exists():
            shutil.rmtree(folder, ignore_errors=True)


def listing(limit=50) -> dict:
    """Refused deliveries, newest first, for Media review."""
    config = MediaAdmissionConfig.load_or_default()
    kept = RecurringDelivery.objects.exclude(kept_bytes=0)
    return {
        "policy": config.get_deliveries_display(), "keep_days": config.keep_days, "keep_megabytes": config.keep_megabytes,
        "used_bytes": sum(kept.values_list("kept_bytes", flat=True)),
        "deliveries": [{
            "id": row.pk, "program": row.program, "segments": [Path(path).name for path in row.paths],
            "at": timezone.localtime(row.finished_at or row.created_at).strftime("%Y-%m-%d %H:%M"), "reason": row.reason,
            "findings": row.evidence, "fresh_copy": row.second_outcome, "not_kept": row.not_kept,
            "keep_until": timezone.localtime(row.keep_until).strftime("%Y-%m-%d") if row.keep_until else "",
            "superseded": timezone.localtime(row.superseded_at).strftime("%Y-%m-%d %H:%M") if row.superseded_at else "",
            "files": [{"number": number, "segment": entry["segment"], "size": entry["size"]}
                      for number, entry in enumerate(row.files) if kept_file(row, number) is not None],
        } for row in RecurringDelivery.objects.filter(state=S.REFUSED).order_by("-created_at")[:limit]]}
