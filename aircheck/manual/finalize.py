"""Validate and publish one closed manual source, with a durable promotion plan."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
import selectors
import stat
import subprocess
import time
from uuid import uuid4

from aircheck.manual import storage, units
from aircheck.manual.config import FRAME_BYTES, Preset
from aircheck.manual.encoder import FFMPEG

BLOCK = 65536
PROGRESS_TIMEOUT = 30
SCRATCH_OVERHEAD = 4 * 1024**2


class DisputedSource(OSError):
    pass


class FinalizationError(RuntimeError):
    pass


def fd_path(fd):
    return f"/proc/self/fd/{fd}"


def media(args, fds, output):
    """Bound buffering and supervise lack of progress, regardless of file length."""
    with subprocess.Popen(["/usr/bin/nice", "-n", "10", *args], pass_fds=fds, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process, selectors.DefaultSelector() as sel:
        tail = bytearray()
        sel.register(process.stdout, selectors.EVENT_READ, output)

        def error(data):
            tail.extend(data)
            del tail[:-BLOCK]

        sel.register(process.stderr, selectors.EVENT_READ, error)
        deadline = time.monotonic() + PROGRESS_TIMEOUT
        try:
            while sel.get_map():
                if time.monotonic() >= deadline:
                    raise FinalizationError("media child stopped making progress")
                for key, _ in sel.select(0.2):
                    data = os.read(key.fd, BLOCK)
                    if data:
                        deadline = time.monotonic() + PROGRESS_TIMEOUT
                        key.data(data)
                    else:
                        sel.unregister(key.fd)
            if process.wait(timeout=5):
                raise FinalizationError(tail.decode(errors="replace").strip() or "media validation child failed")
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            raise


def stream_fd(fd, length=None):
    size = os.fstat(fd).st_size if length is None else length
    offset = 0
    while offset < size:
        data = os.pread(fd, min(BLOCK, size - offset), offset)
        if not data:
            raise DisputedSource("source shrank while it was being read")
        offset += len(data)
        yield data


def stat_key(info):
    """The Library's source witness of an open or examined file: device, inode, size, mtime, ctime, type.

    The same tuple as ``library.services.track_deletion.source_witness``, so a witness established here
    is compared there, under the path's registration lock, before anything is registered or unlinked."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, stat.S_IFMT(info.st_mode))


def digest_file(fd, limit=None):
    sha = hashlib.sha256()
    for block in stream_fd(fd, limit):
        sha.update(block)
    return sha.hexdigest()


def ffmpeg(fd, codec):
    return [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-err_detect", "explode",
            "-threads", "1", "-f", codec, "-i", fd_path(fd), "-map", "0:a:0"]


@dataclass(frozen=True)
class Source:
    extent: int
    frames: int
    packets: int
    sha256: str
    excluded: int


def scan(fd, preset, rate):
    if preset in (Preset.HE_AAC_V2_64, Preset.AAC_LC_256):
        delim = units.AdtsDelimiter(rate, 1 if preset == Preset.HE_AAC_V2_64 else 2)
    elif preset == Preset.MP3_320:
        delim = units.Mp3Delimiter(rate)
    else:
        delim = units.FlacDelimiter(rate)
    extent = frames = count = 0
    sha = hashlib.sha256()

    def account(packets):
        nonlocal extent, frames, count
        for packet in packets:
            info = packet.info or {}
            if (preset == Preset.MP3_320 and (info["bitrate"] != 320000 or info["channels"] != 2)
                    or preset == Preset.FLAC and packet.samples and info["first_sample"] != frames):
                raise DisputedSource("source geometry or frame order differs from its preset")
            sha.update(packet.data)
            extent += len(packet.data)
            frames += packet.samples
            count += bool(packet.samples)

    size = os.fstat(fd).st_size
    try:
        for block in stream_fd(fd, size):
            account(delim.feed(block))
        account(delim.finish()[0])
    except units.DelimiterError as exc:
        account(exc.completed)
    if not count:
        raise DisputedSource("source contains no verified complete audio units")
    return Source(extent, frames, count, sha.hexdigest(), size - extent)


def validate_checkpoint(fd, checkpoint, fact, manifest):
    if not checkpoint:
        return 0
    extent = checkpoint.get("encoded_bytes")
    if (checkpoint.get("recording_id") != manifest["recording_id"] or
            checkpoint.get("capture_generation") != manifest["capture_generation"] or
            type(extent) is not int or not 0 < extent <= fact.extent or
            digest_file(fd, extent) != checkpoint.get("verified_prefix_sha256")):
        raise DisputedSource("durable checkpoint and source prefix disagree")
    return extent


def decoded(fd, codec):
    sha = hashlib.sha256()
    length = 0

    def account(data):
        nonlocal length
        sha.update(data)
        length += len(data)

    media(ffmpeg(fd, codec) + ["-c:a", "pcm_s16le", "-threads", "1", "-f", "s16le", "pipe:1"], (fd,), account)
    if not length or length % FRAME_BYTES:
        raise DisputedSource("audio failed full decode with complete stereo frames")
    return length // FRAME_BYTES, sha.hexdigest()


def aac_units(fd, codec):
    """Compare packet payload order independently of source/container time bases."""
    sha = hashlib.sha256()
    pending = bytearray()
    count = 0
    next_dts = None
    bad_timing = False

    def account(data):
        nonlocal count, next_dts, bad_timing
        pending.extend(data)
        lines = pending.split(b"\n")
        pending[:] = lines.pop()
        if len(pending) > BLOCK:
            raise FinalizationError("oversized framehash record")
        for line in lines:
            if line.startswith(b"#") or not line:
                continue
            fields = [field.strip() for field in line.split(b",")]
            if len(fields) < 6 or fields[0] != b"0":
                raise FinalizationError("unexpected AAC framehash record")
            dts, pts, duration = (int(value) for value in fields[1:4])
            if dts != pts or duration <= 0 or dts != (next_dts if next_dts is not None else 0):
                bad_timing = True
            next_dts = dts + duration
            # The muxer can append hashes of transport side data such as the
            # first ADTS-generated AudioSpecificConfig. Profile and decoder
            # geometry are checked separately; compare access-unit payloads.
            sha.update(b",".join(fields[4:6]) + b"\n")
            count += 1

    args = ffmpeg(fd, codec) + ["-c:a", "copy"]
    if codec == "aac":
        args += ["-bsf:a", "aac_adtstoasc"]
    media(args + ["-f", "framehash", "-hash", "sha256", "pipe:1"], (fd,), account)
    if pending or not count or (codec == "mov" and bad_timing):
        raise DisputedSource("AAC packet stream or permanent timestamps are incomplete")
    return count, sha.hexdigest()


def probe(fd, codec):
    output = bytearray()

    def collect(data):
        output.extend(data)
        if len(output) > BLOCK:
            raise FinalizationError("oversized audio probe response")

    media(["/usr/bin/ffprobe", "-v", "error", "-f", codec, "-show_entries",
           "stream=codec_name,profile,sample_rate,channels,duration,start_time,bits_per_raw_sample",
           "-of", "json", fd_path(fd)], (fd,), collect)
    streams = json.loads(output)["streams"]
    if len(streams) != 1:
        raise DisputedSource("expected exactly one permanent audio stream")
    return streams[0]


def produce(source, candidate, codec, bound):
    if codec == "mp3":
        for block in stream_fd(source):
            storage.write_all(candidate, block)
    else:
        args = ffmpeg(source, codec) + ["-map_metadata", "-1", "-threads", "1"]
        if codec == "aac":
            args += ["-c:a", "copy", "-bsf:a", "aac_adtstoasc", "-f", "ipod"]
        else:
            args += ["-c:a", "flac", "-sample_fmt", "s16", "-f", "flac"]
        media(args + ["-fs", str(bound), "-progress", "pipe:1", "-y", fd_path(candidate)],
              (source, candidate), lambda data: None)
    os.fsync(candidate)


class Finalizer:
    def __init__(self, staging, destination):
        self.staging = staging
        self.destination = destination
        self.binding = destination.binding

    @contextmanager
    def temporary(self, name, fds):
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.binding.root_fd)
        self.destination.track(fds, fd)
        try:
            yield fd
        finally:
            self.destination.release(fds, fd)

    def name(self, leg):
        ext = "m4a" if leg.manifest["source_file"] == "source.adts" else leg.manifest["source_file"].split(".")[-1]
        return (leg.recording.name + (f"-cont{leg.ordinal}" if leg.ordinal else "")
                + ("-recovered" if leg.recovered else "") + "." + ext)

    def prepare(self, leg):
        self.verify_destination(leg)
        manifest = leg.manifest
        rate = manifest["configuration"]["rate"]
        preset = Preset(manifest["configuration"]["preset"])
        codec = {"source.adts": "aac", "source.mp3": "mp3", "source.flac": "flac"}[manifest["source_file"]]
        result = leg.result
        name = f"{leg.pk}.{uuid4().hex}.candidate"
        prefix_name = name + ".prefix"
        keep = False
        with self.staging.existing(manifest) as stage, stage.open_source() as original:
            before = os.fstat(original)
            fact = scan(original, preset, rate)
            checkpoint = validate_checkpoint(original, stage.read("checkpoint.json"), fact, manifest)
            if not leg.recovered and (fact.excluded or result.get("source_sha256") != fact.sha256
                                      or result.get("encoded_bytes") != fact.extent
                                      or result.get("encoded_frames") != fact.frames):
                raise DisputedSource("complete staged source disagrees with its terminal witness")
            # FLAC rewriting may expand a highly compressible input; PCM plus framing is a conservative budget.
            bound = max(fact.extent + fact.packets * 64, fact.frames * (FRAME_BYTES + 1) if codec == "flac" else 0)
            bound += SCRATCH_OVERHEAD
            with self.destination.reserve(self.staging.binding, bound + (fact.extent if fact.excluded else 0)) as fds:
                try:
                    with ExitStack() as stack:
                        source = original
                        if fact.excluded:
                            source = stack.enter_context(self.temporary(prefix_name, fds))
                            for block in stream_fd(original, fact.extent):
                                storage.write_all(source, block)
                        target = stack.enter_context(self.temporary(name, fds))
                        produce(source, target, codec, bound)
                        target_codec = "mov" if codec == "aac" else codec
                        self.verify_candidate(source, target, codec, target_codec, preset, rate, fact)
                        after = os.fstat(original)
                        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                            raise DisputedSource("staged source changed during finalization")
                        candidate = os.fstat(target)
                        if not 0 < candidate.st_size <= bound:
                            raise DisputedSource("candidate exceeded its verified scratch extent")
                        plan = {"name": self.name(leg), "candidate": name, "inode": candidate.st_ino,
                                "bytes": candidate.st_size, "sha256": digest_file(target),
                                "source_sha256": fact.sha256, "source_bytes": fact.extent, "frames": fact.frames,
                                "duration_seconds": fact.frames / rate, "excluded_tail_bytes": fact.excluded,
                                "checkpoint_bytes": checkpoint, "uncheckpointed_bytes": fact.extent - checkpoint,
                                "completeness_uncertain": leg.recovered, "codec": codec,
                                "capture_accounting": self.capture_accounting(manifest, result, fact,
                                                                              stage.read("checkpoint.json"), codec)}
                        os.fsync(self.binding.root_fd)
                    keep = True
                    return plan
                finally:
                    if fact.excluded:
                        self.remove_temporary(prefix_name)
                    if not keep:
                        self.remove_temporary(name)

    def capture_accounting(self, manifest, result, fact, checkpoint, codec):
        progress = checkpoint or {}
        accepted = result.get("accepted_end_sample", progress.get("accepted_end_sample"))
        delivered = accepted - manifest["first_sample"] if type(accepted) is int else None
        input_bytes = result.get("input_bytes", progress.get("input_bytes"))
        written = input_bytes // FRAME_BYTES if type(input_bytes) is int else None
        return {"observed_accepted_frames": delivered, "observed_encoder_input_frames": written,
                "known_missing_flac_frames": max(0, delivered - fact.frames)
                if codec == "flac" and delivered is not None else None,
                "accepted_observation": "terminal" if "accepted_end_sample" in result else
                "checkpoint" if delivered is not None else "unavailable",
                "loss_after_last_admission_observation": "unknown" if not result else None}

    def verify_candidate(self, source, target, codec, target_codec, preset, rate, fact):
        decoded_source = decoded(source, codec)
        if decoded_source[0] != fact.frames or decoded(target, target_codec) != decoded_source:
            raise DisputedSource("permanent candidate does not decode to the complete initialized source")
        observed = probe(target, target_codec)
        if (observed.get("codec_name"), int(observed.get("sample_rate", 0)), observed.get("channels")) != (codec, rate, 2):
            raise DisputedSource("permanent codec or decoded geometry differs from the preset")
        if codec == "aac":
            expected = "HE-AACv2" if preset == Preset.HE_AAC_V2_64 else "LC"
            if observed.get("profile") != expected:
                raise DisputedSource("permanent AAC decoder profile differs from the preset")
            source_units = aac_units(source, codec)
            if source_units[0] != fact.packets or aac_units(target, target_codec) != source_units:
                raise DisputedSource("M4A packet sequence differs from the initialized ADTS source")
        if codec != "mp3" and abs(float(observed["duration"]) * rate - fact.frames) > 2:
            raise DisputedSource("container duration disagrees with the complete decoded frames")

    def verify_destination(self, leg):
        self.binding.verify()
        if leg.recording.applied["destination"] != self.binding.scope():
            raise DisputedSource("publication destination no longer matches the accepted snapshot")

    def remove_temporary(self, name):
        try:
            os.unlink(name, dir_fd=self.binding.root_fd)
        except FileNotFoundError:
            return
        os.fsync(self.binding.root_fd)

    @contextmanager
    def verified(self, plan, key, directory):
        """Yield the open descriptor and the complete witness established during hashing."""
        fd = os.open(plan[key], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, "rb"):
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_ino != plan["inode"] or info.st_size != plan["bytes"]
                    or digest_file(fd) != plan["sha256"]):
                raise DisputedSource("publication identity, extent, or content differs from the durable candidate")
            # 2.1-B Release D corrections (D5.2): the digest proves only the bytes read while the file was
            # unchanged; a write during hashing changes its modification or change time.
            witness = stat_key(info)
            if stat_key(os.fstat(fd)) != witness:
                raise DisputedSource("publication changed while its content was verified")
            yield fd, witness

    def publish(self, leg):
        self.verify_destination(leg)
        plan = leg.publication
        root, output = self.binding.root_fd, self.binding.output_fd
        try:
            with self.verified(plan, "name", output) as (final, _witness):
                os.fsync(final)
        except FileNotFoundError:
            with self.verified(plan, "candidate", root) as (candidate, _witness):
                os.fsync(candidate)
                self.binding.verify()
                try:
                    os.link(plan["candidate"], plan["name"], src_dir_fd=root, dst_dir_fd=output, follow_symlinks=False)
                except FileExistsError:
                    pass
                with self.verified(plan, "name", output):
                    pass
        os.fsync(output)
