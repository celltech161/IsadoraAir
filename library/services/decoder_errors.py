"""What a failed ffprobe or ffmpeg says about the file, and what it only says about the host (roadmap 2.29 R10-B).

Imports nothing of the application: a service that an update does not restart may load this beside its older modules."""
import errno
import os
import re

#: Errors of the host or the process, whatever the file holds. EIO is not here, because FFmpeg also uses it for a file that
#: ends too early, and neither are EINVAL and EPERM. An unknown text says nothing about the host.
_HOST = tuple(os.strerror(number) for number in (
    errno.ENOMEM, errno.EMFILE, errno.ENFILE, errno.EAGAIN, errno.EACCES, errno.ENOSPC, errno.ENODEV, errno.ESTALE,
    errno.ETIMEDOUT, errno.EINTR, errno.ENOENT))
_AMBIGUOUS = os.strerror(errno.EIO)
#: Who wrote FFmpeg's line: a reader, parser or decoder of the input. Filters, resampler, encoders and outputs are not here.
_INPUT = re.compile(r"\[(in#|ist#|aist#|vist#|dec:|(mp[123]|flac|aac|alac|pcm|wav|aiff|mov|ogg|vorbis|opus|id3|ape|mpegaudio"
                    r"|mjpeg|png|bmp|gif|webp|tiff)[a-z0-9_,]*( |\]))", re.IGNORECASE)


def _lines(stderr):
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, (bytes, bytearray)) else stderr or ""
    return [line.strip() for line in text.splitlines() if line.strip()]


def host_failure(returncode, stderr) -> str:
    """``decoder_killed`` or ``operational`` (library.services.analysis_jobs' codes) if the program, not the file, failed;
    otherwise ``""``."""
    if returncode < 0:
        return "decoder_killed"
    if returncode in (126, 127):                # it could not be started, e.g. a library was missing
        return "operational"
    return "operational" if any(line.rstrip(" ).").endswith(_HOST) for line in _lines(stderr)) else ""


def refuses_input(returncode, stderr) -> bool:
    """The first complaint is about reading or decoding the input. An FFmpeg process that also resamples or writes the
    waveform can fail there instead, which proves nothing about the audio."""
    lines = _lines(stderr)
    return bool(lines and not host_failure(returncode, stderr) and _INPUT.match(lines[0])
                and not any(line.rstrip(" ).").endswith(_AMBIGUOUS) for line in lines))
