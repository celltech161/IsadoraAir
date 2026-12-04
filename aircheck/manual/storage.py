"""Descriptor-bound persistent storage primitives from the frozen Aircheck recorder."""
import os
import json
import time
import stat
import threading
import fcntl
from contextlib import contextmanager, suppress
from uuid import UUID

GiB = 1024 ** 3
RESERVE_BYTES = 5 * GiB
HYSTERESIS_BYTES = 2 * GiB
CHECKPOINT_PERIOD = 1
GROWTH_ALLOWANCE = 4 * 1024**2
METADATA_LIMIT = 256 * 1024

class StorageIdentityError(OSError):
    pass


def _directory_fd(path, *, parent=None):
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def _identity(fd):
    stat = os.fstat(fd)
    try:
        with open(f"/proc/self/fdinfo/{fd}") as f:
            mount = next(int(line.split()[1]) for line in f if line.startswith("mnt_id:"))
    except (ValueError, StopIteration, IndexError) as e:
        raise StorageIdentityError("mount identity is unavailable") from e
    return mount, stat.st_dev, stat.st_ino


def _mount_source(mount_id):
    with open("/proc/self/mountinfo") as f:
        for line in f:
            fields = line.split()
            if fields and fields[0] == str(mount_id):
                return fields[fields.index("-") + 2].replace("\\040", " ")
    raise StorageIdentityError(f"mount {mount_id} is unavailable")


def mount_agrees(configured, observed, device):
    for prefix, directory in (("UUID=", "by-uuid"), ("PARTUUID=", "by-partuuid")):
        if configured.startswith(prefix):
            label = configured[len(prefix):]
            if not label or label != os.path.basename(label) or label in (".", ".."):
                return False
            info = os.stat(os.path.join("/dev/disk", directory, label))
            return stat.S_ISBLK(info.st_mode) and info.st_rdev == device
    return configured == observed


class StorageBinding:
    """Pin both directories so a detached mount cannot redirect writes."""

    def __init__(self, output, root, *, expected_source):
        self.output = os.path.realpath(output)
        self.root = os.path.abspath(root)
        self.expected_source = expected_source
        if os.path.dirname(os.path.realpath(self.root)) != self.output:
            raise StorageIdentityError("recorder storage must be a direct child of the validated output directory")
        self.output_fd = _directory_fd(self.output)
        self.root_fd = None
        try:
            self.output_identity = _identity(self.output_fd)
            if not expected_source or not mount_agrees(expected_source, _mount_source(self.output_identity[0]),
                                                       self.output_identity[1]):
                raise StorageIdentityError("output is not on the configured mount source")
            # Relative to the checked directory, including if the named mount is detached now.
            name = os.path.basename(self.root)
            try:
                os.mkdir(name, mode=0o700, dir_fd=self.output_fd)
            except FileExistsError:
                pass
            self.root_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.output_fd)
            self.root_identity = _identity(self.root_fd)
            if self.output_identity[:2] != self.root_identity[:2]:
                raise StorageIdentityError("recorder directory is on a different mount")
            if os.fstat(self.root_fd).st_uid != os.geteuid() or os.fstat(self.root_fd).st_mode & 0o077:
                raise StorageIdentityError("manual recorder staging must be private to the service account")
            self.verify()
            os.fsync(self.output_fd)
        except BaseException:
            self.close()
            raise

    def verify(self):
        for path, expected in ((self.output, self.output_identity), (self.root, self.root_identity)):
            try:
                fd = _directory_fd(path)
            except OSError as exc:
                raise StorageIdentityError(f"bound storage is not accessible at {path}: {exc}") from exc
            try:
                if _identity(fd) != expected:
                    raise StorageIdentityError(f"storage identity changed at {path}")
                if not os.access(path, os.W_OK | os.X_OK):
                    raise StorageIdentityError(f"storage is not writable at {path}")
            finally:
                os.close(fd)
        reason = volatile_reason(self.output)
        if reason:
            raise StorageIdentityError(reason)

    def scope(self):
        return {"path": self.output, "mount": self.expected_source, "root_inode": self.root_identity[2]}

    def free(self):
        self.verify()
        values = os.fstatvfs(self.root_fd)
        return values.f_bavail * values.f_frsize

    def close(self):
        if self.root_fd is not None:
            os.close(self.root_fd)
        os.close(self.output_fd)


def filesystem_type(path):
    """fstype of the mount containing `path` (longest mount-point prefix in /proc/self/mounts)."""
    real = os.path.realpath(path)
    best, fstype = "", None
    with open("/proc/self/mounts") as f:
        for line in f:
            parts = line.split()
            if len(parts) < 3:
                continue
            mnt = parts[1].replace("\\040", " ")
            if (real == mnt or real.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= len(best):
                best, fstype = mnt, parts[2]
    return fstype


VOLATILE_FSTYPES = ("tmpfs", "ramfs", "devtmpfs", "overlay", "squashfs", "proc", "sysfs")
VOLATILE_PREFIXES = ("/run", "/tmp", "/dev/shm", "/var/run", "/var/tmp")


def volatile_reason(path, fstype=None):
    """Why `path` is not acceptable persistent recording storage, or None."""
    real = os.path.realpath(path)
    for pre in VOLATILE_PREFIXES:
        if real == pre or real.startswith(pre + "/"):
            return f"{real} is under {pre}"
    fstype = fstype if fstype is not None else filesystem_type(real)
    if fstype in VOLATILE_FSTYPES:
        return f"{real} is on a {fstype} filesystem"
    if fstype is None:
        return f"filesystem type of {real} could not be determined"
    return None


def write_all(fd, data):
    view = memoryview(data)
    while view:
        count = os.write(fd, view)
        if count <= 0:
            raise OSError("staging write made no progress")
        view = view[count:]


def discard_reservation(root_fd, recording_id, stage, notes=()):
    """Remove a reservation this process made and never committed, closing ``stage``.

    Only the exact directory still holding the empty source this stage created, plus
    the named notes the caller wrote, is removed. Anything else stays for inventory.
    """
    try:
        directory = _directory_fd(recording_id, parent=root_fd)
        try:
            held, found = os.fstat(stage.directory), os.fstat(directory)
            names = set(os.listdir(directory))
            if (held.st_dev, held.st_ino) != (found.st_dev, found.st_ino) or not names <= {stage.name, *notes}:
                raise StorageIdentityError("unused reservation is not as it was made")
            source = os.stat(stage.name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(source.st_mode) or source.st_ino != os.fstat(stage.fd).st_ino or source.st_size:
                raise StorageIdentityError("unused reservation holds audio or another file")
            for name in names:
                os.unlink(name, dir_fd=directory)
            os.rmdir(recording_id, dir_fd=root_fd)
            os.fsync(root_fd)
        finally:
            os.close(directory)
    finally:
        stage.close()


def remove_abandoned(root_fd, name, root_id):
    """Remove one never-used continuation reservation; False if it is anything else."""
    directory = _directory_fd(name, parent=root_fd)
    try:
        names = set(os.listdir(directory))
        if names:
            sources = names & {"source.adts", "source.mp3", "source.flac"}
            notes = names & {"start.json", "start.json.pending"}
            if len(sources) != 1 or not notes or names != sources | notes:
                return False
            source = os.stat(sources.pop(), dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(source.st_mode) or source.st_size:
                return False
            fd = os.open(min(notes), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as file:
                manifest = json.loads(file.read(METADATA_LIMIT))
            if not (isinstance(manifest, dict) and manifest.get("root_id") == root_id
                    and manifest.get("recording_id") == name and manifest.get("continuation_index")):
                return False
            for entry in names:
                os.unlink(entry, dir_fd=directory)
        os.rmdir(name, dir_fd=root_fd)
        os.fsync(root_fd)
        return True
    finally:
        os.close(directory)


class Staging:
    """One private nonlegacy root on the explicitly selected persistent mount."""

    def __init__(self, parent, expected_mount):
        if not expected_mount:
            raise StorageIdentityError("configured staging mount source is required")
        reason = volatile_reason(parent)
        if reason:
            raise StorageIdentityError(reason)
        self.binding = StorageBinding(parent, os.path.join(parent, ".manual-aircheck-v1"),
                                      expected_source=expected_mount)
        self.latched = False
        self.destination = None

    def check(self, growth=0, *, starting=False):
        destination = getattr(self, "destination", None)
        available = self.binding.free()
        if destination:
            required_growth = growth if starting else max(GROWTH_ALLOWANCE, growth)
            destination.check(self.binding, required_growth)
            growth = required_growth
        required = RESERVE_BYTES + growth
        if starting and self.latched:
            required += HYSTERESIS_BYTES
        if available < required:
            self.latched = True
            raise StorageIdentityError(f"staging reserve low: {available} bytes free, {required} required")
        if starting:
            self.latched = False

    def open_recording(self, recording_id, extension, growth):
        self.check(growth, starting=True)
        root = self.binding.root_fd
        os.mkdir(recording_id, mode=0o700, dir_fd=root)
        try:
            os.fsync(root)
            directory = _directory_fd(recording_id, parent=root)
            try:
                if _identity(directory)[:2] != self.binding.root_identity[:2]:
                    raise StorageIdentityError("recording directory is on a different mount")
                return Stage(directory, extension, self.check, self.binding.scope())
            except BaseException:
                os.close(directory)
                raise
        except BaseException:
            with suppress(OSError):
                os.rmdir(recording_id, dir_fd=root)       # ours, and removable only while empty
            raise

    def discard(self, recording_id, stage, notes=()):
        discard_reservation(self.binding.root_fd, recording_id, stage, notes)

    def abandoned(self, root_id, committed):
        """Remove and name the reservations an interrupted continuation of ``root_id`` left behind.

        Only for startup, under the service leases. A directory goes only if it is
        empty, or if it has no leg, its source is empty and its manifest names a
        continuation of this recording. Anything else stays for inventory.
        """
        for name in list(self.directories()):
            try:
                if str(UUID(name)) != name or committed(name):
                    continue
                if remove_abandoned(self.binding.root_fd, name, root_id):
                    yield name
            except (OSError, ValueError):
                continue

    @contextmanager
    def lease(self):
        fd = os.open("recorder.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=self.binding.root_fd)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise StorageIdentityError("staging lease is not a regular file")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def directories(self):
        self.binding.verify()
        with os.scandir(self.binding.root_fd) as entries:
            for entry in entries:
                yield entry.name

    @contextmanager
    def existing(self, manifest):
        self.binding.verify()
        stage = manifest["stage"]
        if stage["scope"] != self.binding.scope():
            raise StorageIdentityError("staging binding differs from the accepted recording")
        name = str(UUID(manifest["recording_id"]))
        directory = _directory_fd(name, parent=self.binding.root_fd)
        try:
            identity = _identity(directory)
            if identity[:2] != self.binding.root_identity[:2] or identity[2] != stage["directory_inode"]:
                raise StorageIdentityError("recording directory identity was replaced")
            yield ExistingStage(directory, manifest["source_file"], stage["source_inode"])
        finally:
            os.close(directory)

    def cancellation(self, root_id, *, synchronize=False):
        """Read a root's negative-only witness. A torn file is uncertainty."""
        self.binding.verify()
        root_id = str(UUID(str(root_id)))
        name = f".cancel-{root_id}.json"
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.binding.root_fd)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise StorageIdentityError("invalid cancellation witness type")
            try:
                witness = json.loads(file.read(4097))
            except (ValueError, UnicodeError) as exc:
                raise StorageIdentityError("torn cancellation witness") from exc
            if synchronize:
                os.fsync(file.fileno())
        if (not isinstance(witness, dict) or witness.get("schema") != 1 or witness.get("root_id") != root_id
                or not isinstance(witness.get("reason"), str)):
            raise StorageIdentityError("invalid cancellation witness identity")
        return witness

    def record_cancellation(self, root_id, reason, evidence):
        self.binding.verify()
        root_id = str(UUID(str(root_id)))
        directory = self.binding.root_fd
        name = f".cancel-{root_id}.json"
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        except FileExistsError:
            # A prior writer may have died without syncing the name. An
            # existing witness still prohibits automatic continuation.
            if not self.cancellation(root_id, synchronize=True):
                raise StorageIdentityError("cancellation witness disappeared")
            os.fsync(directory)
            return True
        try:
            note = {"schema": 1, "root_id": root_id, "reason": reason, "evidence": evidence}
            write_all(fd, (json.dumps(note, sort_keys=True) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(directory)
        return True

    def close(self):
        self.binding.close()


class Stage:
    """Single-writer source. Partial bytes remain available on every failure."""

    def __init__(self, directory, extension, check, scope=None):
        self.directory = directory
        self.name = "source." + extension
        self.check = check
        self.fd = os.open(self.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                          0o600, dir_fd=directory)
        self.next_sync = self.advanced = 0
        self.syncer = self.sync_started = self.sync_error = None
        self.scope = scope

    def identity(self):
        return {"scope": self.scope, "directory_inode": os.fstat(self.directory).st_ino,
                "source_inode": os.fstat(self.fd).st_ino}

    def note(self, name, data, *, replace=False):
        pending = name + ".pending"
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=self.directory)
        try:
            write_all(fd, (json.dumps(data, sort_keys=True) + "\n").encode())
            self._sync(fd)
        finally:
            os.close(fd)
        if replace:
            os.replace(pending, name, src_dir_fd=self.directory, dst_dir_fd=self.directory)
        else:
            os.link(pending, name, src_dir_fd=self.directory, dst_dir_fd=self.directory, follow_symlinks=False)
            os.unlink(pending, dir_fd=self.directory)
        self._sync(self.directory)

    def _sync(self, fd):
        os.fsync(fd)
        self.advanced = time.monotonic()       # a completed step, for the stall watchdog

    def append(self, data):
        write_all(self.fd, data)

    def checkpoint(self, evidence):
        """Start making the written prefix durable, without holding up the caller.

        The evidence is sampled here, between the caller's writes. The syncs run on
        their own thread, one checkpoint at a time; none is queued behind a slow one.
        A failure is raised by a later call here or by ``settle``, and stays raised:
        a later successful sync does not show that the failed one's data arrived.
        """
        if self.sync_error:
            raise self.sync_error
        now = time.monotonic()
        if now >= self.next_sync and not (self.syncer and self.syncer.is_alive()):
            syncer = threading.Thread(target=self._synchronize, args=(evidence(),), name="manual-checkpoint",
                                      daemon=True)
            self.next_sync = now + CHECKPOINT_PERIOD
            self.sync_started = now
            syncer.start()
            self.syncer = syncer

    def _synchronize(self, witness):
        try:
            self._sync(self.fd)
            self.note("checkpoint.json", dict(witness, synchronized_utc_ns=time.time_ns()), replace=True)
            self.check()
        except Exception as exc:
            self.sync_error = exc
        finally:
            self.sync_started = None

    def progress_time(self):
        """For the stall watchdog: while a checkpoint runs its owner is dated from the start of it.

        ``advanced`` then shows whether the storage is still completing sync steps.
        """
        return self.sync_started or time.monotonic()

    def _wait(self):
        if self.syncer:
            self.syncer.join()

    def settle(self):
        """Wait for any checkpoint in progress and raise a checkpoint failure."""
        self._wait()
        if self.sync_error:
            raise self.sync_error

    def finish(self, result):
        self._wait()
        # A result already marked failed is still worth writing.
        if self.sync_error and result.get("state") != "failed":
            raise self.sync_error
        self._sync(self.fd)
        self.check()
        self.note("result.json", dict(result, file_bytes=os.fstat(self.fd).st_size))

    def close(self):
        self._wait()                       # never close a descriptor under a running sync
        os.close(self.fd)
        os.close(self.directory)


class ExistingStage:
    def __init__(self, directory, name, inode):
        if name not in ("source.adts", "source.mp3", "source.flac"):
            raise StorageIdentityError("unrecognized staged codec path")
        self.directory, self.name, self.inode = directory, name, inode

    @contextmanager
    def open_source(self):
        fd = os.open(self.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_ino != self.inode:
                raise StorageIdentityError("staged source identity was replaced")
            yield fd
        finally:
            os.close(fd)

    def read(self, name):
        if name not in ("start.json", "result.json", "checkpoint.json"):
            raise ValueError("unknown stage metadata name")
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise StorageIdentityError("stage metadata is not a regular file")
            data = file.read(METADATA_LIMIT + 1)
        if len(data) > METADATA_LIMIT:
            raise StorageIdentityError("stage metadata is oversized")
        try:
            payload = json.loads(data)
        except (ValueError, UnicodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def cleanup(self):
        with self.open_source():
            os.unlink(self.name, dir_fd=self.directory)
        os.fsync(self.directory)


class PublicationStore:
    """One destination-filesystem scratch reservation shared with capture admission."""

    def __init__(self, parent, expected_source):
        self.binding = StorageBinding(parent, os.path.join(parent, ".manual-aircheck-publish-v1"),
                                      expected_source=expected_source)
        self.lock = threading.Lock()
        self.job = None
        self.low = False

    def _remaining(self):
        if self.job:
            total, fds = self.job
            return max(0, total - sum(os.fstat(fd).st_blocks * 512 for fd in fds))
        return 0

    def _check(self, staging, growth, scratch, *, latch):
        free = self.binding.free()
        same = staging.root_identity[1] == self.binding.root_identity[1]
        required = RESERVE_BYTES + scratch + (growth if same else 0)
        if self.low:
            required += HYSTERESIS_BYTES
        if free < required:
            self.low = self.low or latch
            raise StorageIdentityError(f"publication reserve low: {free} bytes free, {required} required")
        self.low = False

    def check(self, staging, growth):
        with self.lock:
            self._check(staging, growth, self._remaining(), latch=True)

    @contextmanager
    def reserve(self, staging, total):
        fds = []
        with self.lock:
            if self.job:
                raise StorageIdentityError("finalization scratch is already reserved")
            self._check(staging, GROWTH_ALLOWANCE, total, latch=False)
            self.job = total, fds
        try:
            yield fds
        finally:
            with self.lock:
                self.job = None

    def track(self, fds, fd):
        with self.lock:
            fds.append(fd)

    def release(self, fds, fd):
        with self.lock:
            fds.remove(fd)
            os.close(fd)

    def close(self):
        self.binding.close()
