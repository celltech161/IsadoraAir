"""r0163 presentation changes in a real browser (Chromium): Monitoring acknowledgment, History views,
Track Detail waveform trust and the reconciliation hash budget. Disposable fixtures; the recorder's status
reply is a stand-in and no scan is started."""
import base64
import importlib
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import connections
from django.db.migrations.operations import RunPython
from django.urls import reverse

import authz.migrations
from aircheck.manual.acknowledge import PRIVATE_DIRECTORY
from aircheck.models import ManualRecordingIssueAcknowledgement as Acknowledgement
from aircheck.models import ManualRecordingLeg
from aircheck.tests.test_issue_acknowledgment import FAILURE, AcknowledgmentFixture
from library.services import library_reconciliation as reconciliation
from library.tests.test_console_browser_2_23 import sync_playwright


def seed_capabilities():
    """Re-run the authz data migrations (they are written to be repeatable)."""
    for path in sorted(Path(authz.migrations.__path__[0]).glob("0*.py")):
        for operation in importlib.import_module(f"authz.migrations.{path.stem}").Migration.operations:
            if isinstance(operation, RunPython):
                operation.code(apps, None)


@unittest.skipIf(sync_playwright is None, "Playwright is not installed")
class R0163BrowserTests(AcknowledgmentFixture, StaticLiveServerTestCase):
    def setUp(self):
        super().setUp()
        seed_capabilities()               # the pages' menu needs them, and an earlier flush removes them

    def browse(self, work):
        self.client.force_login(self.admin)
        session = self.client.cookies["sessionid"].value
        errors = []
        self.addCleanup(connections.close_all)
        with patch("aircheck.manual.views.protocol.request", self.reply), sync_playwright() as playwright:
            with playwright.chromium.launch() as browser:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                context.add_cookies([{"name": "sessionid", "value": session, "url": self.live_server_url}])
                page = context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                work(page)
        self.assertEqual(errors, [])

    def shot(self, locator, name):
        if os.environ.get("R0163_BROWSER_SHOTS"):
            print(f"\nSHOT {name} {base64.b64encode(locator.screenshot()).decode()}")

    def test_acknowledging_from_monitoring(self):
        old = self.failed("first.flac")
        other = self.leg(self.recording(), "second.flac", ordinal=1, library_state="failed")
        ManualRecordingLeg.objects.filter(pk=other.pk).update(problem="Library registration: disk full")

        def work(page):
            page.on("dialog", lambda dialog: dialog.accept())
            page.goto(self.live_server_url + reverse("monitoring:dashboard"))
            page.locator("#manualMonitorToggle").click()
            issue = page.locator("#manualMonitorIssue")
            first = page.get_by_role("button", name="Acknowledge issue for first.flac")
            first.wait_for(timeout=20000)
            self.assertEqual(issue.get_by_role("button").count(), 2)
            self.shot(page.locator("#manualMonitorDetails"), "monitoring-before")
            first.click()
            page.get_by_text("Acknowledged by ack_admin: first.flac").wait_for(timeout=20000)
            self.assertEqual(issue.get_by_role("button").count(), 1)
            self.assertIn("disk full", issue.inner_text())
            self.shot(page.locator("#manualMonitorDetails"), "monitoring-after")

        self.browse(work)
        self.assertEqual([str(a.leg_id) for a in Acknowledgement.objects.all()], [str(old.pk)])

    def test_history_views(self):
        good = self.occurrence("Good Show", minutes_ago=60)
        self.leg(self.recording(good), "good.flac")
        bad = self.occurrence("Failed Show", minutes_ago=120)
        leg = self.leg(self.recording(bad), "failed.flac", library_state="failed")
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(problem=FAILURE)

        def work(page):
            page.goto(self.live_server_url + reverse("aircheck:recording"))
            page.locator("#tab-history").click()
            rows = page.locator("#list-history > .rec-row")
            page.wait_for_function("document.querySelectorAll('#list-history > .rec-row').length === 2")
            page.get_by_label("Show", exact=True).select_option("attention")
            page.wait_for_function("document.querySelectorAll('#list-history > .rec-row').length === 1")
            self.assertIn("Failed Show", rows.inner_text())
            self.assertIn("1 matching in all 2 scheduled recordings", page.locator("#historyNote").inner_text())
            self.shot(page.locator("#panel-history"), "history-attention")
            page.get_by_label("Show", exact=True).select_option("gone")
            page.get_by_text("No scheduled recordings match this view.").wait_for()
            page.reload()                                             # the choice survives a reload
            page.locator("#tab-history").click()
            self.assertEqual(page.get_by_label("Show", exact=True).input_value(), "gone")

        self.browse(work)

    def test_a_deletion_marker_without_a_confirmed_absence_is_not_called_deleted(self):
        leg = self.failed("first.flac")
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(
            publication=dict(leg.publication, deletion={"file": "removed", "by": "rf_operator"}))   # the file is still there

        def work(page):
            page.goto(self.live_server_url + reverse("monitoring:dashboard"))
            page.locator("#manualMonitorToggle").click()
            page.get_by_text("cannot be confirmed").wait_for(timeout=20000)         # the issue stays, with its reason
            details = page.locator("#manualMonitorDetails")
            self.assertIn("Deletion not confirmed", details.inner_text())
            self.assertNotIn("Deleted ·", details.inner_text())
            self.assertEqual(page.get_by_role("button", name="Acknowledge issue for first.flac").count(), 0)

        self.browse(work)
        self.assertEqual(Acknowledgement.objects.count(), 0)

    def test_history_labels_agree_with_the_view_they_are_listed_in(self):
        """Every file appears in each view under the label that view stands for, and nowhere else."""
        elsewhere = self.library_root / "AIR2"
        elsewhere.mkdir()
        legs = {}
        for index, name in enumerate(("Good", "Gone", "Still there", "Uncertain", "Claimed", "Vanished", "Other disk")):
            folder = elsewhere if name == "Other disk" else self.folder
            root = self.recording(self.occurrence(name, minutes_ago=60 * (index + 1)), folder=folder)
            legs[name] = self.leg(root, f"{name}.flac", folder=folder)
        for name, marker in (("Gone", {}), ("Still there", {}), ("Uncertain", {"original_unlink_uncertain": True}),
                             ("Claimed", {})):
            ManualRecordingLeg.objects.filter(pk=legs[name].pk).update(
                publication=dict(legs[name].publication, deletion={"file": "removed", "by": "op", **marker}))
        ManualRecordingLeg.objects.filter(pk=legs["Claimed"].pk).update(claim=uuid4())
        for name in ("Gone", "Uncertain", "Claimed", "Vanished"):
            (self.folder / f"{name}.flac").unlink()
        (elsewhere / PRIVATE_DIRECTORY).rename(elsewhere / "parked")             # readable, not the recorded scope
        unconfirmed = "Deletion not confirmed"
        expected = {
            "available": {"Good": None},
            "gone": {"Gone": "File deleted", "Vanished": "File missing"},
            "attention": {"Still there": unconfirmed, "Uncertain": unconfirmed, "Claimed": unconfirmed,
                          "Vanished": "File missing", "Other disk": "Recording storage not confirmed"},
        }
        expected["all"] = {**expected["available"], **expected["gone"], **expected["attention"]}

        def work(page):
            page.goto(self.live_server_url + reverse("aircheck:recording"))
            page.locator("#tab-history").click()
            for view, rows in expected.items():
                page.get_by_label("Show", exact=True).select_option(view)
                page.wait_for_function("n => document.querySelectorAll('#list-history > .rec-row').length === n",
                                       arg=len(rows))
                for name, label in rows.items():
                    row = page.locator("#list-history > .rec-row").filter(has_text=f"{name}.flac")
                    self.assertEqual(row.locator(".file-state[class*='f-']").all_inner_texts(),
                                     [label] if label else [], (view, name))
                    self.assertEqual("Deleted by" in row.inner_text(), name == "Gone", (view, name))
            other = page.locator("#list-history > .rec-row").filter(has_text="Other disk.flac")
            self.assertEqual(other.locator("audio").count(), 1)                  # Preview is as it was
            self.shot(page.locator("#panel-history"), "history-labels")

        self.browse(work)

    def test_an_unsupported_identity_is_not_explained_as_a_moved_file(self):
        leg = self.leg(self.recording(), "wave.flac")
        track = self.register(leg)
        cache = Path(settings.WAVEFORMS_DIR) / f"{track.pk}.json"
        payload = json.loads(cache.read_text())
        payload["audio_identity"]["algorithm"] = "SYNTHETIC-UNSUPPORTED-v0"
        cache.write_text(json.dumps(payload))

        def work(page):
            page.goto(self.live_server_url + f"/track/{track.pk}/")
            trust = page.locator("#waveTrust")
            page.wait_for_function("document.getElementById('waveTrust').dataset.status === 'unverified_audio'")
            text = trust.inner_text()
            self.assertIn("Audio check not supported", text)
            self.assertNotIn("changed or moved", text)

        self.browse(work)

    def test_waveform_trust_and_hash_budget(self):
        leg = self.leg(self.recording(), "wave.flac")
        track = self.register(leg)
        cache = Path(settings.WAVEFORMS_DIR) / f"{track.pk}.json"
        (self.library_root / "Recon").mkdir()
        for name in ("a", "b"):
            (self.library_root / "Recon" / f"same-{name}.mp3").write_bytes(b"x" * 4096)
        with patch.object(reconciliation, "FRESH_SECONDS", 0):           # as the scanner tests do
            report = reconciliation.run_scan(max_hash_bytes=1024)
        self.assertEqual(report["budgets"]["unhashed_files"], 2, report["errors"])
        reconciliation.write_report(report)
        sent = []

        def work(page):
            loaded = page.goto(self.live_server_url + f"/track/{track.pk}/")
            self.assertEqual(loaded.status, 200, page.content()[:1500])
            trust = page.locator("#waveTrust")
            page.wait_for_function("document.getElementById('waveTrust').dataset.status")
            self.assertEqual(trust.get_attribute("data-status"), "trusted")
            self.assertIn("Waveform: Verified", trust.inner_text())
            self.shot(page.locator("#cuePointsSection .cue-bulk"), "trust-verified")
            cache.write_text("{")
            page.reload()
            page.wait_for_function("document.getElementById('waveTrust').dataset.status === 'malformed'")
            self.assertIn("Damaged cache", trust.inner_text())
            self.shot(page.locator("#cuePointsSection .cue-bulk"), "trust-damaged")

            def run(route):
                sent.append(json.loads(route.request.post_data))
                route.fulfill(status=409, content_type="application/json",
                              body=json.dumps({"code": "scan_running", "error": "A scan is already running."}))

            page.route("**/api/tracks/reconciliation/run/", run)
            page.goto(self.live_server_url + reverse("library:library-reconciliation"))
            page.get_by_text("Scans are read only").wait_for()
            self.assertIn("Duplicate check incomplete: 2 equal-size file(s)", page.locator("#scanStatus").inner_text())
            self.shot(page.locator("#scanStatus"), "reconciliation-partial")
            page.locator("#runBtn").click()
            budget = page.get_by_label("Exact-duplicate hash budget:")
            self.assertEqual(budget.input_value(), "20")
            self.assertEqual(budget.locator("option").all_inner_texts(),
                             ["20 GiB (default)", "40 GiB", "80 GiB", "160 GiB"])
            budget.select_option("80")
            self.shot(page.locator("#actionPanel"), "reconciliation-run")
            page.get_by_role("button", name="Start read-only scan").click()
            page.get_by_text("Not started: A scan is already running.").wait_for()

        self.browse(work)
        self.assertEqual(sent, [{"verify_audio_pairs": 0, "max_hash_gib": 80}])
