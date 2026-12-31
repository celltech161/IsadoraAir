"""What is already known about the audio of the whole Library, as one list (docs/INTEGRITY_EVIDENCE.md).

Two kinds of records exist and stay where they are: the waveform file of each Track, which says which audio it was measured
on and what a FLAC's own checksum and length said, and the integrity check in the database. This module adds none. The
reconciliation scan reads the waveform files once (``collect``) and keeps a short row for each in one file beside its report;
``listing`` puts the database's answers to it.

Nothing here opens an audio file, decodes, starts a check or changes a Track. A Track shown on a page is looked at again
there, so that the page never shows what was true at the last scan only."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections import Counter
from datetime import datetime, timezone as utc
from types import SimpleNamespace

from django.db.models import Q
from django.utils import timezone

from library.models import Track, TrackAnalysisJob, TrackIntegrityCheck
from library.services import (audio_identity, hidden_track_detection, integrity_checks, media_integrity, media_review,
                              native_flac, waveform_cache)

log = logging.getLogger(__name__)

SCHEMA, FILENAME = "isadoraair.integrity_evidence", "integrity-evidence.json"
#: Raise this when the same files could give another row: all waveform files are then read again.
VERSION = 1
#: Reading the waveform files of one scan. What is left is read by the next one.
MAX_SECONDS = 900
#: Looking again at the Tracks with a FLAC discrepancy, for one list of Media review.
LOOK_SECONDS = 1.5
PAGE_SIZE = 25

#: What of a Track decides its row, beside the two files.
FIELDS = ("pk", "duration_seconds", "waveform_path", *hidden_track_detection._VERDICT_COLUMNS)
COLUMNS = ("id", *FIELDS[1:])

FINDING, VERIFICATION, WAVEFORM, CHECK = "Findings", "Verification of the audio", "Waveform file", "Integrity check"
#: code -> (group, label, tone)
CONDITIONS = {
    "damaged": (FINDING, "Audio missing or damaged", "error"),
    "flac_short": (FINDING, "FLAC holds less audio than it states", "error"),
    "flac_checksum": (FINDING, "FLAC checksum does not match", "warn"),
    "flac_long": (FINDING, "FLAC holds more audio than it states", "warn"),
    "flac_earlier": (FINDING, "FLAC discrepancy found earlier, not settled since", "warn"),
    "decode_failed": (FINDING, "Strict decoding failed", "warn"),
    "last_frame": (FINDING, "Last MP3 frame incomplete", "warn"),
    "unproven": (FINDING, "Extent of a problem unknown", "warn"),
    "metadata": (FINDING, "Track details differ from the file", "warn"),
    "verified": (VERIFICATION, "Whole file verified", "ok"),
    "range": (VERIFICATION, "Audio verified, with other data around it", "ok"),
    "unidentified": (VERIFICATION, "Waveform names no verified audio", ""),
    "legacy": (VERIFICATION, "Older waveform, for display only", ""),
    "changed": (VERIFICATION, "File changed since its waveform was made", ""),
    "flac_unchecked": (VERIFICATION, "FLAC checksum not compared yet", ""),
    "stale_markers": (WAVEFORM, "Waveform current, its copy of the cue points older", ""),
    "no_stereo": (WAVEFORM, "Waveform without its picture", ""),
    "missing": (WAVEFORM, "Waveform file missing", "warn"),
    "malformed": (WAVEFORM, "Waveform file unusable", "warn"),
    "inconsistent": (WAVEFORM, "Waveform contradicts the Track", "warn"),
    "not_read": (WAVEFORM, "Waveform not read yet", ""),
    "check_current": (CHECK, "Checked as it is now", "ok"),
    "check_outdated": (CHECK, "Checked, but the file changed since", ""),
    "check_unknown": (CHECK, "Check without an answer", ""),
    "never_checked": (CHECK, "Never checked", ""),
}
CURRENT, STALE, UNKNOWN = "current", "stale", "unknown"
#: Whether anything verified is known about the file as it is now. No statement about the audio.
STANDINGS = {CURRENT: "Current", STALE: "Outdated", UNKNOWN: "Unknown"}
SORTS = {"id": "Track ID", "title": "Title", "artist": "Artist", "category": "Category", "verified": "Verified longest ago",
         "added": "Newest first"}

_STATES = {
    waveform_cache.TRUSTED: ("verified",), waveform_cache.TRUSTED_STALE_MARKERS: ("verified", "stale_markers"),
    waveform_cache.RANGE_VERIFIED: ("range",), waveform_cache.RANGE_VERIFIED_STALE_MARKERS: ("range", "stale_markers"),
    waveform_cache.LEGACY: ("legacy",), waveform_cache.INCOMPLETE: ("no_stereo",),
    waveform_cache.MISSING: ("missing",), waveform_cache.INCONSISTENT: ("inconsistent",),
}
#: What another writer could have been changing while it was read.
_LOOK_AGAIN = {"missing", "malformed", "inconsistent", "changed"}
_KINDS = {"flac": {"flac"}, "mp3": {"mpeg"}, "mp2": {"mpeg"}, "m4a": {"mp4"}, "mp4": {"mp4"}}


# ------------------------------------------------------------------ one Track

def read(track) -> tuple[tuple, object]:
    """``(codes, verdict)`` of one Track's waveform file. Reads that file and the audio file's status."""
    loaded = hidden_track_detection.load_envelope(track.waveform_path)
    verdict = hidden_track_detection._verdict(track, loaded) if loaded.ok else waveform_cache.validate(track)
    if verdict.status == waveform_cache.UNVERIFIED_AUDIO:
        codes = ("changed" if verdict.payload.get("audio_identity") else "unidentified",)
    else:
        codes = _STATES.get(verdict.status, ("malformed",))
    if verdict.incomplete_end:
        codes += ("last_frame",)
    if verdict.measurable and native_flac.is_flac(track):
        table = native_flac.current(track, verdict)
        if table is None or table["checksum"] in (native_flac.NOT_VERIFIED, native_flac.FAILED):
            codes += ("flac_unchecked",)
        codes += _flac_codes(table)                      # each answer for itself: the length counts without the checksum
    return codes, verdict


FLAC = {"flac_checksum": "checksum", "flac_short": "samples", "flac_long": "samples"}


def _flac_codes(table) -> tuple:
    return () if table is None else (("flac_checksum",) if table["checksum"] == native_flac.MISMATCH else ()) + {
        native_flac.SHORTER: ("flac_short",), native_flac.LONGER: ("flac_long",)}.get(table["samples"], ())


def _flac_findings(track, verdict, source, before=()) -> list:
    """``[code, status of the file, its decoded audio]`` of each FLAC discrepancy that counts: those the waveform file names
    now, and those of ``before`` that nothing has settled. One is settled by a later comparison of the same kind that gave an
    answer, or by an analysis that found other audio in the file. An analysis that could not compare, a waveform that is
    gone or a file that merely changed settle nothing."""
    if not native_flac.is_flac(track):
        return []
    table = native_flac.current(track, verdict)
    now = [[code, list(source), table["audio_sha256"][:16]] for code in _flac_codes(table)] if source else []

    def settled(code, audio):
        return table is not None and (table[FLAC[code]] not in (native_flac.NOT_VERIFIED, native_flac.FAILED)
                                      or table["audio_sha256"][:16] != audio)
    return now + [[code, list(seen), audio] for code, seen, audio in before if not settled(code, audio)]


def _provenance(verdict) -> tuple:
    """``(when, by which decoder)`` the audio of the waveform was verified; nothing if it was not."""
    if not verdict.measurable:
        return None, ""
    return verdict.payload["generation"]["started_ns"] // 1_000_000_000, str(verdict.payload["audio_identity"].get("decoder") or "")


def _key(track, source, waveform) -> str:
    """Names everything ``read`` depends on. The same key: the same answer, without reading the file."""
    return hashlib.blake2b(repr((VERSION, media_integrity.INSPECTOR, [getattr(track, name) for name in FIELDS], source, waveform)).encode(),
                           digest_size=9).hexdigest()


def _status(path):
    try:
        info = os.stat(path) if path else None
    except (OSError, ValueError):
        return None
    return info and (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _again(track):
    values = Track.objects.filter(pk=track.pk).values_list(*COLUMNS).first()
    return SimpleNamespace(**dict(zip(FIELDS, values))) if values else None


# ------------------------------------------------------------------ the scan's part

def collect(directory, scan_id, entries, *, max_seconds=MAX_SECONDS, progress=None, everything=False, clock=time.monotonic) -> dict:
    """Bring the rows up to date and store them. ``entries``: ``(Track values, status of its audio file)`` of the scan.
    A row whose Track and two files are unchanged is kept without reading anything (``everything``: read all the same).
    Returns the numbers for the scan's report."""
    began = clock()
    known = {row[0]: row for row in (_load(directory) or {}).get("rows", ())}
    old = {} if everything else known

    def earlier(pk):
        return known[pk][6] if pk in known else ()
    decoders = list((_load(directory) or {}).get("decoders", ())) if old else []
    rows, counts, reads = [], Counter(), Counter()
    waiting = []
    for number, (track, source) in enumerate(entries, 1):
        key = _key(track, source, _status(track.waveform_path))
        kept = old.get(track.pk)
        if kept is not None and kept[1] == key and "not_read" not in kept[2]:
            rows.append(kept)
            reads["reused"] += 1
        else:
            waiting.append((track, source))
        if progress and number % 2000 == 0:
            progress("waveforms", number)
    for number, (track, source) in enumerate(waiting, 1):
        if clock() - began >= max_seconds:
            left = earlier(track.pk)
            rows.append([track.pk, "", ["not_read", *(["flac_earlier"] if left else [])], list(source), None, -1, left])
            reads["not_read"] += 1
            continue
        # The key is taken before reading: what changes meanwhile is read again by the next scan.
        key = _key(track, source, _status(track.waveform_path))
        codes, verdict = read(track)
        if _LOOK_AGAIN.intersection(codes):
            track = _again(track)
            if track is None:                            # deleted since
                continue
            source = _status(track.filepath) or source
            key = _key(track, source, _status(track.waveform_path))
            codes, verdict = read(track)
        when, decoder = _provenance(verdict)
        if decoder and decoder not in decoders:
            decoders.append(decoder)
        flac = _flac_findings(track, verdict, source, earlier(track.pk))
        if len(flac) > len(FLAC.keys() & set(codes)):
            codes += ("flac_earlier",)
        rows.append([track.pk, key, list(codes), list(source), when, decoders.index(decoder) if decoder else -1, flac])
        reads["read"] += 1
        if progress and number % 500 == 0:
            progress("waveforms", reads["reused"] + number)
    rows.sort()
    for row in rows:
        counts.update(row[2])
    from library.services.library_reconciliation import _write_json_atomic
    _write_json_atomic(directory / FILENAME, {
        "schema": SCHEMA, "version": VERSION, "inspector": media_integrity.INSPECTOR, "scan_id": scan_id,
        "scanned_at": timezone.now().isoformat(), "decoders": decoders, "rows": rows})
    return {"tracks": len(rows), "read": reads["read"], "reused": reads["reused"], "not_read": reads["not_read"],
            "max_seconds": max_seconds, "seconds": round(clock() - began, 3), "conditions": dict(counts)}


_CACHE: dict = {}


def _load(directory=None) -> dict | None:
    """The stored rows, parsed once per version of the file; None if there are none that this release can use."""
    from library.services.library_reconciliation import report_dir
    path = (directory or report_dir()) / FILENAME
    try:
        info = path.stat()
        key = (str(path), info.st_ino, info.st_mtime_ns, info.st_size)
        if _CACHE.get("key") != key:
            data = json.loads(path.read_bytes())
            if not isinstance(data, dict) or (data.get("schema"), data.get("version"), data.get("inspector")) != (
                    SCHEMA, VERSION, media_integrity.INSPECTOR):
                return None
            for row in data["rows"]:                     # most rows say one of a few things: one tuple for each of them
                row[2] = _INTERNED.setdefault(tuple(row[2]), tuple(row[2]))
            _CACHE.clear()
            _CACHE.update(key=key, data=data)
        return _CACHE["data"]
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


_INTERNED: dict = {}


def _stored(pk) -> list | None:
    """The row of one Track."""
    data = _load()
    if data is None:
        return None
    if _CACHE.get("numbers") is None:
        _CACHE["numbers"] = {row[0]: row for row in data["rows"]}
    return _CACHE["numbers"].get(pk)


def flac_findings(track, verdict) -> list:
    """The FLAC discrepancies of a Track that count at this moment: ``(code, whether about an earlier file)``."""
    row, source = _stored(track.pk), _status(track.filepath)
    return [(code, source is None or tuple(seen) != source) for code, seen, _audio in _flac_findings(
        track, verdict, source, row[6] if row else ())]


def flac_mismatches() -> list:
    """Tracks with a FLAC discrepancy at the last scan that nothing has settled since, for Media review. The waveform file of
    one is read again if it or the audio file changed since the scan, once for each such change; no audio is read. What the
    time limit leaves out stays listed."""
    data = _load()
    if data is None:
        return []
    listed = {row[0]: row for row in data["rows"] if row[6]}
    settled, seen, deadline = set(), _CACHE.setdefault("settled", {}), time.monotonic() + LOOK_SECONDS
    for values in Track.objects.filter(pk__in=listed).values_list(*COLUMNS) if listed else ():
        if time.monotonic() > deadline:
            break
        track = SimpleNamespace(**dict(zip(FIELDS, values)))
        source, row = _status(track.filepath), listed[track.pk]
        key = _key(track, source, _status(track.waveform_path))
        if key == row[1]:
            continue
        if seen.get(track.pk, ("",))[0] != key:
            seen[track.pk] = key, not _flac_findings(track, read(track)[1], source, row[6])
        if seen[track.pk][1]:
            settled.add(track.pk)
    return [pk for pk in listed if pk not in settled]


# ------------------------------------------------------------------ the database's part

_CHECK = ("track_id", "state", "source", "report__status", "report__completeness", "report__only_last_frame", "report__audio",
          "report__kind", "report__standing", "track__filepath", "track__duration_seconds", "track__sample_rate", "track__format")


def differences(audio, kind, *, duration, rate, format) -> list:
    """What the Track says about its file and the file does not. ``audio``: rate and seconds as decoded, or None."""
    out = []
    if kind and _KINDS.get((format or "").lower(), {kind}) != {kind} and kind not in ("other", "unknown"):
        out.append(f"the Track says {format}, the file is {'MP3' if kind == 'mpeg' else kind.upper()}")
    if isinstance(audio, dict):
        if waveform_cache._duration_mismatch(duration, audio.get("seconds") or 0):
            out.append(f"the Track says {duration:.1f} s, the file holds {audio['seconds']:.1f} s")
        if rate and audio.get("rate") and rate != audio["rate"]:
            out.append(f"the Track says {rate} Hz, the file is {audio['rate']} Hz")
    return out


def _judge(source, path, state, seen, status, completeness, last_frame, audio, kind, standing, duration, rate, format) -> tuple:
    """The codes of one integrity check, for the file with this status (dev, ino, size, mtime, ctime)."""
    now = source and dict(zip(audio_identity.WITNESS_FIELDS, (path, *source)))
    # What was found before and no check has answered since.
    before = tuple({"refused": "decode_failed"}.get(code, code) for code, entry in (standing or {}).items()
                   if audio_identity.same_content_witness(entry["source"], now))
    if state != TrackIntegrityCheck.State.DONE:
        return ("check_unknown", *before)
    same = audio_identity.same_witness(seen, now)
    if status != media_integrity.INSPECTED:
        return ("check_unknown", *before)
    if not same and not audio_identity.same_content_witness(seen, now):
        return ("check_outdated",)
    codes = ("check_current",) if same else ("check_outdated",)     # a renamed file keeps what is wrong with it
    if completeness == media_integrity.INCOMPLETE:
        codes += ("last_frame" if last_frame else "damaged",)
    elif completeness == media_integrity.UNPROVEN:
        codes += ("unproven",)
    if same and differences(audio, kind, duration=duration, rate=rate, format=format):
        codes += ("metadata",)
    return codes


def _refused(state, code, seen, source) -> bool:
    """Whether the last analysis found that the file with this status does not decode."""
    return bool(state == "failed" and code in media_review.REFUSED_CODES and seen and source
                and (seen.get("size"), seen.get("mtime_ns")) == (source[2], source[3]))


def standing_of(codes) -> str:
    if {"verified", "range", "check_current"}.intersection(codes):
        return CURRENT
    return STALE if {"changed", "check_outdated"}.intersection(codes) else UNKNOWN


def _all(data) -> dict:
    """Track -> its codes, from the stored rows and the database as it is now."""
    sources = {row[0]: row[3] for row in data["rows"]}
    codes = {row[0]: row[2] + ("never_checked",) for row in data["rows"]}
    waveform = {row[0]: row[2] for row in data["rows"]}
    for pk, *check in TrackIntegrityCheck.objects.values_list(*_CHECK).iterator(chunk_size=2000):
        if pk in waveform:
            state, seen, status, completeness, last, audio, kind, standing, path, *track = check
            codes[pk] = tuple(dict.fromkeys(waveform[pk] + _judge(sources[pk], path, state, seen, status, completeness, last,
                                                                  audio, kind, standing, *track)))
    for pk, *job in TrackAnalysisJob.objects.filter(state="failed").values_list("track_id", "state", "error_code", "source"):
        if _refused(*job, sources.get(pk)) and "decode_failed" not in codes[pk]:
            codes[pk] += ("decode_failed",)
    return codes


# ------------------------------------------------------------------ the list

def _tracks(category, q):
    rows = Track.objects.all()
    if category:
        rows = rows.filter(category_id=category)
    if q:
        text = Q(title__icontains=q) | Q(artist__name__icontains=q) | Q(filename__icontains=q)
        rows = rows.filter(text | Q(pk=int(q)) if q.isdecimal() and len(q) < 10 else text)
    return rows


def _fits(codes, condition, wanted) -> bool:
    return (not condition or condition in codes) and (not wanted or standing_of(codes) == wanted)


def matching(*, condition="", standing="", category=None, q="") -> list:
    """Every Track that ``listing`` would list for these filters, by number."""
    data = _load()
    codes = _all(data) if data else {}
    return [pk for pk in _tracks(category, q).order_by("pk").values_list("pk", flat=True)
            if pk in codes and _fits(codes[pk], condition, standing)]


def listing(*, condition="", standing="", category=None, q="", sort="id", page=1) -> dict:
    """One page. Four queries and the files of the Tracks on that page, whatever the size of the Library."""
    data = _load()
    if data is None:
        return {"scanned_at": None, "total": 0, "page": 1, "pages": 1, "tracks": [], "conditions": {}, "standings": {},
                "not_in_scan": 0, "listed": 0}
    codes = _all(data)
    when = {row[0]: row[4] or 0 for row in data["rows"]} if sort == "verified" else {}
    order = {"title": ("title", "pk"), "artist": ("artist__name", "title", "pk"), "category": ("category__code", "title", "pk"),
             "added": ("-pk",)}.get(sort, ("pk",))
    everyone = list(_tracks(category, q).order_by(*order).values_list("pk", flat=True))
    known = [pk for pk in everyone if pk in codes]
    # Each number is for the other filter as it stands, so that a choice never leads to an empty page unannounced.
    conditions, standings = Counter(), Counter()
    found = []
    for pk in known:
        if _fits(codes[pk], "", standing):
            conditions.update(codes[pk])
        if _fits(codes[pk], condition, ""):
            standings[standing_of(codes[pk])] += 1
            if _fits(codes[pk], "", standing):
                found.append(pk)
    if sort == "verified":
        found.sort(key=lambda pk: (when[pk] == 0, when[pk], pk))
    pages = max(1, -(-len(found) // PAGE_SIZE))
    page = min(max(1, page), pages)
    shown = found[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    tracks = {t.pk: t for t in Track.objects.filter(pk__in=shown).select_related(
        "artist", "category", "analysis_job", "integrity_check")}
    return {"scanned_at": data["scanned_at"], "total": len(found), "page": page, "pages": pages, "listed": len(known),
            "not_in_scan": len(everyone) - len(known), "conditions": {code: conditions[code] for code in CONDITIONS},
            "standings": {code: standings[code] for code in STANDINGS},
            "tracks": [_row(tracks[pk], codes[pk]) for pk in shown if pk in tracks]}


def _row(track, listed) -> dict:
    """A Track as it is at this moment. ``listed``: its codes in the list, which can be older."""
    codes, verdict = read(track)
    source = _status(track.filepath)
    earlier = [(code, old) for code, old in flac_findings(track, verdict) if code not in codes or old]
    if earlier:
        codes += ("flac_earlier",)
    check, job = getattr(track, "integrity_check", None), getattr(track, "analysis_job", None)
    notes, checked = [], None
    if check is None:
        codes += ("never_checked",)
    else:
        report = check.report
        args = (report.get("audio"), report.get("kind"))
        codes += _judge(source, track.filepath, check.state, check.source, report.get("status"), report.get("completeness"),
                        report.get("only_last_frame"), *args, report.get("standing"), track.duration_seconds, track.sample_rate, track.format)
        if check.state == TrackIntegrityCheck.State.DONE:
            checked = check.finished_at.isoformat()
            problem, answers, found = integrity_checks.describe(report)
            notes += [f"Integrity check: {text}" for text in ([problem] if problem else [
                f"{a['label']}: {a['text']}" for a in answers] + found)]
            if "metadata" in codes:
                notes += [f"Details: {text}." for text in differences(
                    *args, duration=track.duration_seconds, rate=track.sample_rate, format=track.format)]
        else:
            notes.append("An integrity check of this file waits or runs.")
    if job is not None and _refused(job.state, job.error_code, job.source, source):
        codes += ("decode_failed",)
        notes.append(f"Analysis: {job.reason or 'the file does not decode without errors.'}")
    if not verdict.measurable:
        notes.append(f"Waveform: {verdict.reason}. This is no evidence of damaged audio.")
    elif native_flac.is_flac(track):
        table = native_flac.current(track, verdict)
        if table:
            notes += [f"{a['label']}: {a['text']}" for a in native_flac.describe(table)]
    notes += [f"Found earlier, not settled since: {CONDITIONS[code][1]}" + (", in the file as it was then." if old else ".")
              for code, old in earlier]
    codes = tuple(dict.fromkeys(codes))
    when, decoder = _provenance(verdict)
    return {"id": track.pk, "title": track.title, "artist": track.artist.name if track.artist_id else "",
            "category": track.category.code if track.category_id else "", "format": track.format,
            "duration_seconds": track.duration_seconds, "ready2air": track.ready2air, "file_missing": source is None,
            "standing": standing_of(codes), "conditions": [code for code in CONDITIONS if code in codes],
            "changed_since_listed": set(codes) != set(listed), "listed_conditions": [code for code in CONDITIONS if code in listed],
            "verified_at": datetime.fromtimestamp(when, utc.utc).isoformat() if when else None, "decoder": decoder,
            "checked_at": checked, "check_decoder": check.report.get("decoder", "") if checked else "",
            "eligible": _eligible(codes, check), "notes": notes}


def _eligible(codes, check) -> str:
    """What the D4-P analysis can measure of this file, as far as that is known."""
    if "verified" in codes:
        return "the whole file"
    if "last_frame" in codes and ("range" in codes or "check_current" in codes):
        return "all audio before the incomplete last frame"
    if "range" in codes:
        return "the audio, without the data around it"
    if "check_current" not in codes:
        return ""
    return {media_integrity.STRICT_FILE: "the whole file", media_integrity.STRICT_RANGE: "the audio, without the data around it"}.get(
        check.report.get("method"), "nothing: the audio could not be verified")
