"""PROTOTYPE, not product code: the trusted release chain with a handful of Git processes instead of six per release.

``SinglePassRepository`` answers the questions that release.load_chain() asks, from three bounded reads of the same
trusted Git objects. load_chain() itself, and every rule in it, is the shipped code, unmodified. Nothing is cached
between executions: there is no evidence file to protect, expire or forge.

Anything that is not the plain case goes to the shipped per-release method. So a release is refused only by the shipped
rule, and is accepted without it only when the whole history shows exactly one commit touching the manifest, adding it.

One rule is stricter than the shipped code: a manifest whose stored bytes do not hash to the blob id in the tip's tree is
refused. `git show` does not check that by itself."""
from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
import re

from isadoraair_updater.release import RELEASE_DIR, ReleaseError, TrustedRepository

HISTORY_LIMIT = 16 * 1024 * 1024
MANIFEST_LIMIT = 65536
RECORD = b"\x00\x1e\x00"
SHA = re.compile(r"[0-9a-f]{40}")
ENTRY = re.compile(rb"(\d{6}) (\w+) ([0-9a-f]{40}) +(\d+|-)\t(.+)", re.S)


class SinglePassRepository(TrustedRepository):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tip = None
        self._blobs: dict[str, bytes] = {}
        self._oids: dict[str, str] = {}
        self._added: dict[str, str] = {}
        self._on_tip: set[str] = set()
        self.fallbacks = 0

    # ---- the one place that reads ahead; load_chain() asks for this list first
    def list_release_files(self, sha: str) -> list[str]:
        names = super().list_release_files(sha)
        self._tip, self._blobs, self._oids, self._added, self._on_tip = None, {}, {}, {}, set()
        if SHA.fullmatch(sha) and self.commit_exists(sha):
            self._read_manifests(sha)
            self._read_history(sha)
            self._tip = sha
        return names

    def _read_manifests(self, tip: str) -> None:
        """Contents in one process. Each is accepted only if it hashes to the blob id the tip's tree names."""
        listing = self._run(["ls-tree", "-l", "-z", tip, "--", f"{RELEASE_DIR}/"])
        if not listing.ok:
            return
        wanted = []
        for raw in listing.stdout.split(b"\x00")[:-1]:
            entry = ENTRY.fullmatch(raw)
            if entry is None or entry[2] != b"blob" or entry[1] not in (b"100644", b"100755"):
                continue
            size = int(entry[4])
            self._oids[entry[5].decode("utf-8", "strict")] = entry[3].decode("ascii")
            if size <= MANIFEST_LIMIT:
                wanted.append((entry[5].decode("utf-8", "strict"), entry[3].decode("ascii"), size))
        for start in range(0, len(wanted), 256):
            part = wanted[start:start + 256]
            result = self.runner.run(
                [*self._git(), "show", *(oid for _path, oid, _size in part)], timeout=30,
                output_limit=sum(size for *_rest, size in part) + 1)
            if not result.ok or len(result.stdout) != sum(size for *_rest, size in part):
                continue
            offset = 0
            for path, oid, size in part:
                content = result.stdout[offset:offset + size]
                offset += size
                if hashlib.sha1(b"blob %d\x00" % size + content).hexdigest() == oid:
                    self._blobs[path] = content

    def _read_history(self, tip: str) -> None:
        """Every commit in the tip's ancestry that touches the release directory, merges included (-c names what a
        merge itself changed). No history simplification, so nothing is hidden: --full-history."""
        result = self.runner.run(
            [*self._git(), "log", tip, "--full-history", "-c", "--no-renames", "--no-ext-diff", "--name-status", "-z",
             "--format=%x00%x1e%x00%H%x00", "--", f"{RELEASE_DIR}/"],
            timeout=60, output_limit=HISTORY_LIMIT)
        if not result.ok:
            return
        touched: dict[str, list[tuple[str, str]]] = {}
        commits = set()
        records = result.stdout.split(RECORD)
        if records[0] not in (b"", b"\n"):
            return
        for record in records[1:]:
            fields = record.split(b"\x00")
            try:
                sha = fields[0].decode("ascii")
                rest = [f.decode("utf-8").lstrip("\n") for f in fields[1:]]
            except UnicodeDecodeError:
                return
            while rest and not rest[-1]:
                rest.pop()
            while rest and not rest[0]:
                rest.pop(0)
            if not SHA.fullmatch(sha) or len(rest) % 2:
                return
            commits.add(sha)
            for status, path in zip(rest[::2], rest[1::2]):
                if not re.fullmatch(r"[A-Z]+", status) or not path.startswith(f"{RELEASE_DIR}/"):
                    return
                touched.setdefault(path, []).append((status, sha))
        self._on_tip = commits
        self._added = {path: seen[0][1] for path, seen in touched.items() if len(seen) == 1 and seen[0][0] == "A"}

    def _git(self) -> list[str]:
        from isadoraair_updater.release import GIT
        return [GIT, f"--git-dir={self.path}", "-c", "core.hooksPath=/dev/null"]

    # ---- the shipped questions
    def read_file(self, sha: str, path: str, *, maximum: int = 1024 * 1024):
        if sha == self._tip and path in self._blobs and len(self._blobs[path]) <= maximum:
            return self._blobs[path]
        content = super().read_file(sha, path, maximum=maximum)
        if (sha == self._tip and path in self._oids and content is not None
                and hashlib.sha1(b"blob %d\x00" % len(content) + content).hexdigest() != self._oids[path]):
            raise ReleaseError(f"trusted object of {path} does not match its identity")
        return content

    def introducing_commit(self, path: str, trusted_tip: str):
        if trusted_tip == self._tip and path in self._added:
            return self._added[path]
        self.fallbacks += 1
        return super().introducing_commit(path, trusted_tip)

    def commit_exists(self, sha: str) -> bool:
        return sha in self._on_tip or super().commit_exists(sha)

    def is_ancestor(self, ancestor: str, descendant: str):
        if descendant == self._tip and ancestor in self._on_tip:
            return True
        return super().is_ancestor(ancestor, descendant)
