"""Cut one FLAC into two parts, sample for sample (docs/TRACK_SPLITTING.md).

The source is decoded once, by the station's ffmpeg, to PCM of its own rate, channels and sample size. The bytes of the two
selected ranges go unchanged into two new FLAC encoders: nothing is resampled, mixed, faded or scaled. Each part is then
decoded again and compared with the range it was cut from. Nothing here knows about Tracks, and the source is only read."""
from __future__ import annotations

import hashlib
import subprocess
import tempfile
import threading
import time
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from mutagen.flac import FLAC

#: Bits per sample -> (ffmpeg's raw format, bytes per sample, what the FLAC encoder needs to keep that size).
FORMATS = {16: ("s16le", 2, ["-sample_fmt", "s16"]),
           24: ("s24le", 3, ["-sample_fmt", "s32", "-bits_per_raw_sample", "24"])}
TIMEOUT_SECONDS = 1800
BLOCK = 1 << 20


class Unusable(Exception):
    """This file cannot be split as asked; the text is for the operator."""


def sample_of(seconds, rate) -> int:
    """The first sample at or after a time: the time is taken as written (decimal) and rounded to the nearest sample,
    halves upwards. A boundary ``n`` ends a part before sample ``n`` and starts a part with it."""
    return int((Decimal(str(seconds)) * rate).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def streaminfo(path) -> dict:
    """What the file states about itself."""
    try:
        info = FLAC(str(path)).info
    except Exception as exc:  # noqa: BLE001 -- mutagen raises what it likes for a damaged file
        raise Unusable(f"It cannot be read as FLAC ({type(exc).__name__}).") from exc
    return {"sample_rate": info.sample_rate, "channels": info.channels, "bits": info.bits_per_sample,
            "total_samples": info.total_samples, "md5": info.md5_signature}


def supported(info) -> str:
    """Why a FLAC of these properties is not split, or an empty string."""
    if info["bits"] not in FORMATS:
        return f"Only 16-bit and 24-bit FLAC can be split; this file has {info['bits']} bits."
    if info["channels"] not in (1, 2):
        return f"Only mono and stereo FLAC can be split; this file has {info['channels']} channels."
    return ""


class _Process:
    """An ffmpeg whose messages are kept: any message is a failure, as in every strict decode here.

    A read from it or a write to it that waits cannot look at the clock, so it is stopped at the deadline whatever it is
    doing, as the identity decoder is (``audio_identity``): the wait then ends at once."""

    def __init__(self, args, deadline, **pipes):
        self.deadline, self.log, self.expired = deadline, tempfile.TemporaryFile(), threading.Event()
        try:
            self.process = subprocess.Popen(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *args],
                                            stderr=self.log, **pipes)
        except OSError as exc:
            self.log.close()
            raise Unusable(f"ffmpeg could not be started ({exc.strerror}).") from exc
        self.watchdog = threading.Timer(max(deadline - time.monotonic(), 0), self._expire)
        self.watchdog.daemon = True
        self.watchdog.start()

    def _expire(self) -> None:
        self.expired.set()
        self.process.kill()

    def left(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or self.expired.is_set():
            raise Unusable("Splitting took too long and was stopped.")
        return remaining

    def finish(self, what) -> None:
        try:
            code = self.process.wait(timeout=self.left())
        except subprocess.TimeoutExpired as exc:
            raise Unusable("Splitting took too long and was stopped.") from exc
        self.left()                                      # stopped at the deadline: that, not its exit code, is the reason
        self.log.seek(0)
        said = self.log.read(2000).decode("utf-8", "replace").strip()
        if code or said:
            raise Unusable(f"{what}: {said.splitlines()[0][:200] if said else f'ffmpeg ended with {code}'}")

    def close(self) -> None:
        self.watchdog.cancel()
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        for pipe in (self.process.stdin, self.process.stdout):
            if pipe is not None and not pipe.closed:
                try:
                    pipe.close()
                except OSError:
                    pass
        self.log.close()


def _decoder(path, fmt, deadline) -> _Process:
    return _Process(["-xerror", "-i", f"file:{path}", "-map", "0:a:0", "-vn", "-sn", "-dn", "-c:a", f"pcm_{fmt}",
                     "-f", fmt, "pipe:1"], deadline, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)


def _encoder(path, info, deadline) -> _Process:
    fmt, _width, keep = FORMATS[info["bits"]]
    return _Process(["-f", fmt, "-ar", str(info["sample_rate"]), "-ac", str(info["channels"]), "-i", "pipe:0",
                     "-map_metadata", "-1", "-c:a", "flac", *keep, "-f", "flac", "-n", f"file:{path}"],
                    deadline, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)


def _decoded(path, info, deadline) -> tuple[int, str]:
    """(samples, SHA-256 of the PCM) of a FLAC in its own format."""
    fmt, width, _keep = FORMATS[info["bits"]]
    digest, size = hashlib.sha256(), 0
    decoder = _decoder(path, fmt, deadline)
    try:
        while block := decoder.process.stdout.read(BLOCK):
            digest.update(block)
            size += len(block)
            decoder.left()
        decoder.finish("A new part does not decode")
    finally:
        decoder.close()
    return size // (width * info["channels"]), digest.hexdigest()


def split(source, end_a: int, start_b: int, target_a, target_b, *, timeout=None) -> dict:
    """Write samples ``[0, end_a)`` of ``source`` to ``target_a`` and ``[start_b, end)`` to ``target_b``, both new files.

    Refuses a source that does not decode completely, or whose audio disagrees with the length or checksum it states, and
    any part that does not decode to exactly the bytes of its range."""
    info = streaminfo(source)
    if reason := supported(info):
        raise Unusable(reason)
    total = info["total_samples"]
    if not 0 < end_a <= start_b:
        raise Unusable("The first part must end after the start, and the second must not begin before the first ends.")
    if total and start_b >= total:
        raise Unusable("The second part would begin at or after the end of the file.")
    fmt, width, _keep = FORMATS[info["bits"]]
    frame = width * info["channels"]
    ranges = ((0, end_a * frame), (start_b * frame, None))
    whole, hashes, sums = hashlib.md5(usedforsecurity=False), [hashlib.sha256(), hashlib.sha256()], \
        [hashlib.md5(usedforsecurity=False), hashlib.md5(usedforsecurity=False)]
    written, position = [0, 0], 0
    deadline = time.monotonic() + (TIMEOUT_SECONDS if timeout is None else timeout)
    processes = []
    try:
        decoder = _decoder(source, fmt, deadline)
        processes.append(decoder)
        encoders = []
        for target in (target_a, target_b):
            encoders.append(_encoder(target, info, deadline))
            processes.append(encoders[-1])
        while block := decoder.process.stdout.read(BLOCK):
            whole.update(block)
            view = memoryview(block)
            for number, (first, last) in enumerate(ranges):
                begin = max(first - position, 0)
                end = len(block) if last is None else min(last - position, len(block))
                if begin < end:
                    piece = view[begin:end]
                    hashes[number].update(piece)
                    sums[number].update(piece)
                    written[number] += end - begin
                    try:
                        encoders[number].process.stdin.write(piece)
                    except OSError:
                        encoders[number].finish("A new part could not be written")
                        raise Unusable("A new part could not be written.")
            position += len(block)
            decoder.left()
        decoder.finish("The file does not decode without errors")
        for encoder in encoders:
            try:
                encoder.process.stdin.close()
            except OSError:
                pass
            encoder.finish("A new part could not be written")
    finally:
        for process in processes:
            process.close()
    samples = position // frame
    if position % frame or total and samples != total:
        raise Unusable(f"The file holds {samples} samples but states {total}. Repair or replace it before splitting it.")
    if info["md5"] and int.from_bytes(whole.digest(), "big") != info["md5"]:
        raise Unusable("The audio disagrees with the checksum stored in the file. Repair or replace it before splitting it.")
    if not written[0] or not written[1]:
        raise Unusable("Both parts must hold audio; check the two boundaries against the length of the recording.")
    parts = []
    for number, target in enumerate((target_a, target_b)):
        expected = written[number] // frame
        made = streaminfo(target)
        if any(made[name] != info[name] for name in ("sample_rate", "channels", "bits")) \
                or made["total_samples"] != expected or made["md5"] != int.from_bytes(sums[number].digest(), "big") \
                or _decoded(target, info, deadline) != (expected, hashes[number].hexdigest()):
            raise Unusable("A new part does not hold exactly the audio of its range. Nothing was changed.")
        parts.append({"samples": expected, "first_sample": 0 if number == 0 else start_b,
                      "pcm_sha256": hashes[number].hexdigest(), "size": Path(target).stat().st_size})
    return {"sample_rate": info["sample_rate"], "channels": info["channels"], "bits": info["bits"],
            "source_samples": samples, "source_checksum": "verified" if info["md5"] else "none stored", "parts": parts}
