"""Weather Health while an alert announcement is being prepared, through Monitoring's own cycle and its e-mail.

From the 2026-12-22 WRJE evidence: a Winter Weather Advisory set to Reminder only, timed reminders on, every
generation published, aired and recorded without an error -- and an OK -> warning -> OK pair of notifications for each
of them.  Recorded fixtures and a simulated clock: nothing is rendered, published, inserted or sent."""
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core import mail

from isadoraair import wx_alert_coordination
from isadoraair import wx_alert_decision as decision
from isadoraair import wx_alert_state as ws
from library.models import Track
from monitoring.models import MonitorCheck, NotificationConfig, SystemEvent
from monitoring.services import monitor as monitor_module
from weather import diagnostics
from weather.tests.test_diagnostics import NOW, make_track, write_json, write_matching_provenance
from weather.tests.test_wx_alert_requirement import AMBER_ALERT, KEY, Fixture, advisory_entry, iso, warning_entry

GRACE = decision.GENERATION_GRACE


class PreparationTests(Fixture):
    timed = True

    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        real = diagnostics.get_weather_diagnostics

        def alert_facts():
            """The real diagnostics at the simulated time; only the alert facts, as this station has nothing else."""
            snapshot = real(now=self.now, data_dir=self.data, library_root=self.lib)
            return diagnostics.WeatherDiagnosticsSnapshot(
                generated_at=snapshot.generated_at,
                facts=tuple(f for f in snapshot.facts if f.key in (KEY, "wx_alert_state")))
        for target, name, value in ((monitor_module, "STATE_PATH", Path(folder.name) / "state.json"),
                                    (monitor_module, "close_old_connections", lambda: None),   # one test connection
                                    (diagnostics, "get_weather_diagnostics", alert_facts)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        MonitorCheck.objects.update(enabled=False)
        config = NotificationConfig.load()
        config.enabled, config.recipients, config.cooldown_minutes = True, "ops@example.com", 30
        config.save()
        self.check = MonitorCheck.objects.create(name="Weather Health", kind="weather")   # two bad polls flip it
        self.manager = monitor_module.MonitorManager()
        self.now, self.generation = NOW, 83

    # ---- the station ----
    def poll(self, entries, at=None):
        """The NWS poller commits the snapshot; the coordinator that follows has not finished yet."""
        self.now = at or self.now
        write_json(self.data / "active_watches_warnings.json", entries)
        os.utime(self.data / "active_watches_warnings.json", (self.now.timestamp(),) * 2)

    def items(self, state):
        disabled = () if (self.data / "active_amber_alerts.json").exists() else ("amber",)
        alerts, sources, _x = ws.effective_alerts(self.data, self.now, disabled=disabled)
        return decision.compose(state, alerts, sources, self.now, lambda: decision.timed_interval(self.timed, 30))

    def publish_now(self, content=b"fLaC"):
        """The coordinator's successful pass: file, Track, provenance and its record."""
        state = ws.read_state(ws.state_path(self.data))[0]
        items = self.items(state)
        self.assertTrue(items, "nothing was due")
        self.generation += 1
        path = self.lib / "WxAlert" / "wx_alert.flac"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content + str(self.generation).encode())
        if not Track.objects.filter(filepath=str(path)).exists():
            make_track(path, self.category)
        write_matching_provenance(self.data, "WxAlert", path, alert_family="nws_watch_warning")
        self.record(**{**state, "generation": self.generation, "fingerprint": ws.content_fingerprint(items),
                       "items": items, "active": True, "audio": ws.audio_identity(path), "delivered_at": None,
                       "published_at": iso(self.now), "required_since": None, "last_error": None,
                       "valid_until": iso(min(ws.parse_ts(i["deadline"]) for i in items))})
        return path

    def aired(self):
        state = ws.read_state(ws.state_path(self.data))[0]
        self.record(**{**state, "active": False, "delivered_at": iso(self.now), "last_delivered_at": iso(self.now)})

    def note(self, **fields):
        self.record(**{**ws.read_state(ws.state_path(self.data))[0], **fields})

    # ---- Monitoring ----
    def watch(self, seconds=30):
        """Monitoring's ten-second cycles over ``seconds``.  Returns the check's status."""
        for _ in range(max(1, seconds // 10)):
            with patch.object(monitor_module, "create_transmitter_driver", return_value=None), \
                    patch.object(self.manager, "_poll_shoutcast_listeners"), \
                    patch.object(monitor_module.sd_notify, "watchdog_enabled", return_value=False):
                self.manager._run_cycle()
            self.now += timedelta(seconds=10)
        return self.manager._current_status[self.check.id]

    def fact(self):
        return next(f for f in diagnostics.get_weather_diagnostics().facts if f.key == KEY)

    def subjects(self):
        return [message.subject.removeprefix("[IsadoraAir] Weather Health: ") for message in mail.outbox]

    def quiet(self):
        """No e-mail and no event: the operator was told nothing."""
        self.assertEqual(self.subjects(), [])
        self.assertEqual(SystemEvent.objects.filter(category="monitor").count(), 0)

    def due(self, entries=None, ago=timedelta(seconds=11), **fields):
        """A station that has been running quietly when something becomes due ``ago``."""
        self.poll([])
        self.record(last_delivered_at=iso(self.now - timedelta(minutes=30) - ago))
        self.assertEqual(self.watch(), "ok")
        self.poll([advisory_entry()] if entries is None else entries)
        self.note(**fields)


class OrdinaryPreparationTests(PreparationTests):
    def test_three_timed_reminders_in_a_row_as_at_wrje(self):
        """Generations 84, 85 and 86: due, prepared, waiting to air, aired, not due -- and again."""
        self.poll([advisory_entry()])
        self.record(last_delivered_at=iso(self.now))
        self.assertEqual(self.watch(), "ok")
        for _generation in range(3):
            aired = ws.parse_ts(ws.read_state(ws.state_path(self.data))[0]["last_delivered_at"])
            self.poll([advisory_entry()], at=aired + timedelta(minutes=30, seconds=11))
            self.assertIn("is being prepared", self.fact().summary)
            self.assertEqual(self.watch(20), "ok")
            self.note(required_since=iso(self.now - timedelta(seconds=5)))
            self.assertEqual(self.watch(60), "ok")
            self.publish_now()
            self.assertIn("waiting to air", self.fact().summary)
            self.assertEqual(self.watch(120), "ok")
            self.aired()
            self.assertIn("not yet due", self.fact().summary)
            self.assertEqual(self.watch(60), "ok")
        self.assertEqual(self.generation, 86)
        self.quiet()

    def test_what_the_diagnostic_says_meanwhile(self):
        self.due()
        self.publish_now()                              # the previous announcement's audio is still there
        self.aired()
        self.poll([advisory_entry()], at=self.now + timedelta(minutes=30, seconds=11))
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable")          # healthy, but the audio is not "ready"
        for words in ("became due 1", "s ago", "is being prepared", "allowed up to 630 s", "does not say it"):
            self.assertIn(words, fact.summary)
        self.assertEqual(fact.evidence["announcement"]["verdict"], decision.REQUIRED)
        self.assertFalse(fact.evidence["announcement"]["published"])

    def test_the_first_announcement_ever(self):
        self.due([warning_entry()], required_since=iso(self.now - timedelta(seconds=5)))
        fact = self.fact()
        self.assertFalse(fact.evidence["exists"])
        self.assertNotIn("does not say it", fact.summary)
        self.assertEqual(self.watch(60), "ok")
        self.publish_now()
        self.assertEqual(self.watch(60), "ok")
        self.quiet()

    def test_the_whole_allowance_is_healthy_and_not_a_second_more(self):
        self.due([warning_entry()])
        onset = self.now
        self.note(required_since=iso(onset))
        while self.now <= onset + GRACE:
            self.poll([warning_entry()])                # polls and retries go on; the onset stays
            self.assertEqual(self.watch(10), "ok", self.now - onset)
        self.quiet()
        self.assertEqual(self.watch(20), "critical")
        self.assertIn("has not been published", self.fact().summary)
        self.assertEqual(self.subjects(), ["CRITICAL"])


class GenuineFailureTests(PreparationTests):
    def test_a_failed_pass_during_preparation_is_critical_and_then_recovers(self):
        self.due()
        self.assertEqual(self.watch(), "ok")
        self.note(last_error="synthesis failed", required_since=iso(self.now - timedelta(seconds=40)))
        self.assertEqual(self.watch(), "critical")
        self.assertIn("synthesis failed", mail.outbox[0].body)
        self.publish_now()
        self.assertEqual(self.watch(), "ok")
        self.assertEqual(self.subjects(), ["CRITICAL", "RECOVERED"])

    def test_every_recorded_failure_ends_the_allowance_at_once(self):
        for failure in ("synthesis failed", "publication not confirmed: disk full",
                        "Engine synchronization nudge failed (refused); retried next cycle."):
            with self.subTest(failure=failure):
                self.due()
                self.note(last_error=failure, required_since=iso(self.now))
                self.assertEqual(self.watch(), "critical")
                self.note(last_error=None)

    def test_a_coordinator_that_failed_to_run_for_either_source(self):
        for outcome in ("launch_failed", "timeout", "exit"):
            for source in ("nws", "amber"):
                with self.subTest(outcome=outcome, source=source):
                    self.due()
                    failing = {"since": iso(self.now), "outcome": outcome, "error": "exit status 1", "source": source}
                    with patch.object(wx_alert_coordination, "failure", return_value=failing):
                        self.assertEqual(self.watch(), "critical")

    def test_published_audio_that_is_missing_or_not_the_one_published(self):
        for damage in (lambda path: path.unlink(), lambda path: path.write_bytes(b"something else"),
                       lambda path: Track.objects.filter(filepath=str(path)).update(ready2air=False)):
            self.due()
            path = self.publish_now()
            self.assertEqual(self.watch(), "ok")
            damage(path)
            self.assertEqual(self.watch(), "critical")
            Track.objects.all().delete()
            path.unlink(missing_ok=True)

    def test_a_failed_insertion_is_not_ordinary_waiting(self):
        self.due()
        self.publish_now()
        self.assertEqual(self.watch(300), "ok")          # the next playout opportunity may be a while
        self.quiet()
        self.note(last_error="Engine synchronization nudge failed (refused); retried next cycle.")
        self.assertEqual(self.watch(), "critical")

    def test_one_sources_outage_neither_starts_nor_hides_the_others_announcement(self):
        self.amber([AMBER_ALERT])
        (self.data / "active_watches_warnings.json").unlink()
        self.record(sources={"nws": "ok", "amber": "ok"}, required_since=iso(self.now - timedelta(minutes=2)))
        self.assertEqual(self.fact().state, "not_applicable")
        self.assertEqual(self.fact().evidence["announcement"]["unknown_sources"], ["nws"])
        self.note(sources={"nws": "missing", "amber": "ok"})
        self.assertEqual(self.watch(), "critical")       # the coordinator's own fact reports the NWS outage
        self.assertIn("NWS alert snapshot cannot be read", self.manager_detail())

    def manager_detail(self):
        return mail.outbox[-1].body

    def test_unreadable_source_evidence_is_still_a_warning(self):
        self.due([])
        (self.data / "active_watches_warnings.json").write_text("{bad")
        self.assertEqual(self.watch(), "warning")
        self.assertEqual(self.subjects(), ["WARNING"])

    def test_the_diagnostics_write_nothing(self):
        self.due([warning_entry()], required_since=iso(self.now))
        before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.data.rglob("*") if p.is_file()}
        self.watch(60)
        self.assertEqual({p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.data.rglob("*") if p.is_file()}, before)
