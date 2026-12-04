"""r0155: the Monitoring version indicator names the installed release.

``release_status.installed_release_id`` is exercised against small real git
repositories in temporary directories, so the release-commit rule is the one git
actually answers. No network and no remote ref is involved.
"""
import json
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from monitoring.services import release_status


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=fixture", "-c", "user.email=fixture@invalid",
                           "-c", "commit.gpgsign=false", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class Repository:
    def __init__(self, root):
        self.root = root
        git(root, "init", "-q", "-b", "main")
        self.commit("bootstrap", {"README": "x"})

    def commit(self, message, files=(), removed=()):
        for name, content in dict(files).items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content if isinstance(content, str) else json.dumps(content))
            git(self.root, "add", name)
        for name in removed:
            git(self.root, "rm", "-q", name)
        git(self.root, "commit", "-q", "--allow-empty", "-m", message)
        return git(self.root, "rev-parse", "HEAD")

    def release(self, release_id, **extra):
        manifest = dict({"schema_version": 1, "release_id": release_id}, **extra)
        return self.commit(f"release {release_id}", {f"deploy/releases/{release_id}.json": manifest})


class InstalledReleaseIdTests(SimpleTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="r0155-release-id-")))
        self.repo = Repository(self.root)
        self.enterContext(patch.object(release_status.version_info, "PROJECT_ROOT", self.root))
        self.enterContext(patch.dict(release_status._release_cache, {"commit": None, "release_id": None}))

    def resolve(self, commit):
        release_status._release_cache.update(commit=None, release_id=None)
        return release_status.installed_release_id(commit)

    def test_a_release_commit_names_its_release(self):
        r1 = self.repo.release("r0001")
        self.assertEqual(self.resolve(r1), "r0001")

    def test_the_installed_release_not_a_newer_available_one(self):
        r1 = self.repo.release("r0001")
        self.repo.release("r0002")                       # published later: an available update
        git(self.root, "checkout", "-q", "--detach", r1)  # the station is still on r0001
        self.assertEqual(self.resolve(git(self.root, "rev-parse", "HEAD")), "r0001")

    def test_a_development_commit_has_no_release(self):
        self.repo.release("r0001")
        dev = self.repo.commit("unpublished work", {"app.py": "print()"})
        self.assertIsNone(self.resolve(dev))
        self.assertIsNone(self.resolve(git(self.root, "rev-parse", "HEAD~2")))      # before any release

    def test_ambiguous_or_inconsistent_manifests_have_no_release(self):
        both = self.repo.commit("two at once", {"deploy/releases/r0001.json": {"release_id": "r0001"},
                                                "deploy/releases/r0002.json": {"release_id": "r0002"}})
        self.assertIsNone(self.resolve(both))
        wrong = self.repo.commit("mislabelled", {"deploy/releases/r0003.json": {"release_id": "r0009"}})
        self.assertIsNone(self.resolve(wrong))
        self.repo.commit("withdrawn", removed=["deploy/releases/r0003.json"])
        readded = self.repo.release("r0003")              # added a second time
        self.assertIsNone(self.resolve(readded))
        other = self.repo.commit("not a release name", {"deploy/releases/notes.json": {"release_id": "notes"}})
        self.assertIsNone(self.resolve(other))

    def test_no_git_or_no_commit_is_unknown_not_an_error(self):
        self.assertIsNone(self.resolve(None))
        self.assertIsNone(self.resolve("f" * 40))
        with patch.object(release_status.version_info, "PROJECT_ROOT", self.root / "missing"):
            self.assertIsNone(self.resolve(self.repo.release("r0001")))
        with patch.object(release_status.git_adapter, "run_git", side_effect=OSError("fixture")):
            self.assertIsNone(self.resolve(self.repo.release("r0002")))

    def test_resolved_once_per_commit(self):
        r1 = self.repo.release("r0001")
        with patch.object(release_status, "_resolve_release_id", wraps=release_status._resolve_release_id) as spy:
            for _ in range(3):
                self.assertEqual(release_status.installed_release_id(r1), "r0001")
        self.assertEqual(spy.call_count, 1)

    def test_no_network_operation_is_used(self):
        r1 = self.repo.release("r0001")
        calls = []
        real = release_status.git_adapter.run_git

        def record(args, *rest, **kwargs):
            calls.append(args[0])
            return real(args, *rest, **kwargs)

        with patch.object(release_status.git_adapter, "run_git", side_effect=record), \
                patch.object(release_status.git_adapter, "fetch_remote", side_effect=AssertionError("network")):
            self.assertEqual(self.resolve(r1), "r0001")
        self.assertTrue(calls)
        self.assertTrue(set(calls) <= {"show", "log", "cat-file", "rev-parse"}, calls)


@override_settings(SECURE_SSL_REDIRECT=False)  # as test_release_status: the plain-HTTP client would 301
class MonitoringIndicatorTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="r0155-indicator-")))
        self.repo = Repository(self.root)
        self.enterContext(patch.object(release_status.version_info, "PROJECT_ROOT", self.root))
        self.enterContext(patch.dict(release_status._release_cache, {"commit": None, "release_id": None}))
        staff = User.objects.create_user("monitor-staff", password="x", is_staff=True)
        self.client.force_login(staff)
        state = self.root / "run"
        from monitoring import views as monitoring_views
        self.enterContext(patch.object(monitoring_views, "STATE_PATH", state / "monitoring_state.json"))
        state.mkdir()
        (state / "monitoring_state.json").write_text(json.dumps({"timestamp": time.time(), "checks": []}))

    def checkout(self, commit, dirty=False):
        identity = {"commit": commit, "short_commit": commit[:7], "dirty": dirty}
        with patch("monitoring.services.release_status.get_checkout_identity", return_value=identity):
            return self.client.get(reverse("monitoring:api-status")).json()["checkout"]

    def test_status_carries_the_release_with_the_commit(self):
        r1 = self.repo.release("r0001")
        self.assertEqual(self.checkout(r1), {"commit": r1, "short_commit": r1[:7], "dirty": False,
                                             "release_id": "r0001"})
        dev = self.repo.commit("unpublished", {"app.py": "x"})
        self.assertEqual(self.checkout(dev, dirty=True)["release_id"], None)

    def test_the_failure_fallback_keeps_the_commit_only_shape(self):
        with patch("monitoring.views.get_release_status", side_effect=RuntimeError("boom")):
            data = self.client.get(reverse("monitoring:api-status")).json()
        self.assertEqual(data["checkout"], {"commit": None, "short_commit": None, "dirty": None, "release_id": None})

    def test_dashboard_formats_commit_dash_release(self):
        page = self.client.get(reverse("monitoring:dashboard")).content.decode()
        self.assertIn('id="monRelease" class="mon-release-line"', page)
        self.assertIn("`${currentCheckout.short_commit} - ${currentCheckout.release_id}`", page)
        self.assertIn("el.textContent = dirty ? `${identity} · modified` : identity;", page)
