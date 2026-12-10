"""R0157-07: the Update Center renders through the r0157 release fence.

The dashboard's planner reads `git status` on the same checkout the WSGI
fence watches. A plain status takes Git's optional index lock, changes the
fence's Git-directory fingerprint and made the page discard its own HTML.
These tests drive the shipped ``isadoraair.wsgi`` admission path, the real
Update Center view and the real planner against a real Git checkout.
"""
import copy
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.test import RequestFactory
from django.urls import include, path

from isadoraair import static_storage
from isadoraair.tests import test_web_release as fence
from isadoraair.web_release import SourceRevision
from updatecenter import git_adapter, planner, views as uc_views
from updatecenter.planner import SafetyStatus
from updatecenter.tests.test_views import UnreachableUpdaterMixin

PROJECT_TEMPLATES = copy.deepcopy(settings.TEMPLATES)

urlpatterns = [
    *fence.urlpatterns,
    path("", include("isadoraair.urls")),
]


class UpdateCenterRenderFenceTests(UnreachableUpdaterMixin, fence.ReleaseRenderingTests):
    def setUp(self):
        super().setUp()
        templates = copy.deepcopy(PROJECT_TEMPLATES)
        templates[0]["DIRS"] = [str(self.templates), *templates[0]["DIRS"]]
        self.enterContext(self.settings(ROOT_URLCONF=__name__, TEMPLATES=templates))
        self.enterContext(mock.patch.object(uc_views, "CHECKOUT_ROOT", self.repo))
        self.origin = self.base / "origin.git"
        self.git("init", "-q", "--bare", str(self.origin))
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-q", "origin", f"{self.target}:refs/heads/main")
        self.git("checkout", "-q", "-B", "main", self.old)
        self.git("branch", "-q", "--set-upstream-to=origin/main")
        self.staff = User(username="r0157-staff", is_staff=True)
        # A settled station checkout: refresh stat data once, as Git does after
        # a checkout has aged. (A stale stat makes the fence's own `git diff`
        # refresh the index once; that self-clearing case is not this defect.)
        self.git("update-index", "-q", "--refresh")

    def staff_get(self, worker, url="/updates/"):
        handler, generation = worker
        request = RequestFactory().get(url)
        request.user = self.staff
        with mock.patch.object(static_storage, "PROCESS_GENERATION", generation):
            return handler.get_response(request)

    def stamps(self):
        git_dir = self.repo / ".git"
        index = git_dir / "index"
        return (SourceRevision(self.repo)._fingerprint(),
                git_dir.stat().st_mtime_ns, index.stat().st_mtime_ns)

    def stale_index_stat(self):
        """Give the index something to refresh, as on a long-running station."""
        tracked = self.templates / "page.html"
        tracked.touch()

    def test_authenticated_update_center_renders_repeatedly(self):
        worker = self.start_worker()
        for _ in range(5):
            before = self.stamps()
            response = self.staff_get(worker)
            self.assertEqual(response.status_code, 200, response.content[:300])
            self.assertIn(b"Update", response.content)
            self.assertEqual(self.stamps(), before)
            self.assertEqual(self.request(worker).status_code, 200)
            self.assertEqual(self.request(worker, "/healthz/").status_code, 200)
            self.assertEqual(self.request(worker, "/api/").status_code, 200)
        print("UPDATE_CENTER_RENDER five authenticated 200s; fingerprint and index mtime unchanged")

    def test_observational_status_keeps_fingerprint_and_index(self):
        self.stale_index_stat()
        before = self.stamps()
        self.assertIs(git_adapter.get_worktree_dirty(self.repo), False)
        self.assertEqual(self.stamps(), before)

    def test_dirty_checkout_detection_is_unchanged(self):
        self.stale_index_stat()
        self.assertIs(git_adapter.get_worktree_dirty(self.repo), False)   # stat-only change is clean

        untracked = self.repo / "untracked.txt"
        untracked.write_text("x")
        self.assertIs(git_adapter.get_worktree_dirty(self.repo), True)
        self.assertEqual(planner.build_plan(self.repo).safety_status, SafetyStatus.DIRTY_CHECKOUT)
        untracked.unlink()

        page = self.templates / "page.html"
        original = page.read_text()
        page.write_text(original + "<!-- modified -->")
        self.assertIs(git_adapter.get_worktree_dirty(self.repo), True)
        self.assertEqual(planner.build_plan(self.repo).safety_status, SafetyStatus.DIRTY_CHECKOUT)

        self.git("add", "templates/page.html")
        self.assertIs(git_adapter.get_worktree_dirty(self.repo), True)
        self.assertEqual(planner.build_plan(self.repo).safety_status, SafetyStatus.DIRTY_CHECKOUT)
        self.git("reset", "-q", "--hard", "HEAD")
        self.assertIs(git_adapter.get_worktree_dirty(self.repo), False)

    def test_status_failure_still_reads_as_unknown(self):
        with mock.patch.object(git_adapter, "_run_git_argv", return_value=(None, b"")):
            self.assertIsNone(git_adapter.get_worktree_dirty(self.repo))
        self.assertIsNone(git_adapter.get_worktree_dirty(Path(self.base / "not-a-repository")))

    def test_source_advance_still_fences_the_incumbent_update_center(self):
        worker = self.start_worker()
        self.assertEqual(self.staff_get(worker).status_code, 200)
        self.advance()
        fenced = self.staff_get(worker)
        self.assert_safe_interruption(fenced)
        self.assertEqual(self.request(worker, "/healthz/").status_code, 200)
