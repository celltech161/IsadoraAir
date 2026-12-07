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
"""
from __future__ import annotations

import os
from pathlib import Path

from django.conf import settings

from library.management.commands.import_songs import SUPPORTED_EXT

CARTS_ROOT = "/srv/isadoraair/carts"
MAX_ENTRIES = 1000
MAX_PATH = 1024


class BrowseError(ValueError):
    """A request that names something outside the permitted roots, or nothing usable."""


def roots():
    """[(key, label, resolved Path)] of the permitted roots, in display order."""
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
    return found


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _root(key):
    for found_key, label, path in roots():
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
    key, label, root = _root(key)
    parts = _relative(relative)
    target = Path(os.path.realpath(root.joinpath(*parts)))
    if not _inside(target, root):
        raise BrowseError("That folder leads outside the permitted media folder.")
    if not target.is_dir():
        raise FileNotFoundError("That folder does not exist or is not readable.")
    needle = str(query or "").strip().lower()[:200]
    dirs, files, truncated = [], [], False
    with os.scandir(target) as entries:
        for entry in entries:
            name = entry.name
            if name.startswith("."):
                continue
            resolved = Path(os.path.realpath(entry.path))
            if not _inside(resolved, root):
                continue                                    # a symlink out of the root is never offered
            try:
                is_dir = entry.is_dir()
                is_file = not is_dir and entry.is_file()
            except OSError:
                continue
            if is_dir:
                if not needle or needle in name.lower():
                    dirs.append(name)
            elif is_file and Path(name).suffix.lower() in SUPPORTED_EXT:
                if not needle or needle in name.lower():
                    try:
                        size = resolved.stat().st_size
                    except OSError:
                        continue
                    files.append({"name": name, "path": str(target / name), "size": size})
            if len(dirs) + len(files) >= MAX_ENTRIES:
                truncated = True
                break
    rel = target.relative_to(root)
    return {"root": key, "root_label": label, "path": "" if str(rel) == "." else rel.as_posix(),
            "absolute": str(target), "parent": None if target == root else (
                "" if str(rel.parent) == "." else rel.parent.as_posix()),
            "dirs": sorted(dirs, key=str.lower), "files": sorted(files, key=lambda f: f["name"].lower()),
            "truncated": truncated, "extensions": sorted(SUPPORTED_EXT)}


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
    """The canonical path for a cart's Filepath, or BrowseError explaining why it cannot be saved."""
    text = str(value or "")
    if "\x00" in text or len(text) > 512:
        raise BrowseError("Enter a valid file path.")
    if not os.path.isabs(text):
        raise BrowseError("Enter an absolute path, for example /srv/isadoraair/carts/laugh.wav.")
    resolved = Path(os.path.realpath(text))
    if not any(_inside(resolved, root) for _key, _label, root in roots()):
        allowed = ", ".join(str(root) for _key, _label, root in roots())
        raise BrowseError(f"Choose a file inside a permitted media folder ({allowed}).")
    if resolved.is_dir():
        raise BrowseError("That path is a folder. Choose an audio file.")
    if not resolved.is_file():
        raise BrowseError("No audio file exists at that path.")
    if resolved.suffix.lower() not in SUPPORTED_EXT:
        raise BrowseError("That file type is not a supported audio format "
                          f"({', '.join(sorted(ext.lstrip('.') for ext in SUPPORTED_EXT))}).")
    return text
