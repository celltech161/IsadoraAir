"""Who may begin background analysis work, and when: one worker at a time, and none while an update holds the analyzer.

The protected updater writes HOLD before it changes code or database, then waits until the worker lock is free. A worker
takes the lock first and looks at the hold afterwards. In whichever order the two meet, one sees the other: the worker
finds the hold, or the updater finds the lock. See docs/ANALYSIS_JOBS.md."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

from django.db import connection

#: Written and removed only by the protected updater (root). The application can read the folder, not change it.
HOLD = Path("/var/lib/isadoraair-updater/analyzer.hold")
LOCK = (0x414E4C5A, 1)                                   # "ANLZ"; a PostgreSQL session advisory lock

HELD = "An update holds the analyzer. Nothing was started; it continues by itself after the update."
BUSY = "Another analysis worker is running."


class NotAdmitted(Exception):
    """No analyzer work may begin now. Nothing was done."""


class Held(NotAdmitted):
    pass


class Busy(NotAdmitted):
    pass


def held() -> bool:
    """A hold that cannot be read counts as one; a missing folder is a station without this updater."""
    try:
        HOLD.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


@contextmanager
def admitted():
    """The worker lock, for as long as the work lasts. Raises before anything is touched."""
    if held():
        raise Held(HELD)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", LOCK)
        if not cursor.fetchone()[0]:
            raise Busy(BUSY)
    try:
        if held():                                       # placed between the first look and the lock
            raise Held(HELD)
        yield
    finally:
        # A connection that broke has lost the lock already, and must not hide what broke it.
        if connection.connection is not None and connection.is_usable():
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s, %s)", LOCK)
