"""Media Upload History, the findings of the source review of r0189: a qualification that fails, duplicate claims after a file
changes, who may delete reports, and which day a file was imported. Generated audio in temporary directories only."""
import json
import os
import shutil
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.utils import timezone

from library.models import Track, TrackAnalysisJob, TrackIntegrityCheck, UploadItem, UploadSession
from library.services import upload_history
from library.tests.test_authz_library_closeout_2_5e import make_capable_group
from library.tests.test_upload_history import _History

C = UploadItem.Condition
_REAL_NOW = timezone.now


class _Clock(_History):
    def at(self, moment):
        """Everything that asks for the time is told ``moment``."""
        return patch("django.utils.timezone.now", return_value=moment)

    def later(self, **delta):
        ahead = timedelta(**delta)
        return patch("django.utils.timezone.now", side_effect=lambda: _REAL_NOW() + ahead)

    def delete_reports(self, *ids, client=None, status=200):
        answer = (client or self.client).post("/api/reports/uploads/delete/", data=json.dumps({"sessions": list(ids)}),
                                              content_type="application/json")
        self.assertEqual(answer.status_code, status, answer.content)
        return answer.json() if status == 200 else None

    def session_row(self):
        return self.history()["sessions"]["rows"][0]


class QualificationFailureTests(_Clock):
    """``_codes`` is a step only qualification takes, late enough that everything before it has happened."""

    def breaking(self, calls=None):
        def broken(*args):
            if calls is not None:
                calls.append(1)
            raise RuntimeError("cannot summarize")
        return patch.object(upload_history, "_codes", side_effect=broken)

    def fail_until_given_up(self, calls):
        with self.breaking(calls), self.assertLogs("library.services.upload_history", "WARNING"):
            self.run_worker()
            for hours in range(1, 12):
                with self.later(hours=hours):
                    self.run_worker()

    def test_a_passing_failure_is_retried_and_recovers_by_itself(self):
        track = self.imported("passing.flac")
        with self.breaking(), self.assertLogs("library.services.upload_history", "WARNING"):
            self.run_worker()
        self.assertEqual((self.row(track)["condition"], self.session_row()["state"]), ("analyzing", "qualifying"))
        job = TrackAnalysisJob.objects.values().get()
        with self.later(minutes=2):                                   # the analyzer's ordinary next run
            self.run_worker()
        item = self.item(track)
        self.assertEqual((item.condition, item.original_condition), (C.EXCELLENT, C.EXCELLENT))
        self.assertEqual(TrackAnalysisJob.objects.values().get(), job)
        self.assertEqual(self.session_row()["state"], "complete")

    def test_it_is_not_tried_again_at_once(self):
        track, calls = self.imported("patient.flac"), []
        with self.breaking(calls), self.assertLogs("library.services.upload_history", "WARNING"):
            for _ in range(8):
                self.run_worker()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.row(track)["condition"], "analyzing")

    def test_a_failure_that_stays_ends_in_unknown_with_something_to_do(self):
        track, calls = self.imported("stays.flac"), []
        self.fail_until_given_up(calls)
        self.assertEqual(len(calls), upload_history.QUALIFY_ATTEMPTS)
        self.assertEqual(TrackAnalysisJob.objects.get().state, "completed")
        self.assertFalse(TrackIntegrityCheck.objects.exists())
        row = self.row(track)
        self.assertEqual((row["condition"], row["hidden"], row["analysis"]), ("unknown", "unavailable", "complete"))
        self.assertIn("could not be recorded", row["summary"])
        self.assertIn("Track Detail", row["summary"])
        self.assertIn("Result not recorded in this report", [f["label"] for f in row["findings"]])
        self.assertEqual(row["original"]["condition_label"], "")
        self.assertEqual(self.export("full")[1][0]["Integrity now"], "Unknown")
        session = self.session_row()
        self.assertEqual((session["state"], session["analyzing"], session["hidden_pending"], session["deletable"]),
                         ("complete", 0, 0, True))
        self.assertEqual(self.delete_reports(session["id"])["deleted"], [session["id"]])
        self.assertTrue(Track.objects.filter(pk=track.pk).exists())

    def test_analyzing_the_track_again_after_that_brings_the_report_up_to_date(self):
        track, calls = self.imported("again.flac"), []
        self.fail_until_given_up(calls)
        with self.later(days=1):
            self.post(track)                                          # Reanalyze on Track Detail
            self.run_worker()
        item = self.item(track)
        self.assertEqual((item.condition, item.original_condition, item.codes, item.qualify_attempts, item.retry_at),
                         (C.EXCELLENT, C.EXCELLENT, [], 0, None))

    def test_a_refresh_that_keeps_failing_does_not_go_on_showing_the_old_answer(self):
        track, calls = self.imported("refresh.flac"), []
        self.run_worker()
        self.assertEqual(self.item(track).condition, C.EXCELLENT)
        UploadItem.objects.update(checked_at=None)                    # something happened to the Track
        self.fail_until_given_up(calls)
        item = self.item(track)
        self.assertEqual((item.condition, item.original_condition), (C.UNKNOWN, C.EXCELLENT))
        self.assertEqual(len(calls), upload_history.QUALIFY_ATTEMPTS)

    def test_other_files_are_analyzed_and_reported_meanwhile(self):
        first, second = self.imported("bad.flac"), self.imported("good.flac")
        real = upload_history._codes

        def only_the_first(found, witness, summary):
            if witness["path"] == first.filepath:
                raise RuntimeError("cannot summarize")
            return real(found, witness, summary)
        with patch.object(upload_history, "_codes", side_effect=only_the_first), \
                self.assertLogs("library.services.upload_history", "WARNING"):
            self.run_worker()
        self.assertEqual(set(TrackAnalysisJob.objects.values_list("state", flat=True)), {"completed"})
        self.assertEqual(self.item(second).condition, C.EXCELLENT)

    def test_a_failure_while_noting_a_failure_stops_nothing(self):
        track = self.imported("noted.flac")
        with self.breaking(), patch.object(upload_history, "_put_off", side_effect=RuntimeError("cannot note it")), \
                self.assertLogs("library.services.upload_history", "WARNING"):
            self.run_worker()
        self.assertEqual(TrackAnalysisJob.objects.get(track_id=track.pk).state, "completed")


class DuplicateEvidenceTests(_Clock):
    def setUp(self):
        super().setUp()
        self.body = self.tone("mp3")
        self.other = self.tone("mp3", freq=700, seconds=4)

    def change(self, track):
        """As a repair or replacement does: another file takes its place."""
        staged = self.dir / "staged.mp3"
        staged.write_bytes(self.other)
        os.replace(staged, track.filepath)

    def state(self, track):
        row = self.row(track)
        return row["duplicate_of"], row["duplicate_state"]

    def test_while_both_files_are_as_imported_it_is_a_duplicate(self):
        first, second = self.imported("One.mp3", self.body), self.imported("Two.mp3", self.body)
        self.assertEqual(self.state(second), (first.pk, "current"))
        self.assertEqual(self.state(first), (None, ""))

    def test_replacing_either_file_ends_the_claim(self):
        first, second = self.imported("One.mp3", self.body), self.imported("Two.mp3", self.body)
        for changed in (first, second):
            with self.subTest(changed.title):
                kept = Path(changed.filepath).read_bytes()
                self.change(changed)
                self.assertEqual(self.state(second), (first.pk, "matched"))
                shutil.copyfile(self.library / self.category.code / "Two.mp3" if changed == first else first.filepath,
                                changed.filepath)
                self.assertEqual(self.state(second), (first.pk, "matched"))     # not the file that was compared
                Path(changed.filepath).write_bytes(kept)

    def test_reimport_after_a_replacement_names_no_file_that_no_longer_holds_it(self):
        first = self.imported("One.mp3", self.body)
        self.change(first)
        again = self.imported("Again.mp3", self.body)
        item = self.item(again)
        self.assertEqual((item.duplicate_of, item.duplicate_source), (first.pk, None))
        self.assertEqual(self.state(again), (first.pk, "matched"))
        # A copy that does still hold it is preferred to the earlier one that does not.
        third = self.imported("Third.mp3", self.body)
        self.assertEqual(self.state(third), (again.pk, "current"))

    def test_the_file_that_holds_it_is_named_rather_than_one_that_changed(self):
        first = self.imported("One.mp3", self.body)
        self.change(first)
        again, third = self.imported("Again.mp3", self.body), self.imported("Third.mp3", self.body)
        self.assertEqual(self.item(third).duplicate_of, again.pk)

    def test_the_replacement_itself_is_not_called_a_copy_of_the_old_content(self):
        first = self.imported("One.mp3", self.body)
        self.change(first)
        new = self.imported("New.mp3", self.other)
        self.assertEqual(self.state(new), (None, ""))            # no earlier import had it; nothing is read to find out

    def test_deleting_the_original_ends_the_claim(self):
        first, second = self.imported("One.mp3", self.body), self.imported("Two.mp3", self.body)
        Track.objects.get(pk=first.pk).delete()
        self.assertEqual(self.state(second), (first.pk, "matched"))
        third = self.imported("Three.mp3", self.body)
        self.assertEqual(self.state(third), (second.pk, "current"))
        Track.objects.all().delete()
        self.assertEqual(self.item(self.imported("Four.mp3", self.body)).duplicate_of, None)

    def test_a_renamed_file_is_still_the_same_file(self):
        first = self.imported("One.mp3", self.body)
        moved = Path(first.filepath).with_name("moved.mp3")
        os.rename(first.filepath, moved)
        Track.objects.filter(pk=first.pk).update(filepath=str(moved))
        self.assertEqual(self.state(self.imported("Two.mp3", self.body)), (first.pk, "current"))


class ReportDeletionPermissionTests(_Clock):
    def setUp(self):
        super().setUp()
        self.send([("one.txt", b"x")])
        self.session = UploadSession.objects.get()

    def reads(self, client):
        return [client.get(path).status_code for path in (
            "/reports/uploads/", "/api/reports/uploads/", "/api/reports/uploads/export/full.csv",
            "/api/reports/uploads/export/adds.csv")]

    def signed_in(self, name, *, staff, manager):
        user = User.objects.create_user(name, f"{name}@example.invalid", "pw", is_staff=staff)
        if manager:
            user.groups.add(make_capable_group(f"{name} group", f"{name} role", ["library.manage_tracks"],
                                               ["/api/tracks/", "/reports/", "/api/reports/"]))
        client = self.client_class()
        client.force_login(user)
        return client

    def test_deleting_needs_the_capability_and_reading_does_not(self):
        # Today every staff account holds it by the compatibility rule; the endpoint must ask all the same.
        with patch("authz.evaluator.STAFF_ROLE_REQUIRED_CAPABILITIES", frozenset({"library.manage_tracks"})):
            reader = self.signed_in("reader", staff=True, manager=False)
            self.assertEqual(self.reads(reader), [200, 200, 200, 200])
            self.delete_reports(self.session.pk, client=reader, status=403)
            self.assertNotIn(b'id="uhDelete"', reader.get("/reports/uploads/").content)
            self.assertTrue(UploadSession.objects.exists())
            manager = self.signed_in("manager", staff=True, manager=True)
            self.assertIn(b'id="uhDelete"', manager.get("/reports/uploads/").content)
            self.assertEqual(self.delete_reports(self.session.pk, client=manager)["deleted"], [self.session.pk])

    def test_reports_stay_staff_only_and_staff_may_delete_as_documented(self):
        outsider = self.signed_in("outsider", staff=False, manager=True)
        self.assertEqual(self.reads(outsider), [403, 403, 403, 403])
        self.delete_reports(self.session.pk, client=outsider, status=403)
        self.assertTrue(UploadSession.objects.exists())
        staff = self.signed_in("staff", staff=True, manager=False)
        self.assertEqual(self.delete_reports(self.session.pk, client=staff)["deleted"], [self.session.pk])


class UploadDateTests(_Clock):
    """A list registered on one day, half sent then, the rest the next day."""

    def setUp(self):
        super().setUp()
        noon = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0)
        self.first_day, self.second_day = noon - timedelta(days=3), noon - timedelta(days=2)
        files = [(f"Artist - {name}.flac", self.tone(seconds=seconds))
                 for name, seconds in (("Early", 2), ("Late", 3), ("Never", 4))]
        with self.at(self.first_day):
            self.key = self.register([name for name, _ in files])
            answer = self.send(files[:1], session=self.key, positions=[0])
        self.early = Track.objects.get(pk=answer["results"][0]["track_id"])
        with self.at(self.second_day):
            answer = self.send(files[1:2], session=self.key, positions=[1])
            self.client.post(f"/api/library/upload/session/{self.key}/stop/", data=json.dumps({}),
                             content_type="application/json")
        self.late = Track.objects.get(pk=answer["results"][0]["track_id"])
        Track.objects.update(ready2air=True)

    def day(self, moment):
        return timezone.localtime(moment).date().isoformat()

    def titles(self, **query):
        return [row["filename"].removeprefix("Artist - ").removesuffix(".flac") for row in self.history(**query)["rows"]]

    def test_a_file_is_dated_when_it_was_imported_and_otherwise_when_it_was_listed(self):
        rows = {row["filename"]: row for row in self.history()["rows"]}
        early, late, never = (rows[f"Artist - {name}.flac"] for name in ("Early", "Late", "Never"))
        for row in (early, late, never):
            self.assertEqual(row["listed_at"][:10], self.first_day.isoformat()[:10])
        self.assertEqual((early["date"], late["date"]), (early["imported_at"], late["imported_at"]))
        self.assertGreater(late["date"], early["date"])
        self.assertEqual((never["result"], never["date"], never["imported_at"]), ("not_received", never["listed_at"], None))

    def test_music_adds_names_the_day_each_track_came_in(self):
        added = {row["Title"]: row["Date added"] for row in self.export("adds")[1]}
        by_title = {self.early.title: self.day(self.first_day), self.late.title: self.day(self.second_day)}
        self.assertEqual(added, by_title)
        second = self.export("adds", date_from=self.day(self.second_day), date_to=self.day(self.second_day))[1]
        self.assertEqual([row["Title"] for row in second], [self.late.title])

    def test_date_filters_and_order_follow_the_same_date(self):
        first, second = self.day(self.first_day), self.day(self.second_day)
        self.assertEqual(sorted(self.titles(date_from=first, date_to=first)), ["Early", "Never"])
        self.assertEqual(self.titles(date_from=second, date_to=second), ["Late"])
        self.assertEqual(self.history(date_from=second, date_to=second)["summary"]["submitted"], 1)
        self.assertEqual(self.titles()[0], "Late")
        self.assertEqual(self.titles(sort="uploaded")[-1], "Late")

    def test_a_session_is_listed_on_each_day_something_of_it_is_dated(self):
        for moment in (self.first_day, self.second_day):
            day = self.day(moment)
            sessions = self.history(date_from=day, date_to=day)["sessions"]
            self.assertEqual((sessions["total"], sessions["rows"][0]["key"]), (1, self.key), day)
        before = self.day(self.first_day - timedelta(days=1))
        self.assertEqual(self.history(date_to=before)["sessions"]["total"], 0)

    def test_the_full_report_states_both_times(self):
        rows = {row["Original filename"]: row for row in self.export("full")[1]}
        late, never = rows["Artist - Late.flac"], rows["Artist - Never.flac"]
        self.assertEqual((late["Listed for upload"][:10], late["Imported at"][:10]),
                         (self.day(self.first_day), self.day(self.second_day)))
        self.assertEqual((never["Listed for upload"][:10], never["Imported at"]), (self.day(self.first_day), ""))
