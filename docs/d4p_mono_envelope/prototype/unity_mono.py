"""PROTOTYPE, not product code. Unity-gain mono for D4-P's envelope branch, applied to the r0180 module at run time.

ffmpeg's "-ac 2" writes mono to each channel at 0.7071. "pan" copies it unchanged. Only that one conversion differs: the
number of decodes, the identity branch (which Cue Out also reads) and every non-mono command stay byte for byte as they are."""
from contextlib import contextmanager
from unittest import mock

from library.services import stereo_analysis as sa

PAN = "pan=stereo|c0=c0|c1=c0"
_probe, _command = sa._probe, sa._command


def _probe_marked(source, fd, timeout):
    streams, demuxer = _probe(source, fd, timeout)
    # The fallback decode lets ffmpeg choose the stream, so with several streams all of them must be mono: on a stereo
    # stream this filter would drop the right channel.
    streams[0]["mono"] = all(stream.get("channels") == 1 for stream in streams)
    return streams, demuxer


def command(source, sample_rate, stream, identity_fd=None):
    cmd = _command(source, sample_rate, stream, identity_fd)
    if not stream.get("mono"):
        return cmd
    if identity_fd is None:
        at = cmd.index("-ac")
        return [*cmd[:at], "-af", PAN, *cmd[at + 2:]]
    at = cmd.index("-filter_complex") + 1
    graph = f"[0:{stream['index']}]asplit=2[mono][identity];[mono]{PAN}[stereo]"
    cmd = [*cmd[:at], graph, *cmd[at + 1:]]
    at = cmd.index("-ac")                                   # the first one belongs to the [stereo] output
    return [*cmd[:at], *cmd[at + 2:]]


@contextmanager
def applied():
    with mock.patch.object(sa, "_probe", _probe_marked), mock.patch.object(sa, "_command", command):
        yield
