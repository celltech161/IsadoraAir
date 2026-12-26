"""Read-only integrity inspection of one media file (roadmap 2.29, FLAC-F and R10-A).

``inspect(path)`` answers separate questions separately; there is no overall boolean:

  status        could the question be answered at all (inspected, source_changed, time_limit, operational_failure)
  strict        what the existing strict identity (``audio_identity``) says about the file: the decoder's success only
  completeness  what the structure says about the audio
                  complete               an independent count of the audio agrees with what is here
                  no_loss_found          nothing is wrong, but nothing in the file states how long it should be
                  incomplete_or_damaged  evidence of missing or broken audio
                  unproven               something could not be identified
                  not_assessed           this format's structure is not parsed
  method        how the decoded samples were verified: strict_file, strict_audio_range or none
  findings      what is wrong or merely unusual, each with an area (audio, metadata, artwork, structure)
  terminal_frame  whether the only defect is an incomplete last MPEG frame
  repair        whether ``media_repair`` has a lossless staged operation for the file

None of them is waveform trust, a successful analysis or readiness to air, and nothing here changes any of those.
``strict_file`` can go together with ``incomplete_or_damaged``: FFmpeg accepts files that were cut.

``strict_audio_range`` is the *same strict decoder* shown only the audio's own bytes.  It is granted only if every
other byte is accounted for and nothing suggests missing or extra audio.  No answer rests on a tolerant decode.

Cost: one strict decode, plus one strict decode of the range if the file was refused or ends in a partial frame, plus
``flac -t`` for a FLAC.  Ordinary analysis, import and publication never call this; ``integrity_checks`` does after an
analysis was given up, or when an operator asks.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path

from library.services import audio_identity
from library.services.media_structure import structure

DEFAULT_TIMEOUT_SECONDS = 1800
#: Raise this when the same bytes could get another answer. Stored with every kept answer and every range analysis.
INSPECTOR = "range/1"

INSPECTED, SOURCE_CHANGED, TIME_LIMIT, OPERATIONAL_FAILURE = (
    "inspected", "source_changed", "time_limit", "operational_failure")
COMPLETE, NO_LOSS_FOUND, INCOMPLETE, UNPROVEN, NOT_ASSESSED = (
    "complete", "no_loss_found", "incomplete_or_damaged", "unproven", "not_assessed")
STRICT_FILE, STRICT_RANGE, NO_METHOD = "strict_file", "strict_audio_range", "none"
#: Not a method of a report: what range_analysis calls the analysis of all whole frames in front of an incomplete last one.
STRICT_RANGE_CUT = "strict_audio_range_incomplete_end"
UNWRAP_FLAC, REPLACE_ARTWORK = "unwrap_flac", "replace_artwork"

#: Every finding and the area it is about.
FINDINGS = {
    "audio_truncated": "audio", "audio_damaged": "audio", "partial_final_frame": "audio", "frames_missing": "audio",
    "decoded_length_differs": "audio", "flac_integrity_failed": "audio", "extra_partial_frame": "audio",
    "more_frames_than_declared": "audio", "frame_count_inconsistent": "audio", "frame_count_off_by_one": "audio", "no_streaminfo_md5": "audio",
    "unidentified_bytes": "structure", "metadata_between_frames": "structure", "flac_structure": "structure",
    "mp4_structure": "structure", "unsupported_or_ambiguous": "structure", "padding": "structure",
    "valid_historical_metadata": "metadata", "foreign_metadata": "metadata", "malformed_metadata_bounded": "metadata",
    "malformed_id3v2": "metadata", "malformed_apev2": "metadata", "malformed_lyrics3": "metadata",
    "artwork_unreadable": "artwork", "artwork_defect_readable": "artwork",
}
#: Evidence that audio is missing or broken.
AUDIO_FINDINGS = {"audio_truncated", "audio_damaged", "partial_final_frame", "decoded_length_differs", "frames_missing"}
#: The audio may be whole, but that cannot be shown.
DOUBTS = {"unidentified_bytes", "metadata_between_frames", "more_frames_than_declared", "extra_partial_frame",
          "flac_integrity_failed", "flac_structure", "frame_count_inconsistent"}
#: What the file states about its length does not fit, and that is no evidence that audio is missing.
LENGTH_DOUBTS = {"more_frames_than_declared", "frame_count_inconsistent"}
#: Frames.  An encoder's count may or may not include the frame that carries it; anything beyond that is substantial.
MINOR_FRAMES = 1
_SIGNATURES = (b"LYRICSBEGIN", b"APETAGEX", b"TAG", b"ID3", b"3DI")
#: What ``audio_identity`` says when its tools, not the file, failed.  The last one is an ffmpeg that ended without
#: a message, e.g. because it was killed.  "ffprobe could not read the file" is about the file unless its code names the
#: host (``decoder_errors``); an ffprobe that fails without saying why still cannot be told from an unreadable file.
_TOOL_FAILURES = ("ffprobe timed out", "ffprobe unavailable", "ffmpeg unavailable", "not an open file")
_SILENT_FAILURE = "the audio does not decode cleanly"


@dataclass
class Report:
    path: str
    status: str = OPERATIONAL_FAILURE
    reason: str = ""                            # why there is no answer; empty if inspected
    kind: str = ""                              # flac / mpeg / mp4 / other / unknown
    strict: dict = field(default_factory=dict)          # {"verified", "reason"}
    completeness: str = ""
    basis: list = field(default_factory=list)
    method: str = NO_METHOD
    identity: dict | None = None                # of the whole file or of the range, according to ``method``
    range_decodes: bool | None = None           # None: not tried
    range_identity: dict | None = None          # of the range that was decoded, whatever that is worth
    findings: list = field(default_factory=list)        # {"code", "area", "detail"}
    regions: list = field(default_factory=list)         # {"name", "offset", "bytes", "status"}
    facts: dict = field(default_factory=dict)
    terminal_frame: dict | None = None          # only if the last MPEG frame is incomplete
    repair: dict = field(default_factory=dict)          # {"operation", "eligible", "blocked_by"}
    witness: dict | None = None
    seconds: dict = field(default_factory=dict)
    audio_range: dict | None = None             # {"offset", "end"}: exactly the bytes given to the range decode

    @property
    def codes(self):
        return {finding["code"] for finding in self.findings}

    def find(self, code, detail=""):
        self.findings.append({"code": code, "area": FINDINGS[code], "detail": detail})

    def as_dict(self):
        return asdict(self)


class ToolFailure(Exception):
    """A program or the host failed; the file has no answer."""


def range_bounds(s) -> tuple[int, int]:
    """Offset and end of the audio's own bytes."""
    return (s.facts["first_frame"], s.facts["frames_end"]) if s.kind == "mpeg" else (s.facts["frames_start"], s.end)


def audio_range(fd, s):
    """``(ffmpeg input, descriptors, descriptor to close)``: the audio alone, read from the open file.  FLAC gets a
    42-byte header with the file's own STREAMINFO in front of its frames, so no other metadata is parsed."""
    begin, end = range_bounds(s)
    part = f"subfile,,start,{begin},end,{end},,:/proc/self/fd/{fd}"
    if s.kind == "mpeg":
        return part, (fd,), None
    head = os.memfd_create("flac-header", os.MFD_CLOEXEC)
    os.write(head, b"fLaC\x80\x00\x00\x22" + os.pread(fd, 34, s.start + 8))
    return f"concat:/proc/self/fd/{head}|{part}", (fd, head), head


def _strict(source, fds, seconds):
    """``audio_identity``'s own probe and decode, of any FFmpeg input: ``(identity or None, reason)``."""
    try:
        return audio_identity._identify(source, fds, time.monotonic() + seconds, seconds), ""
    except audio_identity.IdentityUnavailable as exc:
        reason, code = str(exc), exc.code
    if code in ("operational", "decoder_killed") or reason.startswith(_TOOL_FAILURES) or reason == _SILENT_FAILURE:
        raise ToolFailure(reason)
    return None, re.sub(r" @ 0x[0-9a-f]+", "", reason)     # the same words every time


def native_flac_check(fd, s, seconds):
    """``(passed, message)`` of ``flac -t`` (frame checksums, length and MD5) on the native stream only."""
    with subprocess.Popen(["flac", "-t", "-s", "-"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE) as process:
        limit = threading.Timer(seconds, process.kill)
        limit.start()
        try:
            position = s.start
            while position < s.end:
                block = os.pread(fd, min(1 << 20, s.end - position), position)
                if not block:
                    break
                process.stdin.write(block)
                position += len(block)
            process.stdin.close()
        except BrokenPipeError:
            pass
        finally:
            text = process.stderr.read().decode("utf-8", "replace").strip()
            status = process.wait()
            limit.cancel()
    if status < 0:
        raise ToolFailure("flac was stopped")
    return status == 0, text.splitlines()[-1].strip()[:160] if text and status else ""


def ffmpeg_reads_image(data, seconds):
    """True if FFmpeg reads the picture without a message.  It does not notice every defect."""
    probe = subprocess.run(["ffprobe", "-v", "error", "-f", "image2pipe", "-i", "pipe:0"], input=data,
                           capture_output=True, timeout=seconds)
    return not probe.stderr and not probe.returncode


def _pictures(fd, s, left, report):
    from mutagen.flac import Picture
    from PIL import Image
    for number, (_kind, offset, length) in enumerate([b for b in s.facts["blocks"] if b[0] == 6], 1):
        data = b""
        try:
            picture = Picture(os.pread(fd, length - 4, offset + 4))
            data = picture.data
            with Image.open(BytesIO(data)) as image:
                image.load()
        except Exception as exc:  # noqa: BLE001 -- any failure means it cannot be read
            report.find("artwork_unreadable", f"picture {number}: {len(data)} bytes ({type(exc).__name__})")
            continue
        if not ffmpeg_reads_image(data, left()):
            report.find("artwork_defect_readable", f"picture {number}: type {picture.type}, {len(data)} bytes")


def _mpeg(fd, s, report):
    facts, find = s.facts, report.find
    declared, present = facts.get("declared_frames"), facts["frames"] - 1
    report.basis.append("frames follow one another")
    if declared:
        off, detail = present - declared, f"the encoder wrote {declared} frames, {present} are here"
        if off < -MINOR_FRAMES:
            # The same header may state the bytes, too. If they are all here, its count is wrong and nothing is missing.
            stated, here = facts.get("declared_bytes"), facts["frames_end"] - facts["first_frame"]
            whole = stated and here >= stated - here / facts["frames"]
            find("frame_count_inconsistent" if whole else "frames_missing", detail)
        elif off > MINOR_FRAMES:
            find("more_frames_than_declared", detail)
        elif off:
            find("frame_count_off_by_one", detail)
        else:
            report.basis.append("encoder's frame count")
    partial = facts["partial_frame"]
    if partial:
        every_frame = declared and 0 <= present - declared <= MINOR_FRAMES
        find("extra_partial_frame" if every_frame else "partial_final_frame",
             f"has {partial['has']} of {partial['needs']} bytes")
    inside = [g for g in facts["gaps"] if facts["first_frame"] < g[0] < facts["frames_end"]]
    tags = [g for g in inside if os.pread(fd, 11, g[0]).startswith(_SIGNATURES)]
    if tags:                                    # e.g. two whole files joined; how it sounds there is not established
        find("metadata_between_frames", f"{len(tags)} place(s)")
    if len(inside) > len(tags):
        find("audio_damaged", f"frame sequence broken at {len(inside) - len(tags)} place(s)")


def _terminal_frame(s, report):
    """Is an incomplete last frame the *only* thing wrong?  A fact for a later policy (R10-B): such a file stays
    ``incomplete_or_damaged`` and gets no method from it."""
    partial = s.facts.get("partial_frame") if s.kind == "mpeg" else None
    if not partial:
        return None
    # An off-by-one count is what this defect looks like when the encoder counted the last frame.
    blocked = sorted(report.codes & (AUDIO_FINDINGS | DOUBTS) - {"partial_final_frame"})
    if not report.range_decodes and "audio_damaged" not in blocked:
        blocked.append("preceding_frames_do_not_decode")
    return {"isolated": not blocked, "blocked_by": blocked, "offset": partial["offset"], "present_bytes": partial["has"],
            "expected_bytes": partial["needs"], "whole_frames": s.facts["frames"],
            "declared_frames": s.facts.get("declared_frames"), "samples_per_frame": s.facts["samples"] // s.facts["frames"]}


def _repair(s, report):
    """Eligibility only; ``media_repair`` proves everything again on the stage itself."""
    codes = report.codes
    wanted = [operation for operation, code in ((UNWRAP_FLAC, "foreign_metadata"), (REPLACE_ARTWORK, "artwork_defect_readable"))
              if code in codes] if s.kind == "flac" else []
    if not wanted:
        return {"operation": None, "eligible": False, "blocked_by": []}
    blocked = codes & (AUDIO_FINDINGS | DOUBTS | {"malformed_metadata_bounded"})
    if wanted[0] == REPLACE_ARTWORK:
        blocked |= codes & {"artwork_unreadable"}
    elif len(wanted) == 2:                      # the unwrapped file could not pass the strict decoder
        blocked |= {"artwork_defect_readable"}
    if report.completeness != COMPLETE and not blocked:
        blocked = {"audio_not_proven_complete"}
    return {"operation": wanted[0], "eligible": not blocked, "blocked_by": sorted(blocked)}


def _completeness(s, report, decoded):
    codes = report.codes
    if codes & AUDIO_FINDINGS or "flac_integrity_failed" in codes and not decoded:
        return INCOMPLETE
    if codes & DOUBTS:
        return UNPROVEN
    if s.kind == "other":
        return NOT_ASSESSED
    if not decoded:
        return UNPROVEN
    return COMPLETE if len(report.basis) > 1 or s.kind == "flac" and report.basis else NO_LOSS_FOUND


def _inspect(fd, report, left, refusal=None, measure=None):
    def timed(name, function, *args):
        began = time.monotonic()
        try:
            return function(*args)
        finally:
            report.seconds[name] = round(time.monotonic() - began, 3)
            left()                              # what a killed decoder left behind is not a result

    s = timed("structure", structure, fd, time.monotonic() + left())
    report.kind = s.kind
    report.facts = {k: v for k, v in s.facts.items() if k not in ("blocks", "atoms")}
    report.regions = [{"name": n, "offset": o, "bytes": b, "status": status} for n, o, b, status in s.regions]
    whole, problem = (None, refusal) if refusal else timed("strict_file", _strict, f"/proc/self/fd/{fd}", (fd,), left())
    report.strict = {"verified": whole is not None, "reason": problem}

    for code, detail in s.problems:
        report.find(code, detail)
    for region in report.regions:
        size = f"{region['bytes']} bytes"
        if region["status"] == "unidentified":
            report.find("unidentified_bytes", size + ("" if region["name"] == "unknown" else f", begins like {region['name']}"))
        elif region["status"] == "bounded":
            report.find("malformed_metadata_bounded", f"{region['name']}, {size}")
        elif region["status"] == "padding":
            report.find("padding", size)
    old = [r["name"] for r in report.regions if r["status"] == "parsed" and (
        s.kind == "flac" or r["name"].startswith(("APE", "Lyrics3")))]
    if old:
        report.find("foreign_metadata" if s.kind == "flac" else "valid_historical_metadata", ", ".join(old))

    parsed = s.kind == "mpeg" or s.kind == "flac" and "frames_start" in s.facts
    if s.kind == "mpeg":
        _mpeg(fd, s, report)
    elif parsed:
        good, message = timed("flac_test", native_flac_check, fd, s, left())
        if not good:
            report.find("flac_integrity_failed", message)
        elif s.facts["total_samples"]:
            report.basis.append("sample count and frame checksums")
        if not int(s.facts["md5"], 16):
            report.find("no_streaminfo_md5", "completeness rests on frame checksums and the sample count")
        elif good:
            report.basis.append("STREAMINFO MD5")
        _pictures(fd, s, left, report)
    elif s.kind == "mp4":
        report.basis.append("container sizes")

    ranged = None
    if parsed and s.facts.get("rate") and (whole is None or s.facts.get("partial_frame")):
        source, fds, close = audio_range(fd, s)
        report.audio_range = dict(zip(("offset", "end"), range_bounds(s)))
        try:
            if measure is not None and whole is None:
                ranged, message = timed("strict_range", measure, fd, report.witness, source, fds, left())
            else:
                ranged, message = timed("strict_range", _strict, source, fds, left())
        finally:
            if close is not None:
                os.close(close)
        report.range_decodes, report.range_identity = ranged is not None, ranged
        if ranged is None and not report.codes & (AUDIO_FINDINGS - {"partial_final_frame"} | {"unidentified_bytes"}):
            report.find("audio_damaged", message)
    elif whole is None:
        report.find("unsupported_or_ambiguous", problem)
    decoded = whole or ranged
    total = s.facts.get("total_samples") if s.kind == "flac" else None
    if decoded and total and decoded["frames"] != total:
        report.find("decoded_length_differs", f"{decoded['frames']} of {total} samples")

    report.completeness = _completeness(s, report, decoded)
    if report.completeness not in (COMPLETE, NO_LOSS_FOUND):
        report.basis = []
    if whole:
        report.method, report.identity = STRICT_FILE, whole
    elif ranged and report.completeness in (COMPLETE, NO_LOSS_FOUND):
        report.method, report.identity = STRICT_RANGE, ranged
    report.terminal_frame = _terminal_frame(s, report)
    report.repair = _repair(s, report)


def missing_audio(path, *, timeout=DEFAULT_TIMEOUT_SECONDS) -> Report:
    """For a file that the strict decoder has verified as a whole: does its own structure say that audio is missing? A file
    that ends early can decode without an error. Reads the frame headers, decodes nothing. Only ``AUDIO_FINDINGS`` and
    ``LENGTH_DOUBTS`` are looked for: what else is unusual did not disturb the decoder."""
    report = Report(str(path))
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            s = structure(fd, time.monotonic() + timeout)
            for code, detail in s.problems:
                report.find(code, detail)
            if s.kind == "mpeg":
                _mpeg(fd, s, report)
        finally:
            os.close(fd)
    except Exception as exc:  # noqa: BLE001 -- as inspect()
        report.reason = f"the inspection itself failed ({type(exc).__name__})"
        return report
    report.kind, report.status, report.range_decodes, report.strict = s.kind, INSPECTED, True, {"verified": True, "reason": ""}
    report.findings = [finding for finding in report.findings if finding["code"] in AUDIO_FINDINGS | LENGTH_DOUBTS]
    return report


def inspect(path, *, timeout=DEFAULT_TIMEOUT_SECONDS, witness=None, refusal=None, measure=None) -> Report:
    """Inspect one regular file (a final symlink is not followed).  Never raises for the file's sake.

    ``timeout`` bounds everything, every subprocess included.  Anything but status "inspected" carries no answers.

    The rest is for library.services.range_analysis, which has decoded the file already.  ``witness``: the file that was
    decoded; another one is not inspected.  ``refusal``: why the strict decoder refused all of that file, if it did, so that
    it need not refuse it again.  ``measure(fd, witness, source, fds, seconds)`` makes the strict decode of the audio range
    of a refused file instead of ``_strict``, with the same answers: an identity, or None and a reason, or ToolFailure."""
    path, deadline = Path(path), time.monotonic() + timeout

    def left():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    report = Report(str(path))

    def unanswered(status, reason):
        return Report(str(path), status, reason, seconds=report.seconds)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError) as exc:
        return unanswered(OPERATIONAL_FAILURE, f"cannot be opened: {getattr(exc, 'strerror', None) or exc}")
    try:
        report.witness = audio_identity.stat_source_fd(fd, path)
        if report.witness is None:
            return unanswered(OPERATIONAL_FAILURE, "not a regular file")
        if witness is not None and not audio_identity.same_witness(witness, report.witness):
            return unanswered(SOURCE_CHANGED, "the file changed before the inspection")
        _inspect(fd, report, left, refusal, measure)
        if not all(audio_identity.same_witness(report.witness, now) for now in (
                audio_identity.stat_source_fd(fd, path), audio_identity.stat_source(path))):
            return unanswered(SOURCE_CHANGED, "the file changed during the inspection")
        report.status = INSPECTED
        return report
    except (TimeoutError, subprocess.TimeoutExpired):
        return unanswered(TIME_LIMIT, f"not finished in {round(timeout, 1):g} s")
    except ToolFailure as exc:
        return unanswered(OPERATIONAL_FAILURE, str(exc))
    except OSError as exc:
        name = f"{exc.filename}: " if exc.filename in ("ffmpeg", "ffprobe", "flac") else ""
        return unanswered(OPERATIONAL_FAILURE, name + (exc.strerror or type(exc).__name__))
    except Exception as exc:  # noqa: BLE001 -- one file must not end a category run, nor get a verdict from a fault here
        return unanswered(OPERATIONAL_FAILURE, f"the inspection itself failed ({type(exc).__name__})")
    finally:
        os.close(fd)
