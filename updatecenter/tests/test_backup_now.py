"""Backups and updates exclude each other, however the two begin; and Run Backup Now on the page."""
import fcntl
from pathlib import Path
import tempfile
import threading
import uuid
from unittest import mock

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from isadoraair import backup_assurance
from updatecenter import presentation, views as uc_views
from updatecenter.backend_client import BackendRejectedError
from .test_held_work import NEW, OLD, DaemonTests, Killed, _Job, _Station
from .test_update_diagnostics import ABLE
from .test_views import READY_BACKEND, _operator_plan
from isadoraair_updater.analyzer import BACKUP
from isadoraair_updater.executor import ExecutionError
from isadoraair_updater.protocol import ProtocolError

SERVICE, TIMER = "isadoraair-backup.service", "isadoraair-backup.timer"
REPOSITORY = Path(__file__).resolve().parents[2]


class TimerTests(_Station, SimpleTestCase):
    def test_the_timer_is_stopped_before_the_hold_exists(self):
        """Fired into a held service, it would count this night's turn as done."""
        seen = {}
        stop = self.units.stop_held_unit
        self.units.stop_held_unit = lambda unit: (seen.setdefault(unit, (self.life.record()["phase"], (self.root / "state/backup.hold").exists())), stop(unit))
        self.hold()
        self.assertEqual(seen[TIMER], ("holding", False))
        self.assertTrue((self.root / "state/backup.hold").exists())

    def test_the_schedule_catches_up_by_itself(self):
        text = (REPOSITORY / "deploy/isadoraair-backup.timer").read_text()
        self.assertIn("\nPersistent=true\n", text)

    def test_cut_between_stopping_the_timer_and_holding(self):
        with mock.patch("isadoraair_updater.analyzer.write_durably", side_effect=self.only_the_record), self.assertRaises(Killed):
            self.hold()
        self.assertEqual(self.active(TIMER), "inactive")
        self.assertFalse((self.root / "state/backup.hold").exists())
        self.started_again().settle(self.facts(OLD))
        self.assertEqual(self.active(TIMER), "active")

    @staticmethod
    def only_the_record(path, text, mode, _real=__import__("isadoraair_updater.analyzer", fromlist=["x"]).write_durably):
        if path.name.endswith(".hold"):
            raise Killed
        _real(path, text, mode)

    def test_a_backup_in_progress_is_waited_for_whoever_began_it(self):
        self.hold()
        held = lambda work: bool(work.lock_name) and self.life.file_lock_held(work)
        self.assertIsNone(self.life.busy(held))
        self.units.states[SERVICE]["ActiveState"] = "activating"              # a oneshot service while it runs
        self.assertIs(self.life.busy(held), BACKUP)
        self.units.states[SERVICE]["ActiveState"] = "failed"
        with open(self.root / "state/backup.lock", "rb") as by_hand:
            fcntl.flock(by_hand, fcntl.LOCK_EX)
            self.assertIs(self.life.busy(held), BACKUP)
        self.assertIsNone(self.life.busy(held))
        self.assertNotIn(f"stop {SERVICE}", self.units.asked)


class RequestTests(_Job):
    daemon, ask = DaemonTests.daemon, DaemonTests.ask

    def setUp(self):
        super().setUp()
        self.store.fail(self.job, "X", "x", manual=False)

    def start(self, daemon):
        operation = self.ask(daemon, "START_BACKUP")["maintenance"]["operation_id"]
        worker = daemon._maintenance_worker
        if worker:
            worker.join(5)
        return self.store.load_maintenance(operation)["result_code"]

    def test_every_answer(self):
        daemon = self.daemon()
        self.assertEqual(self.ask(daemon, "PING")["backup"], "idle")
        self.assertEqual(self.start(daemon), "BACKUP_STARTED")
        self.assertEqual(self.ask(daemon, "PING")["backup"], "running")
        self.assertEqual(self.start(daemon), "BACKUP_ALREADY_RUNNING")
        self.units.states[SERVICE]["ActiveState"] = "failed"
        self.executor.lifecycle.make_locks()
        with open(self.executor.lifecycle.state_root / "backup.lock", "rb") as by_hand:
            fcntl.flock(by_hand, fcntl.LOCK_EX)
            self.assertEqual(self.start(daemon), "BACKUP_ALREADY_RUNNING")
        self.executor.lifecycle.hold(job_id=self.job, installed=OLD, target=NEW)
        self.assertEqual(self.start(daemon), "BACKUP_HELD")
        self.executor._installed_facts = lambda: (NEW, True)
        self.executor.settle_held_work()
        self.units.states[SERVICE]["LoadState"] = "not-found"
        self.assertEqual(self.start(daemon), "BACKUP_UNAVAILABLE")
        self.assertEqual(self.ask(daemon, "PING")["backup"], "unavailable")
        self.assertEqual(self.units.asked.count("start-backup"), 1)

    def test_not_during_an_update(self):
        daemon = self.daemon()
        self.store.accept(str(uuid.uuid4()), "r0003", self.plan.fingerprint)
        self.assertEqual(self.start(daemon), "UPDATE_ACTIVE")
        self.assertNotIn("start-backup", self.units.asked)

    def test_a_backup_and_an_update_asked_for_together(self):
        """Either the backup is seen by the update's wait, or the update is seen by the backup's request."""
        for _ in range(40):
            self.units.states[SERVICE]["ActiveState"] = "inactive"
            daemon, job, answers = self.daemon(), str(uuid.uuid4()), {}
            daemon._ensure_worker = lambda job_id: None
            daemon.config = mock.Mock(update_execution_enabled=True)
            barrier = threading.Barrier(2)

            def update():
                barrier.wait()
                self.ask(daemon, "START_UPDATE", job_id=job, requested_target_release_id="r0003", expected_plan_fingerprint=self.plan.fingerprint)

            def backup():
                barrier.wait()
                answers["backup"] = daemon._start_backup()[0]
            threads = [threading.Thread(target=update), threading.Thread(target=backup)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            busy = self.executor.lifecycle.busy(lambda work: False)
            self.assertEqual(answers["backup"], "BACKUP_STARTED" if busy else "UPDATE_ACTIVE")
            self.store.fail(job, "X", "x", manual=False)

    def test_not_while_the_lock_cannot_be_relied_on(self):
        daemon = self.daemon()
        self.assertIn("start_backup", self.ask(daemon, "PING")["abilities"])
        lock = self.executor.lifecycle.state_root / BACKUP.lock_name
        lock.unlink()
        lock.symlink_to("/dev/null")
        answer = self.ask(daemon, "PING")
        self.assertNotIn("start_backup", answer["abilities"])
        self.assertEqual((answer["backup"], answer["analyzer"]["phase"]), ("unknown", "unknown"))
        self.assertIn("backup.lock cannot be opened", answer["analyzer"]["detail"])
        self.start(daemon)
        self.assertNotIn("start-backup", self.units.asked)
        with self.assertRaises(ExecutionError) as caught:
            self.wait()                                                       # and no update either
        self.assertEqual((caught.exception.classification, caught.exception.manual), ("HOLD_NOT_ESTABLISHED", False))
        self.assertNotIn("changes_started", self.store.load(self.job)["milestones"])
        lock.unlink()
        self.assertIn("start_backup", self.ask(daemon, "PING")["abilities"])

    def test_not_with_a_stale_recovery_payload(self):
        daemon, life = self.daemon(), self.executor.lifecycle
        life.identity, life.payload = (17, "7" * 64), life.state_root / "manifest.json"
        life.payload.write_text('{"active": {"generation": 16, "descriptor_sha256": "%s"}}' % ("6" * 64))
        life.hold(job_id=self.job, installed=OLD, target=NEW)
        self.executor._installed_facts = lambda: (NEW, True)
        self.assertEqual(self.executor.settle_held_work()["phase"], "attention")
        self.assertEqual(self.start(daemon), "BACKUP_NEEDS_PAYLOAD")
        self.assertTrue(self.ask(daemon, "PING")["analyzer"]["waits_for_payload"])
        daemon._follow_payload()
        self.assertEqual(self.units.states[TIMER]["ActiveState"], "inactive")
        life.payload.write_text('{"active": {"generation": 17, "descriptor_sha256": "%s"}}' % ("7" * 64))
        daemon._follow_payload()                                              # not before a minute has passed
        self.assertEqual(self.units.states[TIMER]["ActiveState"], "inactive")
        self.assertEqual(self.start(daemon), "BACKUP_STARTED")
        self.assertEqual((self.units.states[TIMER]["ActiveState"], life.status()["phase"]), ("active", "resumed"))

    def test_not_while_nothing_can_be_said_about_the_payload(self):
        """Neither the look once a minute, nor a request, nor an operator's recheck lets a waiting backup go."""
        life = self.executor.lifecycle
        life.identity, life.payload = (17, "7" * 64), life.state_root / "manifest.json"
        life.payload.write_text('{"active": {"generation": 16, "descriptor_sha256": "%s"}}' % ("6" * 64))
        life.hold(job_id=self.job, installed=OLD, target=NEW)
        self.executor._installed_facts = lambda: (NEW, True)
        self.executor.settle_held_work()

        def look(daemon):
            daemon._next_payload_look = 0.0
            daemon._follow_payload()
            for thread in threading.enumerate():
                if thread.name == "recovery-payload":
                    thread.join(5)
        for name, damage in (("missing", life.payload.unlink), ("cut short", lambda: life.payload.write_text('{"active": {"gen'))):
            with self.subTest(name):
                damage()
                daemon = self.daemon()
                look(daemon)
                self.assertEqual(self.start(daemon), "BACKUP_NEEDS_PAYLOAD")
                self.assertEqual(daemon._recheck_held_work()[0], "ANALYZER_ATTENTION")
                self.assertTrue(self.ask(daemon, "PING")["analyzer"]["waits_for_payload"])
                self.assertEqual(self.units.states[TIMER]["ActiveState"], "inactive")
                self.assertTrue((life.state_root / "backup.hold").exists())
                self.assertNotIn("start-backup", self.units.asked)
        life.payload.write_text('{"active": {"generation": 17, "descriptor_sha256": "%s"}}' % ("7" * 64))
        look(daemon)
        self.assertEqual((self.units.states[TIMER]["ActiveState"], life.status()["phase"]), ("active", "resumed"))
        self.assertEqual(self.start(daemon), "BACKUP_STARTED")

    def test_a_station_whose_backups_do_not_wait(self):
        """Without a wait nothing changes: the backup is tried, and its own validation decides about the payload."""
        life = self.executor.lifecycle
        life.identity, life.payload = (17, "7" * 64), life.state_root / "manifest.json"
        self.assertEqual(self.start(self.daemon()), "BACKUP_STARTED")

    def test_the_updater_notices_the_new_payload_by_itself(self):
        daemon, life = self.daemon(), self.executor.lifecycle
        with mock.patch.object(life, "payload_has_come", return_value=True), mock.patch.object(daemon, "_recheck_held_work") as recheck:
            daemon._follow_payload()
            for thread in threading.enumerate():
                if thread.name == "recovery-payload":
                    thread.join(5)
            daemon._follow_payload()
        recheck.assert_called_once_with()

    def test_the_action_carries_nothing(self):
        with self.assertRaises(ProtocolError):
            self.ask(self.daemon(), "START_BACKUP", service="x.service")
        with self.assertRaises(ProtocolError):
            self.ask(self.daemon(), "START_BACKUP", version=3)


class WaitForBackupTests(_Job):
    def test_an_update_waits_for_the_backup_and_says_so(self):
        self.units.states[SERVICE]["ActiveState"] = "activating"
        seen = []

        def sleep(seconds):
            seen.append(self.store.load(self.job)["analyzer_wait"])
            self.sleep(seconds)
            if self.now > 1050:
                self.units.states[SERVICE]["ActiveState"] = "inactive"
        self.executor._sleep = sleep
        self.wait()
        self.assertEqual((seen[0]["work"], seen[0]["reason"]), ("backup", "a backup is running"))
        self.assertIn("changes_started", self.store.load(self.job)["milestones"])

    def test_a_backup_that_does_not_end(self):
        self.units.states[SERVICE]["ActiveState"] = "activating"
        with self.assertRaises(ExecutionError) as caught:
            self.wait()
        self.assertEqual(caught.exception.classification, "BACKUP_BUSY")
        self.assertNotIn(f"stop {SERVICE}", self.units.asked)


@override_settings(SECURE_SSL_REDIRECT=False)
class PageTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("chief", password="x")
        self.staff = User.objects.create_user("desk", password="x", is_staff=True)
        self.client.force_login(self.admin)
        self.updater = self.enterContext(mock.patch.object(uc_views, "UpdaterClient")).return_value
        self.enterContext(mock.patch.object(uc_views.planner, "build_plan", return_value=_operator_plan()))
        self.enterContext(mock.patch.object(presentation, "recovery_payload_notice", return_value=None))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(mock.patch.dict("os.environ", {"BACKUP_ASSURANCE_STATE_DIR": folder.name}))
        self.folder = Path(folder.name)

    def page(self, backup="idle", abilities=(*ABLE, "start_backup"), phase="none", **analyzer):
        readiness = {**READY_BACKEND, "abilities": abilities, "analyzer": {"phase": phase, **analyzer}, "backup": backup}
        with mock.patch.object(uc_views, "_backend_readiness", return_value=readiness):
            return self.client.get(reverse("updatecenter:dashboard")).content.decode()

    def backed_up(self, name="isadoraair-backup-1.tar.gz"):
        backup_assurance.record_success(
            remote_filename=name, archive_bytes=5 * 1024 * 1024, archive_sha256="a" * 64, backup_script_version="1", archive_format_version="3",
            recovery_class="self_contained_v3", retention_days=30, git_state={"sha": "b" * 40, "branch": "main", "detached": False, "dirty": False},
            product_contract_sha256=None, validations={key: True for key in backup_assurance._SUCCESS_VALIDATION_KEYS})

    def test_upload_is_not_verification(self):
        page = self.page()
        self.assertIn("None recorded", page)
        self.backed_up()
        page = self.page()
        self.assertIn("5.0", page)
        self.assertIn("Uploaded — isadoraair-backup-1.tar.gz", page)
        self.assertRegex(page, r"verified independently</span><span class=\"v\">Not yet")
        check = dict(expected_sha256="a" * 64, observed_sha256="a" * 64, backup_git_sha="b" * 40, inspector_result="pass",
                     pg_restore_catalog_result="pass", main_ancestry_result="pass")
        backup_assurance.record_roundtrip_success(remote_filename="isadoraair-backup-1.tar.gz", **check)
        self.assertIn("(the latest backup)", self.page())
        self.backed_up("isadoraair-backup-2.tar.gz")
        self.assertIn("(an earlier backup: isadoraair-backup-1.tar.gz)", self.page())

    def test_an_attempt_that_was_cut_short_and_a_damaged_record(self):
        backup_assurance.record_attempt_start("dump")
        self.assertIn("interrupted at dump", self.page())
        self.assertIn("running at dump", self.page(backup="running"))
        (self.folder / "last-success.json").write_text("{")
        self.assertIn("A backup record cannot be read.", self.page())

    def test_the_panels_own_address(self):
        url = reverse("updatecenter:backup-status")

        def ask(backup="idle", **more):
            readiness = {**READY_BACKEND, "abilities": (*ABLE, "start_backup"), "analyzer": {"phase": "none"}, "backup": backup, **more}
            with mock.patch.object(uc_views, "_backend_readiness", return_value=readiness):
                return self.client.get(url).json()
        self.backed_up()
        running, idle = ask("running"), ask()
        self.assertEqual((running["running"], running["can_start"], idle["running"], idle["can_start"]), (True, False, False, True))
        self.assertIn("Running", running["html"])
        self.assertIn("isadoraair-backup-1.tar.gz", idle["html"])
        self.assertIn(idle["html"].strip()[:60], self.page())                 # the same rows as the page itself
        self.assertFalse(ask(analyzer={"phase": "attention", "waits_for_payload": True})["can_start"])
        self.assertEqual(ask(abilities=()), {"running": False, "can_start": False, "html": None})
        self.assertEqual(self.client.post(url).status_code, 405)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.logout()
        self.assertNotEqual(self.client.get(url).status_code, 200)
        self.updater.start_backup.assert_not_called()

    def test_the_button(self):
        ready, disabled = 'type="submit">Run Backup Now', 'type="submit" disabled>Run Backup Now'
        self.assertIn(ready, self.page())
        self.assertIn(ready, self.page(phase="attention"))
        for page in (self.page(backup="running"), self.page(backup="unknown"), self.page(phase="held")):
            self.assertIn(disabled, page)
        with mock.patch.object(presentation, "recovery_payload_notice", return_value={"payload_generation": 16, "installed_generation": 17}):
            self.assertIn(disabled, self.page(phase="attention"))
        waits = self.page(phase="attention", waits_for_payload=True, detail="At the last check it was missing or could not be read.")
        self.assertIn(disabled, waits)                                        # though the page itself sees nothing wrong
        for text in ("Backups wait for the recovery payload", "missing or could not be read"):
            self.assertIn(text, waits)
        for page in (self.page(backup="unavailable"), self.page(abilities=ABLE)):
            self.assertNotIn("uc-backup", page)
        self.client.force_login(self.staff)
        self.assertNotIn("Run Backup Now", self.page())
        self.assertEqual(self.client.post(reverse("updatecenter:start-backup")).status_code, 403)
        self.updater.start_backup.assert_not_called()

    def test_the_answers(self):
        url = reverse("updatecenter:start-backup")
        self.assertEqual(self.client.get(url).status_code, 405)
        for code, text in (("BACKUP_STARTED", "was started"), ("UPDATE_ACTIVE", "An update is running"), ("BACKUP_ALREADY_RUNNING", "already running")):
            self.updater.start_backup.return_value = {"state": "succeeded", "result_code": code, "operation_id": "x"}
            with self.assertLogs("updatecenter.views", "INFO") as log:
                self.client.post(url)
            self.assertIn(f"backup requested by chief: {code}", log.output[0])
            self.assertIn(text, self.page())
        self.updater.start_backup.side_effect = BackendRejectedError("another operator maintenance action is active")
        self.client.post(url)
        self.assertIn("could not be started: another operator", self.page())
