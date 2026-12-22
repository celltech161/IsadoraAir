"""PROTOTYPE, not production code (FLAC-F/R10-A).  Read-only integrity inspection of one media file.

Five separate answers, never one boolean:
  strict     what today's strict identity says about the file as it is
  structure  what the container says: where the audio is, which metadata surrounds it
  findings   what is wrong or merely unusual, each with its evidence
  audio      whether the audio itself is proven complete, and by what
  repair     whether a staged lossless operation exists, and whether it is needed at all

The audio proof is the *same strict decoder*, shown only the byte range the format identifies as audio.  Nothing is
decoded tolerantly to reach a verdict, and a range-verified identity is labelled as such, not as "strict".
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
#: Findings that say the audio itself is damaged or missing.
AUDIO_FINDINGS = {"audio_truncated", "audio_damaged", "partial_final_frame", "decoded_length_differs",
                  "flac_integrity_failed"}


class SourceChanged(Exception):
    pass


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


def pictures(fd, s):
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
                                   capture_output=True)
            entry["ffmpeg_clean"] = not probe.stderr and not probe.returncode
        found.append(entry)
    return found


def inspect(path, *, timeout=1800, native_check=True):
    path = Path(path)
    report = {"file": path.name, "findings": [], "cost": {}}

    def find(code, detail="", audio=False):
        report["findings"].append({"code": code, "detail": detail})

    def lap(name, began):
        report["cost"][name] = round(time.monotonic() - began, 3)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        return {**report, "status": "operational_failure", "reason": exc.strerror}
    try:
        witness = audio_identity.stat_source_fd(fd, path)
        if witness is None:
            return {**report, "status": "operational_failure", "reason": "not a regular file"}
        began = time.monotonic()
        s = structure(fd)
        lap("structure_s", began)
        report["structure"] = {"kind": s.kind, "audio": [s.start, s.end], "leading": s.leading, "trailing": s.trailing,
                               **{k: v for k, v in s.facts.items() if k not in ("blocks", "atoms")}}
        began = time.monotonic()
        try:
            identity, problem = audio_identity.compute_fd(fd, timeout=timeout), ""
        except audio_identity.IdentityUnavailable as exc:
            identity, problem = None, str(exc)
        lap("strict_file_s", began)
        report["strict"] = {"verified": identity is not None, "reason": problem}
        for code, detail in s.problems:
            find(code, detail)
        historical = [name for name, _o, _l in s.leading + s.trailing
                      if s.kind == "flac" or name.startswith(("APE", "Lyrics3"))]
        if historical:
            find("foreign_metadata" if s.kind == "flac" else "valid_historical_metadata", ", ".join(historical))
        audio = {"complete": identity is not None, "proof": "strict_file" if identity else "none"}

        if s.kind == "mpeg":
            facts = s.facts
            end, rest = facts["frames_end"], s.end - facts["frames_end"]
            if facts["partial_frame"]:
                find("partial_final_frame", "has {has} of {needs} bytes".format(**facts["partial_frame"]))
            elif rest:
                tail = os.pread(fd, min(rest, 65536), end)
                if not tail.strip(b"\0"):
                    find("padding_after_audio", f"{rest} bytes")
                elif tail.startswith(SIGNATURES):
                    find("unparsed_metadata_after_audio", f"{rest} bytes, begins {tail[:11]!r}")
                else:
                    find("unrecognized_bytes_after_audio", f"{rest} bytes")
            declared = facts.get("declared_frames")
            if declared and declared != facts["frames"] - 1:
                find("frame_count_differs", f"the encoder wrote {declared} frames, {facts['frames'] - 1} are here")
            inside = [g for g in facts["gaps"] if g[0] > facts.get("first_frame", 0) and g[0] < end]
            tags = [g for g in inside if os.pread(fd, 11, g[0]).startswith(SIGNATURES)]
            if tags:                            # e.g. two whole files joined; how it sounds there is not established
                find("metadata_between_frames", f"{len(tags)} place(s), first at byte {tags[0][0]}")
            if len(inside) > len(tags):
                find("audio_damaged", f"frame sequence broken at {len(inside) - len(tags)} place(s)")
        elif s.kind == "flac" and "frames_start" in s.facts:
            if native_check and (identity is None or historical):
                began = time.monotonic()
                good, reason = flac_test(fd, s, timeout)
                lap("flac_test_s", began)
                report["structure"]["native_check"] = good
                if not good:
                    find("flac_integrity_failed", reason)
            if not int(s.facts["md5"], 16):
                find("no_streaminfo_md5", "completeness rests on frame checksums and the sample count")
            for picture in pictures(fd, s):
                if not picture.get("readable"):
                    find("artwork_unreadable", json.dumps(picture))
                elif picture.get("ffmpeg_clean") is False:
                    find("artwork_defect_readable", json.dumps(picture))

        if s.kind in ("mpeg", "flac") and s.facts.get("rate") and (identity is None or historical):
            source, fds, keep = view(fd, s)
            began = time.monotonic()
            seen, line, _status = strict(source, fds, s.facts["rate"], timeout)
            lap("strict_range_s", began)
            if keep is not None:
                os.close(keep)
            if seen is None:
                if not {f["code"] for f in report["findings"]} & AUDIO_FINDINGS:
                    find("audio_damaged", line)
            else:
                if identity and not audio_identity.same_audio(identity, seen):
                    find("range_differs_from_file", f"{identity['frames']} and {seen['frames']} frames")
                if s.kind == "flac" and s.facts["total_samples"] and seen["frames"] != s.facts["total_samples"]:
                    find("decoded_length_differs", f"{seen['frames']} of {s.facts['total_samples']} samples")
                report["range_identity"] = {k: seen[k] for k in ("sha256", "sample_rate", "frames")}
                blocking = {f["code"] for f in report["findings"]} & (
                    AUDIO_FINDINGS | {"unrecognized_bytes_after_audio", "range_differs_from_file"})
                if identity is None and not blocking:
                    audio = {"complete": True, "proof": "strict_audio_range"}
        elif identity is None and s.kind in ("mp4", "other", "unknown"):
            find("unsupported_or_ambiguous", problem)
        codes = {f["code"] for f in report["findings"]}
        if codes & (AUDIO_FINDINGS | {"metadata_between_frames"}):
            audio = {"complete": False, "proof": "none"}
        report["audio"] = audio
        if identity:
            report["file_identity"] = {k: identity[k] for k in ("sha256", "sample_rate", "frames")}
        operation = None
        if audio["complete"] and s.kind == "flac":
            operation = ("unwrap_flac" if "foreign_metadata" in codes else
                         "replace_artwork" if "artwork_defect_readable" in codes else None)
        report["repair"] = {"operation": operation, "needed_for_audio": False,
                            "refused": sorted(codes & (AUDIO_FINDINGS | {"artwork_unreadable"}))}
        if not audio_identity.same_witness(witness, audio_identity.stat_source_fd(fd, path)) or \
                not audio_identity.same_witness(witness, audio_identity.stat_source(path)):
            return {"file": path.name, "status": "source_changed", "findings": []}
        report["status"] = "inspected"
        return report
    except (OSError, subprocess.SubprocessError) as exc:
        return {**report, "status": "operational_failure", "reason": f"{type(exc).__name__}: {exc}"}
    finally:
        os.close(fd)


if __name__ == "__main__":
    if not shutil.which("flac"):
        sys.exit("flac is required")
    for name in sys.argv[1:]:
        print(json.dumps(inspect(name), indent=1, default=str))
