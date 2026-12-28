"""The trusted release chain, read with a handful of Git processes instead of six for each release.

``SinglePassRepository`` answers the questions that release.load_chain() asks. load_chain() itself, and every rule in it,
is untouched. Nothing is kept between executions: there is no evidence file to protect, expire or forge.

The history is read once, without simplification. Only the plain case is answered from it: exactly one commit in the
whole ancestry touches the manifest, and it adds it. Anything else, also any output that is not understood completely,
goes to the established question for that release.

One rule is stricter than before, on both ways: a manifest counts only if its bytes hash to the object that the trusted
commit names, through every tree in between. Git does not check that by itself when it reads. Replacement refs and
grafts, which could show another ancestry, are switched off for every trusted question."""
from __future__ import annotations

import hashlib
import os
import re

from .process import ProcessResult
from .release import GIT, RELEASE_DIR, ReleaseError, TrustedRepository


HISTORY_LIMIT = 16 * 1024 * 1024
MANIFEST_LIMIT = 65536
RECORD = b"\x00\x1e\x00"
SHA = re.compile(r"[0-9a-f]{40}")
FILE_MODES = frozenset({b"100644", b"100755"})
#: Whatever a repository carries to rewrite its own ancestry, except the objects themselves.
PLAIN_HISTORY = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": "/dev/null"}


#: Git syncs a pack and a reference, but not the single objects of a small fetch. After a power cut the references then name
#: empty files, and every later fetch into that store fails.
ON_DISK = ("-c", "core.fsync=all")


def object_id(kind: str, content: bytes) -> str:
    return hashlib.sha1(b"%s %d\x00" % (kind.encode("ascii"), len(content)) + content).hexdigest()


def parse_tree(content: bytes) -> dict[bytes, tuple[bytes, str]]:
    """{name: (mode, object id)} of one raw tree object."""
    entries, at = {}, 0
    while at < len(content):
        space, end = content.find(b" ", at), content.find(b"\x00", at)
        if not at < space < end or end + 21 > len(content):
            raise ReleaseError("a trusted tree object is malformed")
        name = content[space + 1:end]
        if name in entries:
            raise ReleaseError("a trusted tree object names a file twice")
        entries[name] = (content[at:space], content[end + 1:end + 21].hex())
        at = end + 21
    return entries


class SinglePassRepository(TrustedRepository):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._forget()

    def _forget(self) -> None:
        self._tip = self._reading = None
        self._blobs: dict[str, bytes] = {}               # manifest path -> verified content
        self._added: dict[str, str] = {}                 # manifest path -> the only commit that touches it
        self._on_tip: set[str] = set()                   # commits seen in the tip's ancestry
        self.asked_again = 0                             # questions that went the established way

    def _git(self, args: list[str], *, timeout: float, limit: int) -> ProcessResult:
        return self.runner.run(
            [GIT, f"--git-dir={self.path}", "-c", "core.hooksPath=/dev/null", "-c", "core.commitGraph=false", *ON_DISK, *args],
            timeout=timeout, env=PLAIN_HISTORY, output_limit=limit)

    def _run(self, args: list[str], timeout: float = 30) -> ProcessResult:
        return self._git(args, timeout=timeout, limit=1024 * 1024)

    def fetch(self) -> str:
        """As before; afterwards the store is on the disk, also what an older runtime fetched into it."""
        tip = super().fetch()
        for folder, _folders, files in os.walk(self.path / "objects", topdown=False):
            for path in (*(os.path.join(folder, name) for name in files), folder):
                fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        return tip

    # ---- reading ahead; load_chain() asks for this list first

    def list_release_files(self, sha: str) -> list[str]:
        self._forget()
        names = super().list_release_files(sha)
        if not SHA.fullmatch(sha):
            return names
        shallow = self._run(["rev-parse", "--is-shallow-repository"])
        if not shallow.ok or shallow.stdout.strip() != b"false":
            raise ReleaseError("the trusted repository does not hold its complete history")
        self._read_manifests(sha, names)
        self._read_history(sha)
        self._tip = sha
        return names

    def _object(self, kind: str, sha: str, limit: int) -> bytes:
        """One object, accepted only if it is what its name says."""
        result = self._git(["cat-file", kind, sha], timeout=30, limit=limit)
        if not result.ok or object_id(kind, result.stdout) != sha:
            raise ReleaseError(f"trusted {kind} {sha[:12]} is unreadable or does not match its identity")
        return result.stdout

    def _read_manifests(self, tip: str, names: list[str]) -> None:
        self._reading = tip
        commit = self._object("commit", tip, 1024 * 1024)
        if not re.match(rb"tree [0-9a-f]{40}\n", commit):
            raise ReleaseError("the trusted commit names no tree")
        tree = commit[5:45].decode("ascii")
        for part in RELEASE_DIR.split("/"):
            mode, tree = parse_tree(self._object("tree", tree, 16 * 1024 * 1024)).get(part.encode(), (b"", ""))
            if mode != b"40000":
                raise ReleaseError("the trusted commit holds no release directory")
        entries = parse_tree(self._object("tree", tree, 16 * 1024 * 1024))
        wanted = []
        for name in names:
            mode, oid = entries.get(name.encode("utf-8"), (b"", ""))
            if mode not in FILE_MODES:
                raise ReleaseError(f"{name}: a release manifest must be a plain file")
            wanted.append((f"{RELEASE_DIR}/{name}", oid))
        for start in range(0, len(wanted), 256):
            self._read_blobs(wanted[start:start + 256])

    def _read_blobs(self, wanted: list[tuple[str, str]]) -> None:
        """Many small files from one process. ``git show`` writes them one after another; the sizes Git reports cut them
        apart, and only the hash decides: a piece that is not what its name says is read again by itself, or refused."""
        sizes = self._sizes()
        total = sum(sizes.get(path, MANIFEST_LIMIT + 1) for path, _oid in wanted)
        whole = b""
        if total <= MANIFEST_LIMIT * len(wanted):
            result = self._git(["show", "--no-textconv", *(oid for _path, oid in wanted)], timeout=30, limit=total + 1)
            whole = result.stdout if result.ok and len(result.stdout) == total else b""
        offset = 0
        for path, oid in wanted:
            content = whole[offset:offset + sizes.get(path, 0)]
            offset += len(content)
            if object_id("blob", content) != oid:
                content = self._object("blob", oid, MANIFEST_LIMIT)
            self._blobs[path] = content

    def _sizes(self) -> dict[str, int]:
        """What Git says about the sizes. Never trusted, only used to cut."""
        result = self._run(["ls-tree", "-l", "-z", self._reading, "--", f"{RELEASE_DIR}/"])
        found = re.findall(rb"\d{6} blob [0-9a-f]{40} +(\d{1,9})\t([^\x00]+)\x00", result.stdout) if result.ok else []
        return {path.decode("utf-8", "replace"): int(size) for size, path in found}

    def _read_history(self, tip: str) -> None:
        """Every commit in the tip's ancestry that touches the release directory, merges included (-c names what a merge
        itself changed). Whatever is not understood leaves nothing behind, and each release is asked for singly."""
        result = self._git(
            ["log", tip, "--full-history", "-c", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-show-signature",
             "--no-notes", "--no-color", "--name-status", "-z", "--format=%x00%x1e%x00%H%x00", "--", f"{RELEASE_DIR}/"],
            timeout=60, limit=HISTORY_LIMIT)
        if not result.ok:
            return
        touched: dict[str, list[tuple[str, str]]] = {}
        commits = set()
        records = result.stdout.split(RECORD)
        if records[0] not in (b"", b"\n"):
            return
        for record in records[1:]:
            try:
                fields = [field.decode("utf-8").lstrip("\n") for field in record.split(b"\x00")]
            except UnicodeDecodeError:
                return
            sha, rest = fields[0], fields[1:]
            while rest and not rest[-1]:
                rest.pop()
            while rest and not rest[0]:
                rest.pop(0)
            if not SHA.fullmatch(sha) or sha in commits or len(rest) % 2:
                return
            commits.add(sha)
            for status, path in zip(rest[::2], rest[1::2]):
                if not re.fullmatch(r"[A-Z]+", status) or not path.startswith(f"{RELEASE_DIR}/"):
                    return
                touched.setdefault(path, []).append((status, sha))
        self._on_tip = commits
        self._added = {path: seen[0][1] for path, seen in touched.items() if len(seen) == 1 and seen[0][0] == "A"}

    # ---- the established questions

    def read_file(self, sha: str, path: str, *, maximum: int = 1024 * 1024) -> bytes | None:
        # Also at the commit that introduced it: nothing has touched the file since, so it is the same object.
        if path in self._blobs and (sha == self._tip or sha == self._added.get(path)):
            content = self._blobs[path]
            return content if len(content) <= maximum else None
        return super().read_file(sha, path, maximum=maximum)

    def introducing_commit(self, path: str, trusted_tip: str) -> str | None:
        if trusted_tip == self._tip and path in self._added:
            return self._added[path]
        self.asked_again += 1
        commit = super().introducing_commit(path, trusted_tip)
        if commit and trusted_tip == self._tip:
            self._added[path] = commit
        return commit

    def commit_exists(self, sha: str) -> bool:
        return sha in self._on_tip or super().commit_exists(sha)

    def is_ancestor(self, ancestor: str, descendant: str) -> bool | None:
        if descendant == self._tip and ancestor in self._on_tip:
            return True
        return super().is_ancestor(ancestor, descendant)
