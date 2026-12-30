"""Exercise the real Django render path over controlled Git source advancement."""
import errno
import re
import runpy
import subprocess
import threading
import time
from unittest import mock

import django
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.template import engines
from django.template.response import TemplateResponse
from django.test import RequestFactory, SimpleTestCase
from django.urls import path

from isadoraair import static_generations, static_storage
from isadoraair.health import healthz
from isadoraair.tests.test_static_permissions import FIXTURE_PREFIX, GenerationFixtureMixin, collect
from isadoraair.web_release import SourceRevision


def page(request):
    advance = getattr(settings, "TEST_ADVANCE_DURING_RENDER", None)
    if advance is not None:
        advance()
    return TemplateResponse(request, "page.html")


urlpatterns = [
    path("", page),
    path("api/", lambda request: JsonResponse({"ok": True})),
    path("healthz/", healthz),
]


class ReleaseRenderingTests(GenerationFixtureMixin, SimpleTestCase):
    databases = {"default"}

    def setUp(self):
        super().setUp()
        self.repo = self.base / "checkout"
        self.repo.mkdir()
        self.templates = self.repo / "templates"
        self.templates.mkdir()
        self.assets = self.repo / "assets"
        self.assets.mkdir()
        self.enterContext(self.settings(
            MIDDLEWARE=[], ROOT_URLCONF=__name__,
            STATICFILES_DIRS=[(FIXTURE_PREFIX, str(self.assets))],
            TEMPLATES=[{"BACKEND": "django.template.backends.django.DjangoTemplates",
                        "DIRS": [str(self.templates)]}],
        ))
        self.git("init", "-q")
        self.old = self.commit_version("old")
        self.target = self.commit_version("new")
        self.git("reset", "--hard", self.old)
        collect()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Release Test", "-c", "user.email=release@example.invalid", *args],
            cwd=self.repo, text=True, stderr=subprocess.PIPE, timeout=5,
        ).strip()

    def commit_version(self, name):
        markup = ('{% load static %}<script src="{% static "'
                  + f'{FIXTURE_PREFIX}/page.js' + '" %}"></script>'
                  + f'<button id="{name}"></button>')
        (self.templates / "page.html").write_text(markup)
        (self.assets / "page.js").write_text(f'document.getElementById("{name}").dataset.ready = "true";')
        self.git("add", "templates", "assets")
        self.git("commit", "-qm", name)
        return self.git("rev-parse", "HEAD")

    def advance(self):
        self.git("merge", "--ff-only", self.target)

    def start_worker(self, during_setup=None):
        # Model each worker's private cache and static binding. Execute the
        # actual WSGI module, with a real Git checkout and Django setup.
        for loader in engines["django"].engine.template_loaders:
            loader.reset()
        worker = static_storage._ProcessGeneration()
        setup = django.setup

        def setup_with_hook(*args, **kwargs):
            if during_setup is not None:
                during_setup()
            return setup(*args, **kwargs)

        with (
            mock.patch("isadoraair.web_release.SourceRevision", side_effect=lambda _: SourceRevision(self.repo)),
            mock.patch("isadoraair.version_info.capture_web_runtime_commit"),
            mock.patch.object(django, "setup", side_effect=setup_with_hook),
            mock.patch.object(static_storage, "PROCESS_GENERATION", worker),
        ):
            handler = runpy.run_module("isadoraair.wsgi")["application"]
        return handler, worker

    def updater_status(self):
        return subprocess.check_output(
            ["git", "-C", str(self.repo), "-c", "core.hooksPath=/dev/null", "status", "--porcelain"],
            text=True, timeout=5,
        ).strip()

    def request(self, worker, url="/"):
        handler, generation = worker
        with mock.patch.object(static_storage, "PROCESS_GENERATION", generation):
            return handler.get_response(RequestFactory().get(url))

    def assert_safe_interruption(self, response):
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Retry-After"], "10")
        self.assertNotIn(b"/static/", response.content)

    def assert_coherent_page(self, response, name):
        self.assertEqual(response.status_code, 200, response.content[:500])
        path = re.search(rb'<script src="(/static/versions/[^"]+)"', response.content)[1].decode()
        self.assertIn(f'<button id="{name}">'.encode(), response.content)
        script = (self.static_root / path.removeprefix("/static/")).read_text()
        self.assertIn(f'getElementById("{name}")', script)
        print(f"COHERENT_RENDER {name} {path}")

    def test_quiet_wsgi_startup_serves_coherent_html(self):
        with self.assertNoLogs("isadoraair.web_release", "ERROR"):
            self.assert_coherent_page(self.request(self.start_worker()), "old")

    def test_initial_identity_failure_is_logged_once_and_remains_fenced(self):
        git = SourceRevision._git

        def fail_initial_commit(revision, *args):
            if args == ("rev-parse", "--verify", "HEAD"):
                return None
            return git(revision, *args)

        with self.assertLogs("isadoraair.web_release", "ERROR") as captured:
            with mock.patch.object(SourceRevision, "_git", autospec=True, side_effect=fail_initial_commit):
                worker = self.start_worker()
                self.assertIsNone(worker[0].revision.commit)
                self.assert_safe_interruption(self.request(worker))
            self.assertEqual(self.git("rev-parse", "HEAD"), self.old)
            for _ in range(3):
                self.assert_safe_interruption(self.request(worker))
                self.assertEqual(self.request(worker, "/api/").status_code, 200)
                self.assertEqual(self.request(worker, "/healthz/").status_code, 200)
            self.assert_coherent_page(self.request(self.start_worker()), "old")
        self.assertEqual(len(captured.records), 1)
        self.assertIn("missing initial Git commit", captured.output[0])
        self.assertIn("Release-bound HTML remains unavailable", captured.output[0])

    def test_wsgi_startup_recovers_after_updater_status(self):
        git_dir = self.repo / ".git"
        stamp = git_dir.stat().st_mtime_ns

        def status_during_setup():
            self.assertEqual(self.updater_status(), "")
            self.assertNotEqual(git_dir.stat().st_mtime_ns, stamp)
            self.assertEqual(self.git("rev-parse", "HEAD"), self.old)

        worker = self.start_worker(during_setup=status_during_setup)
        for _ in range(3):
            self.assert_coherent_page(self.request(worker), "old")

    def test_wsgi_startup_recovers_after_index_lock_releases(self):
        lock = self.repo / ".git" / "index.lock"
        lock.touch()
        try:
            with self.assertNoLogs("isadoraair.web_release", "ERROR"):
                worker = self.start_worker()
            self.assert_safe_interruption(self.request(worker))
            self.assertEqual(self.request(worker, "/api/").status_code, 200)
            health = self.request(worker, "/healthz/")
            self.assertEqual(health.status_code, 200)
            self.assertTrue(health.headers["Content-Type"].startswith("text/plain"))
        finally:
            lock.unlink()
        self.assert_coherent_page(self.request(worker), "old")
        self.assert_coherent_page(self.request(worker), "old")

    def test_generation_lock_recovers_without_an_initial_revision_failure(self):
        with (
            self.assertNoLogs("isadoraair.web_release", "ERROR"),
            mock.patch.object(static_storage, "time") as clock,
        ):
            clock.monotonic.return_value = 100
            with static_generations.GenerationLock(str(self.static_root)):
                worker = self.start_worker()
                self.assertEqual(worker[0].revision.commit, self.old)
                self.assert_safe_interruption(self.request(worker))
            self.assert_safe_interruption(self.request(worker))
            clock.monotonic.return_value += static_storage.GENERATION_RECHECK_SECONDS + 1
            self.assert_coherent_page(self.request(worker), "old")

    def test_wsgi_startup_during_source_advance_stays_fenced(self):
        def advance_and_collect():
            self.advance()
            collect()

        incumbent = self.start_worker(during_setup=advance_and_collect)
        self.assertEqual(incumbent[0].revision.commit, self.old)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.target)
        self.assert_safe_interruption(self.request(incumbent))
        self.assert_coherent_page(self.request(self.start_worker()), "new")
        self.assert_safe_interruption(self.request(incumbent))

    def test_releasing_startup_lock_does_not_admit_invalid_assets(self):
        path = self.versions() / self.identity() / FIXTURE_PREFIX / "page.js"
        path.write_bytes(path.read_bytes().replace(b'"old"', b'"NEW"'))
        lock = self.repo / ".git" / "index.lock"
        lock.touch()
        try:
            worker = self.start_worker()
            self.assertIsNone(worker[0].revision.checkpoint())
        finally:
            lock.unlink()
        with self.assertLogs("isadoraair.static_storage", "ERROR"):
            self.assert_safe_interruption(self.request(worker))

    def test_unbound_generation_does_not_allow_delayed_binding(self):
        with mock.patch.object(static_storage, "prime_process_generation", return_value=None):
            worker = self.start_worker()
        self.assert_safe_interruption(self.request(worker))

    def test_cold_and_warm_incumbents_fail_closed_after_source_advance(self):
        cold = self.start_worker()
        warm = self.start_worker()
        self.assert_coherent_page(self.request(warm), "old")
        self.advance()
        for worker in (cold, warm):
            self.assert_safe_interruption(self.request(worker))
            self.assertEqual(self.request(worker, "/api/").status_code, 200)
        print("SOURCE_ADVANCE: cold and warmed incumbent pages returned 503; JSON returned 200")

    def test_git_advance_during_render_discards_the_response(self):
        worker = self.start_worker()
        with self.settings(TEST_ADVANCE_DURING_RENDER=self.advance):
            self.assert_safe_interruption(self.request(worker))

    def test_active_index_lock_and_failed_collection_wait_for_restart(self):
        incumbent = self.start_worker()
        lock = self.repo / ".git" / "index.lock"
        lock.touch()
        self.assert_safe_interruption(self.request(incumbent))
        lock.unlink()
        self.assert_coherent_page(self.request(incumbent), "old")
        self.advance()
        with mock.patch.object(static_storage, "_write_new_file", side_effect=OSError(errno.ENOSPC, "fixture")):
            with self.assertRaises(OSError):
                collect()
        missing = self.start_worker()
        self.assert_safe_interruption(self.request(incumbent))
        self.assert_safe_interruption(self.request(missing))
        collect()
        self.assert_coherent_page(self.request(self.start_worker()), "new")
        self.assert_safe_interruption(self.request(incumbent))

    def test_invalid_generation_or_failed_lease_refuses_production_html(self):
        with mock.patch.object(static_generations, "write_lease", side_effect=OSError(errno.ENOSPC, "fixture")):
            self.assert_safe_interruption(self.request(self.start_worker()))
        path = self.versions() / self.identity() / FIXTURE_PREFIX / "page.js"
        original = path.read_bytes()
        path.write_bytes(original.replace(b'"old"', b'"NEW"'))
        self.assertEqual(path.stat().st_size, len(original))
        self.assert_safe_interruption(self.request(self.start_worker()))

    # r0194: harmless Git activity beside a request, and the page an operator sees when it is not harmless.

    def beside_the_first_render(self, worker, action):
        """Runs `action` once, while the worker renders its first page."""
        real, done = worker[0].assets_ready, []

        def ready():
            if not done:
                done.append(True)
                action()
            return real()
        return mock.patch.object(worker[0], "assets_ready", ready)

    def test_harmless_git_activity_during_a_render_is_not_an_outage(self):
        def refresh_index():
            (self.templates / "page.html").touch()
            self.updater_status()

        def fetch():
            (self.repo / ".git" / "FETCH_HEAD").write_text("x")
        for action in (refresh_index, fetch):
            with self.subTest(action=action.__name__):
                worker = self.start_worker()
                with self.beside_the_first_render(worker, action):
                    self.assert_coherent_page(self.request(worker), "old")

    def test_a_short_index_lock_is_waited_for(self):
        worker = self.start_worker()
        lock = self.repo / ".git" / "index.lock"
        lock.touch()
        timer = threading.Timer(0.1, lock.unlink)
        timer.start()
        self.addCleanup(timer.join)
        self.assert_coherent_page(self.request(worker), "old")

    def test_a_source_advance_in_the_first_or_second_render_is_never_served(self):
        worker = self.start_worker()
        with self.beside_the_first_render(worker, self.advance):
            self.assert_safe_interruption(self.request(worker))
        self.git("reset", "--hard", self.old)
        worker = self.start_worker()
        real, calls = worker[0].assets_ready, []

        def ready():
            calls.append(True)
            if len(calls) == 1:
                (self.repo / ".git" / "FETCH_HEAD").write_text(str(time.time()))     # harmless: asks for a second render
            elif len(calls) == 3:
                self.advance()                                                       # and that one is overtaken
            return real()
        with mock.patch.object(worker[0], "assets_ready", ready):
            self.assert_safe_interruption(self.request(worker))
        self.assertEqual(len(calls), 3)

    def test_an_edited_file_and_a_held_lock_stay_fenced(self):
        worker = self.start_worker()
        page = self.templates / "page.html"
        page.write_text(page.read_text() + "<!-- edited -->")
        self.assert_safe_interruption(self.request(worker))
        self.git("checkout", "--", "templates")
        lock = self.repo / ".git" / "index.lock"
        lock.touch()
        self.addCleanup(lock.unlink)
        began = time.monotonic()
        self.assert_safe_interruption(self.request(worker))
        self.assertLess(time.monotonic() - began, 1.5)

    def test_a_form_is_never_rendered_or_sent_twice(self):
        worker = self.start_worker()
        calls = []

        def view(request):
            calls.append(request.method)
            (self.repo / ".git" / "FETCH_HEAD").write_text(str(len(calls)))
            return HttpResponse("<p>done</p>")
        with mock.patch.object(urlpatterns[0], "callback", view):
            handler, generation = worker
            with mock.patch.object(static_storage, "PROCESS_GENERATION", generation):
                sent = handler.get_response(RequestFactory().post("/"))
                self.assertEqual(calls, ["POST"])
        self.assertEqual(sent.status_code, 503)
        self.assertNotIn(b"http-equiv", sent.content)
        self.assertIn(b"may already have been carried out", sent.content)

    def test_the_page_needs_nothing_and_tries_again(self):
        worker = self.start_worker()
        self.advance()
        response = self.request(worker)
        self.assert_safe_interruption(response)
        self.assertTrue(response.headers["Content-Type"].startswith("text/html"))
        self.assertIn(b'<meta http-equiv="refresh" content="10">', response.content)
        for outside in (b"<script", b"<link", b"src=", b"href=", b"url("):
            self.assertNotIn(outside, response.content)

    def test_the_backup_reads_git_without_taking_the_lock(self):
        from isadoraair import backup_assurance
        (self.templates / "page.html").touch()
        before = (self.repo / ".git" / "index").stat().st_mtime_ns
        fingerprint = SourceRevision(self.repo)._fingerprint()
        self.assertFalse(backup_assurance.collect_git_state(self.repo)["dirty"])
        self.assertEqual((self.repo / ".git" / "index").stat().st_mtime_ns, before)
        self.assertEqual(SourceRevision(self.repo)._fingerprint(), fingerprint)
