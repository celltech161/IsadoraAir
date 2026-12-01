"""Mounted persistent filesystems offered by the Aircheck configuration form.

Read-only discovery from mountinfo and the /dev/disk links. It only helps an
operator name a filesystem. The recorder's descriptor-bound mount and reserve
verification in :mod:`aircheck.manual.storage` remains the authority.
"""

from dataclasses import dataclass
import os
import re
import stat

from aircheck.manual import storage

# Filesystems without a block-device source that can still hold recordings.
SOURCELESS_FSTYPES = ("nfs", "nfs4", "cifs", "smb3", "ceph", "glusterfs", "zfs")
BOOT_DIRECTORIES = ("/boot", "/efi")


@dataclass(frozen=True)
class Filesystem:
    identity: str         # preferred stored value: UUID=, else PARTUUID=, else the mount source
    aliases: frozenset    # every stored value the recorder's mount check accepts for it
    mount_point: str
    fstype: str
    free: int | None


@dataclass(frozen=True)
class Table:
    filesystems: tuple    # eligible, one per identity
    mount_points: tuple   # every mounted directory, eligible or not
    problem: str = ""
    bound: tuple = ()     # (mount point, identity) for every eligible mount, including binds of a listed filesystem

    def holding(self, directory):
        """The eligible filesystem that holds ``directory``, if any. The longest
        mount point wins, so a directory under an excluded mount has none."""
        if not os.path.isabs(directory or ""):
            return None
        real = os.path.realpath(directory)
        inside = [point for point in self.mount_points
                  if real == point or real.startswith(point.rstrip("/") + "/")]
        if not inside:
            return None
        point = max(inside, key=len)
        identity = dict(self.bound).get(point)
        return next((item for item in self.filesystems if item.identity == identity or
                     (identity is None and item.mount_point == point)), None)

    def matching(self, identity):
        return next((item for item in self.filesystems if identity in item.aliases), None)


def unescape(text):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), text)


def disk_identities(device, disk_root, link_stat):
    """``UUID=`` and ``PARTUUID=`` names that point at exactly this device."""
    found = []
    for prefix, directory in (("UUID=", "by-uuid"), ("PARTUUID=", "by-partuuid")):
        base = os.path.join(disk_root, directory)
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            try:
                info = link_stat(os.path.join(base, name))
            except OSError:
                continue
            if stat.S_ISBLK(info.st_mode) and info.st_rdev == device:
                found.append(prefix + name)
                break
    return found


def suitable(mount_point, fstype, source, options):
    if not (source.startswith("/dev/") or fstype in SOURCELESS_FSTYPES):
        return False  # kernel and memory filesystems
    if "ro" in options.split(","):
        return False
    if any(mount_point == path or mount_point.startswith(path + "/") for path in BOOT_DIRECTORIES):
        return False
    return storage.volatile_reason(mount_point, fstype) is None


def discover(*, mountinfo="/proc/self/mountinfo", disk_root="/dev/disk", statvfs=os.statvfs, link_stat=os.stat):
    mounted = {}
    try:
        with open(mountinfo, encoding="utf-8", errors="surrogateescape") as table:
            for line in table:
                fields = line.split()
                separator = fields.index("-")
                major, minor = fields[2].split(":")
                # A later mount at the same directory hides the earlier one.
                mounted[unescape(fields[4])] = (
                    os.makedev(int(major), int(minor)), fields[5], fields[separator + 1],
                    # Decoded exactly as the recorder's own mount check decodes it.
                    fields[separator + 2].replace("\\040", " "))
    except (OSError, ValueError, IndexError) as exc:
        return Table((), (), f"Mounted filesystems could not be listed: {exc}")
    found, bound = {}, []
    for mount_point in sorted(mounted, key=lambda value: (len(value), value)):
        device, options, fstype, source = mounted[mount_point]
        if not suitable(mount_point, fstype, source, options):
            continue
        identities = disk_identities(device, disk_root, link_stat) if source.startswith("/dev/") else []
        preferred = identities[0] if identities else source
        bound.append((mount_point, preferred))
        if preferred in found:
            continue  # a bind of a filesystem already listed at a shorter path
        try:
            values = statvfs(mount_point)
            free = values.f_bavail * values.f_frsize
        except OSError:
            free = None
        found[preferred] = Filesystem(preferred, frozenset([*identities, source]), mount_point, fstype, free)
    return Table(tuple(found.values()), tuple(mounted), bound=tuple(bound))


def free_text(free):
    if free is None:
        return "free space unavailable"
    if free >= 1024 * storage.GiB:
        return f"{free / (1024 * storage.GiB):.1f} TiB free"
    return f"{free / storage.GiB:.1f} GiB free"


def label(item):
    return f"{item.mount_point} · {item.fstype} · {free_text(item.free)}"
