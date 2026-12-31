"""Who may begin background analysis work, and when: one worker at a time, and none while an update holds the analyzer.

The protected updater writes HOLD before it changes code or database, then waits until the worker lock is free. A worker
takes the lock first and looks at the hold afterwards. In whichever order the two meet, one sees the other: the worker
finds the hold, or the updater finds the lock. See docs/ANALYSIS_JOBS.md.

A command that analyzes or converts by itself (``import_songs``, ``fix_unknown_artists``) is such a worker while it does so.
Looking at ``held`` alone is never enough for that: an update may place its hold right afterwards.

The lock is a file lock, because it has to last as long as the process works: a PostgreSQL session lock is gone as soon as
Django replaces its connection, which recovering an interrupted publication does every time."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import time

from library.services import media_publication

#: Made, written and removed only by the protected updater (root). The application can read the folder, not change it.
HOLD = Path("/var/lib/isadoraair-updater/analyzer.hold")
LOCK_NAME = "analyzer.lock"
LOCK_OWNER = 0
#: On a station whose protected updater is installed, also before that has run for the first time.
UPDATER_INSTALLED = Path("/etc/isadoraair/updater-bootstrap.json")
#: The updater looks at the lock by taking it for an instant; that must not turn a worker away.
LOCK_PATIENCE_SECONDS = 1.0

HELD = "An update holds the analyzer. Nothing was started; it continues by itself after the update."
BUSY = "Another analysis worker is running."
NO_LOCK = ("The analyzer's lock file {path} {why}. Nothing was started, because an update could not see this work. "
           "The protected updater makes the file when it starts; see docs/ANALYSIS_JOBS.md.")


class NotAdmitted(Exception):
    """No analyzer work may begin now. Nothing was done."""


class Held(NotAdmitted):
    pass


class Busy(NotAdmitted):
    pass


class NoLock(NotAdmitted):
    """The lock is needed here and cannot be relied on."""


#: How often this process holds the lock now.
_mine = 0


def mine() -> bool:
    """This process has the lock."""
    return bool(_mine)


def require() -> None:
    """For code that only the holder of the lock may run."""
    if not _mine:
        raise RuntimeError("the analyzer's lock is not held")


def _present(path: Path) -> bool:
    """What cannot be looked at counts as present: neither a hold nor an updater may be overlooked."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def held() -> bool:
    """A missing folder is a station without this updater, or one where it has never run."""
    return _present(HOLD)


def _open_lock() -> tuple[int, Path]:
    if not _present(HOLD.parent) and not _present(UPDATER_INSTALLED):
        # No updater here: one worker at a time is all that is needed, and the application's own file will do.
        try:
            path = media_publication.control_folder("locks") / LOCK_NAME
            return os.open(path, os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644), path
        except OSError as exc:
            raise NoLock(f"The analyzer cannot make its lock file in the music library ({exc.strerror}).") from exc
    path = HOLD.with_name(LOCK_NAME)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise NoLock(NO_LOCK.format(path=path, why="is missing")) from None
    except OSError as exc:
        raise NoLock(NO_LOCK.format(path=path, why=f"cannot be opened ({exc.strerror})")) from exc
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != LOCK_OWNER or info.st_mode & 0o022 or info.st_nlink > 1:
        os.close(fd)
        raise NoLock(NO_LOCK.format(path=path, why="is not the protected file it should be"))
    return fd, path


def _same_file(fd: int, path: Path) -> bool:
    try:
        return os.path.samestat(os.fstat(fd), path.lstat())
    except OSError:
        return False


@contextmanager
def admitted(patience=None):
    """The worker lock, for as long as the work lasts; it ends with the process at the latest, and with nothing else.
    Raises before anything is touched. ``patience``: seconds to wait for another holder."""
    if held():
        raise Held(HELD)
    fd, path = _open_lock()
    try:
        deadline = time.monotonic() + (LOCK_PATIENCE_SECONDS if patience is None else patience)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if held():
                    raise Held(HELD) from None
                if time.monotonic() >= deadline:
                    raise Busy(BUSY) from None
                time.sleep(0.05)
        if not _same_file(fd, path):                     # another file by that name: others would lock that one
            raise NoLock(NO_LOCK.format(path=path, why="was replaced"))
        if held():                                       # placed between the first look and the lock
            raise Held(HELD)
        global _mine
        _mine += 1
        try:
            yield
        finally:
            _mine -= 1
    finally:
        os.close(fd)


@contextmanager
def ensured():
    """``admitted``, unless this process is already: for work that the analyzer does, and a command too."""
    if _mine:
        yield
        return
    with admitted():
        yield
