"""The Update Center page in a real browser: what an operator sees while an update waits, runs and ends, on a phone and on a desktop."""
import os
import unittest
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import connections
from django.test import override_settings
from django.urls import reverse

from library.tests.test_analysis_jobs_browser_r7 import BROWSERS, sync_playwright
from updatecenter import presentation, views as uc_views
from updatecenter.models import UpdateJob, UpdateJobState
from updatecenter.tests.test_update_diagnostics import ABLE, READY_BACKEND, _operator_plan, root

SIZES = {"desktop": {"width": 1280, "height": 900}, "phone": {"width": 390, "height": 844}}
WAITING = root(milestones=["waiting_for_analyzer"], cancellable=True, analyzer_wait={
    "work": "analyzer", "reason": "the background analyzer is finishing its current operation", "waited": 754, "limit": 4500})
CHANGING = root(milestones=["waiting_for_analyzer", "changes_started"], cancellable=False)


@unittest.skipIf(sync_playwright is None, "Playwright not available")
@override_settings(SECURE_SSL_REDIRECT=False, SESSION_COOKIE_SECURE=False, CSRF_COOKIE_SECURE=False)
class UpdatePageBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        environment = {"DJANGO_ALLOW_ASYNC_UNSAFE": "true"}
        if BROWSERS.is_dir():
            environment["PLAYWRIGHT_BROWSERS_PATH"] = str(BROWSERS)
        self.enterContext(mock.patch.dict(os.environ, environment))
        chief = User.objects.create_superuser("chief", password="x")
        self.client.force_login(chief)
        self.updater = self.enterContext(mock.patch.object(uc_views, "UpdaterClient")).return_value
        self.updater.get_job_log.return_value = "milestone: waiting_for_analyzer"
        self.enterContext(mock.patch.object(uc_views.planner, "build_plan", return_value=_operator_plan()))
        self.payload = self.enterContext(mock.patch.object(presentation, "recovery_payload_notice", return_value=None))
        self.ready = self.enterContext(mock.patch.object(uc_views, "_backend_readiness"))
        self.answer(WAITING, backup="idle")
        self.job = UpdateJob.objects.create(
            initiated_by=chief, initiated_by_username="chief", installed_release_id="r0190", target_release_id="r0191",
            installed_commit="a" * 40, target_commit="b" * 40, state=UpdateJobState.RUNNING, plan_snapshot={}, plan_fingerprint="f" * 64, active_lock=1)
        self.answer(WAITING, backup="idle")

    def answer(self, facts, analyzer=None, backup="idle", state="running"):
        job_id = str(self.job.id) if hasattr(self, "job") else ""
        self.updater.get_job_status.return_value = {"job": {"job_id": job_id, "state": state, **facts}}
        self.ready.return_value = {**READY_BACKEND, "abilities": (*ABLE, "start_backup"), "analyzer": analyzer or {"phase": "none", "detail": ""}, "backup": backup}

    def open(self, size):
        playwright = sync_playwright().start()
        self.addCleanup(connections.close_all)
        self.addCleanup(playwright.stop)
        browser = playwright.chromium.launch()
        self.addCleanup(browser.close)
        context = browser.new_context(viewport=SIZES[size])
        context.add_cookies([{"name": "sessionid", "value": self.client.cookies["sessionid"].value, "url": self.live_server_url}])
        page = context.new_page()
        self.errors = []
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto(self.live_server_url + reverse("updatecenter:dashboard"))
        return page

    def seen(self, page, name):
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth"), 0, name)
        self.assertEqual(self.errors, [])

    def _waiting_then_changing(self, size):
        page = self.open(size)
        cancel = page.get_by_role("button", name="Cancel update")
        page.get_by_text("12 min 34 s of at most 75 min").wait_for()
        self.assertTrue(cancel.is_visible())
        self.seen(page, f"waiting-{size}")
        page.reload()
        page.get_by_text("12 min 34 s of at most 75 min").wait_for()
        self.answer(CHANGING)
        page.locator("#uc-job-state", has_text="Applying update").wait_for(timeout=10000)
        cancel.wait_for(state="hidden", timeout=2000)
        self.seen(page, f"changing-{size}")

    def test_waiting_then_changing_on_a_desktop(self):
        self._waiting_then_changing("desktop")

    def test_waiting_then_changing_on_a_phone(self):
        self._waiting_then_changing("phone")

    def _afterwards(self, size):
        UpdateJob.objects.filter(pk=self.job.pk).update(state=UpdateJobState.SUCCEEDED, active_lock=None)
        trouble = {"phase": "attention", "detail": "isadoraair-analyze.path did not start again."}
        self.answer(root(analyzer=trouble, timings=[{"step": "source_advanced", "seconds": 1.2}]), analyzer=trouble, state="succeeded")
        self.payload.return_value = {"payload_generation": 16, "installed_generation": 17}
        page = self.open(size)
        for name in ("Recheck", "Run Backup Now"):
            self.assertTrue(page.get_by_role("button", name=name).is_visible(), name)
        for text in ("Needs Attention", "Recovery payload needs a refresh"):
            self.assertTrue(page.get_by_text(text).first.is_visible(), text)
        self.seen(page, f"attention-{size}")

    def test_afterwards_on_a_desktop(self):
        self._afterwards("desktop")

    def test_afterwards_on_a_phone(self):
        self._afterwards("phone")

    def test_the_backup_panel_follows_a_backup_without_a_reload(self):
        UpdateJob.objects.filter(pk=self.job.pk).update(state=UpdateJobState.SUCCEEDED, active_lock=None)
        self.answer(root(), backup="running", state="succeeded")
        page = self.open("desktop")
        now, button = page.locator("#uc-backup .v").first, page.get_by_role("button", name="Run Backup Now")
        self.assertEqual((now.inner_text(), button.is_enabled()), ("Running", False))
        page.evaluate("window.kept = true")
        self.ready.return_value = {**self.ready.return_value, "abilities": ()}         # the updater restarts: nothing changes
        page.wait_for_timeout(4500)
        self.assertEqual(now.inner_text(), "Running")
        self.answer(root(), backup="idle", state="succeeded")
        page.locator("#uc-backup .v", has_text="Idle").first.wait_for(timeout=10000)
        page.wait_for_function("!document.querySelector('#uc-backup button').disabled")
        self.assertTrue(page.evaluate("window.kept"))                                  # not by reloading the page
        self.seen(page, "backup")
