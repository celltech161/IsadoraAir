"""r0163: Recording History visibility choices, from the existing file and Library classification. Every
recording is a disposable fixture."""
import os
from pathlib import Path
from unittest.mock import patch

from django.urls import reverse

from aircheck.models import ManualRecordingLeg, RecordingOccurrence
from aircheck.scheduling import views
from aircheck.tests.test_release_d_files import FileFixture


class HistoryFilterTests(FileFixture):
    def program(self, label, minutes_ago, **leg_fields):
        occurrence = self.occurrence(label, minutes_ago=minutes_ago)
        leg = self.leg(self.recording(occurrence), f"{label}.flac", **leg_fields)
        return occurrence, leg

    def view(self, name=None, user=None):
        self.client.force_login(user or self.operator)
        url = reverse("aircheck:recording-overview")
        response = self.client.get(url + (f"?history={name}" if name else ""))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def labels(self, name=None):
        return [item["label"] for item in self.view(name)["history"]]

    def make_mixed(self):
        self.program("Good", 60)
        _, deleted = self.program("Deleted", 120)
        ManualRecordingLeg.objects.filter(pk=deleted.pk).update(
            publication=dict(deleted.publication, deletion={"file": "removed", "by": "op"}))
        (self.folder / "Deleted.flac").unlink()
        self.program("Missing", 180)
        (self.folder / "Missing.flac").unlink()
        self.program("Replaced", 240)
        (self.folder / "Replaced.flac").write_bytes(b"something else")
        _, touched = self.program("Unverified", 300)
        os.utime(self.folder / "Unverified.flac", ns=(1, 1))
        _, failed = self.program("Failed", 360, library_state="failed")
        ManualRecordingLeg.objects.filter(pk=failed.pk).update(problem="Library registration: boom")
        _, unpublished = self.program("Unpublished", 420)
        ManualRecordingLeg.objects.filter(pk=unpublished.pk).update(state="quarantined", problem="bad")
        nothing = self.occurrence("Never aired", minutes_ago=480)
        RecordingOccurrence.objects.filter(pk=nothing.pk).update(state="missed")

    def test_each_view_lists_what_it_says_and_the_default_is_unchanged(self):
        self.make_mixed()
        everything = ["Good", "Deleted", "Missing", "Replaced", "Unverified", "Failed", "Unpublished", "Never aired"]
        self.assertEqual(self.labels(), everything)
        self.assertEqual(self.labels("all"), everything)
        self.assertEqual(self.labels("available"), ["Good", "Failed"])
        self.assertEqual(self.labels("gone"), ["Deleted", "Missing"])
        self.assertEqual(self.labels("attention"),
                         ["Missing", "Replaced", "Unverified", "Failed", "Unpublished", "Never aired"])

    def test_filtering_changes_no_rows_and_no_eligibility(self):
        self.make_mixed()
        rows = {item["label"]: item for item in self.view()["history"]}
        for name in ("available", "attention", "gone"):
            for item in self.view(name)["history"]:
                self.assertEqual(item, rows[item["label"]], f"{name}: {item['label']}")
        self.assertEqual(rows["Deleted"]["files"][0]["availability"], "deleted")
        self.assertEqual(rows["Missing"]["files"][0]["availability"], "missing")

    def test_the_window_is_bounded_and_said_to_be(self):
        for index in range(5):
            self.program(f"P{index}", 60 * (index + 1))
        (self.folder / "P4.flac").unlink()
        with patch.object(views, "HISTORY_FILTER_WINDOW", 3), patch.object(views, "HISTORY_LIMIT", 2):
            default = self.view()["history_view"]
            self.assertEqual((default["shown"], default["total"]), (2, 5))
            filtered = self.view("available")
            self.assertEqual([i["label"] for i in filtered["history"]], ["P0", "P1"])
            self.assertEqual(filtered["history_view"],
                             {"filter": "available", "shown": 2, "searched": 3, "total": 5, "limit": 2})
            self.assertEqual(self.labels("gone"), [])                  # older than the window: not searched

    def test_a_filtered_view_hashes_and_decodes_nothing(self):
        self.make_mixed()
        with patch("aircheck.scheduling.files._digest", side_effect=AssertionError("hashed media")), patch(
                "subprocess.run", side_effect=AssertionError("ran")), patch(
                "subprocess.Popen", side_effect=AssertionError("ran")):
            for name in ("attention", "gone"):
                self.view(name)

    def test_unknown_view_and_missing_authority_are_refused(self):
        self.client.force_login(self.operator)
        url = reverse("aircheck:recording-overview")
        self.assertEqual(self.client.get(url + "?history=everything").status_code, 400)
        self.client.force_login(self.nobody)
        self.assertEqual(self.client.get(url + "?history=attention").status_code, 403)
        self.client.logout()
        self.assertIn(self.client.get(url + "?history=attention").status_code, (302, 401))

    def test_the_page_offers_the_choices(self):
        self.client.force_login(self.operator)
        html = self.client.get(reverse("aircheck:recording")).content.decode()
        for value in views.HISTORY_FILTERS:
            self.assertIn(f'<option value="{value}">', html)
        script = Path(views.__file__).resolve().parents[1] / "static" / "aircheck" / "recording.js"
        self.assertIn("older ones are not searched", script.read_text())
