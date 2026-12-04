"""Stock encoders and bounded, full-duplex streaming for one recording."""

from dataclasses import dataclass
import hashlib
import os
import re
import select
import subprocess
import time

from aircheck.manual.config import FRAME_BYTES, PRESET_BITRATES, Preset
from aircheck.manual import units

TRANSPORT_TIMEOUT = 2
DRAIN_TIMEOUT = 5
READ_SIZE = 65536
PREVIEW_LIMIT = 65536
FDKAAC = ("/usr/local/bin/fdkaac", "/usr/bin/fdkaac")
FFMPEG = "/usr/bin/ffmpeg"
# A cold launch in the integration guest took 9.522 seconds. Bound each
# FFmpeg startup probe while leaving live transport and drain limits independent.
FFMPEG_PROBE_TIMEOUT = 15


class EncoderError(RuntimeError):
    pass


@dataclass(frozen=True)
class Executable:
    path: str
    sha256: str
    version: str
    signature: tuple

    def check(self, path):
        if file_signature(os.stat(path)) != self.signature:
            raise EncoderError("encoder executable changed since configuration verification")


def file_signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def inspect_executable(path, args, banner, *, check_exit=True, timeout=3):
    target = os.path.realpath(path)
    try:
        with open(target, "rb") as binary:
            signature = file_signature(os.fstat(binary.fileno()))
            sha = hashlib.file_digest(binary, "sha256").hexdigest()
        version = subprocess.run([target, *args], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
        lines = (version.stdout + version.stderr).decode(errors="replace").splitlines()
        if (check_exit and version.returncode) or not lines or not lines[0].startswith(banner):
            raise EncoderError(f"{path} did not identify as {banner}")
        result = Executable(target, sha, lines[0], signature)
        result.check(target)
        return result
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EncoderError(f"unavailable executable {path}: {exc}") from exc


@dataclass(frozen=True)
class Plan:
    preset: Preset
    rate: int
    executable: Executable
    args: tuple
    extension: str
    codec: str
    bitrate: int | None
    profile: int | None = None
    ffmpeg: Executable | None = None

    def identity(self):
        return {"preset": self.preset.value, "native_rate": self.rate, "pcm": "S16_LE stereo",
                "codec": self.codec, "bitrate_bps": self.bitrate, "bitrate_mode": "CBR" if self.bitrate else None,
                "aac_aot": self.profile, "afterburner": True if self.profile else None,
                "argv": [self.executable.path, *self.args], "encoder_sha256": self.executable.sha256,
                "encoder_version": self.executable.version}

    def delimiter(self):
        if self.profile:
            return units.AdtsDelimiter(self.rate, 1 if self.profile == 29 else 2)
        if self.preset == Preset.MP3_320:
            return units.Mp3Delimiter(self.rate)
        return units.FlacDelimiter(self.rate)


def prepare(config):
    ffmpeg = inspect_executable(FFMPEG, ["-version"], "ffmpeg version", timeout=FFMPEG_PROBE_TIMEOUT)
    if config.preset in (Preset.HE_AAC_V2_64, Preset.AAC_LC_256):
        path = next((p for p in FDKAAC if os.path.isfile(p)), None)
        if path is None:
            raise EncoderError("stock fdkaac is required for the selected AAC preset")
        exe = inspect_executable(path, ["--help"], "fdkaac ", check_exit=False)
        aot = 29 if config.preset == Preset.HE_AAC_V2_64 else 2
        bitrate = PRESET_BITRATES[config.preset]
        args = ("-S", "-R", "--raw-channels", "2", "--raw-rate", str(config.rate), "--raw-format", "S16L",
                "-p", str(aot), "-b", str(bitrate), "-m", "0", "-a", "1", "-f", "2",
                "--header-period", "1", "--no-timestamp")
        if aot == 29:
            args += ("-s", "2")
        return Plan(config.preset, config.rate, exe, args + ("-o", "-", "-"), "adts", "aac",
                    bitrate, aot, ffmpeg)

    is_mp3 = config.preset == Preset.MP3_320
    codec = "libmp3lame" if is_mp3 else "flac"
    try:
        probe = subprocess.run([ffmpeg.path, "-hide_banner", "-h", f"encoder={codec}"],
                               capture_output=True, stdin=subprocess.DEVNULL, check=True, timeout=FFMPEG_PROBE_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise EncoderError(f"cannot verify FFmpeg encoder {codec}: {exc}") from exc
    if not probe.stdout.startswith(f"Encoder {codec} ".encode()):
        raise EncoderError(f"FFmpeg does not supply {codec}")
    args = ("-nostdin", "-hide_banner", "-v", "error", "-threads", "1", "-probesize", "32",
            "-analyzeduration", "1", "-f", "s16le", "-ar", str(config.rate), "-ac", "2", "-i", "pipe:0",
            "-map", "0:a:0", "-c:a", codec, "-threads", "1")
    if is_mp3:
        args += ("-b:a", f"{PRESET_BITRATES[config.preset] // 1000}k",
                 "-write_xing", "0", "-id3v2_version", "0", "-write_id3v1", "0")
    extension = "mp3" if is_mp3 else "flac"
    return Plan(config.preset, config.rate, ffmpeg, args + ("-f", extension, "pipe:1"),
                extension, codec, PRESET_BITRATES.get(config.preset))


class Output:
    def __init__(self, plan, stage, first_packet, checkpoint):
        self.plan = plan
        self.stage = stage
        self.first_packet = first_packet
        self.checkpoint = checkpoint
        self.delimiter = plan.delimiter()
        self.preview = bytearray()
        self.sha = hashlib.sha256()
        self.bytes = self.frames = self.packets = 0

    def receive(self, data):
        try:
            packets = self.delimiter.feed(data)
        except units.DelimiterError as exc:
            self.store(exc.completed)
            self.preserve_tail(self.delimiter.finish()[1])
            raise EncoderError(str(exc)) from exc
        self.store(packets)

    def preserve_tail(self, data):
        if data:
            self.stage.append(data)

    def store(self, packets):
        for packet in packets:
            info = packet.info or {}
            if self.plan.preset == Preset.MP3_320 and (
                    packet.samples != 1152 or info["bitrate"] != 320000 or info["channels"] != 2):
                self.preserve_tail(packet.data)
                raise EncoderError("unexpected MPEG-1 Layer III format or CBR")
            if self.plan.preset == Preset.FLAC and packet.samples and info["first_sample"] != self.frames:
                self.preserve_tail(packet.data)
                raise EncoderError("FLAC frame position is discontinuous")
            self.stage.append(packet.data)
            self.sha.update(packet.data)
            self.bytes += len(packet.data)
            self.frames += packet.samples
            if packet.samples:
                self.packets += 1
                if self.packets == 1:
                    self.first_packet()
            if self.plan.profile and self.packets <= 4 and len(self.preview) + len(packet.data) <= PREVIEW_LIMIT:
                self.preview.extend(packet.data)
        if packets and self.packets:
            self.checkpoint(self.evidence())

    def finish(self):
        packets, trailing = self.delimiter.finish()
        self.store(packets)
        if trailing:
            self.preserve_tail(trailing)
            raise EncoderError("encoder output ended in an incomplete codec unit")

    def evidence(self):
        return {"encoded_frames": self.frames, "encoded_bytes": self.bytes, "packets": self.packets,
                "verified_prefix_sha256": self.sha.hexdigest()}

    def verify(self, input_frames):
        plan, info = self.plan, self.delimiter.first_info or {}
        if not self.packets or input_frames <= 0:
            raise EncoderError("recording contains no accepted program frames")
        excess = self.frames - input_frames
        limit = {Preset.HE_AAC_V2_64: 5 * 2048, Preset.AAC_LC_256: 3 * 1024,
                 Preset.MP3_320: 2 * 1152, Preset.FLAC: 0}[plan.preset]
        if not 0 <= excess <= limit:
            raise EncoderError("codec frame count disagrees with supplied PCM")
        if plan.profile:
            width, channels = (2048, 1) if plan.profile == 29 else (1024, 2)
            expected_core = plan.rate if width == 1024 else plan.rate // 2
            if info.get("aot") != 2 or info.get("core_rate") != expected_core or info.get("channels") != channels:
                raise EncoderError("ADTS core does not match the selected FDK preset")
            observed = self.decode_preview(width)
        else:
            if info.get("rate") != plan.rate or info.get("channels") != 2:
                raise EncoderError("encoded source geometry differs from the selected preset")
            if plan.preset == Preset.FLAC and info.get("bps") != 16:
                raise EncoderError("FLAC did not preserve the encoder input bit depth")
            observed = {"native_rate": plan.rate, "channels": 2}
        return dict(self.evidence(), source_sha256=self.sha.hexdigest(),
                    unassigned_codec_frames=excess, observed_codec=observed)

    def decode_preview(self, width):
        """Actual decoder geometry distinguishes mono-core PS from downsampled AAC."""
        exe = self.plan.ffmpeg
        exe.check(exe.path)
        args = (exe.path, "-nostdin", "-hide_banner", "-v", "info", "-xerror", "-threads", "1",
                "-filter_threads", "1", "-f", "aac", "-i", "pipe:0", "-frames:a", "4",
                "-af", "ashowinfo", "-f", "null", "-")
        try:
            decoded = subprocess.run(args, input=self.preview, capture_output=True, timeout=2)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EncoderError(f"AAC decoded profile verification failed: {exc}") from exc
        frames = set(re.findall(rb"channels:(\d+)\s+chlayout:\S+\s+rate:(\d+)\s+nb_samples:(\d+)",
                                decoded.stderr))
        if decoded.returncode or frames != {(b"2", str(self.plan.rate).encode(), str(width).encode())}:
            raise EncoderError("decoded AAC rate, stereo or SBR/PS geometry disagrees with the preset")
        return {"native_rate": self.plan.rate, "channels": 2, "frame_width": width,
                "profile": "HE-AACv2" if self.plan.profile == 29 else "AAC-LC"}


class Pump:
    """One encoder owner. Storage and subprocess calls occur off the capture thread."""

    def __init__(self, plan, stage, session):
        self.plan = plan
        self.session = session
        self.output = Output(plan, stage, session.first_packet, self.checkpoint)
        self.stage = stage
        self.input_sha = hashlib.sha256()
        self.input_bytes = 0
        self.stderr = bytearray()
        self.exit_code = None

    def checkpoint(self, evidence):
        def witness():
            with self.session.lock:
                accepted = self.session.next_sample
            clock = self.session.clock()
            return dict(evidence, recording_id=self.session.recording_id, root_id=self.session.root_id,
                        capture_generation=self.session.generation, input_bytes=self.input_bytes,
                        input_pcm_sha256=self.input_sha.hexdigest(), accepted_end_sample=accepted,
                        boot_id=self.session.boot_id, observation_mono_ns=clock["mono_ns"], restart_clock=clock)

        self.stage.checkpoint(witness)

    def run(self):
        plan = self.plan
        exe = plan.executable
        exe.check(exe.path)
        if self.session.aborted:
            raise EncoderError(self.session.aborted)
        child = subprocess.Popen([exe.path, *plan.args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, bufsize=0, start_new_session=True)
        self.session.process = child
        try:
            try:
                exe.check(f"/proc/{child.pid}/exe")
            except FileNotFoundError as exc:
                raise EncoderError("encoder exited before executable verification") from exc
            try:
                self.transfer(child)
            except (EncoderError, OSError):
                try:
                    self.output.finish()
                except (EncoderError, OSError):
                    pass
                raise
            self.output.finish()
            self.stage.settle()
            return self.output.verify(self.input_bytes // FRAME_BYTES)
        finally:
            try:
                if child.poll() is None:
                    child.kill()
                self.exit_code = child.wait(timeout=DRAIN_TIMEOUT)
            finally:
                for stream in (child.stdin, child.stdout, child.stderr):
                    stream.close()

    def transfer(self, child):
        for stream in (child.stdin, child.stdout, child.stderr):
            os.set_blocking(stream.fileno(), False)
        outputs = [child.stdout, child.stderr]
        pending = memoryview(b"")
        drain_deadline = None
        transport_deadline = None
        last_output = time.monotonic()
        while outputs or child.poll() is None:
            self.session.progress = self.stage.progress_time()
            if self.session.aborted:
                raise EncoderError(self.session.aborted)
            if not pending and drain_deadline is None:
                block, done = self.session.input_block()
                if block:
                    if len(block) % FRAME_BYTES:
                        raise EncoderError("partial stereo PCM input frame")
                    pending = memoryview(block)
                    if not self.input_bytes:
                        # Hold-back or a future boundary can delay the first input; time output from it.
                        last_output = time.monotonic()
                    transport_deadline = time.monotonic() + TRANSPORT_TIMEOUT
                elif done:
                    child.stdin.close()
                    drain_deadline = time.monotonic() + DRAIN_TIMEOUT
            now = time.monotonic()
            if drain_deadline is not None and now >= drain_deadline:
                raise EncoderError("encoder drain timed out")
            if pending and now >= transport_deadline:
                raise EncoderError("encoder input or output stopped making progress")
            if drain_deadline is None and child.stdout not in outputs:
                raise EncoderError("encoder closed its output before input EOF")
            if (drain_deadline is None and self.input_bytes >= READ_SIZE * 2
                    and now - last_output >= TRANSPORT_TIMEOUT):
                raise EncoderError("encoder consumed PCM without timely encoded output")
            readable, writable, _ = select.select(outputs, [child.stdin] if pending else [], [], 0.025)
            for stream in readable:
                try:
                    data = os.read(stream.fileno(), READ_SIZE)
                except BlockingIOError:
                    continue
                if not data:
                    outputs.remove(stream)
                elif stream == child.stdout:
                    last_output = time.monotonic()
                    self.output.receive(data)
                else:
                    self.stderr.extend(data)
                    del self.stderr[:-READ_SIZE]
            if writable:
                try:
                    count = os.write(child.stdin.fileno(), pending)
                except BlockingIOError:
                    continue
                except BrokenPipeError as exc:
                    raise EncoderError(f"encoder stdin: {exc}") from exc
                if count <= 0:
                    raise EncoderError("encoder stdin write made no progress")
                self.input_bytes += count
                self.input_sha.update(pending[:count])
                pending = pending[count:]
                transport_deadline = time.monotonic() + TRANSPORT_TIMEOUT
        self.exit_code = child.poll()
        if drain_deadline is None or self.exit_code != 0:
            raise EncoderError(f"encoder exited before successful drain (status {self.exit_code})")
