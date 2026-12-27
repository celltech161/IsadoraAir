"""Holding the analyzer during an update: order, waiting, cancelling, coming back, and every place it can be cut short."""
import json
from pathlib import Path
import tempfile
import threading
import uuid
from unittest import mock

from django.test import SimpleTestCase

from .phase_b_helpers import HeldUnits, config_dict, idle_analyzer
from .test_phase_b_executor import trusted_plan
from isadoraair_updater import analyzer, daemon as daemon_module, executor as executor_module
from isadoraair_updater.analyzer import DROP_IN, HELD_WORK, Lifecycle, LifecycleError, belongs_together
from isadoraair_updater.config import validate_config_dict
from isadoraair_updater.executor import ExecutionError, Executor
from isadoraair_updater.jobs import MILESTONE_CHANGES_STARTED, Cancelled, JobError, JobStore
from isadoraair_updater.process import CommandRunner
from isadoraair_updater.protocol import ProtocolError, decode_request
from isadoraair_updater.supervisor_client import SupervisorTransportError
from isadoraair_updater.systemd import SystemdError, SystemdManager

OLD, NEW, OTHER = "a" * 40, "b" * 40, "c" * 40
PATH, TIMER, SERVICE = "isadoraair-analyze.path", "isadoraair-analyze.timer", "isadoraair-analyze.service"


class Killed(BaseException):
    """The process ends here. Not an Exception, so nothing in the code can catch it."""


class _Station:
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.units = HeldUnits()
        (self.root / "state").mkdir()
        (self.root / "units").mkdir()
        self.life = self.started_again()

    def started_again(self):
        return Lifecycle(self.root / "state", self.root / "units", self.units)

    def hold(self, life=None, job="job-1", installed=OLD, target=NEW):
        (life or self.life).hold(job_id=job, installed=installed, target=target)

    @property
    def hold_file(self):
        return self.root / "state" / analyzer.HOLD.name

    def active(self, unit):
        return self.units.states[unit]["ActiveState"]

    @staticmethod
    def facts(head, clean=True):
        return lambda: (head, clean)


class HoldTests(_Station, SimpleTestCase):
    def test_order_record_then_hold_then_stop(self):
        seen = []
        stop = self.units.stop_held_unit
        self.units.stop_held_unit = lambda unit: unit == TIMER and seen.append((self.life.record()["phase"], self.hold_file.exists())) or stop(unit)
        self.hold()
        self.assertEqual(seen, [("holding", True)])
        self.assertNotIn(f"stop {SERVICE}", self.units.asked)                 # the work itself is never stopped

    def test_drop_ins_only_on_installed_units_and_reload_only_when_needed(self):
        self.units.states[PATH]["LoadState"] = "not-found"
        other = self.root / "units" / f"{TIMER}.d" / "20-fallback.conf"
        other.parent.mkdir()
        other.write_text("[Timer]\nOnBootSec=2min\n")
        self.hold()
        self.assertFalse((self.root / "units" / f"{PATH}.d").exists())
        for unit in (TIMER, SERVICE):
            self.assertIn(f"ConditionPathExists=!{self.hold_file}\n", (self.root / "units" / f"{unit}.d" / DROP_IN).read_text())
        self.assertEqual(other.read_text(), "[Timer]\nOnBootSec=2min\n")
        self.assertEqual(self.units.asked.count("daemon-reload"), 1)
        self.hold()
        self.assertEqual(self.units.asked.count("daemon-reload"), 1)
        self.units.states[TIMER]["NeedDaemonReload"] = "yes"                  # written, then cut short before the reload
        self.hold()
        self.assertEqual(self.units.asked.count("daemon-reload"), 2)

    def test_a_planted_drop_in_is_replaced_not_followed(self):
        folder = self.root / "units" / f"{SERVICE}.d"
        folder.mkdir()
        victim = self.root / "victim"
        victim.write_text("untouched")
        (folder / DROP_IN).symlink_to(victim)
        self.hold()
        self.assertEqual(victim.read_text(), "untouched")
        self.assertFalse((folder / DROP_IN).is_symlink())

    def test_an_unusable_record_is_never_replaced_silently(self):
        for text in ("{", "[]", '{"schema_version": 2, "phase": "quiet", "found": {}}', '{"schema_version": 1, "phase": "x", "found": {}}'):
            self.life.record_path.write_text(text)
            self.life.record_path.chmod(0o600)
            with self.subTest(text), self.assertRaises(LifecycleError):
                self.hold()
            self.assertEqual(self.life.status()["phase"], "unknown")
        self.life.record_path.write_text('{"schema_version": 1, "phase": "resumed", "found": {}}')
        self.life.record_path.chmod(0o666)
        with self.assertRaisesMessage(LifecycleError, "not protected"):
            self.hold()

    def test_only_compiled_units_can_be_asked_for(self):
        manager = SystemdManager(mock.Mock(), mock.Mock())
        for call, unit in ((manager.unit_state, "ssh.service"), (manager.stop_held_unit, "ssh.service"),
                           (manager.start_held_unit, "isadoraair-engine.service"), (manager.stop_held_unit, SERVICE)):
            with self.subTest(unit), self.assertRaises(SystemdError):
                call(unit)
        manager.runner.run.assert_not_called()


class ComingBackTests(_Station, SimpleTestCase):
    def test_the_decision_table(self):
        migrated = {"installed": OLD, "target": NEW, "migrating": NEW}
        plain = {"installed": OLD, "target": NEW, "migrating": None}
        for name, record, facts, expected in (
            ("nothing applied", plain, dict(head=OLD, clean=True), True),
            ("source at the target", plain, dict(head=NEW, clean=True), True),
            ("migrated and advanced", migrated, dict(head=NEW, clean=True), True),
            ("migrations begun, old source looks clean", migrated, dict(head=OLD, clean=True), False),
            ("another commit", plain, dict(head=OTHER, clean=True), False),
            ("pending migrations or changed files", plain, dict(head=NEW, clean=False), False),
            ("schema unreadable", plain, dict(head=NEW, clean=None), False),
            ("commit unreadable", plain, dict(head=None, clean=None), False),
            ("a later release proved by its own postflight", migrated, dict(head=OTHER, clean=True, verified=OTHER), True),
            ("proved, but no longer clean", migrated, dict(head=OTHER, clean=False, verified=OTHER), False),
        ):
            with self.subTest(name):
                self.assertIs(belongs_together(record, **{"verified": None, **facts}), expected)

    def test_everything_as_it_was(self):
        self.hold()
        self.life.quiet()
        self.assertEqual(self.life.settle(self.facts(NEW))["phase"], "resumed")
        self.assertFalse(self.hold_file.exists())
        self.assertEqual((self.active(PATH), self.active(TIMER)), ("active", "active"))
        self.assertNotIn(f"start {SERVICE}", self.units.asked)
        self.assertEqual(self.life.settle(self.facts(NEW)), {"phase": "none", "detail": ""})

    def test_stopped_disabled_and_missing_units(self):
        self.units.states[PATH]["ActiveState"] = "inactive"                   # stopped by the operator before the update
        self.hold()
        self.units.states[TIMER]["UnitFileState"] = "disabled"                # switched off during it
        outcome = self.life.settle(self.facts(NEW))
        self.assertEqual(outcome["phase"], "resumed")
        self.assertIn(f"{PATH} was already stopped before this update", outcome["detail"])
        self.assertIn(f"{TIMER} was switched off during the update", outcome["detail"])
        self.assertFalse([asked for asked in self.units.asked if asked.startswith("start isadoraair-analyze")])

    def test_a_unit_that_does_not_start_needs_attention_and_is_tried_again(self):
        self.hold()
        start = self.units.start_held_unit
        self.units.start_held_unit = mock.Mock(side_effect=SystemdError("no"))
        outcome = self.life.settle(self.facts(NEW))
        self.assertEqual(outcome["phase"], "attention")
        self.assertIn(f"{PATH} did not start again", outcome["detail"])
        self.assertFalse(self.hold_file.exists())
        self.units.start_held_unit = start
        self.assertEqual(self.started_again().settle(self.facts(NEW))["phase"], "resumed")
        self.assertEqual(self.active(PATH), "active")

    def test_the_first_state_survives_several_attempts(self):
        self.hold(job="job-1")
        self.life.migrating(NEW)
        self.assertEqual(self.life.settle(self.facts(OLD))["phase"], "held")
        for job in ("job-2", "job-3"):
            life = self.started_again()
            self.hold(life, job=job)
            self.assertEqual(life.settle(self.facts(OLD))["phase"], "held")   # a job that failed early changes nothing
            self.assertTrue(self.hold_file.exists())
        life = self.started_again()
        self.hold(life, job="job-4", target=OTHER)
        self.assertEqual(life.settle(self.facts(OLD))["phase"], "held")       # still ahead of the code
        self.hold(life, job="job-5", target=OTHER)
        self.assertEqual(life.settle(self.facts(OTHER), verified=OTHER)["phase"], "resumed")
        self.assertEqual((self.active(PATH), self.active(TIMER)), ("active", "active"))

    def test_a_removed_hold_is_put_back_while_the_answer_is_no(self):
        self.hold()
        self.life.migrating(NEW)
        self.hold_file.unlink()
        with self.assertRaises(LifecycleError):
            self.life.quiet()
        self.life.settle(self.facts(OLD))
        self.assertTrue(self.hold_file.exists())


class InterruptionTests(_Station, SimpleTestCase):
    """Killed before and after every durable step and every systemd call, then started again."""

    def cut(self, at):
        """Count the steps; end the process at step ``at``."""
        steps = [0]

        def step(real):
            def call(*args, **kwargs):
                steps[0] += 1
                if steps[0] == at:
                    raise Killed
                result = real(*args, **kwargs)
                steps[0] += 1
                if steps[0] == at:
                    raise Killed
                return result
            return call
        patches = [mock.patch.object(analyzer, "write_durably", step(analyzer.write_durably)),
                   mock.patch.object(analyzer, "sync_folder", step(analyzer.sync_folder)),
                   mock.patch.object(Path, "unlink", step(Path.unlink)),
                   *(mock.patch.object(self.units, name, step(getattr(self.units, name)))
                     for name in ("stop_held_unit", "start_held_unit", "daemon_reload"))]
        return steps, patches

    def test_every_step(self):
        for before_migration in (False, True):
            at = 0
            while True:
                at += 1
                self.setUp()
                steps, patches = self.cut(at)
                killed, facts = False, self.facts(OLD)
                for patch in patches:
                    patch.start()
                try:
                    self.hold()
                    self.life.quiet()
                    if before_migration:
                        self.life.migrating(NEW)
                    facts = self.facts(NEW)
                    self.life.settle(facts, verified=NEW)
                except Killed:
                    killed = True
                finally:
                    for patch in reversed(patches):
                        patch.stop()
                with self.subTest(at=at, migration=before_migration):
                    record = self.life.record()
                    if self.hold_file.exists():
                        self.assertIsNotNone(record)                          # never a hold that nobody remembers
                    if self.active(PATH) == "inactive" or self.active(TIMER) == "inactive":
                        self.assertNotEqual(record["phase"], "resumed")       # never forgotten while stopped
                    # The machine reboots: held units do not start, the others do.
                    if self.hold_file.exists():
                        for unit in (PATH, TIMER, "isadoraair-backup.timer"):
                            self.units.states[unit]["ActiveState"] = "inactive"
                    again = self.started_again()
                    again.settle(facts)
                    if record and record.get("migrating") and facts()[0] == OLD:
                        self.assertTrue(self.hold_file.exists())
                        self.hold(again, job="job-2")
                        again.settle(self.facts(NEW), verified=NEW)
                    self.assertFalse(self.hold_file.exists())
                    self.assertEqual((self.active(PATH), self.active(TIMER)), ("active", "active"))
                    self.assertEqual(self.active("isadoraair-backup.timer"), "active")
                    self.assertFalse(list((self.root / "state").glob("*.hold")))
                if not killed:
                    break
            self.assertGreater(at, 20)

    def test_no_half_written_file(self):
        target = self.root / "state" / "x"
        analyzer.write_durably(target, "old", 0o600)
        with mock.patch.object(analyzer.os, "replace", side_effect=Killed), self.assertRaises(Killed):
            analyzer.write_durably(target, "new", 0o600)
        self.assertEqual(target.read_text(), "old")
        analyzer.write_durably(target, "new", 0o600)                          # what was left behind is no obstacle
        self.assertEqual(target.read_text(), "new")


class _Job(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.config = validate_config_dict(config_dict(root, str(root / "upstream.git")), allow_local_repository=True)
        self.store = JobStore(self.config.jobs_root, self.config.logs_root, acquire_daemon_lock=False)
        self.addCleanup(self.store.close)
        self.job, self.plan = str(uuid.uuid4()), trusted_plan()
        self.store.accept(self.job, "r0003", self.plan.fingerprint)
        self.executor = Executor(self.config, self.store, CommandRunner())
        self.units = self.executor.systemd = idle_analyzer(self.executor)
        self.now = 1000.0
        self.executor._clock = self.executor._wall_clock = lambda: self.now
        self.executor._sleep = self.sleep

    def sleep(self, seconds):
        self.now += seconds

    def wait(self):
        self.executor._wait_until_quiet(self.job, self.plan)

    def work_until(self, moment):
        self.executor.lifecycle.busy = lambda held: HELD_WORK[0] if self.now < moment else None


class WaitingTests(_Job):
    def test_idle_costs_nothing(self):
        self.wait()
        state = self.store.load(self.job)
        self.assertEqual(self.now, 1000.0)
        self.assertEqual(state["milestones"], ["waiting_for_analyzer", "analyzer_quiet", MILESTONE_CHANGES_STARTED])
        self.assertTrue(state["analyzer_wait"]["over"])

    def test_the_wait_is_visible_and_ends_by_itself(self):
        self.work_until(1100)
        shown = []
        self.executor._sleep = lambda s: (shown.append(self.store.load(self.job)["analyzer_wait"]), self.sleep(s))
        self.wait()
        self.assertEqual(shown[0]["limit"], 4500)
        self.assertIn("finishing its current operation", shown[0]["reason"])
        self.assertGreaterEqual(shown[-1]["waited"], 85)
        self.assertNotIn(f"stop {SERVICE}", self.units.asked)

    def test_a_manual_worker_is_waited_for(self):
        answers = iter([True, True, False])
        self.executor._work_lock_held = lambda work: work is HELD_WORK[0] and next(answers)
        self.wait()
        self.assertEqual(self.now, 1004.0)

    def test_the_limit_is_one_for_the_whole_job(self):
        self.work_until(float("inf"))
        self.executor._sleep = lambda s: (_ for _ in ()).throw(Killed) if self.now >= 3000 else self.sleep(s)
        with self.assertRaises(Killed):
            self.wait()
        # The machine was off for a while, and its steady clock began again.
        self.now += 1000
        self.executor._clock = lambda: self.now - 3900
        self.executor._sleep = self.sleep
        with self.assertRaises(ExecutionError) as caught:
            self.wait()
        self.assertEqual((caught.exception.classification, caught.exception.manual), ("ANALYZER_BUSY", False))
        self.assertLess(self.now, 1000 + 4500 + 5)
        with self.assertRaises(ExecutionError):                               # and no further allowance
            before = self.now
            self.wait()
        self.assertEqual(self.now, before)
        self.assertNotIn(MILESTONE_CHANGES_STARTED, self.store.load(self.job)["milestones"])

    def test_a_wall_clock_set_back_does_not_lengthen_the_wait(self):
        self.work_until(float("inf"))
        steady = [0.0]
        self.executor._clock, self.executor._wall_clock = lambda: steady[0], lambda: 1000 - steady[0]
        self.executor._sleep = lambda s: steady.__setitem__(0, steady[0] + s)
        with self.assertRaises(ExecutionError):
            self.wait()
        self.assertLess(steady[0], 4505)

    def test_a_database_that_never_answers_ends_the_job(self):
        self.executor._work_lock_held = mock.Mock(side_effect=ExecutionError("MIGRATION_OBSERVATION_FAILED", "x"))
        with self.assertRaises(ExecutionError):
            self.wait()
        self.assertLess(self.now, 1060)

    def test_the_lock_question(self):
        executor = Executor(self.config, self.store, CommandRunner())
        with mock.patch.object(executor, "_psql_lines", return_value=["0"]) as asked:
            self.assertFalse(executor._work_lock_held(HELD_WORK[0]))
            self.assertIn("classid = 1095650394 AND objid = 1", asked.call_args.args[0])
            self.assertNotIn("pg_try_advisory", asked.call_args.args[0])
            for answer in (["1"], [], ["x"]):
                asked.return_value = answer
                self.assertTrue(executor._work_lock_held(HELD_WORK[0]))


class CancelTests(_Job):
    def test_only_while_waiting(self):
        with self.assertRaisesMessage(JobError, "cannot be cancelled now"):
            self.store.cancel(self.job)
        self.store.milestone(self.job, "waiting_for_analyzer")
        self.assertEqual(self.store.cancel(self.job)[1], True)
        self.assertEqual(self.store.cancel(self.job)[1], False)               # asked twice, answered once
        with self.assertRaises(Cancelled):
            self.store.begin_changes(self.job)

    def test_too_late(self):
        self.wait()
        with self.assertRaisesMessage(JobError, "can no longer be cancelled"):
            self.store.cancel(self.job)

    def test_an_accepted_cancellation_survives_a_restart(self):
        self.store.milestone(self.job, "waiting_for_analyzer")
        self.store.cancel(self.job)
        self.executor.store = JobStore(self.config.jobs_root, self.config.logs_root, acquire_daemon_lock=False)
        with self.assertRaises(Cancelled):
            self.wait()

    def test_cancelled_or_changed_never_both(self):
        """Two threads, many times: exactly one of them wins."""
        won = {"cancel": 0, "change": 0}
        for _ in range(150):
            job = str(uuid.uuid4())
            state = {**self.store.load(self.job), "job_id": job, "milestones": ["waiting_for_analyzer"]}
            self.store._atomic_write(self.store._state_path(job), state)
            barrier, results = threading.Barrier(2), {}

            def run(name, call, refusal):
                barrier.wait()
                try:
                    call(job)
                    results[name] = True
                except refusal:
                    results[name] = False
            threads = [threading.Thread(target=run, args=("cancel", self.store.cancel, JobError)),
                       threading.Thread(target=run, args=("change", self.store.begin_changes, Cancelled))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(sorted(results.values()), [False, True])
            state = self.store.load(job)
            self.assertEqual(MILESTONE_CHANGES_STARTED in state["milestones"], results["change"])
            self.assertEqual(bool(state["cancel_requested"]), results["cancel"])
            won["cancel" if results["cancel"] else "change"] += 1
            self.store._state_path(job).unlink()
        self.assertEqual(sum(won.values()), 150)

    def test_a_cancelled_job_changes_nothing_and_brings_the_analyzer_back(self):
        self.work_until(float("inf"))
        self.executor._sleep = lambda s: self.store.cancel(self.job)
        self.executor._installed_facts = lambda: (OLD, True)
        with mock.patch.object(self.executor, "_live_identity", return_value={"head": OLD}), \
                mock.patch.object(self.executor.repository, "fetch", return_value=OTHER), \
                mock.patch.object(executor_module, "derive_plan", return_value=self.plan), \
                mock.patch.object(executor_module, "manual_blockers", return_value=()), \
                mock.patch.object(executor_module, "materialize") as staged, \
                mock.patch.object(executor_module, "create_checkpoint") as checkpoint, \
                mock.patch.object(self.executor, "_advance_source") as advance:
            state = self.executor.execute(self.job)
        for call in (staged, checkpoint, advance):
            call.assert_not_called()
        self.assertEqual((state["state"], state["failure_classification"]), ("failed", "CANCELLED_BEFORE_CHANGES"))
        self.assertEqual(self.store.load(self.job)["analyzer"]["phase"], "resumed")
        self.assertEqual(self.units.states[PATH]["ActiveState"], "active")


class _Supervisor:
    answers, confirmed = [], []

    def __init__(self, _socket):
        pass

    def get_runtime_state(self):
        answer = type(self).answers.pop(0) if len(type(self).answers) > 1 else type(self).answers[0]
        if isinstance(answer, Exception):
            raise answer
        generation, in_flight = answer
        return {"active_slot": "A", "active_generation": generation, "active_descriptor_sha256": str(generation % 10) * 64,
                "activation_in_flight": in_flight}

    def confirm_runtime_acceptance(self, **facts):
        type(self).confirmed.append(facts)


class AuthorityTests(_Job):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(executor_module, "SupervisorClient", _Supervisor))
        self.executor.config = mock.Mock(wraps=self.config, phase_d_supervisor_activation_socket=Path("/x"))
        self.executor.runtime_identity = (17, "7" * 64)
        _Supervisor.confirmed = []

    def test_confirmed(self):
        for answers in ([(17, False)], [SupervisorTransportError("away"), (16, True), (17, False)]):
            _Supervisor.answers = list(answers)
            self.executor._confirm_runtime_active(self.job)

    def test_no_hold_without_the_supervisors_word(self):
        for answers in ([(16, False)], [(17, True)], [(16, True)], [SupervisorTransportError("away")]):
            _Supervisor.answers = answers
            with self.subTest(answers), self.assertRaises(ExecutionError) as caught:
                self.executor._confirm_runtime_active(self.job)
            self.assertEqual(caught.exception.classification, "RUNTIME_AUTHORITY_UNCONFIRMED")
        self.executor.runtime_identity = None
        with self.assertRaises(ExecutionError):
            self.executor._confirm_runtime_active(self.job)
        self.assertIsNone(self.executor.lifecycle.record())

    def test_an_abandoned_handoff_ends_and_one_in_flight_is_left_alone(self):
        self.store.milestone(self.job, "runtime_activation_requested")
        self.executor.config.staging_root = self.config.staging_root
        plan = mock.Mock(wraps=self.plan, fingerprint=self.plan.fingerprint)
        for answer, expected in ((SupervisorTransportError("away"), "running"), ((17, True), "running"),
                                 ((16, False), "running"), ((17, False), "failed")):
            _Supervisor.answers = [answer]
            with self.subTest(answer), mock.patch.object(self.executor, "_live_identity", return_value={"head": OLD}), \
                    mock.patch.object(self.executor.repository, "fetch", return_value=OTHER), \
                    mock.patch.object(executor_module, "derive_plan", return_value=plan), \
                    mock.patch.object(executor_module, "dataclass_to_dict", return_value={}), \
                    mock.patch.object(executor_module, "manual_blockers", return_value=()), \
                    mock.patch.object(executor_module, "handoff_required", return_value=True), \
                    mock.patch.object(self.executor, "_enter_mutation_phase") as changes:
                state = self.executor.execute(self.job)
                changes.assert_not_called()
                self.assertEqual(state["state"], expected)
        self.assertEqual(state["failure_classification"], "RUNTIME_HANDOFF_ABANDONED")
        self.assertIsNone(self.executor.lifecycle.record())
        self.assertEqual(_Supervisor.confirmed, [])

    def test_a_lost_acceptance_is_repeated_only_by_its_own_candidate(self):
        record = {"generation": 17, "descriptor_sha256": "7" * 64, "candidate_slot": "B"}
        self.store.update(self.job, protected_runtime_candidate=record)
        _Supervisor.answers = [(16, True), (17, False)]
        self.executor._confirm_runtime_active(self.job)
        self.assertEqual(_Supervisor.confirmed, [])                           # not launched for this job
        self.executor.expected_resumable_job_uuid = self.job
        _Supervisor.answers = [(16, True), (17, False)]
        self.executor._confirm_runtime_active(self.job)
        self.assertEqual([facts["candidate_generation"] for facts in _Supervisor.confirmed], [17])


class DaemonTests(_Job):
    def daemon(self):
        import os
        return daemon_module.UpdaterDaemon(self.config, store=self.store, executor=self.executor,
                                           authorized_uids={os.getuid()}, authorized_gids=set())

    def ask(self, daemon, action, version=4, **fields):
        return daemon._dispatch(decode_request(json.dumps({"protocol_version": version, "action": action, **fields}).encode()))

    def test_new_actions_are_closed_and_v4_only(self):
        for payload in ({"action": "CANCEL_UPDATE"}, {"action": "CANCEL_UPDATE", "job_id": "x"},
                        {"action": "RECHECK_ANALYZER_HOLD", "force": True}, {"action": "RECHECK_ANALYZER_HOLD", "unit": "x"}):
            with self.subTest(payload), self.assertRaises(ProtocolError):
                decode_request(json.dumps({"protocol_version": 4, **payload}).encode())
        for payload in ({"action": "RECHECK_ANALYZER_HOLD"}, {"action": "CANCEL_UPDATE", "job_id": self.job}):
            with self.subTest(payload), self.assertRaises(ProtocolError):
                decode_request(json.dumps({"protocol_version": 3, **payload}).encode())

    def test_ping_names_what_it_can_do_to_new_pages_only(self):
        daemon = self.daemon()
        new, old = self.ask(daemon, "PING"), self.ask(daemon, "PING", version=3)
        self.assertLessEqual({"analyzer_hold", "cancel_update", "recheck_analyzer_hold"}, set(new["abilities"]))
        self.assertEqual(new["analyzer"]["phase"], "none")
        self.assertEqual({"abilities", "analyzer"} & set(old), set())

    def test_cancel(self):
        self.store.milestone(self.job, "waiting_for_analyzer")
        daemon = self.daemon()
        self.assertTrue(self.ask(daemon, "GET_JOB_STATUS", job_id=self.job)["job"]["cancellable"])
        self.assertFalse(self.ask(daemon, "CANCEL_UPDATE", job_id=self.job)["idempotent"])
        self.assertTrue(self.ask(daemon, "CANCEL_UPDATE", job_id=self.job)["idempotent"])
        self.assertTrue(self.ask(daemon, "GET_JOB_STATUS", job_id=self.job)["job"]["cancel_requested"])

    def recheck(self, daemon):
        operation = self.ask(daemon, "RECHECK_ANALYZER_HOLD")["maintenance"]["operation_id"]
        worker = daemon._maintenance_worker
        if worker:
            worker.join(5)
        return self.store.load_maintenance(operation)

    def test_recheck_applies_the_same_rule_and_leaves_a_running_job_alone(self):
        daemon = self.daemon()
        self.executor.lifecycle.hold(job_id=self.job, installed=OLD, target=NEW)
        self.assertEqual(self.recheck(daemon)["result_code"], "UPDATE_ACTIVE")
        self.executor.lifecycle.migrating(NEW)
        self.store.fail(self.job, "X", "x", manual=True)
        self.executor._installed_facts = lambda: (OLD, True)
        self.assertEqual(self.recheck(daemon)["result_code"], "ANALYZER_HELD")
        self.executor._installed_facts = lambda: (NEW, True)
        self.assertEqual(self.recheck(daemon)["result_code"], "ANALYZER_RESUMED")
        self.assertEqual(self.recheck(daemon)["result_code"], "ANALYZER_NONE")

    def left_over(self):
        self.executor.lifecycle.hold(job_id=self.job, installed=OLD, target=NEW)
        self.store.fail(self.job, "X", "x", manual=True)
        daemon = self.daemon()
        daemon._stop.wait = lambda delay: False
        daemon._settle_left_over_hold()
        for thread in threading.enumerate():
            if thread.name == "held-work":
                thread.join(5)
        return self.executor.lifecycle.status()["phase"]

    def test_at_start_a_left_over_hold_is_decided_and_unknown_is_asked_again(self):
        answers = [(None, None), (OLD, None), (OLD, True)]
        self.executor._installed_facts = lambda: answers.pop(0)
        self.assertEqual(self.left_over(), "resumed")
        self.assertEqual(answers, [])

    def test_at_start_a_clear_no_stays_no(self):
        self.executor._installed_facts = mock.Mock(return_value=(OTHER, True))
        self.assertEqual(self.left_over(), "held")
        self.executor._installed_facts.assert_called_once_with()


class FactsTests(_Job):
    def test_facts_are_read_not_assumed(self):
        git = {"rev-parse": mock.Mock(ok=True, stdout=(OLD + "\n").encode()), "status": mock.Mock(ok=True, stdout=b"")}
        clean = {"conflicts": {}, "replacements": [], "plan": []}
        with mock.patch.object(self.executor, "_app_git", side_effect=lambda args: git[args[0]]), \
                mock.patch.object(self.executor, "_probe", return_value=clean) as probe:
            self.assertEqual(self.executor._installed_facts(), (OLD, True))
            probe.return_value = {**clean, "plan": [{}]}
            self.assertEqual(self.executor._installed_facts(), (OLD, False))
            probe.side_effect = ExecutionError("PROBE_FAILED", "x")
            self.assertEqual(self.executor._installed_facts(), (OLD, None))
            git["status"] = mock.Mock(ok=True, stdout=b" M library/x.py\n")   # a fast-forward that was cut short
            self.assertEqual(self.executor._installed_facts(), (OLD, False))
            git["rev-parse"] = mock.Mock(ok=False, stdout=b"")
            self.assertEqual(self.executor._installed_facts(), (None, None))

    def test_settling_never_hides_the_failure_it_follows(self):
        with mock.patch.object(self.executor.lifecycle, "settle", side_effect=OSError("disk")):
            self.assertEqual(self.executor.settle_held_work(self.job)["phase"], "attention")

    def test_a_job_that_failed_before_the_hold_leaves_an_earlier_one(self):
        self.executor.lifecycle.hold(job_id="earlier", installed=OLD, target=NEW)
        self.executor._installed_facts = mock.Mock()
        self.executor.settle_held_work_of(self.job)
        self.executor._installed_facts.assert_not_called()
