"""Fence rendered pages against a protected Git source advance."""
import logging
import subprocess
import time
from pathlib import Path

from django.core.handlers.wsgi import WSGIHandler
from django.http import HttpResponse


log = logging.getLogger(__name__)

# r0194: how long a page waits for Git's index lock before it gives up. An ordinary `git status` holds the lock for some
# milliseconds without changing a file; a source advance ends with another commit, which no waiting makes acceptable.
LOCK_WAIT_S = 0.4
SAFE_METHODS = ("GET", "HEAD")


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

    def settled_checkpoint(self, wait_s=LOCK_WAIT_S):
        """checkpoint(), after waiting a moment for a lock that is about to be released."""
        deadline = time.monotonic() + wait_s
        while self.paths and self.paths[1].with_name("index.lock").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        return self.checkpoint()


UNAVAILABLE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">%(refresh)s<title>One moment — IsadoraAir</title>
<style>
:root{color-scheme:dark}*{box-sizing:border-box;margin:0}
body{min-height:100vh;display:grid;place-items:center;padding:1.5rem;background:#0b1120;color:#e5e7eb;
font-family:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:30rem;background:#111827;border:1px solid #1f2937;border-radius:10px;padding:1.6rem 1.75rem}
p.brand{color:#9ca3af;font-size:.8rem;font-weight:700;letter-spacing:.04em}h1{font-size:1.2rem;margin:.6rem 0}
p{line-height:1.5;margin-top:.6rem}.quiet{color:#9ca3af;font-size:.85rem}a{color:#22c55e}
</style></head><body><main role="status">
<p class="brand">IsadoraAir</p><h1>This page is briefly unavailable</h1>
<p>IsadoraAir pages are temporarily unavailable while the application or its static assets are being updated.
Playback is not affected by this page.</p>
<p>%(advice)s</p>
<p class="quiet">If this lasts more than a few minutes, an update may need attention.</p>
</main></body></html>
"""


def unavailable_response(request):
    """Self-contained: no static file, template, script or database is needed, since any of them may be what is missing.

    Only a page that was merely asked for is asked for again. After a form was sent nothing repeats by itself."""
    if request.method in SAFE_METHODS:
        page = UNAVAILABLE % {"refresh": '<meta http-equiv="refresh" content="10">',
                              "advice": "It tries again by itself every 10 seconds."}
    else:
        page = UNAVAILABLE % {"refresh": "", "advice": "What you sent may already have been carried out. It is not sent again: "
                                                       "wait a moment, open the page anew and check before you repeat it."}
    return HttpResponse(page, status=503, content_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store", "Retry-After": "10"})


class ReleaseWSGIHandler(WSGIHandler):
    def __init__(self, revision, generation_bound, assets_ready):
        super().__init__()
        self.revision = revision
        self.generation_bound = generation_bound
        self.assets_ready = assets_ready

    def _render(self, request, before):
        """(response, whether it may be sent): HTML only if source and assets were this worker's from start to end."""
        ready = before is not None and self.assets_ready()
        response = super().get_response(request)
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
        if content_type not in ("text/html", "application/xhtml+xml"):
            return response, True
        # Django renders ordinary template responses inside get_response().
        # Streaming HTML cannot be checked here and is not a station page surface.
        return response, ready and not response.streaming and self.revision.checkpoint() == before

    def get_response(self, request):
        # Retry transient checkout uncertainty against the original revision.
        response, coherent = self._render(request, self.revision.checkpoint() if self.generation_bound else None)
        if coherent:
            return response
        response.close()
        if request.method in SAFE_METHODS and self.generation_bound and not response.streaming:
            # A Git status or fetch beside the request changes the index or its folder and no file. Render once more,
            # under exactly the same proof; the discarded page never leaves the worker.
            before = self.revision.settled_checkpoint()
            if before is not None and self.assets_ready():
                response, coherent = self._render(request, before)
                if coherent:
                    return response
                response.close()
        return unavailable_response(request)
