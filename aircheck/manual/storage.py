"""Descriptor-bound persistent storage primitives from the frozen Aircheck recorder."""
import os
import json
import time

GiB = 1024 ** 3
RESERVE_BYTES = 5 * GiB
HYSTERESIS_BYTES = 2 * GiB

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


class StorageBinding:
    """Pin both directories so a detached mount cannot redirect writes."""

    def __init__(self, output, root, *, expected_source):
        self.output = os.path.realpath(output)
        self.root = os.path.abspath(root)
        if os.path.dirname(os.path.realpath(self.root)) != self.output:
            raise StorageIdentityError("recorder storage must be a direct child of the validated output directory")
        self.output_fd = _directory_fd(self.output)
        self.root_fd = None
        try:
            self.output_identity = _identity(self.output_fd)
            if expected_source and _mount_source(self.output_identity[0]) != expected_source:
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
            self.verify()
        except BaseException:
            self.close()
            raise

    def verify(self):
        for path, expected in ((self.output, self.output_identity), (self.root, self.root_identity)):
            fd = _directory_fd(path)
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

    def check(self, growth=0, *, starting=False):
        available = self.binding.free()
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
        os.fsync(root)
        directory = _directory_fd(recording_id, parent=root)
        try:
            if _identity(directory)[:2] != self.binding.root_identity[:2]:
                raise StorageIdentityError("recording directory is on a different mount")
            return Stage(directory, extension, self.check)
        except BaseException:
            os.close(directory)
            raise

    def close(self):
        self.binding.close()


class Stage:
    """Single-writer source. Partial bytes remain available on every failure."""

    def __init__(self, directory, extension, check):
        self.directory = directory
        self.name = "source." + extension
        self.check = check
        self.fd = os.open(self.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                          0o600, dir_fd=directory)
        self.next_sync = 0

    def note(self, name, data):
        pending = name + ".pending"
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=self.directory)
        try:
            write_all(fd, (json.dumps(data, sort_keys=True) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.link(pending, name, src_dir_fd=self.directory, dst_dir_fd=self.directory, follow_symlinks=False)
        os.unlink(pending, dir_fd=self.directory)
        os.fsync(self.directory)

    def append(self, data):
        now = time.monotonic()
        if now >= self.next_sync:
            self.check()
            os.fsync(self.fd)
            self.next_sync = now + 1
        write_all(self.fd, data)

    def finish(self, result):
        os.fsync(self.fd)
        self.check()
        self.note("result.json", dict(result, file_bytes=os.fstat(self.fd).st_size))

    def close(self):
        os.close(self.fd)
        os.close(self.directory)
