"""The Update Center page against a real Gunicorn process and a stand-in for the updater's socket: Gunicorn restarts under an open page,
two operators act at once, and older and newer updaters answer."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request

from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection, connections
from django.test import Client, TransactionTestCase, override_settings

from library.tests.test_analysis_jobs_browser_r7 import BROWSERS, sync_playwright
from updatecenter.models import UpdateJob, UpdateJobState
from updatecenter.tests.test_update_diagnostics import ABLE, root

#: What the station's page would do with the station's own updater must not happen here: the socket is replaced before anything else.
WSGI = """
import os
from pathlib import Path
from unittest import mock
from updatecenter import backend_client
backend_client.UpdaterClient.__init__.__defaults__ = (Path(os.environ["REHEARSAL_SOCKET"]),)
from django.core.wsgi import get_wsgi_application
application = get_wsgi_application()
from updatecenter import presentation, views
from updatecenter.tests.test_views import _operator_plan
mock.patch.object(views.planner, "build_plan", return_value=_operator_plan()).start()
mock.patch.object(presentation, "recovery_payload_notice", return_value=None).start()
"""
SETTINGS = "from isadoraair.settings import *\nSECURE_SSL_REDIRECT = SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = False\n"
PING = {"protocol_version": 4, "protected_runtime_valid": True, "config_valid": True, "trusted_repository_ready": True, "update_execution_enabled": True}


class Updater(threading.Thread):
    """Answers the socket protocol, one request after another, as the real one does."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.ping, self.job, self.cancelled, self.asked = {**PING, "abilities": [*ABLE, "start_backup"], "analyzer": {"phase": "none", "detail": ""}, "backup": "idle"}, {}, 0, []
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(path))
        self.server.listen(16)

    def run(self):
        while True:
            try:
                peer, _ = self.server.accept()
            except OSError:
                return
            with peer:
                raw = b""
                while part := peer.recv(65536):
                    raw += part
                if raw:
                    peer.sendall(json.dumps(self.answer(json.loads(raw))).encode() + b"\n")

    def answer(self, request):
        action = request["action"]
        self.asked.append(action)
        if action == "PING":
            return {"ok": True, **self.ping}
        if action == "GET_JOB_STATUS":
            return {"ok": True, "job": self.job}
        if action == "GET_JOB_LOG":
            return {"ok": True, "log": "milestone: waiting_for_analyzer", "log_tail": "milestone: waiting_for_analyzer"}
        if action == "CANCEL_UPDATE":
            self.cancelled += 1
            if self.cancelled == 1:
                self.job = {**self.job, "state": "failed", "cancellable": False, "failure_classification": "CANCELLED_BEFORE_CHANGES"}
                return {"ok": True, "job": self.job}
            return {"ok": False, "error": "not_cancellable", "detail": "the job has ended"}
        return {"ok": False, "error": "unknown_action", "detail": "unknown action"}


@unittest.skipIf(sync_playwright is None, "Playwright not available")
@override_settings(SECURE_SSL_REDIRECT=False)
class GunicornPageTests(TransactionTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "rehearsal_wsgi.py").write_text(WSGI)
        (self.root / "rehearsal_settings.py").write_text(SETTINGS)
        self.updater = Updater(self.root / "updater.sock")
        self.addCleanup(self.updater.server.close)
        self.updater.start()
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.chief = User.objects.create_superuser("chief", password="x")
        self.job = UpdateJob.objects.create(
            initiated_by=self.chief, initiated_by_username="chief", installed_release_id="r0191", target_release_id="r0192", installed_commit="a" * 40,
            target_commit="b" * 40, state=UpdateJobState.RUNNING, plan_snapshot={}, plan_fingerprint="f" * 64, active_lock=1)
        self.facts(root(milestones=["waiting_for_analyzer"], cancellable=True, analyzer_wait={
            "work": "analyzer", "reason": "the background analyzer is finishing its current operation", "waited": 754, "limit": 4500}))
        self.server = None
        self.addCleanup(self.sessions_end)
        self.addCleanup(self.stop)
        self.start()

    def facts(self, facts, state="running"):
        self.updater.job = {"job_id": str(self.job.id), "state": state, **facts}

    def start(self):
        database = connection.settings_dict
        self.server = subprocess.Popen(
            [sys.executable, "-m", "gunicorn", "rehearsal_wsgi:application", "--bind", f"127.0.0.1:{self.port}", "--workers", "2", "--chdir", str(self.root),
             "--pythonpath", f"{self.root},{settings.BASE_DIR}"], cwd=self.root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": "rehearsal_settings", "REHEARSAL_SOCKET": str(self.root / "updater.sock"), "DB_NAME": database["NAME"],
                 "DB_USER": database["USER"], "DB_PASSWORD": database["PASSWORD"], "DB_HOST": database["HOST"], "DB_PORT": str(database["PORT"])})
        end = time.monotonic() + 60
        while time.monotonic() < end:
            try:
                urllib.request.urlopen(f"{self.url}/healthz/", timeout=5)
                return
            except urllib.error.HTTPError:
                return
            except OSError:
                time.sleep(0.2)
        self.fail("Gunicorn did not start")

    def stop(self):
        if self.server and self.server.poll() is None:
            self.server.send_signal(signal.SIGTERM)
            self.server.wait(30)

    def sessions_end(self):
        end = time.monotonic() + 20                                      # its database sessions end a moment later than the process
        while time.monotonic() < end:
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
                if not cursor.fetchone()[0]:
                    return
            time.sleep(0.1)

    def browser(self):
        environment = {"DJANGO_ALLOW_ASYNC_UNSAFE": "true"}
        if BROWSERS.is_dir():
            environment["PLAYWRIGHT_BROWSERS_PATH"] = str(BROWSERS)
        self.enterContext(unittest.mock.patch.dict(os.environ, environment))
        playwright = sync_playwright().start()
        self.addCleanup(connections.close_all)
        self.addCleanup(playwright.stop)
        browser = playwright.chromium.launch()
        self.addCleanup(browser.close)
        return browser

    @staticmethod
    def signed_in(user):
        """The session's cookie. Asked for before the browser starts: beside its event loop Django opens another connection."""
        client = Client()
        client.force_login(user)
        return client.cookies["sessionid"].value

    def page(self, browser, session):
        context = browser.new_context()
        context.add_cookies([{"name": "sessionid", "value": session, "url": self.url}])
        page = context.new_page()
        page.goto(f"{self.url}/updates/")
        return page

    def test_gunicorn_restarts_under_the_open_page(self):
        session = self.signed_in(self.chief)
        page = self.page(self.browser(), session)
        page.get_by_text("12 min 34 s of at most 75 min").wait_for()
        page.evaluate("window.sameDocument = true")
        before = self.server.pid
        self.stop()
        page.get_by_text("temporarily unavailable; polling will retry").wait_for(timeout=15000)
        self.assertTrue(page.locator("#uc-job-state").is_visible())      # what was known stays on the page
        self.start()
        self.assertNotEqual(self.server.pid, before)
        self.facts(root(milestones=["waiting_for_analyzer", "changes_started"], cancellable=False))
        page.locator("#uc-job-state", has_text="Applying update").wait_for(timeout=30000)
        self.assertTrue(page.evaluate("window.sameDocument === true"))   # by itself, without a reload
        self.assertEqual(page.locator("#uc-job-backend").inner_text(), "")
        page.reload()
        page.locator("#uc-job-state", has_text="Applying update").wait_for()

    def test_two_operators_cancel_at_once_and_others_cannot(self):
        users = (self.chief, User.objects.create_superuser("second", password="x"), User.objects.create_user("desk", password="x", is_staff=True),
                 User.objects.create_user("outsider", password="x"))
        sessions = [self.signed_in(user) for user in users]
        browser = self.browser()
        first, second, watcher, outsider = (self.page(browser, session) for session in sessions)
        for page in (first, second):
            page.get_by_role("button", name="Cancel update").wait_for()
        self.assertEqual((watcher.locator("#uc-job-state").count(), watcher.get_by_role("button", name="Cancel update").count()), (1, 0))
        self.assertEqual(outsider.locator("#uc-job-state").count(), 0)   # no staff account: nothing of the page
        for page in (first, second):
            page.once("dialog", lambda dialog: dialog.accept())
            page.get_by_role("button", name="Cancel update").click(no_wait_after=True)
        first.get_by_text("was cancelled before anything was changed").wait_for()
        second.get_by_text("The update was not cancelled").wait_for()
        self.assertEqual(self.updater.cancelled, 2)                      # both asked; the updater decided once

    def test_an_older_and_a_newer_updater(self):
        UpdateJob.objects.filter(pk=self.job.pk).update(state=UpdateJobState.SUCCEEDED, active_lock=None)
        self.facts(root(), state="succeeded")
        session = self.signed_in(self.chief)
        browser = self.browser()
        self.updater.ping = dict(PING)                                   # generation 16: no abilities, nothing about background work
        page = self.page(browser, session)
        for name in ("Run Backup Now", "Recheck", "Cancel update"):
            self.assertEqual(page.get_by_role("button", name=name).count(), 0, name)
        self.assertEqual(page.get_by_text("reachable, compatible, ready, and armed").count(), 1)
        self.assertNotIn("START_BACKUP", self.updater.asked)
        self.updater.ping = {**PING, "abilities": [*ABLE, "start_backup", "something_new", 7], "analyzer": {"phase": "none", "detail": "", "later": [1]}, "backup": "idle", "unheard_of": {"a": 1}}
        page.reload()
        self.assertTrue(page.get_by_role("button", name="Run Backup Now").is_visible())
        self.assertEqual(page.get_by_text("something_new").count(), 0)
