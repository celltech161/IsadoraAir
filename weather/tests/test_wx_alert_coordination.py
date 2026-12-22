"""Coordinator subprocess failures are visible to Weather Health (r0169).

A run of ``wx_alert.py`` that cannot be launched, exits nonzero or is stopped at its timeout leaves nothing in the
coordinator's own record; the poller that started it records the outcome (``isadoraair/wx_alert_coordination.py``).
Health then stops treating a required announcement as "being prepared" merely because retrieval keeps succeeding.

Nothing is launched: ``subprocess.run`` is replaced; nothing airs; Health writes nothing."""
import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from isadoraair import wx_alert_coordination as coordination
from isadoraair import wx_alert_decision as decision

from .test_diagnostics import NOW
from .test_wx_alert_requirement import AMBER_ALERT, Fixture, iso, warning_entry

KEY = "generated_artifact:wx_alert"


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now


class RunTests(unittest.TestCase):
    """What the poller records, for each way a run can end."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="wx-coordination-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir, True))
        self.log = MagicMock()
        self.clock = Clock(NOW)

    def run_it(self, caller="nws", **kwargs):
        with patch("isadoraair.wx_alert_coordination.subprocess.run", **kwargs):
            result = coordination.run("/x/wx_alert.py", 330, self.dir, caller, self.log, clock=self.clock)
        self.clock.now += timedelta(minutes=5)
        return result

    def record(self, caller="nws"):
        return json.loads((self.dir / coordination.filename(caller)).read_text())

    def test_success_is_recorded(self):
        self.assertEqual(self.run_it(return_value=MagicMock(returncode=0)), coordination.OK)
        self.assertEqual((self.record()["ok"], self.record()["exit_code"], self.record()["failing_since"]), (True, 0, None))

    def test_a_nonzero_exit_a_timeout_and_a_launch_failure_are_each_recorded(self):
        self.run_it(return_value=MagicMock(returncode=1))
        self.assertEqual((self.record()["outcome"], self.record()["exit_code"]), ("exit", 1))
        self.run_it(side_effect=subprocess.TimeoutExpired("wx_alert.py", 330))
        self.assertEqual((self.record()["outcome"], self.record()["error"]), ("timeout", "stopped after 330 s"))
        self.run_it(side_effect=FileNotFoundError("/opt/isadoraair/secret/path"))
        self.assertEqual(self.record()["outcome"], "launch")
        self.assertEqual(self.record()["error"], "could not be run (FileNotFoundError)")      # no path, no detail

    def test_failing_since_carries_through_failures_and_a_success_clears_it(self):
        self.run_it(return_value=MagicMock(returncode=1))
        first = self.record()["failing_since"]
        self.run_it(side_effect=subprocess.TimeoutExpired("x", 1))
        self.run_it(return_value=MagicMock(returncode=2))
        self.assertEqual(self.record()["failing_since"], first)
        self.run_it(return_value=MagicMock(returncode=0))
        self.assertEqual((self.record()["ok"], self.record()["failing_since"], self.record()["error"]), (True, None, None))
        self.run_it(return_value=MagicMock(returncode=1))
        self.assertNotEqual(self.record()["failing_since"], first)                         # a new run of failures

    def test_each_caller_has_its_own_record_and_leaves_no_temporary_file(self):
        self.run_it("nws", return_value=MagicMock(returncode=1))
        self.run_it("amber", return_value=MagicMock(returncode=0))
        self.assertEqual((self.record("nws")["ok"], self.record("amber")["ok"]), (False, True))
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         ["wx_alert_coordination_amber.json", "wx_alert_coordination_nws.json"])

    def test_a_record_that_cannot_be_written_never_disturbs_the_poller(self):
        gone = self.dir / "missing" / "deeper"
        with patch("isadoraair.wx_alert_coordination.subprocess.run", return_value=MagicMock(returncode=1)):
            result = coordination.run("/x/wx_alert.py", 330, gone, "nws", self.log, clock=self.clock)
        self.assertEqual(result, coordination.EXIT)
        self.assertTrue(self.log.warning.called)

    def test_the_pollers_use_it(self):
        from weather_ingest.tests.test_alert_sources import amber_poll, update_local_wx_data
        for module, caller in ((update_local_wx_data, "nws"), (amber_poll, "amber")):
            source = Path(module.__file__).read_text()
            self.assertIn(f'"{caller}", log)', source)
            self.assertNotIn("subprocess.run([sys.executable, WX_ALERT_SCRIPT", source)
            self.assertNotIn("subprocess.run([sys.executable, COORDINATOR_SCRIPT", source)

    def test_the_audio_engine_side_does_not_import_it(self):
        root = Path(__file__).resolve().parents[2]
        importers = sorted(p.relative_to(root).as_posix() for p in root.rglob("*.py")
                           if "wx_alert_coordination" in p.read_text(errors="ignore") and "tests" not in p.parts)
        # (the decision module only names it in a comment; no engine-side module appears)
        self.assertEqual(importers, ["isadoraair/wx_alert_coordination.py", "isadoraair/wx_alert_decision.py",
                                     "weather/diagnostics.py", "weather_ingest/amber_poll.py",
                                     "weather_ingest/update_local_wx_data.py"])


class LatestTests(unittest.TestCase):
    def test_the_newest_outcome_of_either_caller_decides_and_a_success_ends_a_failure(self):
        old = coordination.build_record(None, "exit", started=NOW - timedelta(minutes=20),
                                        finished=NOW - timedelta(minutes=19), exit_code=1)
        new = coordination.build_record(None, "ok", started=NOW - timedelta(minutes=2), finished=NOW - timedelta(minutes=1),
                                        exit_code=0)
        self.assertIsNone(coordination.failure({"nws": old, "amber": new}, NOW))          # recovered by the other caller
        self.assertEqual(coordination.failure({"nws": new, "amber": old}, NOW), None)
        self.assertEqual(coordination.failure({"nws": old}, NOW)["outcome"], "exit")
        self.assertIsNone(coordination.failure({}, NOW))

    def test_a_record_dated_in_the_future_is_not_trusted_over_a_real_one(self):
        future = coordination.build_record(None, "exit", started=NOW + timedelta(days=1),
                                           finished=NOW + timedelta(days=1), exit_code=1)
        real = coordination.build_record(None, "ok", started=NOW - timedelta(minutes=2), finished=NOW - timedelta(minutes=1))
        self.assertIsNone(coordination.failure({"nws": future, "amber": real}, NOW))


class HealthTests(Fixture):
    """The required-but-unpublished announcement and the coordinator's newest run."""

    def outcome(self, caller, outcome, ago, error=None, since_ago=None):
        finished = NOW - ago
        record = coordination.build_record(None, outcome, started=finished - timedelta(seconds=30), finished=finished,
                                           exit_code=None if outcome in ("timeout", "launch") else (0 if outcome == "ok" else 1),
                                           error=error)
        if since_ago is not None:
            record["failing_since"] = iso(NOW - since_ago)
        (self.data / coordination.filename(caller)).write_text(json.dumps(record))

    def required_unpublished(self, **record):
        """A new warning, polled 5 seconds ago (the snapshot is refreshed every cycle), no `required_since` yet."""
        self.nws([warning_entry()], polled=timedelta(seconds=5))
        self.record(**record)

    def test_a_coordinator_that_keeps_failing_before_recording_is_critical_whatever_the_poll_age(self):
        self.required_unpublished()
        self.assertEqual(self.fact().state, "not_applicable")                                  # no evidence of failure: allowance
        for outcome, error in (("exit", "exited 1"), ("timeout", "stopped after 330 s"),
                               ("launch", "could not be run (OSError)")):
            self.outcome("nws", outcome, timedelta(seconds=40), error=error, since_ago=timedelta(minutes=20))
            fact = self.fact()
            self.assertEqual(fact.state, "needs_attention", outcome)
            self.assertIn("newest run", fact.summary)
            self.assertIn(outcome, fact.summary)
            self.assertEqual(fact.evidence["announcement"]["coordinator_run"]["outcome"], outcome)

    def test_a_failure_is_critical_at_once_even_inside_the_first_window(self):
        self.required_unpublished()
        self.outcome("nws", "exit", timedelta(seconds=20), error="exited 1", since_ago=timedelta(seconds=20))
        self.assertEqual(self.fact().state, "needs_attention")

    def test_the_amber_pollers_failure_counts_too_and_its_success_recovers_both(self):
        self.amber([AMBER_ALERT], polled=timedelta(seconds=5))
        self.record(sources={"nws": "ok", "amber": "ok"})
        self.outcome("amber", "timeout", timedelta(minutes=3), error="stopped after 330 s", since_ago=timedelta(minutes=8))
        self.assertEqual(self.fact().state, "needs_attention")
        self.outcome("nws", "ok", timedelta(minutes=1))                                    # the other poller's run succeeded
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)                              # back to the bounded window
        self.assertNotIn("coordinator_run", {k for k, v in fact.evidence["announcement"].items() if v})

    def test_a_later_success_leaves_no_obsolete_failure(self):
        self.required_unpublished()
        self.outcome("nws", "exit", timedelta(minutes=6), error="exited 1", since_ago=timedelta(minutes=6))
        self.assertEqual(self.fact().state, "needs_attention")
        self.outcome("nws", "ok", timedelta(minutes=1))                                    # the poller overwrote its record
        self.assertEqual(self.fact().state, "not_applicable")

    def test_without_a_failure_the_window_stays_bounded_and_polling_does_not_extend_it(self):
        grace = decision.GENERATION_GRACE
        self.nws([warning_entry()], polled=timedelta(seconds=2))                           # polled again just now
        self.record(required_since=iso(NOW - grace - timedelta(minutes=3)))
        self.outcome("nws", "ok", timedelta(seconds=30))                                   # and the coordinator keeps "succeeding"
        self.assertEqual(self.fact().state, "needs_attention")

    def test_a_published_announcement_is_not_made_critical_by_an_old_failure_record(self):
        self.nws([warning_entry()])
        self.publish()
        self.outcome("nws", "exit", timedelta(minutes=1), error="exited 1", since_ago=timedelta(minutes=1))
        self.assertEqual(self.fact().state, "ready")

    def test_nothing_required_is_not_critical_but_the_coordinators_state_says_so(self):
        self.nws([])
        self.record()
        self.outcome("nws", "launch", timedelta(minutes=1), error="could not be run (OSError)", since_ago=timedelta(minutes=9))
        self.assertEqual(self.fact().state, "not_applicable")
        from weather.diagnostics import get_weather_diagnostics
        state = get_weather_diagnostics(now=NOW, data_dir=self.data, library_root=self.lib).get("wx_alert_state")
        self.assertEqual(state.state, "degraded")
        self.assertIn("newest run (launch", state.summary)
        self.outcome("amber", "ok", timedelta(seconds=10))
        state = get_weather_diagnostics(now=NOW, data_dir=self.data, library_root=self.lib).get("wx_alert_state")
        self.assertNotEqual(state.state, "degraded")

    def test_an_unreadable_outcome_record_is_ignored_not_trusted(self):
        self.required_unpublished()
        (self.data / coordination.filename("nws")).write_text("{not json")
        (self.data / coordination.filename("amber")).write_text(json.dumps({"ok": "no"}))
        self.assertEqual(self.fact().state, "not_applicable")

    def test_assessing_changes_nothing(self):
        self.required_unpublished()
        self.outcome("nws", "exit", timedelta(minutes=1), error="exited 1", since_ago=timedelta(minutes=5))

        def listing():
            return sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in self.data.rglob("*") if p.is_file())

        before = listing()
        self.fact()
        self.assertEqual(listing(), before)


if __name__ == "__main__":
    unittest.main()
