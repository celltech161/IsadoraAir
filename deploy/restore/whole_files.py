"""Puts files back so that a file with its final name is always complete, and says what is true of those already there.

A file is written beside its place under another name, flushed, noted in a journal, and only then given its name. The
journal is how a later run knows which files are its own work. A file that nobody here wrote is never overwritten."""
import hashlib, json, os, stat
from pathlib import Path

SUFFIX = ".isadoraair-restoring"           # never a finished file; the backup leaves such names out
RESTORED, COMPLETE, REPAIRED, CHANGED, CONFLICT = "restored", "complete", "repaired", "changed", "conflict"


def _flush_folder(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def make_folder(path):
    """Like mkdir -p, and each new name is on the disk."""
    path = Path(path)
    if not path.is_dir():
        make_folder(path.parent)
        path.mkdir(exist_ok=True)
        _flush_folder(path.parent)


def _write_beside(target, blocks, mode):
    """The complete, flushed contents under a temporary name: path, sha256, size."""
    beside = target.with_name(f".{target.name}{SUFFIX}")
    beside.unlink(missing_ok=True)          # of a run that was cut off
    digest, size = hashlib.sha256(), 0
    with open(os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as out:
        for block in blocks:
            out.write(block); digest.update(block); size += len(block)
        out.flush(); os.fchmod(out.fileno(), mode); os.fsync(out.fileno())
    return beside, digest.hexdigest(), size


def replace(target, data, mode):
    """New contents for a file of our own, in one step."""
    target = Path(target); make_folder(target.parent)
    beside, _, _ = _write_beside(target, [data], mode)
    os.replace(beside, target); _flush_folder(target.parent)


class Files:
    def __init__(self, journal, operation):
        self.journal, self.operation, self.known = Path(journal), operation, {}
        if self.journal.exists():
            for line in self.journal.read_text(errors="replace").splitlines():
                try:
                    entry = json.loads(line)
                    if entry["operation"] == operation:
                        self.known[entry["path"]] = entry
                except (ValueError, KeyError, TypeError):
                    continue                # the last line of a run that was cut off
        else:
            make_folder(self.journal.parent)

    def _note(self, target, beside, digest, size):
        found = beside.lstat()
        entry = {"operation": self.operation, "path": str(target), "sha256": digest, "size": size, "inode": found.st_ino, "mtime_ns": found.st_mtime_ns}
        new = not self.journal.exists()
        with open(self.journal, "a") as out:
            out.write("\n" + json.dumps(entry) + "\n"); out.flush(); os.fsync(out.fileno())
        if new:
            _flush_folder(self.journal.parent)
        self.known[str(target)] = entry

    def put(self, target, blocks, mode):
        """blocks: the file's contents in pieces. Returns one of the words above; CHANGED and CONFLICT leave the file alone.
        A file that is put back whole never becomes readable by more people than it was."""
        target = Path(target); make_folder(target.parent)
        try:
            mode &= stat.S_IMODE(target.lstat().st_mode) | 0o600
        except FileNotFoundError:
            pass
        beside, digest, size = _write_beside(target, blocks, mode)
        try:
            if not os.path.lexists(target):
                self._note(target, beside, digest, size)
                try:
                    os.link(beside, target)             # unlike a rename, this cannot overwrite
                except FileExistsError:
                    return CONFLICT
                return RESTORED
            verdict = self._judge(target, digest, size, beside)
            if verdict == COMPLETE and str(target) not in self.known:
                self._note(target, target, digest, size)        # so a later run knows that it was, whatever the station does with it since
            if verdict == REPAIRED:
                self._note(target, beside, digest, size)
                os.replace(beside, target)
            return verdict
        finally:
            beside.unlink(missing_ok=True); _flush_folder(target.parent)

    def _judge(self, target, digest, size, complete):
        try:
            found = target.lstat()
            if not stat.S_ISREG(found.st_mode):
                return CONFLICT
            here, short = hashlib.sha256(), True
            with open(target, "rb") as have, open(complete, "rb") as want:
                while block := have.read(1 << 20):
                    here.update(block); short = short and want.read(len(block)) == block
        except OSError:
            return CONFLICT
        if here.hexdigest() == digest:
            return COMPLETE
        entry = self.known.get(str(target))
        if not entry or entry["sha256"] != digest:
            return CONFLICT                 # not known to be ours
        untouched = (found.st_ino, found.st_mtime_ns) == (entry["inode"], entry["mtime_ns"])
        # Ours, and damaged: nobody wrote to it since, or only its beginning is there. Else the station has gone on with it.
        return REPAIRED if untouched or (short and found.st_size < size) else CHANGED
