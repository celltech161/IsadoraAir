"""Descriptor-bound persistent storage primitives from the frozen Aircheck recorder."""
import os

GiB = 1024 ** 3
RESERVE_BYTES = 5 * GiB
HYSTERESIS_BYTES = 2 * GiB

OK = "ok"
LOW_STORAGE = "low_storage"
UNAVAILABLE = "storage_unavailable"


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

    def __init__(self, output, root, *, expected_source="", qualification=False):
        self.output = os.path.realpath(output)
        self.root = os.path.abspath(root)
        self.expected_source = expected_source
        self.qualification = qualification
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

    @property
    def anchored_root(self):
        return f"/proc/self/fd/{self.root_fd}"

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
        fs_type = filesystem_type(self.output)
        if self.qualification and fs_type != "tmpfs":
            raise StorageIdentityError("reduced reserve requires the original tmpfs")
        if not self.qualification:
            reason = volatile_reason(self.output, fs_type)
            if reason:
                raise StorageIdentityError(reason)

    def free(self, _path=None):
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
