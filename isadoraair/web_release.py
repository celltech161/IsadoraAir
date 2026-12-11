"""Fence rendered pages against a protected Git source advance."""
import logging
import subprocess
from pathlib import Path

from django.core.handlers.wsgi import WSGIHandler
from django.http import HttpResponse


log = logging.getLogger(__name__)


class SourceRevision:
    """The production worker's tracked source revision.

    Git holds index.lock while changing tracked files. The index directory
    changes even if the lock is created and removed entirely during a request.
    Revalidate after an index or directory change so a benign Git refresh does
    not strand workers, and a partial checkout cannot pass merely on old HEAD.
    """

    def __init__(self, root):
        self.root = root
        index = self._git("rev-parse", "--path-format=absolute", "--git-path", "index")
        head = self._git("rev-parse", "--path-format=absolute", "--git-path", "HEAD")
        self.paths = (Path(index).parent, Path(index), Path(head)) if index and head else ()
        self.commit = self._git("rev-parse", "--verify", "HEAD")
        self.validated = None
        missing = [name for name, value in (
            ("Git index path", index), ("Git HEAD path", head), ("initial Git commit", self.commit),
        ) if not value]
        if missing:
            log.error("Cannot establish initial source revision (missing %s). "
                      "Release-bound HTML remains unavailable in this worker.", ", ".join(missing))

    def _git(self, *args):
        try:
            result = subprocess.run(
                ["git", "--no-optional-locks", *args], cwd=self.root, timeout=3,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    def _fingerprint(self):
        if not self.paths:
            return None
        lock = self.paths[1].with_name("index.lock")
        try:
            if lock.exists():
                return None
            stats = [path.stat() for path in self.paths]
            if lock.exists():
                return None
        except OSError:
            return None
        return tuple((item.st_ino, item.st_mtime_ns, item.st_ctime_ns) for item in stats)

    def checkpoint(self):
        current = self._fingerprint()
        if current is None or self.commit is None:
            return None
        if current != self.validated:
            if (self._git("rev-parse", "--verify", "HEAD") != self.commit
                    or self._git("diff", "--no-ext-diff", "--quiet", self.commit, "--") is None
                    or self._fingerprint() != current):
                return None
            self.validated = current
        return current


class ReleaseWSGIHandler(WSGIHandler):
    def __init__(self, revision, generation_bound, assets_ready):
        super().__init__()
        self.revision = revision
        self.generation_bound = generation_bound
        self.assets_ready = assets_ready

    def get_response(self, request):
        # Retry transient checkout uncertainty against the original revision.
        before = self.revision.checkpoint() if self.generation_bound else None
        ready = before is not None and self.assets_ready()
        response = super().get_response(request)
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
        if content_type not in ("text/html", "application/xhtml+xml"):
            return response
        # Django renders ordinary template responses inside get_response().
        # Streaming HTML cannot be checked here and is not a station page surface.
        if ready and not response.streaming and self.revision.checkpoint() == before:
            return response
        response.close()
        return HttpResponse(
            "IsadoraAir pages are temporarily unavailable while the application or its static assets are being updated. "
            "Retry after the update or recovery completes.\n",
            status=503, content_type="text/plain; charset=utf-8",
            headers={"Cache-Control": "no-store", "Retry-After": "10"},
        )
