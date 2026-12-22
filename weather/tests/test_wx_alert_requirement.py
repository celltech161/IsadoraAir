"""Weather Health and the WxAlert artifact: an active alert is not an announcement.

Reconstructed from the 2026-12-21 KOGR evidence (a Winter Weather Advisory, Announce off / Reminder on, timed
reminders off, coordinator inactive, no WxAlert file or Track, health check 26 critical) and from the coordinator's
own records.  Everything is recorded fixtures and simulated time: nothing is rendered, published, inserted or
acknowledged, and no alert is injected anywhere.

Scenarios the coordinator treats differently -- reminder-only, already read, baseline, timed reminders not yet due or
due, new or changed, being rendered, published and waiting, failed -- must be told apart, and a genuine failure must
still be critical."""
import json
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from isadoraair import wx_alert_decision as decision
from isadoraair import wx_alert_state as ws
from library.models import Track
from weather import provenance as provenance_mod
from weather.diagnostics import get_weather_diagnostics
from weather.models import AmberAlertConfig, WeatherConfig

from .test_diagnostics import (NOW, make_category, make_track, write_amber_poll_ok, write_json,
                               write_matching_provenance)

KEY = "generated_artifact:wx_alert"
ADVISORY = "A Winter Weather Advisory is in effect for Ottawa County until noon Wednesday."
STALE_ADVISORY = ("According to the last update from the National Weather Service, a Winter Weather Advisory "
                  "remains in effect for Ottawa County until noon Wednesday.")
ENDS = NOW + timedelta(hours=20)
FULL_TEXT = "The National Weather Service has issued a Tornado Warning for Ottawa County until 1 PM. Take cover now."


def iso(moment):
    return moment.isoformat()


def advisory_entry(**changes):
    """KTOP.WW.Y.0006 as the KOGR snapshot held it: no description or text, only the reminders."""
    entry = {"key": "KTOP.WW.Y.0006", "event": "Winter Weather Advisory", "areas": ["KSC143"], "ugc": ["KSC143"],
             "home": True, "critical": False, "rank": 5, "beep": False, "sent": iso(NOW - timedelta(hours=3)),
             "ends": iso(ENDS), "expires": iso(ENDS), "evidence_at": iso(NOW - timedelta(minutes=2)),
             "valid_until": iso(ENDS), "detail_until": iso(ENDS), "description": "", "description_core": "",
             "text": "", "text_core": "", "headline": "", "reminder": ADVISORY, "reminder_stale": STALE_ADVISORY,
             "material": {"event": "Winter Weather Advisory", "text": ""}}
    entry.update(changes)
    return entry


def warning_entry(**changes):
    entry = advisory_entry(key="KTOP.TO.W.0001", event="Tornado Warning", critical=True, rank=0, text=FULL_TEXT,
                           text_core=FULL_TEXT, description=FULL_TEXT, description_core=FULL_TEXT,
                           reminder="A Tornado Warning is in effect for Ottawa County until 1 PM.",
                           reminder_stale="", ends=iso(NOW + timedelta(hours=1)),
                           expires=iso(NOW + timedelta(hours=1)), valid_until=iso(NOW + timedelta(hours=1)),
                           detail_until=iso(NOW + timedelta(hours=1)), sent=iso(NOW - timedelta(minutes=1)),
                           material={"event": "Tornado Warning", "text": FULL_TEXT})
    entry.update(changes)
    return entry


class Fixture(TestCase):
    timed = False
    interval = 30

    def setUp(self):
        self.lib = Path(tempfile.mkdtemp(prefix="wx-req-lib-"))
        self.data = Path(tempfile.mkdtemp(prefix="wx-req-data-"))
        for path in (self.lib, self.data):
            self.addCleanup(lambda p=path: __import__("shutil").rmtree(p, True))
        WeatherConfig.objects.update_or_create(pk=1, defaults={
            "alert_confirmation_required": False, "nws_alerts_enabled": True,
            "timed_reminders_enabled": self.timed, "timed_reminder_interval_minutes": self.interval})
        self.category = make_category("WxAlert")
        self.nws([])

    # ---- the records the coordinator reads and writes ----
    def nws(self, entries, polled=timedelta(seconds=10)):
        self._snapshot("active_watches_warnings.json", entries, polled)

    def amber(self, entries=None, enabled=True, polled=timedelta(seconds=10)):
        AmberAlertConfig.objects.update_or_create(pk=1, defaults={"enabled": enabled})
        if entries is not None:
            self._snapshot("active_amber_alerts.json", entries, polled)
            write_amber_poll_ok(self.data)

    def _snapshot(self, name, entries, polled):
        """A snapshot as the poller commits it: written ``polled`` before NOW."""
        path = self.data / name
        write_json(path, entries)
        stamp = (NOW - polled).timestamp()
        os.utime(path, (stamp, stamp))

    def mark_required(self, ago):
        """The coordinator's record of the first pass that found something required (``required_since``)."""
        state, _error = ws.read_state(ws.state_path(self.data))
        ws.write_state(ws.state_path(self.data), {**state, "required_since": iso(NOW - ago)})

    def record_defaults(self):
        return {"active": False, "announced": {}, "last_delivered_at": iso(NOW - timedelta(minutes=10)),
                "delivered_at": None, "items": []}

    def record(self, **fields):
        state = {"generation": 4, "fingerprint": "", "items": [], "active": False, "baseline": False, "alerts": [],
                 "valid_until": None, "published_at": None, "audio": None, "last_error": None, "announced": {},
                 "delivered_at": None, "last_delivered_at": iso(NOW - timedelta(minutes=10)),
                 "sources": {"nws": "ok", "amber": "disabled"}, "excluded": []}
        state.update(fields)
        ws.write_state(ws.state_path(self.data), state)
        return state

    def read_announced(self, entry):
        alerts, _sources, _x = ws.effective_alerts(self.data, NOW, disabled=("amber",))
        return {ws.alert_id(a): [{"material": a["material"], "until": iso(a["until"])}] for a in alerts
                if a["key"] == entry["key"]}

    def publish(self, ready=True, timed=False, **overrides):
        """A genuinely published generation for the current alerts: file, Track, provenance and a matching record."""
        path = self.lib / "WxAlert" / "wx_alert.flac"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fLaC")
        alerts, sources, _x = ws.effective_alerts(self.data, NOW, disabled=("amber",))
        items = decision.compose({**self.record_defaults(), **overrides}, alerts, sources, NOW,
                                 lambda: decision.timed_interval(timed, 30))
        identity = ws.audio_identity(path)
        state = self.record(fingerprint=ws.content_fingerprint(items), items=items, active=True, audio=identity,
                            published_at=iso(NOW - timedelta(seconds=30)),
                            valid_until=iso(min(ws.parse_ts(i["deadline"]) for i in items)), **overrides)
        Track.objects.filter(filepath=str(path)).delete()
        make_track(path, self.category, ready2air=ready)
        write_matching_provenance(self.data, "WxAlert", path, alert_family="nws_watch_warning")
        return path, state

    def fact(self):
        return get_weather_diagnostics(now=NOW, data_dir=self.data, library_root=self.lib).get(KEY)


class ReminderOnlyAdvisoryTests(Fixture):
    """The 2026-12-21 KOGR evidence."""

    def test_the_kogr_advisory_with_timed_reminders_off_and_no_file_is_not_a_failure(self):
        self.nws([advisory_entry()])
        self.record(last_delivered_at=iso(NOW - timedelta(days=2)), sources={"nws": "ok", "amber": "ok"})
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)
        self.assertIn("reminder-only", fact.summary)
        self.assertIn("timed reminders are off", fact.summary)
        self.assertIn("no wx_alert.flac is required", fact.summary)
        self.assertEqual(Track.objects.filter(category=self.category).count(), 0)
        self.assertEqual(fact.evidence["announcement"]["verdict"], decision.NONE_REQUIRED)

    def test_the_same_advisory_keeps_no_historical_file_from_looking_required(self):
        self.nws([advisory_entry()])
        self.record()
        path = self.lib / "WxAlert" / "wx_alert.flac"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fLaC")
        make_track(path, self.category)
        write_matching_provenance(self.data, "WxAlert", path, alert_family="nws_watch_warning")
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable")
        self.assertIn("Historical wx_alert.flac is present", fact.summary)

    def test_with_no_coordinator_record_yet_the_next_pass_baselines_it_and_nothing_is_required(self):
        self.nws([advisory_entry()])
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)
        self.assertIn("records them as already announced", fact.summary)


class TimedReminderTests(Fixture):
    timed = True

    def test_a_reminder_that_is_not_yet_due_is_not_required(self):
        self.nws([advisory_entry()])
        self.record(last_delivered_at=iso(NOW - timedelta(minutes=10)))
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)
        self.assertIn("not yet due", fact.summary)

    def test_a_due_reminder_is_being_prepared_inside_one_cycle_and_failed_beyond_it(self):
        self.nws([advisory_entry()])
        grace = decision.GENERATION_GRACE
        self.record(last_delivered_at=iso(NOW - timedelta(minutes=30) - timedelta(seconds=120)))
        inside = self.fact()
        self.assertEqual(inside.state, "not_applicable", inside.summary)
        self.assertIn("is being prepared", inside.summary)
        self.record(last_delivered_at=iso(NOW - timedelta(minutes=30) - grace - timedelta(seconds=60)))
        beyond = self.fact()
        self.assertEqual(beyond.state, "needs_attention", beyond.summary)
        self.assertIn("has not been published", beyond.summary)

    def test_a_due_reminder_whose_generation_failed_is_critical_at_once(self):
        self.nws([advisory_entry()])
        self.record(last_delivered_at=iso(NOW - timedelta(minutes=31)), last_error="synthesis failed")
        fact = self.fact()
        self.assertEqual(fact.state, "needs_attention")
        self.assertIn("synthesis failed", fact.summary)

    def test_a_published_reminder_waiting_to_air_is_ready(self):
        self.nws([advisory_entry()])
        self.publish(timed=True, last_delivered_at=iso(NOW - timedelta(minutes=31)))
        fact = self.fact()
        self.assertEqual(fact.state, "ready", fact.summary)
        self.assertIn("waiting to air", fact.summary)


class UrgentAnnouncementTests(Fixture):
    def test_a_new_warning_being_rendered_is_not_critical_yet(self):
        self.nws([warning_entry()])
        self.record(required_since=iso(NOW - timedelta(seconds=90)))
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)
        self.assertIn("is being prepared", fact.summary)
        self.assertEqual(fact.evidence["announcement"]["due_evidence"], "observed")

    def test_a_new_warning_that_is_still_not_published_after_a_cycle_is_critical(self):
        self.nws([warning_entry()])
        self.record(required_since=iso(NOW - timedelta(minutes=12)))
        fact = self.fact()
        self.assertEqual(fact.state, "needs_attention", fact.summary)

    def test_an_allowance_never_hides_a_failure_that_the_coordinator_recorded(self):
        self.nws([warning_entry()])
        self.record(last_error="publication not confirmed: disk full", required_since=iso(NOW - timedelta(seconds=20)))
        fact = self.fact()
        self.assertEqual(fact.state, "needs_attention")
        self.assertIn("disk full", fact.summary)

    def test_a_future_onset_is_not_a_longer_allowance(self):
        self.nws([warning_entry()])
        self.record(required_since=iso(NOW + timedelta(days=1)))
        self.assertEqual(self.fact().state, "not_applicable")                  # capped at now: the same bounded allowance
        self.nws([warning_entry()], polled=timedelta(minutes=-5))        # a snapshot dated in the future likewise
        self.record()
        self.assertEqual(self.fact().state, "not_applicable")

    def test_without_any_evidence_of_when_it_became_due_there_is_no_allowance(self):
        self.nws([warning_entry()])
        (self.data / "active_watches_warnings.json").chmod(0o644)
        self.record()
        real_stat = os.stat

        def without_snapshots(path, *args, **kwargs):
            if str(path).endswith(("active_watches_warnings.json", "active_amber_alerts.json")):
                raise OSError("no evidence")
            return real_stat(path, *args, **kwargs)

        with patch("weather.diagnostics.os.stat", side_effect=without_snapshots):
            fact = self.fact()
        self.assertEqual(fact.state, "needs_attention")

    def test_a_published_announcement_waiting_to_air_is_ready(self):
        self.nws([warning_entry()])
        self.publish()
        fact = self.fact()
        self.assertEqual(fact.state, "ready", fact.summary)

    def test_an_older_playable_file_does_not_satisfy_a_newly_required_announcement(self):
        old = warning_entry(key="KTOP.TO.W.0000",
                            text="An earlier warning text.", material={"event": "Tornado Warning", "text": "old"})
        self.nws([old])
        self.publish()
        self.nws([old, warning_entry()])
        self.mark_required(timedelta(minutes=12))
        fact = self.fact()
        self.assertEqual(fact.state, "needs_attention", fact.summary)
        self.assertIn("does not say it", fact.summary)

    def test_the_file_the_record_describes_is_required_to_exist(self):
        self.nws([warning_entry()])
        path, _state = self.publish()
        os.remove(path)
        self.assertEqual(self.fact().state, "needs_attention")

    def test_a_published_generation_without_its_track_or_ready_track_is_critical(self):
        self.nws([warning_entry()])
        path, _state = self.publish()
        Track.objects.filter(filepath=str(path)).update(ready2air=False)
        self.assertEqual(self.fact().state, "needs_attention")
        Track.objects.filter(filepath=str(path)).delete()
        fact = self.fact()
        self.assertEqual(fact.state, "needs_attention")
        self.assertIn("no matching Track", fact.summary)

    def test_a_provenance_mismatch_is_still_critical_whatever_else_is_true(self):
        self.nws([warning_entry()])
        path, _state = self.publish()
        sidecar = provenance_mod.read_provenance(self.data, "WxAlert")[0]
        provenance_mod.write_provenance(
            self.data, category_code="WxAlert", filename="wx_alert.flac", final_path=str(path), producer="test",
            generated_at="2026-09-08T12:00:00Z", voice="Test_Voice", source_kind="event", source_age_seconds=1.0,
            used_fallback=False, alert_family="nws_watch_warning")
        # change the audio after publication: its hash no longer matches what was recorded
        os.utime(path, None)
        path.write_bytes(b"fLaC-replaced")
        self.assertEqual(self.fact().state, "needs_attention")
        self.assertEqual(self.fact().evidence["provenance_state"], "mismatch")
        self.assertTrue(sidecar)

    def test_a_failed_urgent_insertion_is_critical_until_the_retry_recovers_it(self):
        self.nws([warning_entry()])
        self.publish(last_error="Engine synchronization nudge failed (refused); retried next cycle.")
        failed = self.fact()
        self.assertEqual(failed.state, "needs_attention")
        self.assertIn("nudge failed", failed.summary)
        self.publish(last_error=None)                                   # the retry succeeded
        self.assertEqual(self.fact().state, "ready")


class AlreadyHandledTests(Fixture):
    def test_a_description_that_has_aired_needs_no_replay(self):
        entry = warning_entry()
        self.nws([entry])
        self.record(delivered_at=iso(NOW - timedelta(minutes=3)), announced=self.read_announced(entry))
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)
        self.assertIn("already announced", fact.summary)

    def test_alerts_recorded_at_the_baseline_are_not_announced(self):
        entry = warning_entry()
        self.nws([entry])
        self.record(baseline=True, announced=self.read_announced(entry))
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)
        self.assertIn("first run or upgrade", fact.summary)

    def test_an_alert_that_changed_materially_after_it_aired_is_required_again(self):
        entry = warning_entry()
        self.nws([entry])
        announced = self.read_announced(entry)
        changed = warning_entry(text=FULL_TEXT + " The warning now includes golf-ball hail.",
                                material={"event": "Tornado Warning", "text": "changed"})
        self.nws([changed])
        self.record(delivered_at=iso(NOW - timedelta(minutes=30)), announced=announced,
                    required_since=iso(NOW - timedelta(minutes=15)))
        self.assertEqual(self.fact().state, "needs_attention")


class EndedAlertTests(Fixture):
    def test_a_cancelled_alert_and_its_leftover_generation_are_not_required(self):
        self.nws([warning_entry()])
        self.publish()
        self.nws([])                                                    # cancelled
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)
        self.assertIn("historical", fact.summary.lower())

    def test_an_expired_alert_is_not_required(self):
        self.nws([warning_entry(ends=iso(NOW - timedelta(minutes=1)), expires=iso(NOW - timedelta(minutes=1)),
                                valid_until=iso(NOW - timedelta(minutes=1)),
                                detail_until=iso(NOW - timedelta(minutes=1)))])
        self.record()
        self.assertEqual(self.fact().state, "not_applicable")


class SourceIndependenceTests(Fixture):
    def test_a_missing_nws_snapshot_is_unknown_never_all_clear(self):
        (self.data / "active_watches_warnings.json").unlink()
        self.record()
        fact = self.fact()
        self.assertEqual(fact.state, "degraded", fact.summary)
        self.assertNotEqual(fact.state, "not_applicable")

    def test_a_malformed_nws_snapshot_is_unknown(self):
        (self.data / "active_watches_warnings.json").write_text("{bad")
        self.record()
        self.assertEqual(self.fact().state, "degraded")

    def test_a_stale_empty_snapshot_does_not_confirm_there_are_no_alerts(self):
        self.nws([])
        old = (NOW - timedelta(hours=3)).timestamp()
        os.utime(self.data / "active_watches_warnings.json", (old, old))
        self.record()
        self.assertEqual(self.fact().state, "degraded")

    def test_an_amber_alert_is_required_independently_of_the_nws_source(self):
        self.amber([{"identifier": "KS-1", "event_code": "CAE", "event": "Child Abduction Emergency",
                     "sender_name": "KBI", "text": "Missing child.", "text_core": "Missing child.",
                     "expires": iso(NOW + timedelta(hours=2)), "areas": ["Ottawa"]}])
        self.record(sources={"nws": "ok", "amber": "ok"}, required_since=iso(NOW - timedelta(minutes=12)))
        fact = self.fact()
        self.assertEqual(fact.state, "needs_attention", fact.summary)

    def test_a_failing_amber_retrieval_does_not_hide_a_published_nws_announcement(self):
        self.amber([], enabled=True)
        write_json(self.data / "amber_fetch_status.json", {"ok": False, "checked_at": iso(NOW),
                                                           "failing_since": iso(NOW - timedelta(hours=2)),
                                                           "error": "timeout"})
        self.nws([warning_entry()])
        self.publish(sources={"nws": "ok", "amber": "ok"})
        self.assertEqual(self.fact().state, "ready")

    def test_a_failing_amber_retrieval_leaves_an_otherwise_quiet_state_unknown(self):
        self.amber([], enabled=True)
        write_json(self.data / "amber_fetch_status.json", {"ok": False, "checked_at": iso(NOW),
                                                           "failing_since": iso(NOW - timedelta(hours=2)),
                                                           "error": "timeout"})
        self.record(sources={"nws": "ok", "amber": "ok"})
        self.assertEqual(self.fact().state, "degraded")

    def test_a_switched_off_source_is_known_to_be_empty(self):
        WeatherConfig.objects.filter(pk=1).update(nws_alerts_enabled=False)
        self.nws([warning_entry()])
        self.record()
        self.assertEqual(self.fact().state, "not_applicable")

    def test_alert_areas_awaiting_confirmation_announce_nothing(self):
        WeatherConfig.objects.filter(pk=1).update(alert_confirmation_required=True, alerts_confirmed_at=None)
        self.nws([warning_entry()])
        self.record()
        self.assertEqual(self.fact().state, "not_applicable")


AMBER_ALERT = {"identifier": "KS-1", "event_code": "CAE", "event": "Child Abduction Emergency",
               "sender_name": "KBI", "text": "A child is missing.", "text_core": "A child is missing.",
               "expires": iso(NOW + timedelta(hours=2)), "areas": ["Ottawa"]}


class FirstReadableSourceBaselineTests(Fixture):
    """B3.1: a source that could not be read at the first run (``awaiting_baseline``) is taken as already read the
    first time it can be.  Health applies the coordinator's own policy (``wx_alert_decision.finish_baseline``)."""

    def coordinator_would_announce(self, state):
        """What the real coordinator's own baseline step leaves to announce from these records."""
        from weather_ingest.tests.test_speech_paths import wx_alert
        alerts, sources, _x = ws.effective_alerts(self.data, NOW, disabled=() if self.amber_on else ("amber",))
        with patch.object(wx_alert, "_write", side_effect=lambda st, **changes: {**st, **changes}):
            after = wx_alert._finish_baseline(state, alerts, sources)
        return decision.compose(after, alerts, sources, NOW, lambda: None), after["awaiting_baseline"]

    amber_on = False

    def test_a_previously_unavailable_nws_source_becoming_readable_with_active_alerts_needs_no_announcement(self):
        self.nws([warning_entry()])
        state = self.record(awaiting_baseline=["nws"], baseline=True, sources={"nws": "missing", "amber": "disabled"})
        required, waiting = self.coordinator_would_announce(state)
        self.assertEqual((required, waiting), ([], []))                  # the coordinator reads it as already announced
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)
        self.assertIn("first run or upgrade", fact.summary)

    def test_a_previously_unavailable_amber_source_becoming_readable_with_active_alerts_needs_no_announcement(self):
        self.amber_on = True
        self.amber([AMBER_ALERT])
        state = self.record(awaiting_baseline=["amber"], baseline=True,
                            sources={"nws": "ok", "amber": "missing"})
        required, waiting = self.coordinator_would_announce(state)
        self.assertEqual((required, waiting), ([], []))
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)

    def test_a_source_still_unreadable_stays_unknown_and_is_not_baselined(self):
        self.nws([warning_entry()])
        (self.data / "active_watches_warnings.json").unlink()
        self.amber([], enabled=True)
        self.record(awaiting_baseline=["nws"], baseline=True, sources={"nws": "missing", "amber": "ok"})
        fact = self.fact()
        self.assertEqual(fact.state, "degraded", fact.summary)
        self.assertEqual(fact.evidence["announcement"]["verdict"], decision.UNKNOWN)

    def test_a_later_alert_after_the_baseline_is_still_required(self):
        self.nws([warning_entry(), warning_entry(key="KTOP.TO.W.0002", text=FULL_TEXT + " More.",
                                                 text_core=FULL_TEXT + " More.", description="A second, different body.",
                                                 material={"event": "Tornado Warning", "text": "second"})])
        first = [a for a in ws.effective_alerts(self.data, NOW, disabled=("amber",))[0]
                 if a["key"] == "KTOP.TO.W.0001"]
        state = self.record(awaiting_baseline=["nws"], baseline=True, required_since=iso(NOW - timedelta(minutes=2)))
        # the baseline covers what was in the source when it first became readable; this entry is newer
        said = decision.with_announced({}, first)
        self.record(awaiting_baseline=[], announced=said, required_since=iso(NOW - timedelta(minutes=2)))
        fact = self.fact()
        self.assertEqual(fact.evidence["announcement"]["verdict"], decision.REQUIRED, fact.summary)
        self.assertEqual(fact.state, "not_applicable")

    def test_the_other_source_is_independent_of_the_waiting_one(self):
        """NWS waits for its baseline (and is readable: baselined); AMBER, not waiting, has a new alert: required."""
        self.nws([warning_entry()])
        self.amber([AMBER_ALERT])
        self.record(awaiting_baseline=["nws"], baseline=True, sources={"nws": "missing", "amber": "ok"},
                    required_since=iso(NOW - timedelta(minutes=2)))
        fact = self.fact()
        self.assertEqual(fact.evidence["announcement"]["verdict"], decision.REQUIRED, fact.summary)
        items = fact.evidence["announcement"]["items"]
        # What is asked for in full is AMBER's alert; the baselined NWS warning appears only as its reminder.
        self.assertEqual([i for i in items if i.startswith("full:")], ["full:amber:Child Abduction Emergency"])

    def test_the_assessment_does_not_write_the_baseline(self):
        self.nws([warning_entry()])
        state = self.record(awaiting_baseline=["nws"], baseline=True)
        before = (self.data / "wx_alert_state.json").read_bytes()
        self.fact()
        self.assertEqual((self.data / "wx_alert_state.json").read_bytes(), before)


class GenerationAllowanceTests(Fixture):
    """B3.2: one bounded allowance from when the coordinator first found the announcement required."""

    def amber_required(self, **record):
        self.amber([AMBER_ALERT])
        self.record(sources={"nws": "ok", "amber": "ok"}, **record)

    def test_a_newly_discovered_amber_alert_is_being_prepared_inside_the_allowance(self):
        self.amber_required(required_since=iso(NOW - timedelta(minutes=2)))
        fact = self.fact()
        self.assertEqual(fact.state, "not_applicable", fact.summary)
        self.assertIn("is being prepared", fact.summary)

    def test_a_newly_discovered_amber_alert_not_yet_seen_by_the_coordinator_is_allowed_from_its_poll(self):
        self.amber([AMBER_ALERT], polled=timedelta(seconds=40))
        self.record(sources={"nws": "ok", "amber": "ok"})
        fact = self.fact()
        self.assertEqual((fact.state, fact.evidence["announcement"]["due_evidence"]), ("not_applicable", "polled"))

    def test_an_nws_alert_issued_long_ago_but_just_discovered_is_allowed_from_its_discovery(self):
        entry = warning_entry(sent=iso(NOW - timedelta(hours=6)))
        self.nws([entry])
        self.record(required_since=iso(NOW - timedelta(seconds=45)))
        self.assertEqual(self.fact().state, "not_applicable")

    def test_a_generation_that_never_completes_is_critical_beyond_the_allowance(self):
        grace = decision.GENERATION_GRACE
        self.nws([warning_entry()])
        self.record(required_since=iso(NOW - grace + timedelta(seconds=5)))
        self.assertEqual(self.fact().state, "not_applicable")
        self.record(required_since=iso(NOW - grace - timedelta(seconds=5)))
        self.assertEqual(self.fact().state, "needs_attention")
        self.amber_required(required_since=iso(NOW - grace - timedelta(minutes=5)))
        self.assertEqual(self.fact().state, "needs_attention")

    def test_repeated_polling_and_a_refreshed_snapshot_never_extend_it(self):
        grace = decision.GENERATION_GRACE
        self.nws([warning_entry()], polled=timedelta(seconds=2))         # polled again just now, and again, and again
        self.record(required_since=iso(NOW - grace - timedelta(minutes=3)))
        self.assertEqual(self.fact().state, "needs_attention")
        self.amber([AMBER_ALERT], polled=timedelta(seconds=1))
        self.record(sources={"nws": "ok", "amber": "ok"}, required_since=iso(NOW - grace - timedelta(minutes=3)))
        self.assertEqual(self.fact().state, "needs_attention")

    def test_a_changed_requirement_keeps_the_original_onset(self):
        """The coordinator keeps ``required_since`` while nothing has been published, whatever the content."""
        grace = decision.GENERATION_GRACE
        self.nws([warning_entry(), warning_entry(key="KTOP.TO.W.0009", text=FULL_TEXT + " Again.",
                                                 text_core=FULL_TEXT + " Again.",
                                                 material={"event": "Tornado Warning", "text": "again"})])
        self.record(fingerprint="an-older-content", required_since=iso(NOW - grace - timedelta(seconds=30)))
        self.assertEqual(self.fact().state, "needs_attention")

    def test_an_explicit_failure_is_critical_at_once_inside_the_allowance(self):
        for failure in ("synthesis failed", "publication not confirmed: disk full",
                        "published audio identity no longer matches the destination",
                        "Engine synchronization nudge failed (refused); retried next cycle."):
            self.nws([warning_entry()])
            self.record(required_since=iso(NOW - timedelta(seconds=15)), last_error=failure)
            fact = self.fact()
            self.assertEqual(fact.state, "needs_attention", failure)
            self.assertIn(failure.split(":")[0].split(" (")[0], fact.summary)
        self.amber_required(required_since=iso(NOW - timedelta(seconds=15)), last_error="synthesis failed")
        self.assertEqual(self.fact().state, "needs_attention")

    def test_the_two_sources_are_judged_independently(self):
        """AMBER announcement required and observed 2 min ago while NWS cannot be read: still being prepared, and an
        NWS outage never ends or extends the AMBER allowance."""
        self.amber([AMBER_ALERT])
        (self.data / "active_watches_warnings.json").unlink()
        self.record(sources={"nws": "missing", "amber": "ok"}, required_since=iso(NOW - timedelta(minutes=2)))
        self.assertEqual(self.fact().state, "not_applicable")
        self.record(sources={"nws": "missing", "amber": "ok"}, required_since=iso(NOW - timedelta(minutes=20)))
        self.assertEqual(self.fact().state, "needs_attention")

    def test_a_published_generation_needs_no_allowance_whatever_the_onset(self):
        self.nws([warning_entry()])
        self.publish(required_since=iso(NOW - timedelta(hours=1)))
        self.assertEqual(self.fact().state, "ready")


class ReadOnlyTests(Fixture):
    def test_assessing_changes_nothing_on_disk_or_in_the_coordinator_record(self):
        self.nws([warning_entry()])
        self.record(required_since=iso(NOW - timedelta(minutes=12)))

        def listing():
            return sorted((str(p.relative_to(root)), p.stat().st_mtime_ns, p.stat().st_size)
                          for root in (self.data, self.lib) for p in root.rglob("*") if p.is_file())

        before, tracks = listing(), Track.objects.count()
        self.fact()
        self.fact()
        self.assertEqual((listing(), Track.objects.count()), (before, tracks))


class DecisionModuleContractTests(TestCase):
    """The shared decision: one rule for the coordinator and for Weather Health, no engine dependency, and its
    allowance numbers tied to the code that gives them meaning."""

    ROOT = Path(__file__).resolve().parents[2]

    def test_the_allowance_is_one_poll_cycle_plus_one_coordinator_run_as_those_are_configured(self):
        timer = (self.ROOT / "deploy" / "wx-update-local-data.timer").read_text()
        self.assertIn("OnCalendar=*-*-* *:00/5:30", timer)               # every five minutes
        self.assertEqual(decision.POLL_CADENCE_SECONDS, 5 * 60)
        updater = (self.ROOT / "weather_ingest" / "update_local_wx_data.py").read_text()
        self.assertIn(f"COORDINATOR_TIMEOUT_SECONDS = {decision.COORDINATOR_TIMEOUT_SECONDS}", updater)
        self.assertEqual(decision.GENERATION_GRACE,
                         timedelta(seconds=decision.POLL_CADENCE_SECONDS + decision.COORDINATOR_TIMEOUT_SECONDS))

    def test_the_coordinator_delegates_to_the_shared_decision_unchanged(self):
        from weather_ingest.tests.test_speech_paths import wx_alert        # the coordinator, as its own tests import it
        alerts, sources, _x = ws.effective_alerts(self._data([advisory_entry(), warning_entry()]), NOW)
        state = {"announced": {}, "active": False}
        shared = decision.compose(state, alerts, sources, NOW, lambda: None)
        self.assertEqual(wx_alert.compose(state, alerts, sources, NOW), shared)
        self.assertEqual([i["kind"] for i in shared], [ws.FULL, ws.REMINDER])      # the warning in full, then the advisory's reminder

    def test_the_engine_side_modules_do_not_import_it(self):
        """Weather Health and the coordinator (Gunicorn, Monitoring and a subprocess per poll) use it; the audio
        engine's playout does not, so changing it needs no engine restart."""
        for relative in ("library/services/wx_alert_playout.py", "isadoraair/wx_alert_state.py"):
            self.assertNotIn("wx_alert_decision", (self.ROOT / relative).read_text(), relative)
        engine = [p for p in self.ROOT.rglob("*.py") if "wx_alert_decision" in p.read_text(errors="ignore")
                  and "tests" not in p.parts]
        self.assertEqual(sorted(p.relative_to(self.ROOT).as_posix() for p in engine),
                         ["weather/diagnostics.py", "weather_ingest/wx_alert.py"])

    def _data(self, entries):
        folder = Path(tempfile.mkdtemp(prefix="wx-req-contract-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, True))
        write_json(folder / "active_watches_warnings.json", entries)
        return folder
