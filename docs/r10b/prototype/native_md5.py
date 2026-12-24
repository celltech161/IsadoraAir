"""PROTOTYPE (R10-B): FLAC's own MD5 from the decode D4-P already makes.

STREAMINFO holds the MD5 of the unencoded samples: native channels and order, little endian, each sample in as many whole
bytes as its precision needs. D4-P's other two outputs cannot give it: one is resampled 16-bit stereo, and the strict identity
of a mono file is 3 dB lower than the file. So the decoder's output gets a third branch, native in rate, channels and
precision, in the same ffmpeg process; ffmpeg's ``md5`` writer digests it there and prints one line. No second decode."""
import contextlib
import os
import threading

from library.services import stereo_analysis as sa

#: Precisions whose samples ffmpeg can write as FLAC digests them. Others (12 and 20 bits) are shifted by its decoder.
WRITERS = {8: "pcm_s8", 16: "pcm_s16le", 24: "pcm_s24le", 32: "pcm_s32le"}


def command(released, md5_fd, bits):
    """The released single-decode command with a third branch."""
    at = released.index("-filter_complex") + 1
    graph = released[at]
    assert graph.count("asplit=2") == 1
    names = graph.split("asplit=2", 1)[1]
    first = names.index("[", 1)                                 # after the first branch's name
    second = names.index("]", first) + 1
    graph = graph.replace("asplit=2" + names[:second], "asplit=3" + names[:second] + "[native]", 1)
    return [*released[:at], graph, *released[at + 1:], "-map", "[native]", "-vn", "-sn", "-dn",
            "-c:a", WRITERS[bits], "-f", "md5", f"pipe:{md5_fd}"]


@contextlib.contextmanager
def applied(bits):
    """D4-P's single decode also yields the MD5: ``found[0]`` afterwards. For one thread only."""
    found, read_fd, write_fd = [], *os.pipe()
    released_command, popen = sa._command, sa.subprocess.Popen

    def wrapped(source, rate, stream, identity_fd=None):
        built = released_command(source, rate, stream, identity_fd)
        return built if identity_fd is None else command(built, write_fd, bits)

    class Tools:
        def __getattr__(self, name):
            return getattr(saved, name)

        def Popen(self, cmd, **kwargs):
            kwargs["pass_fds"] = (*kwargs.get("pass_fds", ()), write_fd)
            return popen(cmd, **kwargs)
    saved = sa.subprocess
    sa._command, sa.subprocess = wrapped, Tools()

    def read():                                 # a refused first decode may have written a line, too: the last one counts
        with os.fdopen(read_fd) as pipe:
            found.append((pipe.read().split() or [""])[-1].removeprefix("MD5="))
    reader = threading.Thread(target=read)
    reader.start()
    try:
        yield found
    finally:
        sa._command, sa.subprocess = released_command, saved
        os.close(write_fd)
        reader.join(5)
