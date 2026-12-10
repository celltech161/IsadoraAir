"""STATIC_ROOT storage: every destination operation is descriptor-confined.

nginx serves ``/static/`` straight from STATIC_ROOT as a different account, so
every directory there must be traversable and every file readable by others.
Update Center runs ``collectstatic`` under the updater's ``UMask=0077``; with
Django's pathname-based storage a new static directory came out ``0700``
(HTTP 403: r0107's iPortal scripts, the weather CSS/JS before them).

**Invariant (r0108).** No collectstatic destination operation trusts a mutable
pathname. The application account can rename or replace the directories
above STATIC_ROOT (``/home/jreed``, the checkout) and anything inside it, so a
pathname resolved twice -- checked, then used -- can be swapped for a symlink
in between and steer a create, write, delete, rename or chmod onto private
files elsewhere (Codex reproduced each class). So:

* STATIC_ROOT is reached from ``/`` -- the one trusted anchor -- one component
  at a time, each opened relative to the previous directory descriptor with
  ``O_DIRECTORY|O_NOFOLLOW`` and verified with ``fstat()``; a symlink anywhere
  on the way fails closed (StaticConfinementError). Only the final component
  may be created (``mkdir`` relative to its pinned parent, then re-opened
  no-follow, verified and ``fchmod``-ed);
* a destination name becomes a relative component list (no absolute names,
  ``..`` or NUL) walked the same way from the pinned root: intermediate
  directories are opened -- or created -- relative to their pinned parent;
* existence, size and modification time are ``fstatat(AT_SYMLINK_NOFOLLOW)``
  of the leaf relative to its pinned parent; a symlink leaf is reported as
  existing but without a usable time, so collectstatic deletes and replaces
  the ENTRY;
* a file is written to a fresh ``O_CREAT|O_EXCL|O_NOFOLLOW`` temporary in the
  pinned parent, given its mode with ``fchmod`` on that descriptor, and
  renamed over the leaf with ``renameat`` inside the same pinned directory --
  a symlink leaf is replaced as an entry, never written through;
* deletion is ``unlinkat``/``rmdir`` relative to the pinned parent (a symlink's
  referent is never touched; directories are never deleted recursively);
* ``path()`` is not offered: collectstatic then treats this storage as
  non-local and never runs its own pathname code against the destination
  (``os.path.islink``/``os.unlink``/``os.makedirs`` on full paths, and
  ``--link``, which is refused);
* after every run (collectstatic's ``post_process``) the whole tree is
  reconciled through descriptors (``reconcile_static_permissions``).

Directories become ``0755`` and files ``0644`` -- set on the opened object,
adding bits only. Uploads, ProductionMedia, reports and every other storage
keep their own restrictive permissions: FILE_UPLOAD_PERMISSIONS and
FILE_UPLOAD_DIRECTORY_PERMISSIONS stay unset. Without descriptor-relative,
no-follow primitives everything fails closed: there is no pathname fallback.

**Content generations (r0157, roadmap 1.29).** A browser or a CDN edge that
keeps an old ``/static/<name>`` can pair it with new HTML (r0156: stale
Aircheck JavaScript stopped the Console's polling at both stations). So every
collectstatic run also publishes the complete static tree as an immutable,
content-addressed generation::

    STATIC_ROOT/versions/<generation>/<name>

``<generation>`` is derived from every collected logical name and the SHA-256
of its SOURCE bytes (never timestamps, a release label or Git HEAD), so equal
inputs give the same identity and any changed byte gives a new one. Relative
references inside CSS and JavaScript keep working because the whole tree is
copied with its directory structure. The generation is built in a private
temporary directory inside ``versions/``, every file is re-read and verified,
and only then is the directory renamed into place in one ``renameat``: a
generation that exists is complete. An existing generation is never
rewritten: a repeated collection verifies it byte for byte and fails loudly
if it differs. The lifecycle lock protects leases and retention, and
``--clear`` does not touch ``versions/``. The unversioned ``/static/<name>`` tree is kept
for compatibility, and a destination whose bytes differ from the source is
rewritten even when its modification time looks current.

``url()`` (``{% static %}``, Admin ``Media``) names the generation of the
sources this process would collect after verifying and leasing that generation.
Development and compatibility callers can use unversioned paths. The
production WSGI handler withholds rendered pages until a lease is in place.
Every generation operation uses the same descriptor-confined primitives.
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import secrets
import stat
import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone as dt_timezone
from types import SimpleNamespace
from urllib.parse import urljoin

from django.apps import apps
from django.conf import settings
from django.contrib.staticfiles.utils import check_settings
from django.core.exceptions import ImproperlyConfigured, SuspiciousFileOperation
from django.core.files import File
from django.core.files.storage import Storage
from django.utils.encoding import filepath_to_uri

STATIC_DIRECTORY_MODE = 0o755
STATIC_FILE_MODE = 0o644
MAX_DEPTH = 64
TEMP_PREFIX = ".isadoraair-static-"
# r0157 content generations (see the module docstring).
GENERATIONS_DIRECTORY = "versions"
GENERATION_RECORD = ".isadoraair-generation.json"
PRIVATE_LEASES_DIRECTORY = ".isadoraair-leases"
PRIVATE_STAGING = ".isadoraair-private"
PRIVATE_HISTORY = ".isadoraair-generations.json"
GENERATION_FORMAT = 1
GENERATION_ID_LENGTH = 20                      # hex digits of the SHA-256 identity
GENERATION_RECHECK_SECONDS = 10.0              # an unpublished generation is looked for again after this
STALE_TEMPORARY_SECONDS = 3600                 # an interrupted build's directory is removed after this
_READ_CHUNK = 1024 * 1024
logger = logging.getLogger(__name__)
_NOT_A_DIRECTORY = (errno.ELOOP, errno.ENOTDIR, errno.EMLINK)


class StaticPermissionError(OSError):
    """STATIC_ROOT could not be handled safely: an entry lacks access nginx
    needs and could not be fixed, or the safe mechanism is unavailable."""


class StaticConfinementError(StaticPermissionError):
    """A destination pathname component is a symlink or not a directory: it is
    never followed."""


def _primitives():
    """The open flags, or StaticPermissionError when this platform cannot
    provide descriptor-relative, no-follow handling (no pathname fallback)."""
    missing = [name for name in ("O_NOFOLLOW", "O_DIRECTORY", "O_CLOEXEC", "O_NONBLOCK", "O_NOCTTY", "O_EXCL")
               if not hasattr(os, name)]
    for function in (os.open, os.mkdir, os.unlink, os.rmdir, os.rename, os.stat):
        if function not in os.supports_dir_fd:
            missing.append(f"{function.__name__}(dir_fd=)")
    if os.stat not in os.supports_follow_symlinks:
        missing.append("stat(follow_symlinks=False)")
    if os.listdir not in os.supports_fd:
        missing.append("listdir(fd)")
    if not hasattr(os, "fchmod"):
        missing.append("fchmod")
    if missing:
        raise StaticPermissionError(
            f"STATIC_ROOT cannot be handled safely on this platform (missing: {', '.join(missing)})")
    return SimpleNamespace(
        anchor=os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC,
        directory=os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        # Any entry: never follows a final symlink (ELOOP), never blocks on a
        # FIFO, never becomes a controlling terminal; judged by fstat after.
        entry=os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC,
        create=os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
    )


def _refusal(label, exc):
    if exc.errno in _NOT_A_DIRECTORY:
        return StaticConfinementError(exc.errno, f"{label} is a symlink or not a directory; refusing to follow it")
    return StaticPermissionError(exc.errno, f"{label} could not be opened safely: {exc.strerror}")


def _add_mode(fd, info, required, label):
    """Add ``required`` bits to the opened object. True when it changed."""
    mode = stat.S_IMODE(info.st_mode)
    if mode & required == required:
        return False
    try:
        os.fchmod(fd, mode | required)              # the opened object itself; never a path
    except (OSError, NotImplementedError) as exc:
        raise StaticPermissionError(
            f"{label} is mode {mode:04o}; nginx needs at least {required:04o} and it could not be changed: {exc}"
        ) from exc
    return True


def _open_directory(parent_fd, name, label, flags, *, create, static):
    """Open ``name`` relative to ``parent_fd`` as a directory, never following
    a symlink. Absent: None, or -- with ``create`` -- made with mkdir relative
    to the same pinned parent and re-opened (another process winning the race
    is fine; whatever is there is validated the same way). ``static``
    directories (STATIC_ROOT and below) get at least 0755 when ``create``."""
    try:
        fd = os.open(name, flags.directory, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            return None
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)          # private until fchmod below
        except FileExistsError:
            pass
        except OSError as exc:
            raise StaticPermissionError(exc.errno, f"{label} could not be created: {exc.strerror}") from exc
        try:
            fd = os.open(name, flags.directory, dir_fd=parent_fd)
        except OSError as exc:
            raise _refusal(label, exc) from exc
    except OSError as exc:
        raise _refusal(label, exc) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise StaticConfinementError(errno.ENOTDIR, f"{label} is not a directory")
        if create and static:
            _add_mode(fd, info, STATIC_DIRECTORY_MODE, label)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _root_components(root):
    root = os.fspath(root)
    if not os.path.isabs(root):
        raise ImproperlyConfigured(f"STATIC_ROOT must be an absolute path (got {root!r})")
    parts = [part for part in root.split("/") if part not in ("", ".")]
    if not parts or ".." in parts or any("\x00" in part for part in parts):
        raise ImproperlyConfigured(f"STATIC_ROOT {root!r} is not a plain absolute directory path")
    return parts


def open_static_root(root, *, create=False):
    """A descriptor pinning STATIC_ROOT, reached from ``/`` (the trusted anchor)
    one component at a time with O_DIRECTORY|O_NOFOLLOW; None when it does not
    exist and ``create`` is false. Only the final component is ever created;
    a missing ancestor, a symlink or a non-directory anywhere fails closed."""
    flags = _primitives()
    parts = _root_components(root)
    fd = os.open("/", flags.anchor)
    try:
        for index, part in enumerate(parts):
            label = "/" + "/".join(parts[:index + 1])
            last = index == len(parts) - 1
            child = _open_directory(fd, part, label, flags, create=create and last, static=last)
            if child is None:
                if create:
                    raise StaticPermissionError(errno.ENOENT, f"{label} does not exist")
                return None
            os.close(fd)
            fd = child
        result, fd = fd, None
        return result
    finally:
        if fd is not None:
            os.close(fd)


def reconcile_static_permissions(root) -> list[str]:
    """Give every directory under ``root`` (``root`` included) at least
    ``0755`` and every regular file at least ``0644``, adding bits only, and
    return the paths changed (labels only: nothing is opened by them).

    The root is pinned by open_static_root; everything below is reached ONLY
    through that descriptor: each child is opened relative to its parent's
    descriptor with O_NOFOLLOW, judged by fstat() of what was actually
    opened, and changed with fchmod() on that descriptor. Symlinks are skipped
    (never followed), an entry that vanishes is skipped; anything that cannot
    be opened safely or repaired fails the run."""
    flags = _primitives()
    root_fd = open_static_root(root, create=False)
    if root_fd is None:
        return []
    changed = []
    try:
        _reconcile_directory(root_fd, os.fspath(root), flags.entry, changed, depth=0)
    finally:
        os.close(root_fd)
    return changed


def _reconcile_directory(dir_fd, label, entry_flags, changed, *, depth):
    if depth > MAX_DEPTH:
        raise StaticPermissionError(f"{label}: static tree deeper than {MAX_DEPTH} levels")
    info = os.fstat(dir_fd)
    if not stat.S_ISDIR(info.st_mode):
        raise StaticPermissionError(f"{label} is not a directory")
    if _add_mode(dir_fd, info, STATIC_DIRECTORY_MODE, label):
        changed.append(label)
    for name in sorted(os.listdir(dir_fd)):
        if depth == 1 and os.path.basename(label) == GENERATIONS_DIRECTORY and (
                name in (PRIVATE_LEASES_DIRECTORY, PRIVATE_STAGING, PRIVATE_HISTORY) or name.startswith(TEMP_PREFIX)):
            continue
        if depth == 2 and os.path.basename(os.path.dirname(label)) == GENERATIONS_DIRECTORY and name == GENERATION_RECORD:
            continue
        child = os.path.join(label, name)
        try:
            fd = os.open(name, entry_flags, dir_fd=dir_fd)
        except FileNotFoundError:
            continue                                # removed meanwhile
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENXIO):
                continue                            # a symlink (never followed) or a socket
            raise StaticPermissionError(f"{child} could not be opened safely: {exc}") from exc
        try:
            entry = os.fstat(fd)                    # what was ACTUALLY opened decides
            if stat.S_ISDIR(entry.st_mode):
                _reconcile_directory(fd, child, entry_flags, changed, depth=depth + 1)
            elif stat.S_ISREG(entry.st_mode):
                if _add_mode(fd, entry, STATIC_FILE_MODE, child):
                    changed.append(child)
            # FIFOs and anything else: left alone
        finally:
            os.close(fd)


def destination_components(name, *, allow_root=False):
    """A destination name as relative components beneath STATIC_ROOT. Absolute
    names, ``..``, NUL and (unless ``allow_root``) the root itself are refused;
    empty and ``.`` components are dropped."""
    name = os.fsdecode(os.fspath(name))
    if "\x00" in name:
        raise SuspiciousFileOperation("a static destination name contains NUL")
    if name.startswith("/"):
        raise SuspiciousFileOperation(f"absolute static destination name {name!r}")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise SuspiciousFileOperation(f"static destination name {name!r} leaves STATIC_ROOT")
    if not parts and not allow_root:
        raise SuspiciousFileOperation("empty static destination name")
    return parts


class StaticGenerationError(StaticPermissionError):
    """A static content generation could not be built, verified or published,
    or a published generation does not match its identity. Nothing that was
    published before is modified."""


def static_sources(ignore_patterns=None):
    """Every static file collectstatic would collect, as ``{name: (storage,
    path)}`` in collection order -- the same finders, default ignore patterns
    and first-found-wins rule as Django's collectstatic, so the web process
    and collectstatic agree on the generation without sharing any state."""
    from django.contrib.staticfiles.finders import get_finders

    if ignore_patterns is None:
        ignore_patterns = apps.get_app_config("staticfiles").ignore_patterns
    patterns = list({os.path.normpath(pattern) for pattern in ignore_patterns})
    found = {}
    for finder in get_finders():
        for path, storage in finder.list(patterns):
            name = os.path.join(storage.prefix, path) if getattr(storage, "prefix", None) else path
            found.setdefault(name.replace(os.sep, "/"), (storage, path))
    return found


def _hash_stream(handle):
    digest, size = hashlib.sha256(), 0
    while True:
        chunk = handle.read(_READ_CHUNK)
        if not chunk:
            return digest.hexdigest(), size
        digest.update(chunk)
        size += len(chunk)


def _source_entry(storage, path):
    with storage.open(path, "rb") as handle:
        return _hash_stream(handle)


def generation_entries(sources):
    """``[(name, sha256, size)]`` sorted by name, from the SOURCE bytes. A
    source name that would land inside the reserved ``versions/`` namespace,
    or that is not a plain relative name, is refused."""
    entries = []
    for name, (storage, path) in sources.items():
        parts = destination_components(name)
        if parts[0] == GENERATIONS_DIRECTORY:
            raise StaticGenerationError(
                f"static source {name!r} uses the reserved {GENERATIONS_DIRECTORY}/ namespace")
        digest, size = _source_entry(storage, path)
        entries.append(("/".join(parts), digest, size))
    entries.sort()
    return entries


def generation_identity(entries):
    """Deterministic identity of a complete tree: SHA-256 over the canonical
    list of (logical name, content SHA-256, size)."""
    canonical = json.dumps({"format": GENERATION_FORMAT, "files": [list(entry) for entry in entries]},
                           separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()[:GENERATION_ID_LENGTH]


def _record_bytes(identity, entries):
    return (json.dumps({"format": GENERATION_FORMAT, "generation": identity,
                        "files": [list(entry) for entry in entries]},
                       indent=1, ensure_ascii=True) + "\n").encode("ascii")


def _open_child_directory(parent_fd, name, label):
    """An existing child directory, opened no-follow; None when absent."""
    return _open_directory(parent_fd, name, label, _primitives(), create=False, static=False)


def _read_regular(dir_fd, name, label):
    """(bytes-hash, size) of a regular file, opened no-follow relative to its
    pinned directory and judged by fstat of what was opened."""
    flags = _primitives()
    try:
        fd = os.open(name, flags.entry, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            raise StaticGenerationError(exc.errno, f"{label} is not a regular file") from exc
        raise
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise StaticGenerationError(errno.EINVAL, f"{label} is not a regular file")
        return _hash_stream(handle)


def _walk_parent(root_fd, parts, label, *, create):
    """The pinned directory holding ``parts[-1]`` below ``root_fd`` (a new
    descriptor the caller closes), every component opened no-follow; None when
    absent and not ``create``. Created directories are given 0755."""
    flags = _primitives()
    fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            child = _open_directory(fd, part, f"{label}/{part}", flags, create=create, static=True)
            os.close(fd)
            fd = child
            if fd is None:
                return None
        result, fd = fd, None
        return result
    finally:
        if fd is not None:
            os.close(fd)


def _read_record(generation_fd, label):
    flags = _primitives()
    try:
        fd = os.open(GENERATION_RECORD, flags.entry, dir_fd=generation_fd)
    except FileNotFoundError:
        raise StaticGenerationError(errno.ENOENT, f"{label} has no {GENERATION_RECORD}") from None
    except OSError as exc:
        raise StaticGenerationError(exc.errno, f"{label}/{GENERATION_RECORD} could not be opened safely") from exc
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise StaticGenerationError(errno.EINVAL, f"{label}/{GENERATION_RECORD} is not a regular file")
        raw = handle.read(16 * 1024 * 1024)
    try:
        record = json.loads(raw)
        files = [tuple(entry) for entry in record["files"]]
        if record.get("format") != GENERATION_FORMAT or not all(
                len(entry) == 3 and isinstance(entry[0], str) and isinstance(entry[1], str)
                and isinstance(entry[2], int) for entry in files):
            raise ValueError("unexpected record shape")
        return record.get("generation"), files
    except (ValueError, KeyError, TypeError) as exc:
        raise StaticGenerationError(errno.EINVAL, f"{label}/{GENERATION_RECORD} is malformed: {exc}") from exc


def verify_generation(generation_fd, identity, entries, label, *, contents=True):
    """Fail (StaticGenerationError) unless the opened generation directory's
    record names exactly ``identity``/``entries`` and every listed file is a
    regular file of the expected size -- and, with ``contents``, the expected
    SHA-256."""
    recorded_identity, recorded = _read_record(generation_fd, label)
    if recorded_identity != identity or recorded != list(entries):
        raise StaticGenerationError(errno.EINVAL, f"{label}: its record does not match generation {identity}")
    for name, digest, size in entries:
        parts = destination_components(name)
        parent = _walk_parent(generation_fd, parts, label, create=False)
        if parent is None:
            raise StaticGenerationError(errno.ENOENT, f"{label}/{name} is missing")
        try:
            if contents:
                found = _read_regular(parent, parts[-1], f"{label}/{name}")
            else:
                info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    raise StaticGenerationError(errno.EINVAL, f"{label}/{name} is not a regular file")
                found = (digest, info.st_size)
        except FileNotFoundError:
            raise StaticGenerationError(errno.ENOENT, f"{label}/{name} is missing") from None
        finally:
            os.close(parent)
        if found != (digest, size):
            raise StaticGenerationError(errno.EINVAL, f"{label}/{name} does not match generation {identity}")


def open_private_directory(parent_fd, name, label, *, create=False):
    """A directory for internal state, opened relative to its pinned parent."""
    fd = _open_directory(parent_fd, name, f"{label}/{name}", _primitives(), create=create, static=False)
    if fd is not None and stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
        os.close(fd)
        raise StaticPermissionError(errno.EACCES, f"{label}/{name} must have mode 0700")
    return fd


PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600


def _restrict_entry(dir_fd, name, label, changed, *, directory_mode=None):
    """Give one private entry below a pinned directory its exact private mode:
    a regular file 0600, and -- when ``directory_mode`` is given -- a
    directory that mode. The entry is opened no-follow, judged by fstat() of
    what was opened and changed with fchmod() on that descriptor. A symlink,
    socket or anything else is left alone and never followed. A regular file
    with more than one hard link may share its inode with a file outside
    STATIC_ROOT, so its mode is never changed (logged instead)."""
    try:
        fd = os.open(name, _primitives().entry, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO):
            return
        raise StaticPermissionError(exc.errno, f"{label} could not be opened safely: {exc.strerror}") from exc
    try:
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1:
                logger.warning("static generations: %s has %d hard links; its mode was not changed",
                               label, info.st_nlink)
                return
            wanted = PRIVATE_FILE_MODE
        elif stat.S_ISDIR(info.st_mode) and directory_mode is not None:
            wanted = directory_mode
        else:
            return
        mode = stat.S_IMODE(info.st_mode)
        if mode != wanted:
            try:
                os.fchmod(fd, wanted)                   # the opened object itself; never a path
            except OSError as exc:
                raise StaticPermissionError(
                    exc.errno, f"{label} is mode {mode:04o}; it must be {wanted:04o} and could not be restored") from exc
            changed.append(label)
    finally:
        os.close(fd)


def restore_private_permissions(versions_fd, label) -> list[str]:
    """Re-establish the private boundary below the pinned ``versions/``
    descriptor (the caller holds the generation lock) and return the labels
    changed.

    A release older than r0157 does not know these names: its collectstatic
    adds 0755/0644 to everything under STATIC_ROOT, widening the lease and
    staging directories and the private records. open_private_directory()
    rightly refuses a widened directory, so r0157's collection restores the
    exact modes before publication or a worker needs them:

    * ``.isadoraair-leases/`` and ``.isadoraair-private/`` -> 0700;
    * the history, lease files, generation records and the regular files at
      the top of the staging directory -> 0600;
    * interrupted builds at the top of the staging directory -> 0700.

    Removal remnants keep their published modes; the 0700 staging directory
    is their boundary. A private directory that is a symlink or not a
    directory fails closed (StaticConfinementError); an entry that cannot be
    restored fails the collection."""
    changed = []
    _restrict_entry(versions_fd, PRIVATE_HISTORY, f"{label}/{PRIVATE_HISTORY}", changed)
    for directory in (PRIVATE_LEASES_DIRECTORY, PRIVATE_STAGING):
        directory_label = f"{label}/{directory}"
        fd = _open_directory(versions_fd, directory, directory_label, _primitives(), create=False, static=False)
        if fd is None:
            continue
        try:
            info = os.fstat(fd)
            if stat.S_IMODE(info.st_mode) != PRIVATE_DIRECTORY_MODE:
                try:
                    os.fchmod(fd, PRIVATE_DIRECTORY_MODE)
                except OSError as exc:
                    raise StaticPermissionError(
                        exc.errno, f"{directory_label} must have mode 0700 and could not be restored") from exc
                changed.append(directory_label)
            for name in sorted(os.listdir(fd)):
                build = directory == PRIVATE_STAGING and name.startswith(TEMP_PREFIX)
                _restrict_entry(fd, name, f"{directory_label}/{name}", changed,
                                directory_mode=PRIVATE_DIRECTORY_MODE if build else None)
        finally:
            os.close(fd)
    for name in sorted(os.listdir(versions_fd)):
        if name.startswith("."):
            continue
        try:
            generation_fd = os.open(name, _primitives().directory, dir_fd=versions_fd)
        except OSError:
            continue                                    # not a generation directory; never followed
        try:
            _restrict_entry(generation_fd, GENERATION_RECORD, f"{label}/{name}/{GENERATION_RECORD}", changed)
        finally:
            os.close(generation_fd)
    return changed


def _write_new_file(dir_fd, name, chunks, label, *, private=False):
    """Write and sync a new regular file opened exclusively and no-follow."""
    fd = os.open(name, _primitives().create, 0o600, dir_fd=dir_fd)
    try:
        for chunk in chunks:
            view = memoryview(chunk)
            while view:
                view = view[os.write(fd, view):]
        if not private:
            _add_mode(fd, os.fstat(fd), STATIC_FILE_MODE, label)
        os.fsync(fd)
    finally:
        os.close(fd)


def _source_chunks(storage, path):
    with storage.open(path, "rb") as handle:
        while True:
            chunk = handle.read(_READ_CHUNK)
            if not chunk:
                return
            yield chunk


def _remove_tree(parent_fd, name, label, *, depth=0):
    """Remove ``name`` (a directory below ``parent_fd``) and everything in it,
    every operation relative to a pinned descriptor: symlinks are removed as
    entries and never followed; a directory that turns out not to be one (a
    substituted symlink) stops the removal."""
    if depth > MAX_DEPTH:
        raise StaticPermissionError(f"{label}: deeper than {MAX_DEPTH} levels")
    fd = _open_directory(parent_fd, name, label, _primitives(), create=False, static=False)
    if fd is None:
        return
    try:
        for child in os.listdir(fd):
            info = os.stat(child, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                _remove_tree(fd, child, f"{label}/{child}", depth=depth + 1)
            else:
                os.unlink(child, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent_fd)


def _remove_stale_temporaries(versions_fd, label, now, *, prefix=TEMP_PREFIX):
    """Remove aged private staging or detached removal entries of one kind."""
    for name in os.listdir(versions_fd):
        if not name.startswith(prefix):
            continue
        try:
            info = os.stat(name, dir_fd=versions_fd, follow_symlinks=False)
            if now - info.st_mtime < STALE_TEMPORARY_SECONDS:
                continue
            if stat.S_ISDIR(info.st_mode):
                _remove_tree(versions_fd, name, f"{label}/{name}")
            else:
                os.unlink(name, dir_fd=versions_fd)
        except OSError as exc:
            logger.warning("static generations: could not remove private temporary %s/%s: %s", label, name, exc)


def publish_generation(root, sources, *, entries=None, lock=None):
    """Verify an existing generation or publish a complete private build."""
    from .static_generations import GenerationLock

    entries = generation_entries(sources) if entries is None else entries
    identity = generation_identity(entries)
    by_name = {"/".join(destination_components(name)): value for name, value in sources.items()}
    with nullcontext(lock) if lock is not None else GenerationLock(root, create=True) as locked:
        versions_fd = locked.versions_fd
        label = f"{locked.label}/{identity}"
        existing = _open_child_directory(versions_fd, identity, label)
        if existing is not None:
            try:
                verify_generation(existing, identity, entries, label)
            finally:
                os.close(existing)
            return identity, False

        staging = open_private_directory(versions_fd, PRIVATE_STAGING, locked.label, create=True)
        temporary = f"{TEMP_PREFIX}{secrets.token_hex(16)}"
        build_label = f"{locked.label}/{PRIVATE_STAGING}/{temporary}"
        try:
            os.mkdir(temporary, 0o700, dir_fd=staging)
            try:
                build_fd = _open_child_directory(staging, temporary, build_label)
                if build_fd is None:
                    raise StaticGenerationError(errno.ENOENT, f"{build_label} disappeared")
                try:
                    for name, _digest, _size in entries:
                        parts = destination_components(name)
                        parent = _walk_parent(build_fd, parts, build_label, create=True)
                        try:
                            storage, path = by_name[name]
                            _write_new_file(parent, parts[-1], _source_chunks(storage, path), f"{label}/{name}")
                        finally:
                            os.close(parent)
                    _write_new_file(build_fd, GENERATION_RECORD, [_record_bytes(identity, entries)],
                                    f"{label}/{GENERATION_RECORD}", private=True)
                    verify_generation(build_fd, identity, entries, build_label)
                    _add_mode(build_fd, os.fstat(build_fd), STATIC_DIRECTORY_MODE, label)
                    os.fsync(build_fd)
                    os.rename(temporary, identity, src_dir_fd=staging, dst_dir_fd=versions_fd)
                finally:
                    os.close(build_fd)
                os.fsync(versions_fd)
                return identity, True
            except BaseException:
                try:
                    _remove_tree(staging, temporary, build_label)
                except OSError:
                    pass
                raise
        finally:
            os.close(staging)


def published_generations(root):
    """Names of the published generations below ``root`` (temporaries
    excluded), or [] when there are none."""
    root_fd = open_static_root(root, create=False)
    if root_fd is None:
        return []
    try:
        versions_fd = _open_child_directory(root_fd, GENERATIONS_DIRECTORY, f"{root}/{GENERATIONS_DIRECTORY}")
        if versions_fd is None:
            return []
        try:
            return sorted(name for name in os.listdir(versions_fd)
                          if not name.startswith(".")
                          and stat.S_ISDIR(os.stat(name, dir_fd=versions_fd, follow_symlinks=False).st_mode))
        finally:
            os.close(versions_fd)
    finally:
        os.close(root_fd)


class GenerationUnavailable(str):
    """Classify an unavailable generation for diagnostics."""

    def __new__(cls, reason, *, absent, contended=False):
        value = super().__new__(cls, reason)
        value.absent = absent
        value.contended = contended
        return value


def check_published_generation(root, identity, entries, *, contents, lock=None):
    """None when the published generation verifies, else its failure reason."""
    from .static_generations import GenerationLock

    try:
        with nullcontext(lock) if lock is not None else GenerationLock(root, timeout=0) as locked:
            label = f"{locked.label}/{identity}"
            generation_fd = _open_child_directory(locked.versions_fd, identity, label)
            if generation_fd is None:
                return GenerationUnavailable(f"generation {identity} is not published", absent=True)
            try:
                verify_generation(generation_fd, identity, entries, label, contents=contents)
            finally:
                os.close(generation_fd)
    except FileNotFoundError as exc:
        return GenerationUnavailable(str(exc), absent=True)
    except (OSError, ImproperlyConfigured, SuspiciousFileOperation) as exc:
        return GenerationUnavailable(str(exc), absent=False)
    return None


class _ProcessGeneration:
    """Bind the process's source inventory and obtain its lease once.

    Check again at most once per recheck interval when the generation is
    unavailable. The production request handler separately fences rendering
    against changes to the tracked checkout.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._reset()

    def _reset(self):
        self._key = None
        self._identity = None
        self._names = frozenset()
        self._entries = None
        self._published = False
        self._checked_at = None
        self._reported = None

    def reset(self):
        with self._lock:
            self._reset()

    def _bind(self, location):
        """Hash this process's static sources once for ``location`` (lock held)."""
        if self._key == location:
            return
        self._reset()
        self._key = location
        try:
            self._entries = generation_entries(static_sources())
        except Exception as exc:                      # never break page rendering
            self._report(GenerationUnavailable(f"static sources could not be read: {exc}", absent=False))
            self._entries = None
            return
        self._identity = generation_identity(self._entries)
        self._names = frozenset(name for name, _digest, _size in self._entries)

    def prime(self, location):
        """Bind the identity now, from the sources as the process loads its
        code (wsgi.py, at worker start). Without this a worker that serves
        only API requests until after a source advance would hash the NEW
        sources at its first page render and name the new generation from
        old code."""
        with self._lock:
            self._bind(location)
            return self._identity

    def lookup(self, location):
        """(identity, names) when published for ``location``, else None."""
        with self._lock:
            self._bind(location)
            if self._entries is None:
                return None
            if self._published:
                return self._identity, self._names
            now = time.monotonic()
            if self._checked_at is not None and now - self._checked_at < GENERATION_RECHECK_SECONDS:
                return None
            self._checked_at = now
            from .static_generations import GenerationLock, write_lease

            try:
                with GenerationLock(location, timeout=0) as lock:
                    reason = check_published_generation(location, self._identity, self._entries, contents=True, lock=lock)
                    if reason is None:
                        write_lease(location, self._identity, lock=lock)
            except FileNotFoundError as exc:
                reason = GenerationUnavailable(str(exc), absent=True)
            except (OSError, ValueError, ImproperlyConfigured) as exc:
                contended = isinstance(exc, OSError) and exc.errno == errno.EAGAIN
                reason = GenerationUnavailable(str(exc), absent=False, contended=contended)
            if reason is None:
                self._published = True
                return self._identity, self._names
            self._report(reason)
            return None

    def _report(self, reason):
        if reason != self._reported:
            self._reported = reason
            # A busy lifecycle lock and an unpublished generation can clear on retry.
            logger.log(logging.WARNING if reason.absent or reason.contended else logging.ERROR,
                       "static generation unavailable: %s", reason)


PROCESS_GENERATION = _ProcessGeneration()


def prime_process_generation():
    """Capture the worker's source inventory before handling any requests."""
    if settings.DEBUG:
        return None
    try:
        from django.contrib.staticfiles.storage import staticfiles_storage

        if isinstance(staticfiles_storage, StaticRootStorage):
            return PROCESS_GENERATION.prime(staticfiles_storage.location)
    except Exception as exc:
        logger.error("static generation not bound at start-up: %s", exc)
    return None


def process_generation_ready():
    """Check for an immutable generation and record the worker's lease once."""
    from django.contrib.staticfiles.storage import staticfiles_storage

    return (isinstance(staticfiles_storage, StaticRootStorage)
            and PROCESS_GENERATION.lookup(staticfiles_storage.location) is not None)


class StaticRootStorage(Storage):
    """The ``staticfiles`` backend (settings.STORAGES). Deliberately NOT a
    FileSystemStorage: it never offers or uses an absolute destination path
    (see the module docstring for the invariant)."""

    def __init__(self, location=None, base_url=None):
        self._location = location
        self._base_url = base_url
        check_settings(base_url if base_url is not None else settings.STATIC_URL)

    # -- configuration -----------------------------------------------------------------
    @property
    def location(self):
        """Display/configuration only -- never used to reach a file by path."""
        location = self._location if self._location is not None else settings.STATIC_ROOT
        if not location:
            raise ImproperlyConfigured("You're using the staticfiles app without having set the STATIC_ROOT "
                                       "setting to a filesystem path.")
        return os.fspath(location)

    @property
    def base_url(self):
        base_url = self._base_url if self._base_url is not None else settings.STATIC_URL
        if base_url is not None and not base_url.endswith("/"):
            base_url += "/"
        return base_url

    def url(self, name):
        """The published content generation's URL for a collected name (see
        the module docstring); otherwise -- names that are not collected
        static files, DEBUG, or no published generation for this process's
        sources -- the unversioned URL, exactly as before r0157."""
        if self.base_url is None:
            raise ValueError("This file is not accessible via a URL.")
        url = filepath_to_uri(name)
        if url is not None:
            url = url.lstrip("/")
        generation = self._generation_for(name)
        if generation is not None:
            url = f"{GENERATIONS_DIRECTORY}/{generation}/{url}"
        return urljoin(self.base_url, url)

    def _generation_for(self, name):
        if settings.DEBUG or not name:
            return None
        try:
            clean = "/".join(destination_components(name))
        except SuspiciousFileOperation:
            return None
        found = PROCESS_GENERATION.lookup(self.location)
        if found is None or clean not in found[1]:
            return None
        return found[0]

    def path(self, name):
        raise NotImplementedError("STATIC_ROOT is reached only through pinned directory descriptors; "
                                  "this storage offers no absolute destination path")

    # -- descriptor walk ---------------------------------------------------------------------
    @contextmanager
    def _directory(self, parts, *, create):
        """The pinned directory STATIC_ROOT/<parts> (None when absent and not
        ``create``); every component opened relative to the previous one."""
        flags = _primitives()
        fd = open_static_root(self.location, create=create)
        try:
            label = self.location
            for part in parts:
                if fd is None:
                    break
                label = os.path.join(label, part)
                child = _open_directory(fd, part, label, flags, create=create, static=True)
                os.close(fd)
                fd = child
            yield fd
        finally:
            if fd is not None:
                os.close(fd)

    def _leaf_stat(self, name):
        parts = destination_components(name, allow_root=True)
        with self._directory(parts[:-1], create=False) as directory:
            if directory is None:
                raise FileNotFoundError(errno.ENOENT, f"{name}: no such static file")
            if not parts:
                return os.fstat(directory)
            return os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)

    def _regular_stat(self, name):
        """The leaf's metadata -- ONLY for a regular file. Anything else (a
        symlink, never followed; a directory, FIFO, socket, device) is not a
        static file and has no usable time or size: collectstatic, seeing an
        error from get_modified_time(), deletes the ENTRY and saves a real file
        in its place (a non-empty directory makes that deletion fail loudly).
        Reporting such an entry's own mtime would let a newer one be skipped
        as "unmodified", leaving the asset missing."""
        info = self._leaf_stat(name)
        if not stat.S_ISREG(info.st_mode):
            kind, code = ((("a symlink", errno.ELOOP) if stat.S_ISLNK(info.st_mode) else
                           ("a directory", errno.EISDIR) if stat.S_ISDIR(info.st_mode) else
                           ("not a regular file", errno.EINVAL)))
            raise StaticConfinementError(code, f"{name} is {kind} in STATIC_ROOT; it will be replaced")
        return info

    # -- Storage API used by collectstatic -------------------------------------------------
    def exists(self, name):
        """True for ANY entry, regular or not, so that collectstatic goes on to
        get_modified_time() -- which refuses a non-regular leaf -- and then
        replaces it; never a claim that a valid static file is present."""
        try:
            self._leaf_stat(name)
        except FileNotFoundError:
            return False
        return True

    def get_modified_time(self, name):
        tz = dt_timezone.utc if settings.USE_TZ else None
        return datetime.fromtimestamp(self._regular_stat(name).st_mtime, tz=tz)

    def size(self, name):
        return self._regular_stat(name).st_size

    def listdir(self, path):
        parts = destination_components(path, allow_root=True)
        with self._directory(parts, create=False) as directory:
            if directory is None:
                raise FileNotFoundError(errno.ENOENT, f"{path}: no such static directory")
            directories, files = [], []
            for name in os.listdir(directory):
                if not parts and name == GENERATIONS_DIRECTORY:
                    # Retained content generations are not collectstatic's to
                    # list or clear (``--clear`` keeps them).
                    continue
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                (directories if stat.S_ISDIR(info.st_mode) else files).append(name)
            return directories, files

    def delete(self, name):
        parts = destination_components(name)
        with self._directory(parts[:-1], create=False) as directory:
            if directory is None:
                return
            try:
                os.unlink(parts[-1], dir_fd=directory)       # a symlink: the entry, never its referent
            except FileNotFoundError:
                pass
            except IsADirectoryError:
                try:
                    os.rmdir(parts[-1], dir_fd=directory)    # empty directories only; never recursive
                except FileNotFoundError:
                    pass

    def get_available_name(self, name, max_length=None):
        """Static destinations are replaced, never renamed aside."""
        name = "/".join(destination_components(name))
        if max_length is not None and len(name) > max_length:
            raise SuspiciousFileOperation(f"static destination name {name!r} is longer than {max_length}")
        return name

    def _open(self, name, mode="rb"):
        if set(mode) - set("rb"):
            raise ValueError("the static storage opens files for reading only")
        flags = _primitives()
        parts = destination_components(name)
        with self._directory(parts[:-1], create=False) as directory:
            if directory is None:
                raise FileNotFoundError(errno.ENOENT, f"{name}: no such static file")
            try:
                fd = os.open(parts[-1], flags.entry, dir_fd=directory)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise StaticConfinementError(errno.ELOOP, f"{name} is a symlink in STATIC_ROOT") from exc
                if exc.errno == errno.ENXIO:
                    raise StaticConfinementError(errno.ENXIO, f"{name} is not a regular file") from exc
                raise
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise StaticConfinementError(errno.EINVAL, f"{name} is not a regular file")
            return File(os.fdopen(fd, "rb"), name)
        except BaseException:
            os.close(fd)
            raise

    def _save(self, name, content):
        flags = _primitives()
        parts = destination_components(name)
        with self._directory(parts[:-1], create=True) as directory:
            temporary = f"{TEMP_PREFIX}{secrets.token_hex(16)}"
            fd = os.open(temporary, flags.create, 0o600, dir_fd=directory)
            try:
                try:
                    for chunk in content.chunks():
                        view = memoryview(chunk.encode() if isinstance(chunk, str) else chunk)
                        while view:
                            view = view[os.write(fd, view):]
                    _add_mode(fd, os.fstat(fd), STATIC_FILE_MODE, name)
                finally:
                    os.close(fd)
                # Replaces the leaf ENTRY within this pinned directory: a symlink
                # there is replaced, never written through; a directory refuses.
                os.rename(temporary, parts[-1], src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except OSError:
                    pass
                raise
        return "/".join(parts)

    def post_process(self, paths, dry_run=False, **options):
        """collectstatic's last step (r0157):

        1. rewrite every unversioned destination whose bytes differ from its
           source -- collectstatic skips a destination whose modification time
           is not older than the source's, whatever its contents;
        2. under the generation lock, restore the private lease, staging and
           record modes an older release's collection may have widened
           (restore_private_permissions);
        3. publish the content generation of the complete source set (built,
           verified, then renamed into place; an existing one is verified);
        4. repair the whole STATIC_ROOT tree's permissions, as before.

        Yields one ``(name, name, True)`` per rewritten destination. Any
        failure is raised: collectstatic (and the updater's
        COLLECTSTATIC_FAILED) then fails loudly with nothing published
        before it modified."""
        sources = static_sources()
        entries = generation_entries(sources)
        identity = generation_identity(entries)
        if dry_run:
            logger.info("static generation %s would be published (%d files)", identity, len(entries))
            return
        by_name = {"/".join(destination_components(name)): value for name, value in sources.items()}
        for name, digest, size in entries:
            if self._destination_matches(name, digest, size):
                continue
            storage, path = by_name[name]
            with storage.open(path, "rb") as handle:
                self._save(name, File(handle, name))
            yield name, name, True
        from .static_generations import GenerationLock, housekeeping

        with GenerationLock(self.location, create=True) as lock:
            # Before anything opens a private directory (R0157-08): an older
            # release's collection may have widened them.
            restored = restore_private_permissions(lock.versions_fd, lock.label)
            if restored:
                logger.warning("static generations: restored private modes widened outside r0157: %s",
                               ", ".join(restored))
            identity, created = publish_generation(self.location, sources, entries=entries, lock=lock)
            PROCESS_GENERATION.reset()
            logger.info("static generation %s %s (%d files)", identity,
                        "published" if created else "already published and verified", len(entries))
            reconcile_static_permissions(self.location)
            try:
                report = housekeeping(self.location, activate=identity, lock=lock)
            except OSError as exc:
                logger.warning("static generation housekeeping did not complete (%s); %s stays published", exc, identity)
            else:
                for note in report.notes:
                    logger.info("static generations: %s", note)
                for problem in report.problems:
                    logger.warning("static generations: %s", problem)
                if report.pruned:
                    logger.info("static generations pruned: %s", ", ".join(report.pruned))

    def _destination_matches(self, name, digest, size):
        """True when the unversioned destination is a regular file with
        exactly the source's bytes."""
        try:
            info = self._regular_stat(name)
        except (FileNotFoundError, StaticConfinementError):
            return False
        if info.st_size != size:
            return False
        with self._open(name) as handle:
            return _hash_stream(handle) == (digest, size)
