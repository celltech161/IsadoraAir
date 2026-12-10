"""Now Playing metadata publication and its reader contract (r0157, roadmap 1.27).

The engine publishes one resolved snapshot per track presentation::

    {"title": "Song title", "artist": "Artist name", "timestamp": "1796877151.123456"}

All three values are strings (Liquidsoap infers a strict type from the JSON).
The same snapshot -- one dict, one timestamp -- goes to two files on the
volatile runtime filesystem:

* ``now_playing_v2.json`` (AUTHORITATIVE): a uniquely named temporary in the
  same directory, then ``rename()`` over the path. A reader sees the previous
  complete document or the new complete document, never a partial one.
* ``now_playing.json`` (COMPATIBILITY): rewritten in place, exactly as before
  r0157, because the encoder scripts rendered before r0157 (format v6 and
  earlier, including any persisted last-known-good) watch it with Liquidsoap
  ``file.watch()``, which stops firing after the watched inode is replaced.
  A reader can catch it mid-write; such a read is invalid and ignored.

The two files are not updated atomically together.

**Reader contract** (the v7 Liquidsoap reader, RBDS and the RBDS admin
preview implement the same rule): read both files; a file that is missing,
unreadable, not a JSON object, or lacks a string ``title``/``artist`` and a
finite non-negative numeric ``timestamp`` string contributes nothing; of the
valid ones take the one with the greater timestamp, the authoritative file on
a tie. Under a current engine both carry the same timestamp, so the
authoritative file wins. The compatibility file wins only when it is strictly
newer -- which happens only when the authoritative file was not written for
that event: an older engine (restored, or still running between source
advance and its restart) that writes only the compatibility file, or a failed
authoritative write. A stale authoritative file therefore cannot freeze the
metadata while a producer is active. When neither is valid, the reader keeps
its last good snapshot.

The legacy placeholder (``ensure_legacy_placeholder``) is published by
``link()`` from a complete temporary, so it can never overwrite or interleave
with an engine publication; its timestamp is ``"0"`` so it never outranks one.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
from pathlib import Path

RUNTIME_DIRECTORY = Path("/run/isadoraair")
LEGACY_PATH = RUNTIME_DIRECTORY / "now_playing.json"
AUTHORITATIVE_PATH = RUNTIME_DIRECTORY / "now_playing_v2.json"
TEMP_PREFIX = ".now_playing_v2."             # authoritative publication temporaries only
PLACEHOLDER_PREFIX = ".now_playing_placeholder."
TEMP_SUFFIX = ".tmp"
PLACEHOLDER_TIMESTAMP = "0"
MAX_DOCUMENT_BYTES = 64 * 1024
FIELDS = ("title", "artist", "timestamp")


def make_snapshot(title, artist, now=None):
    """The one payload of a publication event."""
    return {"title": str(title), "artist": str(artist), "timestamp": str(time.time() if now is None else now)}


def encode(snapshot):
    return json.dumps(snapshot, ensure_ascii=False).encode("utf-8")


def timestamp_value(text):
    """The timestamp string as a float, or None when it is not a finite,
    non-negative number."""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def validate(data):
    """The snapshot ``{title, artist, timestamp}`` when ``data`` satisfies the
    reader contract, else None. Unknown extra keys are ignored."""
    if not isinstance(data, dict):
        return None
    if not all(isinstance(data.get(name), str) for name in FIELDS):
        return None
    if timestamp_value(data["timestamp"]) is None:
        return None
    return {name: data[name] for name in FIELDS}


def read(path):
    """A valid snapshot from ``path``, or None (missing, unreadable, torn,
    oversized, malformed or invalid)."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_DOCUMENT_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_DOCUMENT_BYTES:
        return None
    try:
        return validate(json.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, ValueError):
        return None


def select(authoritative, legacy):
    """(snapshot, source) under the reader contract; (None, None) when neither
    is valid. ``source`` is "authoritative" or "compatibility"."""
    if authoritative is None and legacy is None:
        return None, None
    if legacy is None:
        return authoritative, "authoritative"
    if authoritative is None:
        return legacy, "compatibility"
    if timestamp_value(legacy["timestamp"]) > timestamp_value(authoritative["timestamp"]):
        return legacy, "compatibility"
    return authoritative, "authoritative"


def read_current(authoritative_path=AUTHORITATIVE_PATH, legacy_path=LEGACY_PATH):
    """One consistent snapshot for a reader tick: (snapshot or None, source)."""
    return select(read(authoritative_path), read(legacy_path))


def publish_authoritative(snapshot, path=AUTHORITATIVE_PATH):
    """Atomic publication: same-directory unique temporary, 0644, rename. On
    any failure the previous file is untouched and the temporary removed."""
    path = Path(path)
    data = encode(snapshot)
    fd, temporary = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX, dir=path.parent)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fchmod(fd, 0o644)
        finally:
            os.close(fd)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def publish_legacy(snapshot, path=LEGACY_PATH):
    """The pre-r0157 in-place write (same inode), for file.watch() readers."""
    Path(path).write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")


def publish(snapshot, *, authoritative_path=AUTHORITATIVE_PATH, legacy_path=LEGACY_PATH):
    """Publish one snapshot to both files, each attempted whatever happened to
    the other. Returns {"authoritative": None | OSError, "compatibility": ...}."""
    outcome = {}
    try:
        Path(authoritative_path).parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass                                  # each write below reports its own failure
    for name, writer, path in (("authoritative", publish_authoritative, authoritative_path),
                               ("compatibility", publish_legacy, legacy_path)):
        try:
            writer(snapshot, path)
            outcome[name] = None
        except OSError as exc:
            outcome[name] = exc
    return outcome


def remove_stale_temporaries(directory=RUNTIME_DIRECTORY):
    """Remove authoritative publication temporaries a killed writer left
    behind (the engine is their only writer; it calls this once at its first
    publication). Placeholder temporaries are never touched here."""
    removed = 0
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    for name in names:
        if name.startswith(TEMP_PREFIX) and name.endswith(TEMP_SUFFIX):
            try:
                os.unlink(os.path.join(directory, name))
                removed += 1
            except OSError:
                pass
    return removed


def ensure_legacy_placeholder(path=LEGACY_PATH):
    """Make sure the compatibility file exists for a ``file.watch()`` script,
    WITHOUT ever replacing or interleaving with a real publication: a complete
    temporary is ``link()``ed to the path, which fails if anything is there.
    Returns True when the placeholder was created."""
    path = Path(path)
    if path.exists():
        return False
    data = json.dumps({"title": "", "artist": "", "timestamp": PLACEHOLDER_TIMESTAMP}).encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=PLACEHOLDER_PREFIX, suffix=TEMP_SUFFIX, dir=path.parent)
    try:
        try:
            os.write(fd, data)
            os.fchmod(fd, 0o644)
        finally:
            os.close(fd)
        try:
            os.link(temporary, path)
            return True
        except FileExistsError:
            return False
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass
