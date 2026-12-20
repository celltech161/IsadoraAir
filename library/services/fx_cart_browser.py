"""2.1-B Release D (D6): read-only server-side audio picker for FX Cart Admin.

Lists directories and supported audio files under the permitted media roots
only. Nothing here copies, moves, writes or deletes a file: choosing one just
fills the Filepath field, and the Admin form re-validates the saved path with
``validate_cart_path``.

Boundaries:

* A request names a root by key and a *relative* path inside it; absolute
  paths, ``..`` components, NUL bytes and over-long input are refused.
* Every directory listed and every entry returned is resolved (symlinks
  followed) and must stay inside the root's own resolved directory, so a
  symlink can never lead out of it. Dot-files are not listed.
* Only regular files with an importer-supported audio extension are offered.

Corrections D6.1/D6.2 (one policy for listing and saving):

* A cart's target is its canonical path (every symlink resolved). It must be
  inside a permitted root, a regular file, and carry a supported audio
  extension itself; an alias's own name never decides. A new or changed
  Filepath is saved as that canonical target, never as the alias, so later
  retargeting a link cannot move a saved cart out of the permitted roots.
* The FX Cart upload folder is always part of the permitted scope, so a file
  the upload widget stores is one the same form accepts.
* A listing examines at most MAX_VISITED directory entries (each at most one
  path resolution) and says so when it stopped early: a filtered listing
  that did not examine the whole folder is reported as incomplete.

Filesystem trust: the permitted roots and their contents are station storage
written only by trusted station accounts. Validation happens at selection and
save time; it does not defend against a privileged account later replacing
the canonical file or a root (that is outside this boundary). Playback is
unchanged.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

from django.conf import settings

from library.management.commands.import_songs import SUPPORTED_EXT
from library.models import FXCart

CARTS_ROOT = "/srv/isadoraair/carts"
MAX_ENTRIES = 1000
MAX_VISITED = 2000
MAX_PATH = 1024
CART_PATH_MAX_LENGTH = FXCart._meta.get_field("filepath").max_length


def browse_response(request):
    """The picker's read-only JSON listing.  The calling admin view has already checked who may choose."""
    from django.http import JsonResponse

    if request.method != "GET":
        return JsonResponse({"error": "Use GET."}, status=405)
    try:
        if "root" in request.GET:
            result = listing(request.GET.get("root"), request.GET.get("path", ""), request.GET.get("q", ""))
        else:
            result = start_listing(request.GET.get("current", ""), request.GET.get("q", ""))
    except BrowseError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except (FileNotFoundError, NotADirectoryError):
        return JsonResponse({"error": "That folder does not exist or is not readable."}, status=404)
    except PermissionError:
        return JsonResponse({"error": "That folder cannot be read by the server."}, status=404)
    result["roots"] = [{"key": key, "label": label} for key, label, _path in roots()]
    return JsonResponse(result)


class BrowseError(ValueError):
    """A request that names something outside the permitted roots, or nothing usable."""


def upload_dir():
    """Where the FX Cart upload widget stores files (library.views.api_fx_cart_upload)."""
    from library import views

    return Path(views.FX_CART_UPLOAD_DIR)


def roots():
    """[(key, label, resolved Path)] of the permitted roots, in display order.

    The upload folder is always included (D6.2): an upload must never produce
    a path the same Admin form then refuses."""
    configured = getattr(settings, "FX_CART_BROWSE_ROOTS", None)
    if configured is None:
        configured = [("carts", "FX Carts", CARTS_ROOT),
                      ("library", "Music Library", getattr(settings, "LIBRARY_ROOT", "/srv/isadoraair/music"))]
    found, seen = [], set()
    for key, label, path in configured:
        resolved = Path(os.path.realpath(path))
        if key in seen:
            continue
        seen.add(key)
        found.append((key, label, resolved))
    uploads = Path(os.path.realpath(upload_dir()))
    if not any(_inside(uploads, root) for _key, _label, root in found):
        key = "uploads" if "uploads" not in seen else "fx-cart-uploads"
        found.append((key, "FX Cart uploads", uploads))
    return found


def cart_target(path_text, permitted=None):
    """The canonical target of a cart path, or BrowseError: the one eligibility policy (D6.1)."""
    permitted = roots() if permitted is None else permitted
    resolved = Path(os.path.realpath(path_text))
    try:
        info = os.stat(resolved)
    except OSError:
        info = None
    _eligible(resolved, info, permitted)
    return resolved


def _eligible(resolved, info, permitted):
    """Containment, regular file and extension checks on an already canonical path and its stat."""
    if not any(_inside(resolved, root) for _key, _label, root in permitted):
        allowed = ", ".join(str(root) for _key, _label, root in permitted)
        raise BrowseError(f"Choose a file inside a permitted media folder ({allowed}).")
    if len(str(resolved)) > CART_PATH_MAX_LENGTH:
        raise BrowseError("Enter a valid file path.")
    if info is None:
        raise BrowseError("No audio file exists at that path.")
    mode = info.st_mode
    if stat.S_ISDIR(mode):
        raise BrowseError("That path is a folder. Choose an audio file.")
    if not stat.S_ISREG(mode):
        raise BrowseError("No audio file exists at that path.")
    if resolved.suffix.lower() not in SUPPORTED_EXT:
        raise BrowseError("That file type is not a supported audio format "
                          f"({', '.join(sorted(ext.lstrip('.') for ext in SUPPORTED_EXT))}).")


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _root(key, permitted=None):
    for found_key, label, path in (roots() if permitted is None else permitted):
        if found_key == key:
            return found_key, label, path
    raise BrowseError("That folder is not one of the permitted media folders.")


def _relative(text):
    text = str(text or "")
    if len(text) > MAX_PATH or "\x00" in text:
        raise BrowseError("That folder name is not valid.")
    if text.startswith(("/", "\\")):
        raise BrowseError("Choose a folder inside a permitted media folder, not an absolute path.")
    parts = [part for part in text.replace("\\", "/").split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise BrowseError("Moving above a permitted media folder is not allowed.")
    return parts


def locate(path_text):
    """(key, relative directory parts) of the permitted root holding ``path_text``'s parent, or None."""
    if not path_text or "\x00" in str(path_text) or not os.path.isabs(str(path_text)):
        return None
    parent = Path(os.path.realpath(os.path.dirname(str(path_text))))
    for key, _label, root in roots():
        if _inside(parent, root):
            return key, list(parent.relative_to(root).parts)
    return None


def listing(key, relative="", query=""):
    """The visible contents of one directory inside a permitted root."""
    permitted = roots()
    key, label, root = _root(key, permitted)
    parts = _relative(relative)
    target = Path(os.path.realpath(root.joinpath(*parts)))
    if not _inside(target, root):
        raise BrowseError("That folder leads outside the permitted media folder.")
    if not target.is_dir():
        raise FileNotFoundError("That folder does not exist or is not readable.")
    needle = str(query or "").strip().lower()[:200]
    dirs, files, truncated, visited, complete = [], [], False, 0, True
    with os.scandir(target) as entries:
        for entry in entries:
            if visited >= MAX_VISITED:
                complete = False                            # the rest of the folder was never examined
                break
            visited += 1
            name = entry.name
            if name.startswith(".") or (needle and needle not in name.lower()):
                continue                                    # decided by name alone: no path resolution
            resolved = Path(os.path.realpath(entry.path))
            if not _inside(resolved, root):
                continue                                    # a symlink out of this root is never offered
            try:
                info = os.stat(resolved)
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                dirs.append(name)
            else:
                try:
                    _eligible(resolved, info, permitted)    # exactly what saving will accept
                except BrowseError:
                    continue
                files.append({"name": name, "path": str(resolved), "size": info.st_size})
            if len(dirs) + len(files) >= MAX_ENTRIES:
                truncated = True
                break
    rel = target.relative_to(root)
    if not complete:
        notice = (f"This folder is too large to examine at once: only {MAX_VISITED} of its entries were checked"
                  + (", so other matching files may exist" if needle else "")
                  + ". Open a subfolder, narrow the filter or type the path in Filepath.")
    elif truncated:
        notice = f"Showing the first {MAX_ENTRIES} matches; type a filter to narrow them."
    else:
        notice = ""
    return {"root": key, "root_label": label, "path": "" if str(rel) == "." else rel.as_posix(),
            "absolute": str(target), "parent": None if target == root else (
                "" if str(rel.parent) == "." else rel.parent.as_posix()),
            "dirs": sorted(dirs, key=str.lower), "files": sorted(files, key=lambda f: f["name"].lower()),
            "truncated": truncated or not complete, "complete": complete, "visited": visited,
            "truncation_notice": notice, "extensions": sorted(SUPPORTED_EXT)}


def start_listing(current="", query=""):
    """The first listing: the current file's folder, else the carts folder, else any permitted folder."""
    notice = ""
    located = locate(current)
    if current and located is None:
        notice = "The current file is not inside a permitted media folder; showing the FX Carts folder instead."
    candidates = ([located] if located else []) + [(key, []) for key, _label, _path in roots()]
    for key, parts in candidates:
        try:
            result = listing(key, "/".join(parts), query)
        except (BrowseError, FileNotFoundError, PermissionError, NotADirectoryError):
            if located and (key, parts) == located:
                notice = "The current file's folder is not available; showing a permitted folder instead."
            continue
        result["notice"] = notice
        return result
    raise FileNotFoundError("No permitted media folder is available on this server.")


def validate_cart_path(value):
    """The canonical target to save for a cart's Filepath, or BrowseError explaining why it cannot be saved."""
    text = str(value or "")
    if "\x00" in text or len(text) > CART_PATH_MAX_LENGTH:
        raise BrowseError("Enter a valid file path.")
    if not os.path.isabs(text):
        raise BrowseError("Enter an absolute path, for example /srv/isadoraair/carts/laugh.wav.")
    return str(cart_target(text))
