"""Durations, failure phase, kept output and its redaction; and what the page makes of them."""
import hashlib
import json
from pathlib import Path
import tempfile
from unittest import mock

from django.contrib.auth.models import User
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from updatecenter import presentation, views as uc_views
from updatecenter.backend_client import BackendRejectedError, BackendTransportError
from updatecenter.job_service import reconcile_job
from updatecenter.models import UpdateJob, UpdateJobState
from .test_held_work import _Job
from .test_views import READY_BACKEND, _operator_plan
from isadoraair_updater import executor as executor_module
from isadoraair_updater.jobs import OUTPUT_BYTES_PER_JOB, OUTPUT_BYTES_PER_STEP
from isadoraair_updater.process import ProcessResult
from isadoraair_updater.protocol import MAX_RESPONSE_BYTES, encode_response

SECRETS = {"SECRET_KEY": "dj&secret+value/1", "DB_PASSWORD": "p@ss word%2", "SMTP_PASS": "mail-pass-3", "AIRNOW_API_KEY": "key-4-abcdef",
           "STREAM_TOKEN": "'quoted token 5'", "SOURCE_DSN": "dsn-6-value", "AWS_CREDENTIAL": "cred\"7\\x"}


class OutputTests(_Job):
    def setUp(self):
        super().setUp()
        env = Path(self.config.application_environment_file)
        env.write_text("DB_NAME=isadoraair\nDB_USER=isadoraair\nPUBLIC_NAME=KOGR station\n# SECRET_OLD=commented\n"
                       + "".join(f"{key}={value}\n" for key, value in SECRETS.items()))

    def log(self):
        return self.store.tail_log(self.job, 65536)

    def note(self, stdout=b"", stderr=b"", **options):
        self.executor._note_output(self.job, "step", ProcessResult(("x",), 0, stdout, stderr), **options)

    def test_no_secret_reaches_the_log(self):
        import urllib.parse
        values = [value.strip("'") for value in SECRETS.values()]
        forms = [form for value in values for form in (value, urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value), json.dumps(value))]
        self.note(("KOGR station " + " ".join(forms)).encode(), b"postgres://someone:other-secret@db/x Authorization: Bearer abcdefgh12345 "
                  b"password=unknown-one api_key: 'unknown-two' {\"token\": \"unknown-three\"}")
        log = self.log()
        self.assertIn("KOGR station", log)
        for value in [*forms, "other-secret", "abcdefgh12345", "unknown-one", "unknown-two", "unknown-three"]:
            self.assertNotIn(value, log)
            self.assertNotIn(json.dumps(value)[1:-1], log)

    def test_a_secret_across_the_cut_is_not_half_shown(self):
        for shift in range(4000, 4120, 7):
            self.note(b"a" * shift + b"key-4-abcdef")
        self.assertNotIn("key-4", self.log())

    def test_nothing_is_kept_if_the_secrets_cannot_be_read(self):
        Path(self.config.application_environment_file).unlink()
        before = self.log()
        self.note(b"anything")
        self.assertEqual(self.log(), before)

    def test_limits(self):
        for kind in (b"x", b'"\\', "\u00e9\u4e2d".encode(), b"\x00\xff"):
            for _ in range(8):
                before = len(self.log())
                self.note(kind * 200000)
                self.assertLessEqual(len(self.log()) - before, OUTPUT_BYTES_PER_STEP)
        kept = sum(len(line) + 1 for line in self.log().splitlines() if "output of" in line)
        self.assertLessEqual(kept, OUTPUT_BYTES_PER_JOB)
        self.assertGreater(kept, OUTPUT_BYTES_PER_JOB * 0.7)

    def test_collectstatic_is_summarized(self):
        text = "\n".join([*(f"Copying '/x/error_{n}.js'" for n in range(3000)), "Found another file with the destination path 'a.css'.",
                          "static generations: restored private modes widened outside r0157: 3", "12 static files copied to '/srv/static', 88 unmodified."])
        summary = executor_module._summarize_static(text)
        self.assertTrue(summary.startswith("12 static files copied"))
        self.assertIn("2 notice(s): | Found another file", summary)
        self.assertIn("restored private modes", summary)
        self.assertNotIn("Copying", summary)
        self.assertEqual(executor_module._summarize_static(""), "")
        self.assertLess(len(executor_module._summarize_static("WARNING " + "w" * 9000 + "\n" + "warning\n" * 500)), 1000)

    def test_failures_still_read_as_before(self):
        self.assertEqual(executor_module._decode(ProcessResult((), 1, b"a  b", b"c"), {"SECRET_KEY": "", "DB_PASSWORD": "b"}), "a [REDACTED] c")


class RecordTests(_Job):
    def test_durations(self):
        with mock.patch("isadoraair_updater.jobs._now", side_effect=lambda: next(moments)):
            moments = iter(f"2026-12-27T10:00:{second:02d}+00:00" for second in (5, 5, 5, 9, 9, 9, 7, 7, 7, 8, 8, 8))
            for name in ("a", "b", "c", "a"):
                self.store.milestone(self.job, name)
        state = {**self.store.load(self.job), "created_at": "2026-12-27T10:00:00+00:00"}
        self.assertEqual([(item["step"], item["seconds"]) for item in self.store.timings(state)], [("a", 5.0), ("b", 4.0), ("c", 0.0)])
        self.assertEqual(self.store.timings({"created_at": "x"}), [])             # accepted by an older updater

    def test_the_number_of_durations_is_bounded(self):
        for number in range(130):
            self.store.milestone(self.job, f"m{number}")
        self.assertEqual(len(self.store.load(self.job)["milestone_times"]), 100)

    def test_failure_phase(self):
        state = {"state": "failed", "milestones": []}
        for reached, phase in ((["changes_started", "target_staged", "checkpoint_created"], "before_changes"), (["migration_started"], "during_changes"),
                               (["database_verified"], "during_changes"), (["database_verified", "services_restarted"], "after_changes")):
            self.assertEqual(self.store.failure_phase({**state, "milestones": reached}), phase)
        self.assertEqual(self.store.failure_phase({**state, "state": "succeeded"}), "")

    def test_a_full_status_answer_fits(self):
        from .test_held_work import DaemonTests
        for number in range(130):
            self.store.milestone(self.job, f"milestone_with_a_long_name_{number}")
        self.store.fail(self.job, "X", "x" * 4000, manual=True)
        answer = DaemonTests.ask(self, DaemonTests.daemon(self), "GET_JOB_STATUS", job_id=self.job)
        self.assertLess(len(encode_response(answer)), MAX_RESPONSE_BYTES / 4)


def job(state, **facts):
    return UpdateJob(state=state, target_release_id="r0191", installed_release_id="r0190", **facts)


def root(**facts):
    return {"timings": [], "milestones": [], "current_step": "", **facts}


class DescribeTests(SimpleTestCase):
    def test_every_status(self):
        running, wait = job(UpdateJobState.RUNNING), {"reason": "it is busy", "waited": 65, "limit": 4500}
        changing = ["waiting_for_analyzer", "changes_started"]
        for expected, item, facts in (
            ("Waiting for analyzer", running, root(milestones=["waiting_for_analyzer"], analyzer_wait=wait, cancellable=True)),
            ("Analyzer quiesced", running, root(milestones=["waiting_for_analyzer"], current_step="analyzer_quiet")),
            ("Applying update", running, root(milestones=changing, current_step="target_staged")),
            ("Restoring analyzer", running, root(milestones=changing, current_step="restoring_analyzer")),
            ("Cancelling", running, root(milestones=["waiting_for_analyzer"], cancel_requested=True)),
            ("Succeeded", job(UpdateJobState.SUCCEEDED), root(analyzer={"phase": "resumed", "detail": "x was already stopped"})),
            ("Needs Attention", job(UpdateJobState.SUCCEEDED), root(analyzer={"phase": "attention", "detail": "y did not start"})),
            ("Needs Attention", job(UpdateJobState.SUCCEEDED), root(analyzer={"phase": "held", "detail": "z"})),
            ("Cancelled before changes", job(UpdateJobState.FAILED, failure_classification="CANCELLED_BEFORE_CHANGES"), root()),
            ("Analyzer Busy", job(UpdateJobState.FAILED, failure_classification="ANALYZER_BUSY"), root()),
        ):
            with self.subTest(expected):
                self.assertEqual(presentation.describe(item, facts)["status"], expected)
        shown = presentation.describe(running, root(milestones=["waiting_for_analyzer"], analyzer_wait=wait, cancellable=True))
        self.assertIn("1 min 05 s of at most 75 min. Nothing has been changed yet.", shown["detail"])
        self.assertTrue(shown["cancellable"])

    def test_a_failure_that_leaves_the_analyzer_held(self):
        shown = presentation.describe(job(UpdateJobState.MANUAL_INTERVENTION_REQUIRED, failure_classification="MIGRATION_FAILED"),
                                      root(failure_phase="during_changes", analyzer={"phase": "held", "detail": "Not together."}))
        self.assertIn("Analyzer Held", shown["status"])
        self.assertEqual((shown["tone"], shown["detail"]), ("bad", "It stopped while the release was being applied. Not together."))

    def test_attention_that_was_resolved_and_an_updater_that_does_not_answer(self):
        item = job(UpdateJobState.SUCCEEDED, progress_detail="Needs Attention: y did not start")
        facts = root(analyzer={"phase": "attention", "detail": "y"})
        self.assertEqual(presentation.describe(item, facts, {"phase": "resumed"})["status"], "Succeeded")
        self.assertEqual(presentation.describe(item, None, None)["status"], "Needs Attention")
        now = {"phase": "attention", "job_id": str(item.id)}
        self.assertEqual(presentation.describe(item, facts, now)["status"], "Needs Attention")
        for phase in ("attention", "held"):                                   # the state of another, later update
            shown = presentation.describe(item, facts, {"phase": phase, "job_id": "another"})
            self.assertEqual((shown["status"], "later update" in shown["detail"]), ("Succeeded", True))

    def test_only_the_payload_is_outstanding(self):
        item = job(UpdateJobState.SUCCEEDED)
        waits = "Backups wait until the recovery payload is refreshed. At the last check it was of another generation."
        facts = root(analyzer={"phase": "attention", "detail": waits})
        now = {"phase": "attention", "job_id": str(item.id), "waits_for_payload": True, "detail": waits}
        shown = presentation.describe(item, facts, now)
        self.assertEqual((shown["status"], shown["tone"]), ("Succeeded, recovery payload refresh needed", "warning"))
        self.assertIn(waits, shown["detail"])
        for other in ({**now, "detail": "isadoraair-analyze.path did not start again. " + waits}, {**now, "waits_for_payload": False},
                      {**now, "waits_for_payload": None}, None):         # anything else outstanding, or not known
            self.assertEqual(presentation.describe(item, facts, other)["status"], "Needs Attention", other)
        self.assertEqual(presentation.describe(item, facts, {**now, "phase": "resumed", "waits_for_payload": False})["status"], "Succeeded")
        self.assertIn("Analyzer Held", presentation.describe(job(UpdateJobState.FAILED), root(analyzer={"phase": "held", "detail": waits}), now)["status"])

    def test_a_job_ended_by_a_restore(self):
        shown = presentation.describe(job(UpdateJobState.INTERRUPTED, failure_classification="RESTORED_FROM_ARCHIVE"))
        self.assertEqual((shown["status"], shown["tone"]), ("Ended by a restore", "warning"))

    def test_notices_tell_a_hold_from_a_debt(self):
        for phase, more, title, words in (("held", {}, "Analyzer Held", "known to agree"),
                                          ("attention", {}, "Background work needs attention", "are fine"),
                                          ("attention", {"waits_for_payload": True}, "Backups wait for the recovery payload", "are fine")):
            notice = presentation.held_notice({"analyzer": {"phase": phase, "detail": "d", **more}}, None)
            self.assertEqual((notice["title"], words in notice["consequence"]), (title, True))

    def test_an_older_updater_changes_nothing(self):
        for state in (UpdateJobState.RUNNING, UpdateJobState.SUCCEEDED, UpdateJobState.FAILED):
            item = job(state)
            shown = presentation.describe(item, {"milestones": ["source_advanced"], "current_step": "source_advanced"})
            self.assertEqual((shown["status"], shown["detail"], shown["cancellable"], shown["timings"]), (item.get_state_display(), "", False, []))

    def test_payload_notice(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest, descriptor = Path(folder, "m"), Path(folder, "d")
            self.assertIsNone(presentation.recovery_payload_notice(manifest, descriptor))
            descriptor.write_text('{"generation": 17}')
            digest = hashlib.sha256(descriptor.read_bytes()).hexdigest()
            for generation, held, expected in ((17, digest, None), (16, "0" * 64, {"payload_generation": 16, "installed_generation": 17}),
                                               (17, "0" * 64, {"payload_generation": 17, "installed_generation": 17})):
                manifest.write_text(json.dumps({"active": {"generation": generation, "descriptor_sha256": held}}))
                self.assertEqual(presentation.recovery_payload_notice(manifest, descriptor), expected)
            for text in ("{", "[]", '{"active": null}', "[" * 200000):
                manifest.write_text(text)
                self.assertIsNone(presentation.recovery_payload_notice(manifest, descriptor))


ABLE = ("analyzer_hold", "cancel_update", "recheck_analyzer_hold", "timings")


@override_settings(SECURE_SSL_REDIRECT=False)
class PageTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("chief", password="x")
        self.staff = User.objects.create_user("desk", password="x", is_staff=True)
        self.client.force_login(self.admin)
        self.updater = self.enterContext(mock.patch.object(uc_views, "UpdaterClient")).return_value
        self.enterContext(mock.patch.object(uc_views.planner, "build_plan", return_value=_operator_plan()))
        self.enterContext(mock.patch.object(presentation, "recovery_payload_notice", return_value=None))
        self.job = UpdateJob.objects.create(
            initiated_by=self.admin, initiated_by_username="chief", installed_release_id="r0190", target_release_id="r0191",
            installed_commit="a" * 40, target_commit="b" * 40, state=UpdateJobState.RUNNING, plan_snapshot={}, plan_fingerprint="f" * 64, active_lock=1)

    def page(self, facts=None, abilities=ABLE, analyzer=None, **job_changes):
        if job_changes:
            UpdateJob.objects.filter(pk=self.job.pk).update(**job_changes)
        self.updater.get_job_status.return_value = {"job": {"job_id": str(self.job.id), "state": "running", **(facts or root())}}
        with mock.patch.object(uc_views, "_backend_readiness", return_value={**READY_BACKEND, "abilities": abilities, "analyzer": analyzer}):
            return self.client.get(reverse("updatecenter:dashboard")).content.decode()

    def test_waiting_can_be_cancelled_by_a_superuser_only(self):
        facts = root(milestones=["waiting_for_analyzer"], cancellable=True, analyzer_wait={"reason": "busy", "waited": 61, "limit": 4500})
        page = self.page(facts)
        self.assertIn("Waiting for analyzer", page)
        self.assertRegex(page, r'id="uc-job-cancel"[^>]*cancel/"\n')
        self.client.force_login(self.staff)
        self.assertNotIn('id="uc-job-cancel"', self.page(facts))
        url = reverse("updatecenter:cancel-update", args=[self.job.id])
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertEqual(self.client.post(reverse("updatecenter:recheck-analyzer-hold")).status_code, 403)
        self.assertFalse(self.client.get(reverse("updatecenter:job-status", args=[self.job.id])).json()["cancellable"])
        self.updater.cancel_update.assert_not_called()

    def test_cancel_and_its_answers(self):
        url = reverse("updatecenter:cancel-update", args=[self.job.id])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(url).status_code, 403)
        for effect, text in ((None, "was cancelled before anything was changed"), (BackendRejectedError("this update can no longer be cancelled"), "can no longer be cancelled"),
                             (BackendTransportError("x"), "may or may not have been cancelled")):
            self.updater.cancel_update.side_effect = effect
            self.client.post(url)
            self.assertIn(text, self.page())

    def test_status_answer(self):
        self.updater.get_job_log.return_value = "log"
        self.page(root(milestones=["waiting_for_analyzer"], cancellable=True, timings=[{"step": "waiting_for_analyzer", "seconds": 2.5}]))
        data = self.client.get(reverse("updatecenter:job-status", args=[self.job.id])).json()
        self.assertEqual((data["status"], data["cancellable"], data["timings"]), ("Waiting for analyzer", True, [{"step": "Hold the analyzer", "seconds": 2.5}]))

    def test_after_a_reload_the_finished_job_still_explains_itself(self):
        done = dict(state=UpdateJobState.SUCCEEDED, active_lock=None)
        page = self.page(root(analyzer={"phase": "attention", "detail": "isadoraair-analyze.path did not start again."},
                              timings=[{"step": "source_advanced", "seconds": 1.2}]), analyzer={"phase": "attention", "detail": "p"}, **done)
        for text in ("Needs Attention", "isadoraair-analyze.path did not start again.", "Install the code", "1.2 s", "Recheck"):
            self.assertIn(text, page)
        self.updater.get_job_status.side_effect = BackendTransportError("away")
        self.assertIn("Succeeded", self.page())

    def test_the_audit_row_remembers_attention(self):
        client = mock.Mock()
        client.get_job_status.return_value = {"job": {"job_id": str(self.job.id), "state": "succeeded", "current_step": "succeeded",
                                                      "analyzer": {"phase": "attention", "detail": "y did not start again."}}}
        client.get_job_log.return_value = "log"
        reconcile_job(self.job, client=client)
        self.job.refresh_from_db()
        self.assertEqual((self.job.state, self.job.progress_detail), ("succeeded", "Needs Attention: y did not start again."))

    def test_held_notice_and_recheck(self):
        held = {"phase": "held", "detail": "<b>may not belong together</b>"}
        page = self.page(analyzer=held, state=UpdateJobState.FAILED, active_lock=None)
        self.assertIn("Analyzer Held", page)
        self.assertNotIn("<b>may not", page)
        self.assertNotIn("Recheck", self.page(analyzer=held, abilities=("analyzer_hold",)))
        self.assertNotIn("uc-analyzer", self.page(analyzer={"phase": "resumed"}))
        for record, text in (({"state": "succeeded", "result_code": "ANALYZER_RESUMED"}, "no longer held"), ({"state": "running", "result_code": ""}, "check is running"),
                             ({"state": "succeeded", "result_code": "ANALYZER_HELD", "result_detail": "Not together"}, "changed nothing: Not together")):
            self.updater.recheck_analyzer_hold.return_value = record
            self.client.post(reverse("updatecenter:recheck-analyzer-hold"))
            self.assertIn(text, self.page())

    def test_an_older_updater_is_offered_nothing_and_asked_nothing_new(self):
        page = self.page(abilities=(), state=UpdateJobState.SUCCEEDED, active_lock=None)
        self.updater.get_job_status.assert_not_called()
        for text in ("Recheck", "Cancel update", "uc-analyzer", "Duration of each step"):
            self.assertNotIn(text, page)

    def test_stale_payload_is_shown(self):
        presentation.recovery_payload_notice.return_value = {"payload_generation": 16, "installed_generation": 17}
        self.assertIn("Backups are refused until it is refreshed", self.page())
