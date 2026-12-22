"""PROTOTYPE, not production code (FLAC-F/R10-A).  Read-only integrity inspection of one media file.

Separate answers, never one boolean:
  strict        what today's strict identity says about the file as it is: the decoder's success, nothing more
  completeness  what the structure says about the audio:
                  complete               an independent count of the audio agrees with what is here
                  no_loss_found          nothing is wrong, but nothing in the file states how long it should be
                  incomplete_or_damaged  evidence of missing or broken audio
                  unproven               something could not be identified
                  not_assessed           this format's structure is not parsed
  verification  the method by which the samples are verified: strict_file, strict_audio_range or none
  findings      what is wrong or merely unusual
  repair        whether a staged lossless operation exists

``strict_file`` can go together with ``incomplete_or_damaged``: FFmpeg accepts files that were cut.  The range method
is the *same strict decoder*, shown only the audio's own bytes, and only if every other byte is accounted for and
nothing suggests missing audio.  Nothing is decoded tolerantly to reach an answer.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

_HERE = Path(__file__).resolve()
sys.path[:0] = [str(_HERE.parent), os.environ.get("ISADORAAIR_ROOT") or str(_HERE.parents[min(3, len(_HERE.parents) - 1)])]
from library.services import audio_identity  # noqa: E402
from media_structure import structure  # noqa: E402

SIGNATURES = (b"LYRICSBEGIN", b"APETAGEX", b"TAG", b"ID3", b"3DI")
#: Evidence that audio is missing or broken.
AUDIO_FINDINGS = {"audio_truncated", "audio_damaged", "partial_final_frame", "decoded_length_differs", "frames_missing"}
#: The audio may be whole, but that cannot be shown.
DOUBTS = {"unidentified_bytes", "metadata_between_frames", "more_frames_than_declared", "extra_partial_frame",
          "flac_integrity_failed"}
#: Frames.  The encoder's count may or may not include the frame that carries it; anything beyond that is substantial.
MINOR_FRAMES = 1


def view(fd, s):
    """``(ffmpeg input, descriptors, keep-alive)``: the audio alone, read from the pinned file.  FLAC gets a 42-byte
    header with the file's own STREAMINFO in front of its frames, so no other metadata is parsed."""
    whole = f"/proc/self/fd/{fd}"
    if s.kind == "mpeg":
        return f"subfile,,start,{s.facts['first_frame']},end,{s.facts['frames_end']},,:{whole}", (fd,), None
    head = os.memfd_create("flac-header", os.MFD_CLOEXEC)
    os.write(head, b"fLaC\x80\x00\x00\x22" + os.pread(fd, 34, s.start + 8))
    return (f"concat:/proc/self/fd/{head}|subfile,,start,{s.facts['frames_start']},end,{s.end},,:{whole}",
            (fd, head), head)


def strict(source, fds, rate, timeout=1800, tolerant=False):
    """audio_identity's decode of ``source``: ``(identity or None, first diagnostic, exit status)``."""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *([] if tolerant else ["-xerror"]), "-i", source,
           "-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", "2", "-ar", str(rate), "-c:a", "pcm_s32le", "-f", "s32le",
           "pipe:1"]
    pcm, errors = audio_identity.PCMIdentity(rate), []
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          pass_fds=fds) as process:
        drain = threading.Thread(target=lambda: errors.append(process.stderr.read(65536) or b""), daemon=True)
        drain.start()
        limit = threading.Timer(timeout, process.kill)
        limit.start()
        try:
            for block in iter(lambda: process.stdout.read(audio_identity.CHUNK_BYTES), b""):
                pcm.add(block)
            status = process.wait()
        finally:
            limit.cancel()
        drain.join(5)
    text = b"".join(errors).decode("utf-8", "replace").strip()
    line = text.splitlines()[0][:160] if text else ""
    if (status or text) and not tolerant or not pcm.total:
        return None, line or f"exit {status}", status
    return pcm.finish(), line, status


def flac_test(fd, s, timeout=1800):
    """The native decoder's own check (frame CRCs, length and MD5) of the native stream only."""
    with subprocess.Popen(["flac", "-t", "-s", "-"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE) as process:
        limit = threading.Timer(timeout, process.kill)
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
        text = process.stderr.read().decode("utf-8", "replace").strip()
        status = process.wait()
        limit.cancel()
    return status == 0, text.splitlines()[-1][:160] if text and status else ""


def pictures(fd, s, left=lambda: 60):
    """Each embedded picture of a native FLAC: what an image decoder and FFmpeg make of it."""
    from io import BytesIO
    from mutagen.flac import Picture
    from PIL import Image
    found = []
    for kind, offset, length in s.facts.get("blocks", ()):
        if kind != 6:
            continue
        entry = {"offset": offset}
        try:
            picture = Picture(os.pread(fd, length - 4, offset + 4))
            entry.update(type=picture.type, mime=picture.mime, bytes=len(picture.data))
            with Image.open(BytesIO(picture.data)) as image:
                image.load()
                entry.update(readable=True, format=image.format, size=list(image.size))
        except Exception as exc:  # noqa: BLE001 -- any failure means it cannot be read
            entry.update(readable=False, reason=type(exc).__name__)
        if entry.get("bytes"):
            probe = subprocess.run(["ffprobe", "-v", "error", "-f", "image2pipe", "-i", "pipe:0"], input=picture.data,
                                   capture_output=True, timeout=left())
            entry["ffmpeg_clean"] = not probe.stderr and not probe.returncode
        found.append(entry)
    return found


def _mpeg_findings(fd, s, find):
    facts = s.facts
    declared, present = facts.get("declared_frames"), facts["frames"] - 1
    if declared:
        off = present - declared
        if off < -MINOR_FRAMES:
            find("frames_missing", f"the encoder wrote {declared} frames, {present} are here")
        elif off > MINOR_FRAMES:
            find("more_frames_than_declared", f"the encoder wrote {declared} frames, {present} are here")
        elif off:
            find("frame_count_off_by_one", f"the encoder wrote {declared} frames, {present} are here")
    if facts["partial_frame"]:
        whole = declared and abs(present - declared) <= MINOR_FRAMES and present >= declared
        find("extra_partial_frame" if whole else "partial_final_frame",
             "has {has} of {needs} bytes".format(**facts["partial_frame"]))
    inside = [g for g in facts["gaps"] if g[0] > facts["first_frame"] and g[0] < facts["frames_end"]]
    tags = [g for g in inside if os.pread(fd, 11, g[0]).startswith(SIGNATURES)]
    if tags:                                    # e.g. two whole files joined; how it sounds there is not established
        find("metadata_between_frames", f"{len(tags)} place(s)")
    if len(inside) > len(tags):
        find("audio_damaged", f"frame sequence broken at {len(inside) - len(tags)} place(s)")


def inspect(path, *, timeout=1800):
    """``timeout`` covers the whole inspection, every subprocess included; past it the status is "time_limit"."""
    path, deadline = Path(path), time.monotonic() + timeout
    report = {"file": path.name, "findings": [], "cost": {}}

    def left():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("time limit")
        return seconds

    def find(code, detail=""):
        report["findings"].append({"code": code, "detail": detail})

    def lap(name, began):
        report["cost"][name] = round(time.monotonic() - began, 3)
        left()                                  # a result obtained by killing the decoder is not a result
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        return {**report, "status": "operational_failure", "reason": exc.strerror}
    try:
        witness = audio_identity.stat_source_fd(fd, path)
        if witness is None:
            return {**report, "status": "operational_failure", "reason": "not a regular file"}
        began = time.monotonic()
        s = structure(fd, deadline)
        lap("structure_s", began)
        report["structure"] = {"kind": s.kind, "audio": [s.start, s.end], "regions": s.regions,
                               **{k: v for k, v in s.facts.items() if k not in ("blocks", "atoms")}}
        began = time.monotonic()
        try:
            identity, problem = audio_identity.compute_fd(fd, timeout=left()), ""
        except audio_identity.IdentityUnavailable as exc:
            identity, problem = None, str(exc)
        lap("strict_file_s", began)
        report["strict"] = {"verified": identity is not None, "reason": problem}
        for code, detail in s.problems:
            find(code, detail)
        for name, _offset, length, status in s.regions:
            if status == "unidentified" and not (s.facts.get("partial_frame") and _offset == s.facts["frames_end"]):
                find("unidentified_bytes", f"{length} bytes" + (f", begins like {name}" if name != "unknown" else ""))
            elif status == "bounded":
                find("malformed_metadata_bounded", f"{name}, {length} bytes")
            elif status == "padding":
                find("padding", f"{length} bytes")
        historical = [name for name, _o, _n, status in s.regions if status == "parsed" and (
            s.kind == "flac" or name.startswith(("APE", "Lyrics3")))]
        if historical:
            find("foreign_metadata" if s.kind == "flac" else "valid_historical_metadata", ", ".join(historical))

        basis = []
        if s.kind == "mpeg":
            _mpeg_findings(fd, s, find)
            basis.append("frames follow one another")
            if s.facts.get("declared_frames") == s.facts["frames"] - 1:
                basis.append("encoder's frame count")
        elif s.kind == "flac" and "frames_start" in s.facts:
            began = time.monotonic()
            good, reason = flac_test(fd, s, left())
            lap("flac_test_s", began)
            report["structure"]["native_check"] = good
            if not good:
                find("flac_integrity_failed", reason)
            elif s.facts["total_samples"]:
                basis.append("sample count and frame checksums")
            if not int(s.facts["md5"], 16):
                find("no_streaminfo_md5", "completeness rests on frame checksums and the sample count")
            elif good:
                basis.append("STREAMINFO MD5")
            for picture in pictures(fd, s, left):
                if not picture.get("readable"):
                    find("artwork_unreadable", json.dumps(picture))
                elif picture.get("ffmpeg_clean") is False:
                    find("artwork_defect_readable", json.dumps(picture))
        elif s.kind == "mp4":
            basis.append("container sizes")

        seen = None
        if identity is None and s.kind in ("mpeg", "flac") and s.facts.get("rate"):
            source, fds, keep = view(fd, s)
            began = time.monotonic()
            try:
                seen, line, _status = strict(source, fds, s.facts["rate"], left())
            finally:
                if keep is not None:
                    os.close(keep)
            lap("strict_range_s", began)
            report["range_decodes"] = seen is not None
            if seen is not None:
                report["range_identity"] = {k: seen[k] for k in ("sha256", "sample_rate", "frames")}
            elif not {f["code"] for f in report["findings"]} & (AUDIO_FINDINGS | {"unidentified_bytes"}):
                find("audio_damaged", line)
        elif identity is None:
            find("unsupported_or_ambiguous", problem)
        decoded = seen or identity
        if decoded and s.kind == "flac" and s.facts.get("total_samples") and decoded["frames"] != s.facts["total_samples"]:
            find("decoded_length_differs", f"{decoded['frames']} of {s.facts['total_samples']} samples")

        codes = {f["code"] for f in report["findings"]}
        if codes & AUDIO_FINDINGS:
            completeness = "incomplete_or_damaged"
        elif s.kind == "flac" and "flac_integrity_failed" in codes and decoded is None:
            completeness = "incomplete_or_damaged"
        elif codes & DOUBTS or s.problems and s.kind in ("flac", "mp4") and "flac_structure" in codes:
            completeness = "unproven"
        elif s.kind == "other":
            completeness = "not_assessed"
        elif not decoded:
            completeness = "unproven"
        else:
            completeness = "complete" if len(basis) > 1 or s.kind == "flac" and basis else "no_loss_found"
        report["completeness"] = {"status": completeness, "basis": basis if completeness in (
            "complete", "no_loss_found") else []}
        method = "strict_file" if identity else "none"
        if seen and completeness in ("complete", "no_loss_found"):
            method = "strict_audio_range"
        report["verification"] = {"method": method}
        if identity:
            report["file_identity"] = {k: identity[k] for k in ("sha256", "sample_rate", "frames")}
        operation = None
        if completeness == "complete" and s.kind == "flac" and method != "none":
            operation = ("unwrap_flac" if "foreign_metadata" in codes else
                         "replace_artwork" if "artwork_defect_readable" in codes else None)
        report["repair"] = {"operation": operation, "needed_for_audio": False,
                            "refused": sorted(codes & (AUDIO_FINDINGS | DOUBTS | {"artwork_unreadable"}))}
        if not audio_identity.same_witness(witness, audio_identity.stat_source_fd(fd, path)) or \
                not audio_identity.same_witness(witness, audio_identity.stat_source(path)):
            return {"file": path.name, "status": "source_changed", "findings": [], "cost": report["cost"]}
        report["status"] = "inspected"
        return report
    except (TimeoutError, subprocess.TimeoutExpired):
        return {"file": path.name, "status": "time_limit", "findings": [], "cost": report["cost"]}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"file": path.name, "status": "operational_failure", "reason": type(exc).__name__, "findings": [],
                "cost": report["cost"]}
    finally:
        os.close(fd)


if __name__ == "__main__":
    if not shutil.which("flac"):
        sys.exit("flac is required")
    for name in sys.argv[1:]:
        print(json.dumps(inspect(name), indent=1, default=str))
