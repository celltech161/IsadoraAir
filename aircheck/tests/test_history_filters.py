"""r0163: Recording History visibility choices, from the existing file and Library classification. Every
recording is a disposable fixture."""
import os
from pathlib import Path
from unittest.mock import patch

from django.urls import reverse

from aircheck.manual import acknowledge as acks
from aircheck.models import ManualRecordingIssueAcknowledgement as Acknowledgement
from aircheck.models import ManualRecordingLeg, RecordingOccurrence
from django.db import connection
from django.test.utils import CaptureQueriesContext
from aircheck.scheduling import views
from aircheck.tests.recorder_scope import RealRecorderScope
from aircheck.tests.test_release_d_files import FileFixture


class HistoryFixture(RealRecorderScope, FileFixture):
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


class HistoryFilterTests(HistoryFixture):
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
            self.assertEqual((default["shown"], default["older"]), (2, True))
            filtered = self.view("available")
            self.assertEqual([i["label"] for i in filtered["history"]], ["P0", "P1"])
            self.assertEqual(filtered["history_view"],
                             {"filter": "available", "shown": 2, "searched": 3, "older": True, "limit": 2})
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


class CorrectedHistoryTests(HistoryFixture):
    """R4/R6: the views use the corrected deletion and storage evidence, and the poll counts nothing."""

    def deleted(self, leg, **marker):
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(
            publication=dict(leg.publication, deletion={"file": "removed", "by": "op", **marker}))

    def test_an_uncertain_unlink_is_attention_and_not_called_deleted(self):
        _, leg = self.program("Ambiguous", 60)
        self.deleted(leg, original_unlink_uncertain=True)
        (self.folder / "Ambiguous.flac").unlink()
        self.assertEqual(self.labels("attention"), ["Ambiguous"])
        self.assertEqual(self.labels("gone"), [])
        self.assertEqual(self.labels("available"), [])
        self.assertEqual(self.labels("all"), ["Ambiguous"])

    def test_a_completed_marker_with_the_file_still_present_is_attention_only(self):
        _, leg = self.program("Still there", 60)
        self.deleted(leg)
        self.assertEqual((self.labels("attention"), self.labels("gone"), self.labels("available")),
                         (["Still there"], [], []))
        for view in ("all", "attention"):
            row = self.view(view)["history"][0]["files"][0]
            self.assertEqual(row["presentation"], "unconfirmed")
            self.assertEqual(row["availability"], "deleted")                 # what the actions go by is unchanged
            self.assertEqual((row["actions"]["delete"], row["url"], row["deletion_retry"]), (False, None, False))

    def test_a_readable_file_on_unconfirmed_storage_is_attention_and_keeps_its_actions(self):
        _, leg = self.program("Unconfirmed scope", 60)
        before = self.view()["history"][0]["files"][0]
        self.assertEqual((before["presentation"], self.labels("available")), ("available", ["Unconfirmed scope"]))
        (self.folder / acks.PRIVATE_DIRECTORY).rename(self.folder / "parked")
        self.assertEqual((self.labels("attention"), self.labels("gone"), self.labels("available")),
                         (["Unconfirmed scope"], [], []))
        after = self.view("attention")["history"][0]["files"][0]
        self.assertEqual(after, dict(before, presentation="unconfirmed_storage"))

    def test_a_marked_deletion_the_recorder_still_works_on_is_attention_only(self):
        from uuid import uuid4

        _, leg = self.program("Claimed", 60)
        self.deleted(leg)
        (self.folder / "Claimed.flac").unlink()
        self.assertEqual((self.labels("attention"), self.labels("gone")), ([], ["Claimed"]))
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(claim=uuid4())
        self.assertEqual((self.labels("attention"), self.labels("gone")), (["Claimed"], []))
        self.assertEqual(self.view("attention")["history"][0]["files"][0]["presentation"], "unconfirmed")

    def test_label_and_view_agree_for_every_kind_of_file(self):
        self.make_mixed()
        _, uncertain = self.program("Uncertain", 540)
        self.deleted(uncertain, original_unlink_uncertain=True)
        (self.folder / "Uncertain.flac").unlink()
        _, kept = self.program("Kept", 600)
        self.deleted(kept)
        views_of = {"available": {"available"}, "deleted": {"gone"}, "missing": {"gone", "attention"}}
        listed = {name: set(self.labels(name)) for name in ("available", "gone", "attention")}
        for item in self.view()["history"]:
            for file in item["files"]:
                expected = set(views_of.get(file["presentation"], {"attention"}))
                if file["presentation"] == "available" and file["problem"]:
                    expected.add("attention")
                self.assertEqual({name for name in listed if item["label"] in listed[name]}, expected, item["label"])

    def test_one_look_decides_both_the_label_and_the_view(self):
        """The folder goes away between classifying the window and building the rows: the answer is not mixed."""
        self.program("Once", 60)
        real, looks = acks._look, []

        def look(leg):
            looks.append(leg.pk)
            found = real(leg)
            (self.folder / acks.PRIVATE_DIRECTORY).rename(self.folder / "parked")
            return found

        with patch.object(acks, "_look", look):
            item, = self.view("available")["history"]
        self.assertEqual((item["files"][0]["presentation"], len(looks)), ("available", 1))

    def test_a_vanished_folder_is_attention_not_missing_and_does_not_keep_an_acknowledgment(self):
        _, leg = self.program("Moved", 60, library_state="failed")
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(problem="Library registration: boom")
        issue = acks.issues([leg.pk])[0]
        from django.test import Client
        import json
        client = Client()
        client.force_login(self.operator)
        self.assertEqual(client.post(reverse("aircheck:manual-acknowledge"), json.dumps(
            {"leg": issue["leg"], "revision": issue["revision"]}), content_type="application/json").status_code, 200)
        self.assertEqual(self.labels("attention"), [])                       # acknowledged, settled, on its storage
        self.folder.rename(self.folder.with_name("parked"))
        self.assertEqual(self.labels("attention"), ["Moved"])                # storage unavailable: current again
        self.assertEqual(self.labels("gone"), [])
        self.assertEqual(Acknowledgement.objects.count(), 1)

    def test_the_poll_issues_no_archive_count_and_reports_whether_older_rows_exist(self):
        for index in range(4):
            self.program(f"P{index}", 60 * (index + 1))
        with patch.object(views, "HISTORY_FILTER_WINDOW", 3), patch.object(views, "HISTORY_LIMIT", 2):
            for name in (None, "available", "attention"):
                with CaptureQueriesContext(connection) as queries:
                    data = self.view(name)
                counts = [q["sql"] for q in queries if "COUNT(" in q["sql"].upper()
                          and "aircheck_recordingoccurrence" in q["sql"]]
                self.assertEqual(counts, [], name)
                self.assertNotIn("total", data["history_view"])
                self.assertTrue(data["history_view"]["older"], name)
        with patch.object(views, "HISTORY_FILTER_WINDOW", 10), patch.object(views, "HISTORY_LIMIT", 10):
            self.assertFalse(self.view()["history_view"]["older"])
            self.assertFalse(self.view("available")["history_view"]["older"])
