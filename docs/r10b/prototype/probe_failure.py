"""PROTOTYPE (R10-B): tell an ffprobe or ffmpeg that failed from a file that cannot be read.

Today every ffprobe exit status above 0 means "ffprobe could not read the file". The tools end with FFmpeg's own words for
an error; for an operating-system error those are the C library's. Nothing is guessed: an unknown text stays "unreadable"."""
import errno
import os

#: Errors of the host or the process, whatever the file holds. EINVAL, for one, is not here: FFmpeg uses it for contents.
RESOURCE = tuple(os.strerror(number) for number in (
    errno.ENOMEM, errno.EMFILE, errno.ENFILE, errno.EAGAIN, errno.EIO, errno.EACCES, errno.EPERM, errno.ENOSPC,
    errno.ENODEV, errno.ESTALE, errno.ETIMEDOUT, errno.EINTR, errno.ENOENT))


def classify(returncode, stderr) -> str:
    """``""`` (it worked), ``decoder_killed``, ``operational`` or ``unreadable``: analysis_jobs' codes."""
    if returncode == 0:
        return ""
    if returncode < 0:
        return "decoder_killed"
    if returncode in (126, 127):                # found but not runnable, e.g. its libraries could not be loaded
        return "operational"
    text = stderr.decode("utf-8", "replace") if isinstance(stderr, bytes) else stderr
    return "operational" if any(line.rstrip().endswith(RESOURCE) for line in text.splitlines()) else "unreadable"
