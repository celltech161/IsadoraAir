"""D4-P's qualified single-source fan-out and stereo M2 numerical analysis."""

from contextlib import ExitStack
from dataclasses import dataclass
import json
import math
import os
import selectors
import subprocess
import time

from library.services import audio_identity, cue_out, decoder_errors, native_flac

ENVELOPE_METHOD = "stereo_m2_v1"
SCRATCH_BYTES = 4 << 20
PCM_BLOCK_BYTES = 256 << 10
STEREO_FRAME_BYTES = 4
DB_FLOOR = -120.0

#: ffmpeg's "-ac 2" writes mono to both channels 3.01 dB lower than it is, and than it is played. This copies it unchanged.
MONO_TO_STEREO = "pan=stereo|c0=c0|c1=c0"
#: The mark of an envelope measured that way, in the tail table: every caller stores that table whole, and releases before
#: this one read a cache with it. They would refuse a new ENVELOPE_METHOD.
ENVELOPE_GAIN, UNITY = "envelope_gain", "unity"

#: Shorter audio gets a shorter window, so that its waveform and cue points are finer: (below this many seconds, window).
#: Only with the settings D4-P is qualified for; a station that has chosen others gets exactly those.
DEFAULT_SETTINGS = (4410, 0.05)
SHORT_WINDOWS = ((20, 0.01), (50, 0.02))


def effective_window(rate, window_seconds, duration) -> float:
    """The RMS window D4-P uses for audio of ``duration`` seconds: the one rule, for analysis and for every comparison.
    ``duration`` is the exact length of the decoded audio (its strict identity), never a tag or a database value."""
    if (rate, window_seconds) == DEFAULT_SETTINGS:
        for below, window in SHORT_WINDOWS:
            if duration < below:
                return window
    return window_seconds


def audio_seconds(identity) -> float:
    return identity["frames"] / identity["sample_rate"]


def threshold_shift(payload) -> float:
    """What to add to a threshold before comparing it with this cache's envelope: -3.01 dB if the envelope is known to be
    D4-P's attenuated one of a mono source, from before ``MONO_TO_STEREO``; otherwise 0, also when that cannot be known.

    Close, but not a new analysis: the attenuated samples were rounded to 16 bits, and a source over full scale was not
    clipped, so a level within a few hundredths of a dB of the threshold can fall on its other side."""
    tail = payload.get("tail")
    if (payload.get("analysis") or {}).get("envelope_method") != ENVELOPE_METHOD \
            or not cue_out.usable(tail, payload.get("audio_identity")) or tail.get("unsupported") \
            or tail.get("source_channels") != 1 or ENVELOPE_GAIN in tail:
        return 0.0
    return 20 * math.log10(cue_out.MONO_GAIN)


@dataclass
class Result:
    times: list[float]
    envelope_db: list[float]
    samples_left: list[int]
    samples_right: list[int]
    identity: dict
    stereo_frames: int
    strategy: str
    window_seconds: float                # the window used, which effective_window chose
    tail: dict | None = None             # library.services.cue_out's table of the final silence
    native_flac: dict | None = None      # library.services.native_flac's findings, for a native FLAC; report only


class AnalysisFailed(Exception):
    """A complete and verified analysis could not be produced. ``code``: see library.services.analysis_jobs.
    ``refuses_file``: the strict decoder itself refused the file's contents. Otherwise that is not established: the
    probe, or the branch that measures the waveform, may have failed on a file whose audio decodes."""

    def __init__(self, message="", code="undecodable", refuses_file=False):
        super().__init__(message)
        self.code, self.refuses_file = code, refuses_file


#: Codes that are about the file's contents, as far as they are known.
CONTENT_CODES = {"undecodable", "unreadable", "no_audio"}


def _code(exc):
    if isinstance(exc, audio_identity.IdentityUnavailable):
        return exc.code
    if isinstance(exc, subprocess.TimeoutExpired):
        return "time_limit"
    if isinstance(exc, (ImportError, OSError, MemoryError, subprocess.SubprocessError)):
        return "operational"
    return "unreadable"


def _level(power, width):
    # Keep the floating-point finish and scale order of qualified D4-P.
    rms = math.sqrt((power / (32768.0 ** 2)) / width)
    return 20 * math.log10(rms) if rms else DB_FLOOR


def _wave(left, right, target):
    count = len(left)
    channels = [[10.0 ** (db / 20.0) if db > DB_FLOOR else 0.0 for db in side] for side in (left, right)]
    shared = max(max(side) for side in channels)
    step = count / float(target) if count > target else 1.0
    output = []
    for side in channels:
        values = []
        for point in range(min(count, target)):
            start, stop = int(point * step), int((point + 1) * step)
            peak = max(side[start:min(count, max(start + 1, stop))])
            values.append(int(round(peak / shared * 255.0)) if shared else 0)
        output.append(values)
    return tuple(output)


class _StereoWindows:
    """Accumulate complete windows with bounded PCM and int32 scratch storage."""

    def __init__(self, rate, seconds, target, *, adaptive=True):
        # Loaded only when audio is analyzed. A broken install fails the analysis, not the application.
        import numpy

        self.numpy = numpy
        self.rate = rate
        self.seconds = seconds
        self.target = target
        self.width = max(1, int(rate * seconds))
        if self.width > SCRATCH_BYTES // 8 or target < 1:
            raise AnalysisFailed("unsupported analysis window or waveform size", "unsupported_settings")
        self.window_bytes = self.width * STEREO_FRAME_BYTES
        batch = min(max(1, PCM_BLOCK_BYTES // self.window_bytes), SCRATCH_BYTES // (8 * self.width))
        self.scratch = numpy.empty((batch, self.width, 2), dtype=numpy.int32)
        self.total = numpy.empty((batch, 2), dtype=numpy.int64)
        self.block_bytes = batch * self.window_bytes
        self.pending = bytearray()
        self.left, self.right, self.m2 = [], [], []
        self.pcm_bytes = 0
        # The length is known only at the end. Until the audio is too long for a shorter window its PCM is kept (under
        # 1 MB), to be measured again without another decode. Longer audio takes the same path as ever.
        self.kept = bytearray() if adaptive and (rate, seconds) == DEFAULT_SETTINGS else None
        self.keep_bytes = (SHORT_WINDOWS[-1][0] + 1) * rate * STEREO_FRAME_BYTES

    def add(self, data):
        self.pcm_bytes += len(data)
        if self.kept is not None:
            if self.pcm_bytes <= self.keep_bytes:
                self.kept.extend(data)
            else:
                self.kept = None
        self.pending.extend(data)
        while len(self.pending) >= self.block_bytes:
            self._reduce(len(self.scratch))

    def _reduce(self, windows):
        length = windows * self.window_bytes
        samples = self.numpy.frombuffer(self.pending, dtype="<i2", count=windows * self.width * 2)
        samples = samples.reshape(windows, self.width, 2)
        block = self.scratch[:windows]
        # int32 can square -32768 without overflowing. Sum in int64.
        self.numpy.multiply(samples, samples, out=block, dtype=self.numpy.int32)
        self.numpy.sum(block, axis=1, dtype=self.numpy.int64, out=self.total[:windows])
        del samples
        del self.pending[:length]
        for left, right in self.total[:windows].tolist():
            self.left.append(_level(left, self.width))
            self.right.append(_level(right, self.width))
            self.m2.append(_level((left + right) / 2, self.width))

    def finish(self, identity, strategy):
        if not self.pcm_bytes or self.pcm_bytes % STEREO_FRAME_BYTES:
            raise AnalysisFailed("stereo branch is empty or ends with a partial frame", "no_audio")
        windows = len(self.pending) // self.window_bytes
        if windows:
            self._reduce(windows)
        if not self.m2:
            raise AnalysisFailed("no complete analysis window", "no_audio")
        if self.kept is not None:
            window = effective_window(self.rate, self.seconds, audio_seconds(identity))
            if window != self.seconds:
                shorter = _StereoWindows(self.rate, window, self.target, adaptive=False)
                shorter.add(self.kept)
                return shorter.finish(identity, strategy)
        times = [(index * self.width + self.width / 2.0) / float(self.rate) for index in range(len(self.m2))]
        left, right = _wave(self.left, self.right, self.target)
        return Result(times, self.m2, left, right, identity, self.pcm_bytes // STEREO_FRAME_BYTES, strategy,
                      self.seconds)


class _WatchedIdentity(audio_identity.PCMIdentity):
    """The strict identity, unchanged, of PCM that ``observe`` sees too."""

    def __init__(self, rate, observe):
        super().__init__(rate)
        self.observe = observe

    def add(self, chunk):
        super().add(chunk)
        self.observe(chunk)


def _probe(source, fds, timeout):
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
         "stream=index,codec_name,channels,sample_rate,channel_layout:format=format_name", "-of", "json", source],
        stdin=subprocess.DEVNULL, capture_output=True, pass_fds=tuple(fds),
        timeout=min(audio_identity.PROBE_TIMEOUT_SECONDS, timeout),
    )
    if probe.returncode or probe.stderr:
        # The strict identity's own probe refuses a file for the exit status only, not for a message.
        host = decoder_errors.host_failure(probe.returncode, probe.stderr)
        raise AnalysisFailed("ffprobe could not read the audio streams cleanly", host or "unreadable",
                             refuses_file=bool(probe.returncode) and not host)
    metadata = json.loads(probe.stdout)
    streams = metadata["streams"]
    if not streams or int(streams[0]["sample_rate"]) <= 0:
        raise AnalysisFailed("no audio stream with a valid native rate", "no_audio")
    return streams, metadata["format"]["format_name"]


def _strategy(streams, demuxer, analysis_rate):
    # Legacy stereo auto-mapping may choose a different audio stream from
    # strict identity. Artwork alone does not interfere with either selection.
    if len(streams) != 1:
        return "multiple-audio-streams"
    if analysis_rate != 4410:
        return "unqualified-analysis-rate"
    stream = streams[0]
    codec, channels = stream["codec_name"], stream["channels"]
    layout = stream.get("channel_layout")
    rate = int(stream["sample_rate"])
    if codec == demuxer == "flac" and (channels, layout) in ((1, "mono"), (2, "stereo")) and rate in (
            22050, 32000, 44100, 48000, 88200, 96000, 192000):
        return "single"
    if demuxer == "mp3" and codec in {"mp3", "mp2"} and (channels, layout, rate) == (2, "stereo", 44100):
        return "single"
    return "unqualified-codec-rate-or-layout"


def _command(source, sample_rate, stream, identity_fd=None, samples_fd=None):
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    mono = stream.get("mono")
    if identity_fd is None:
        # Preserve auto-selection and conversion from the established stereo pass.
        return [*cmd, "-i", source, *(("-af", MONO_TO_STEREO) if mono else ()), "-ac", "2", "-ar", str(sample_rate),
                "-f", "s16le", "pipe:1"]
    # The decoder's own samples once more, for a mono FLAC's checksum: nothing that the identity's output does not use too.
    extra = () if samples_fd is None else (
        "-map", "[samples]", "-vn", "-sn", "-dn", "-c:a", "pcm_s32le", "-f", audio_identity.SAMPLE_FORMAT, f"pipe:{samples_fd}")
    return [*cmd, "-xerror", "-i", source, "-filter_complex",
            f"[0:{stream['index']}]asplit={3 if extra else 2}" + ("[samples]" if extra else "") + (
                f"[mono][identity];[mono]{MONO_TO_STEREO}[stereo]" if mono else "[stereo][identity]"),
            "-map", "[stereo]", "-vn", "-sn", "-dn", "-ac", "2", "-ar", str(sample_rate),
            "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
            "-map", "[identity]", "-vn", "-sn", "-dn", "-ac", str(audio_identity.CHANNELS),
            "-ar", str(stream["sample_rate"]), "-c:a", "pcm_s32le", "-f", audio_identity.SAMPLE_FORMAT,
            f"pipe:{identity_fd}", *extra]


def _decode(source, fds, sample_rate, stream, windows, deadline, native=None, samples=None):
    """``native`` gets the identity's PCM and ``samples``, if given too, the decoder's own; without them only the waveform.
    ``samples`` is optional: without a pipe for it, this is the decode without it."""
    errors = bytearray()

    def retain_error(block):
        available = 4096 - len(errors)
        if available:
            errors.extend(block[:available])

    with ExitStack() as resources:
        pipes = resources.enter_context(selectors.DefaultSelector())
        write_ends = resources.enter_context(ExitStack())
        outputs = []
        for receiver in (native, samples):
            if receiver is not None:
                try:
                    read_fd, write_fd = os.pipe()
                except OSError as exc:
                    if receiver is not samples:
                        raise
                    samples.give_up(exc)
                    continue
                resources.callback(os.close, read_fd)
                write_ends.callback(os.close, write_fd)
                outputs.append(write_fd)
                pipes.register(read_fd, selectors.EVENT_READ, receiver.add)
        with subprocess.Popen(
                _command(source, sample_rate, stream, *outputs), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(*fds, *outputs)) as process:
            try:
                write_ends.close()
                pipes.register(process.stdout, selectors.EVENT_READ, windows.add)
                pipes.register(process.stderr, selectors.EVENT_READ, retain_error)
                while pipes.get_map():
                    ready = pipes.select(audio_identity._remaining(deadline, "draining audio"))
                    for key, _ in ready:
                        block = os.read(key.fd, PCM_BLOCK_BYTES)
                        if block:
                            key.data(block)
                        else:
                            pipes.unregister(key.fileobj)
                status = process.wait(timeout=audio_identity._remaining(deadline, "finishing decoding"))
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
    if status or errors:
        lines = errors.decode("utf-8", "replace").strip().splitlines()
        detail = f": {lines[0][:200]}" if lines else ""
        raise AnalysisFailed(f"ffmpeg did not decode both outputs cleanly{detail}",
                             decoder_errors.host_failure(status, errors) or "undecodable",
                             refuses_file=native is not None and decoder_errors.refuses_input(status, errors))


def _output_may_have_failed(exc) -> bool:
    """Whether a decode that also wrote the optional samples may have failed for them. Not if the decoder refused the file,
    and not if it was killed or the time ran out: the decode without them would end the same way, or has no time left."""
    if isinstance(exc, AnalysisFailed):
        return not exc.refuses_file and exc.code != "decoder_killed"
    return isinstance(exc, (OSError, MemoryError, subprocess.SubprocessError)) and _code(exc) != "time_limit"


def analyze(path, witness, rate, window_seconds, target, *, timeout=audio_identity.DEFAULT_TIMEOUT_SECONDS):
    """Read one pinned regular file throughout. Never retry a failed combined decode, except once without the optional
    output for a mono FLAC's checksum: that is the established command, and what it says about the file is final."""
    deadline = time.monotonic() + timeout

    def run():
        windows = _StereoWindows(rate, window_seconds, target)
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            return _measure(fd, path, witness, windows, deadline)
        finally:
            os.close(fd)
    return _failing_as_analysis(run)


def analyze_range(fd, path, witness, source, fds, rate, window_seconds, target, *, timeout):
    """The same analysis of part of the regular file open as ``fd``: ``source`` is the FFmpeg input that names exactly
    that part of it, ``fds`` the descriptors it needs. Only for library.services.range_analysis: what the result is worth
    depends on the rest of the file, which nobody has looked at here."""
    deadline = time.monotonic() + timeout
    return _failing_as_analysis(lambda: _measure(
        fd, path, witness, _StereoWindows(rate, window_seconds, target), deadline, part=(source, fds)))


def _failing_as_analysis(run):
    try:
        return run()
    except AnalysisFailed:
        raise
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            ArithmeticError, MemoryError, subprocess.SubprocessError, audio_identity.IdentityUnavailable) as exc:
        code = _code(exc)
        refused = isinstance(exc, audio_identity.IdentityUnavailable) and code in CONTENT_CODES \
            and str(exc) != "the audio does not decode cleanly"      # without a reason: ffmpeg just ended
        raise AnalysisFailed(f"{type(exc).__name__}: {exc}", code, refuses_file=refused) from exc


def _measure(fd, path, witness, windows, deadline, part=None):
    rate = windows.rate
    if not audio_identity.same_witness(witness, audio_identity.stat_source_fd(fd, path)):
        raise AnalysisFailed("source changed before decoding", "source_changed")
    source, fds = part or (f"/proc/self/fd/{fd}", (fd,))
    streams, demuxer = _probe(source, fds, audio_identity._remaining(deadline, "probing"))
    if part and len(streams) != 1:
        raise AnalysisFailed("a part of a file with several audio streams is not analyzed", "unsupported_settings")
    strategy = _strategy(streams, demuxer, rate)
    # With several streams ffmpeg chooses the fallback's one itself, and the filter would drop a right channel.
    stream = {**streams[0], "mono": all(each.get("channels") == 1 for each in streams)}
    native_rate = int(stream["sample_rate"])
    tail = cue_out.TailScan(native_rate, stream.get("channels"), len(streams))
    flac = None
    if stream["codec_name"] == demuxer == "flac":
        flac = native_flac.Check(fd, stream, strategy == "single")
    if strategy == "single":
        def decode(windows, tail):
            own_output = flac is not None and flac.wants_output

            def observe(chunk):
                tail.add(chunk)
                if flac is not None and not own_output:
                    flac.add(chunk)              # stereo: the identity's PCM is the file's own
            native = _WatchedIdentity(native_rate, observe)
            _decode(source, fds, rate, stream, windows, deadline, native, **({"samples": flac} if own_output else {}))
            return native
        try:
            native = decode(windows, tail)
        except Exception as exc:
            if flac is None or not flac.wants_output or not _output_may_have_failed(exc):
                raise
            flac.give_up(exc)
            audio_identity._remaining(deadline, "decoding without the FLAC checksum")
            if not audio_identity.same_witness(witness, audio_identity.stat_source_fd(fd, path)):
                raise AnalysisFailed("source changed during decoding", "source_changed") from exc
            # Nothing measured so far is kept.
            windows = _StereoWindows(rate, windows.seconds, windows.target)
            tail = cue_out.TailScan(native_rate, stream.get("channels"), len(streams))
            native = decode(windows, tail)
        identity = native.finish()
    else:
        left = audio_identity._remaining(deadline, "identifying audio")
        if part:
            identity = audio_identity._identify(source, fds, deadline, left, tail.add)
        else:
            watch = {"observe": tail.add} if getattr(audio_identity, "OBSERVABLE", False) else {}
            identity = audio_identity.compute_fd(fd, timeout=left, **watch)
        _decode(source, fds, rate, stream, windows, deadline)
    result = windows.finish(identity, strategy)
    result.tail = tail.table(identity)
    if stream["mono"] and result.tail is not None:
        result.tail[ENVELOPE_GAIN] = UNITY
    if flac is not None:
        result.native_flac = flac.table(identity)
    # Count every received stereo frame, including the tail discarded by
    # the envelope. The caller also checks the published envelope midpoint.
    if not audio_identity.duration_matches(identity, result.stereo_frames / rate, result.window_seconds):
        raise AnalysisFailed("strict audio identity and stereo branch lengths disagree", "inconsistent_length")
    if not audio_identity.same_witness(witness, audio_identity.stat_source_fd(fd, path)):
        raise AnalysisFailed("source changed during decoding", "source_changed")
    return result
