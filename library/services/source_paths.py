"""Per-source-path coordination between Track registration and post-delete media cleanup (3.11, L1).

A deleted Track's audio is unlinked *after* its row deletion commits.  A different transaction that
registers a Track at the same ``filepath`` is invisible to that cleanup until it commits, so without
coordination the cleanup can remove audio a Track is in the middle of claiming.  Both sides therefore
take the same PostgreSQL *transaction-scoped* advisory lock, keyed by the path:

* **Registration** -- ``Track.save()`` (create, or a ``filepath`` change), ``Track.objects.bulk_create`` and
  a literal ``filepath`` in ``QuerySet.update``/``bulk_update`` take the lock inside their transaction
  before the write, and keep it until that transaction ends (commit, rollback or a lost connection all
  release it; nothing can leak).
* **Cleanup** -- takes the lock in its own short transaction (bounded wait), and only then checks for a
  live owner and unlinks.  A registration that holds the lock makes the cleanup wait until it has
  committed (the owner is then visible) or rolled back (the path is genuinely free).

The lock is per path (64-bit hash), never global.  **Order: path lock(s), then the Track row, then any
waveform-cache lock.**  Every path-registering write claims its path before it writes (and so locks) the
row: ``save``/``update``/``bulk_update``/``bulk_create`` claim before their statement, several paths are
claimed in sorted order, and ``TrackQuerySet.update_or_create`` claims a literal ``defaults["filepath"]``
before Django's ``select_for_update``.  Cleanup and ``remove_track_file`` take the lock before their
ownership lookup and lock no Track row.  Every file relocation -- Track Detail's category change, the
reconciliation's category-drift repair and the bulk editor's "move files" -- goes through
``library.services.media_relocation.execute``, which takes the source's and the destination's locks (sorted)
before the Track's row, then claims the destination re-entrantly when it saves the row; its removal of the old
entry after commit takes the old path's lock again in a short transaction of its own and locks no Track row.
(Until 3.11 Track Detail locked the row first and then claimed the destination; that exception is gone: it now
decides the paths from an unlocked read, takes the path locks, then the row, and refuses with 409 if the row
changed in between.)  No documented exception remains.  Should a cycle arise anyway, PostgreSQL detects it and
aborts one side, which rolls back.  A wait is always bounded (``lock_timeout``): the cleanup retains the file, a
registration fails visibly, a relocation reports "busy".

``remove_track_file`` (an explicit recall) and ``sync_track_file`` (registration of a file that already
exists) are the two ends of a recall race.  The recall looks up the Track and unlinks only while holding the
lock.  The registration re-checks, under the lock, that the file is still there and still the file whose
tags it read.  Whichever is first, no committed Track points at recalled audio.

**Unresolved deliveries.**  ``acquire`` also refuses (``PathFenced``, an ``OperationalError``: every caller already
treats that as "busy, nothing changed") a path whose interrupted recurring delivery has not been settled, and any
path inside the delivery staging tree (``library.services.media_publication``).  The journal of a delivery is
written and removed only while this lock is held, so the answer cannot change under a holder.

It does not cover a file an outside program exposes at the final path before it registers a Track (the
syndicated ingest scripts copy the file, then start ``sync_track_file``).  That interval is covered by the
cleanup's conservative freshness rule in :mod:`library.services.track_deletion`.
"""
from __future__ import annotations

import hashlib
import os

from django.db import OperationalError, connections

#: A registration waits at most this long for a cleanup (or another registration) of the same path.
REGISTRATION_LOCK_TIMEOUT_MS = 10_000
#: A cleanup waits at most this long for a registration in flight; on timeout it retains the file.
CLEANUP_LOCK_TIMEOUT_MS = 5_000


class PathFenced(OperationalError):
    """An unsettled recurring delivery owns the path, or it is private delivery staging; nothing was changed."""


def lock_key(path) -> int:
    """Deterministic signed 64-bit advisory-lock key for a source path (same string => same key)."""
    digest = hashlib.blake2b(os.fsencode(os.path.normpath(os.fspath(path))), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def acquire(path, using: str, *, timeout_ms: int) -> None:
    """Take the path's transaction-scoped advisory lock; the caller must be inside ``atomic``.

    Raises ``django.db.OperationalError`` if the lock is not obtained within ``timeout_ms`` (the surrounding
    transaction is then aborted, which releases anything it held), or at once as ``PathFenced`` while an
    unsettled recurring delivery owns the path."""
    with connections[using].cursor() as cursor:
        cursor.execute("SELECT current_setting('lock_timeout')")
        previous = cursor.fetchone()[0]
        cursor.execute("SELECT set_config('lock_timeout', %s, true)", [f"{int(timeout_ms)}ms"])
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_key(path)])
        # The bound applies to this acquisition only, not to later statements of the caller's transaction.
        cursor.execute("SELECT set_config('lock_timeout', %s, true)", [previous])
    from library.services import media_publication
    reason = media_publication.blocked(path)
    if reason:
        raise PathFenced(reason)
