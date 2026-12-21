"""r0137: the combined Weather/AMBER spoken-alert coordinator (wx_alert.py).

Pure unit coverage, no Django, no network, no TTS/ffmpeg: rendering, publication and the engine nudge are
replaced by recording doubles; snapshots, the state record and the published file live in a private temporary
directory.  The publication double replaces the canonical file the way publish_weather_asset does (same-directory
copy, atomic rename, mtime preserved).
"""
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT.parent))
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "lib"))

from isadoraair import wx_alert_state  # noqa: E402
from weather_ingest.tests.test_speech_paths import wx_alert, amber_alert  # noqa: E402,F401  (patched import)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


NOW = datetime.now(timezone.utc)
LATER = NOW + timedelta(hours=2)


def nws(key, text, *, event="Tornado Warning", expires=LATER, ends=None):
    return {"event": event, "text": text, "text_core": text, "key": key,
            "expires": iso(expires) if expires else None, "ends": iso(ends) if ends else None}


def amber(identifier, text, *, event="Child Abduction Emergency", expires=LATER):
    return {"identifier": identifier, "event": event, "event_code": "CAE", "headline": "AMBER Alert",
            "text": text, "text_core": text, "expires": iso(expires) if expires else None, "areas": ["020169"]}


class CoordinatorHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="isadoraair-wxalert-coordinator-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.library_root = self.tmp / "music"
        self.dest = wx_alert_state.audio_path(self.library_root)
        self.rendered = []          # spoken texts of every rendered candidate
        self.published = []         # spoken texts of every publication
        self.nudges = 0
        self.publish_error = None
        self.on_render = None
        self.during_deliver = None
        self.after_deliver = None
        self.amber_cfg = {"enabled": True}
        self.weather_cfg = {}
        self.aired = {}             # published_at -> air start (the engine's played_at)
        patches = [
            patch.object(wx_alert, "SOURCE_DIR", self.tmp),
            patch.object(wx_alert, "STATE_FILE", self.tmp / "wx_alert_state.json"),
            patch.object(wx_alert, "LOCKFILE", self.tmp / ".lock"),
            patch.object(wx_alert, "TMP_DIR", str(self.tmp / "render")),
            patch.object(wx_alert.delivery, "LIBRARY_ROOT", self.library_root),
            patch.object(wx_alert, "render", side_effect=self._render),
            patch.object(wx_alert, "deliver", side_effect=self._deliver),
            patch.object(wx_alert, "fire_insert_urgent", side_effect=self._nudge),
            patch.object(wx_alert, "load_weather_config", side_effect=lambda: {
                "amber_enabled": self.amber_cfg["enabled"], **self.weather_cfg}),
            patch.object(wx_alert.delivery, "alert_aired_at", side_effect=lambda at: self.aired.get(at)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    # -- doubles -----------------------------------------------------------------------------------
    def _render(self, alerts):
        texts = [a["text"] for a in alerts]
        self.rendered.append(texts)
        out = self.tmp / f"candidate-{len(self.rendered)}.flac"
        out.write_text("|".join(texts))
        if self.on_render:
            self.on_render()
        return str(out), {"name": "Max"}

    def _deliver(self, local_path, category_code, filename, **kwargs):
        if self.during_deliver:
            self.during_deliver()          # another poller commits while publication runs
        if self.publish_error:
            raise self.publish_error
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        staging = self.dest.parent / ".staging"
        shutil.copy2(local_path, staging)
        staging.replace(self.dest)
        self.published.append(Path(local_path).read_text().split("|"))
        audio = wx_alert_state.audio_identity(self.dest)
        if self.after_deliver:
            self.after_deliver()
        self.assertTrue(kwargs["with_audio_identity"])
        return self.dest, audio

    def _nudge(self):
        self.nudges += 1

    # -- helpers -----------------------------------------------------------------------------------
    def sources(self, nws_entries=None, amber_entries=None):
        if nws_entries is not None:
            (self.tmp / "active_watches_warnings.json").write_text(json.dumps(nws_entries))
        if amber_entries is not None:
            (self.tmp / "active_amber_alerts.json").write_text(json.dumps(amber_entries))

    def state(self):
        state, error = wx_alert_state.read_state(self.tmp / "wx_alert_state.json")
        self.assertIsNone(error)
        return state

    def run_pass(self, now=None):
        return wx_alert.coordinate(now=now)

    def engine_may_play(self, now=None):
        """What the engine's deck-open/sync decision says about the published generation right now."""
        state = self.state()
        decision = wx_alert_state.playback_decision(
            state, wx_alert_state.audio_identity(self.dest), now or datetime.now(timezone.utc), self.tmp)
        return decision

    def baseline(self):
        self.sources([], [])
        self.assertTrue(self.run_pass())
        self.assertTrue(self.state()["baseline"])


class CombinedAnnouncementTests(CoordinatorHarness):
    def setUp(self):
        super().setUp()
        self.baseline()

    def test_nws_only_announcement(self):
        self.sources([nws("TOP.TO.W.0042", "A tornado warning is in effect.")], [])
        self.assertTrue(self.run_pass())
        self.assertEqual(self.published, [["A tornado warning is in effect."]])
        state = self.state()
        self.assertEqual((state["generation"], state["active"], self.nudges), (1, True, 1))
        self.assertEqual(state["audio"], wx_alert_state.audio_identity(self.dest))

    def test_amber_only_announcement(self):
        self.sources([], [amber("CAP-1", "An AMBER alert has been issued.")])
        self.run_pass()
        self.assertEqual(self.published, [["An AMBER alert has been issued."]])
        self.assertTrue(self.state()["active"])

    def test_combined_announcement_is_nws_then_amber_in_one_recording(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [amber("CAP-1", "Amber text.")])
        self.run_pass()
        self.assertEqual(self.published, [["Tornado text.", "Amber text."]])
        self.assertEqual(sorted(p.name for p in self.dest.parent.iterdir()), ["wx_alert.flac"])

    def test_amber_arriving_rebuilds_one_announcement_containing_both(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        self.run_pass()
        self.sources(None, [amber("CAP-1", "Amber text.")])
        self.run_pass()
        self.assertEqual(self.published, [["Tornado text."], ["Tornado text.", "Amber text."]])
        self.assertEqual(self.state()["generation"], 2)

    def test_nws_text_change_with_unchanged_identity_republishes(self):
        self.sources([nws("TOP.TO.W.1", "Tornado until 4 PM.")], [])
        self.run_pass()
        self.sources([nws("TOP.TO.W.1", "Tornado until 4 PM. Take shelter in a basement now.")], None)
        self.run_pass()
        self.assertEqual(len(self.published), 2)
        self.assertEqual(self.published[-1], ["Tornado until 4 PM. Take shelter in a basement now."])

    def test_amber_text_change_with_unchanged_cap_identifier_republishes(self):
        self.sources([], [amber("CAP-1", "Suspect vehicle a blue sedan.")])
        self.run_pass()
        self.sources(None, [amber("CAP-1", "Suspect vehicle a red pickup.")])
        self.run_pass()
        self.assertEqual(self.published[-1], ["Suspect vehicle a red pickup."])

    def test_one_source_changing_keeps_the_other_sources_active_alerts(self):
        self.sources([nws("TOP.BZ.W.3", "Blizzard text.")], [amber("CAP-1", "Amber one.")])
        self.run_pass()
        self.sources(None, [amber("CAP-1", "Amber one."), amber("CAP-2", "Amber two.")])
        self.run_pass()
        self.assertEqual(self.published[-1], ["Blizzard text.", "Amber one.", "Amber two."])

    def test_unchanged_content_neither_renders_nor_publishes_again_but_re_nudges(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [amber("CAP-1", "Amber text.")])
        self.run_pass()
        for _ in range(3):
            self.assertTrue(self.run_pass())
        self.assertEqual((len(self.rendered), len(self.published)), (1, 1))
        self.assertEqual(self.state()["generation"], 1)
        self.assertEqual(self.nudges, 4)          # idempotent synchronization nudges only

    def test_feed_order_does_not_change_the_fingerprint(self):
        a, b = amber("CAP-A", "Amber A."), amber("CAP-B", "Amber B.")
        self.sources([], [a, b])
        self.run_pass()
        self.sources(None, [b, a])
        self.run_pass()
        self.assertEqual(len(self.published), 1)

    def test_one_expired_alert_is_removed_from_the_replacement_audio(self):
        soon = NOW + timedelta(minutes=10)
        self.sources([nws("TOP.TO.W.1", "Tornado text.", expires=soon)], [amber("CAP-1", "Amber text.")])
        self.run_pass(now=NOW)
        self.run_pass(now=soon + timedelta(seconds=1))      # feed outage: the snapshot still lists it
        self.assertEqual(self.published, [["Tornado text.", "Amber text."], ["Amber text."]])
        state = self.state()
        self.assertEqual(state["generation"], 2)
        self.assertEqual(state["valid_until"], iso(LATER))

    def test_all_alerts_expired_or_cancelled_makes_the_announcement_inactive_without_rendering(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        self.run_pass()
        self.sources([], None)
        self.run_pass()
        state = self.state()
        self.assertEqual((state["active"], state["generation"], state["fingerprint"]), (False, 2, ""))
        self.assertEqual(len(self.rendered), 1)
        self.assertEqual(self.nudges, 1)

    def test_valid_until_is_the_earliest_authoritative_deadline_and_refreshes_without_speech(self):
        first = NOW + timedelta(hours=1)
        self.sources([nws("TOP.WS.W.9", "Winter storm text.", expires=first, ends=NOW + timedelta(days=2))], [])
        self.run_pass(now=NOW)
        self.assertEqual(self.state()["valid_until"], iso(first))
        extended = NOW + timedelta(hours=4)
        self.sources([nws("TOP.WS.W.9", "Winter storm text.", expires=extended, ends=NOW + timedelta(days=2))], None)
        self.run_pass(now=NOW)
        self.assertEqual(self.state()["valid_until"], iso(extended))
        self.assertEqual(len(self.published), 1)

    def test_an_alert_without_any_authoritative_expiration_is_conservatively_excluded(self):
        self.sources([], [amber("CAP-1", "Amber text.", expires=None)])
        self.run_pass()
        self.assertEqual(self.published, [])
        self.assertIn(["amber", "CAP-1", "no authoritative expiration"], self.state()["excluded"])

    def test_a_to_b_to_a_is_three_genuine_announcements(self):
        for text in ("Content A.", "Content B.", "Content A."):
            self.sources([nws("TOP.TO.W.1", text)], [])
            self.run_pass()
        self.assertEqual(self.published, [["Content A."], ["Content B."], ["Content A."]])
        self.assertEqual(self.state()["generation"], 3)

    def test_repeated_publications_never_accumulate_versioned_files(self):
        for i in range(4):
            self.sources([nws("TOP.TO.W.1", f"Revision {i}.")], [])
            self.run_pass()
        self.assertEqual(sorted(p.name for p in self.dest.parent.iterdir()), ["wx_alert.flac"])


class FailureAndConcurrencyTests(CoordinatorHarness):
    def setUp(self):
        super().setUp()
        self.baseline()

    def test_an_unreadable_amber_snapshot_does_not_stop_an_nws_cancellation(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        self.run_pass()
        (self.tmp / "active_amber_alerts.json").write_text("{not json")
        self.sources([], None)
        self.assertFalse(self.run_pass())                         # reported
        state = self.state()
        self.assertEqual((state["generation"], state["active"]), (2, False))
        self.assertTrue(state["sources"]["amber"].startswith("malformed"))

    def test_a_lost_amber_snapshot_after_a_publication_keeps_both_until_their_deadlines(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [amber("CAP-1", "Amber text.")])
        self.run_pass()
        before = self.state()
        (self.tmp / "active_amber_alerts.json").unlink()          # unexpected local loss, AMBER enabled
        self.assertTrue(self.run_pass())
        after = self.state()
        self.assertEqual({k: after[k] for k in ("generation", "fingerprint", "active", "audio")},
                         {k: before[k] for k in ("generation", "fingerprint", "active", "audio")})
        self.assertEqual(after["sources"], {"nws": "ok", "amber": "missing"})
        self.assertTrue(self.engine_may_play().allowed)
        self.assertFalse(self.engine_may_play(now=LATER + timedelta(seconds=1)).allowed)
        self.sources(None, [amber("CAP-1", "Amber text.")])       # restored, unchanged content
        self.run_pass()
        self.assertEqual(len(self.published), 1)                  # no replay
        self.assertEqual(self.state()["sources"], {"nws": "ok", "amber": "ok"})

    def test_a_lost_nws_snapshot_never_withdraws_or_shrinks_the_announcement(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [amber("CAP-1", "Amber text.")])
        self.run_pass()
        (self.tmp / "active_watches_warnings.json").unlink()
        self.run_pass()
        self.assertEqual(len(self.published), 1)                  # not republished as AMBER-only
        self.assertTrue(self.state()["active"])
        self.assertTrue(self.engine_may_play().allowed)           # retained until its own deadline
        self.assertFalse(self.engine_may_play(now=LATER + timedelta(seconds=1)).allowed)

    def test_publication_failure_keeps_the_previous_generation_and_retries_next_pass(self):
        self.sources([nws("TOP.TO.W.1", "First.")], [])
        self.run_pass()
        before = self.state()
        self.sources([nws("TOP.TO.W.1", "Second.")], None)
        self.publish_error = RuntimeError("publish_weather_asset exited 1")
        self.assertFalse(self.run_pass())
        failed = self.state()
        self.assertEqual({k: failed[k] for k in ("generation", "fingerprint", "audio", "published_at")},
                         {k: before[k] for k in ("generation", "fingerprint", "audio", "published_at")})
        self.assertIn("publication not confirmed", failed["last_error"])
        self.publish_error = None
        self.assertTrue(self.run_pass())
        self.assertEqual(self.published, [["First."], ["Second."]])
        self.assertEqual((self.state()["generation"], self.state()["last_error"]), (2, None))
        self.assertTrue(self.run_pass())
        self.assertEqual(len(self.published), 2)                # no duplicate after the retry

    def test_a_failed_nudge_does_not_republish_and_is_retried_by_the_next_pass(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        with patch.object(wx_alert, "fire_insert_urgent", side_effect=RuntimeError("queue full")):
            self.assertFalse(self.run_pass())
            self.assertIn("nudge failed", self.state()["last_error"])
            self.assertFalse(self.run_pass())             # unchanged pending generation fails again
            self.assertIn("queue full", self.state()["last_error"])
        self.assertEqual(self.state()["generation"], 1)
        self.assertTrue(self.state()["active"])
        self.assertIsNone(self.state()["delivered_at"])
        self.assertTrue(self.run_pass())
        self.assertIsNone(self.state()["last_error"])
        self.assertEqual((len(self.published), self.nudges), (1, 1))

    def test_a_source_update_during_synthesis_discards_the_obsolete_candidate(self):
        self.sources([nws("TOP.TO.W.1", "Old text.")], [])
        self.on_render = lambda: self.sources([nws("TOP.TO.W.1", "Newer text.")], None)
        self.assertTrue(self.run_pass())
        self.assertEqual(self.published, [])
        self.assertTrue(self.state()["baseline"])                 # nothing advanced
        self.on_render = None
        self.run_pass()
        self.assertEqual(self.published, [["Newer text."]])

    def test_an_externally_replaced_file_is_republished_on_the_next_unchanged_pass(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        self.run_pass()
        time.sleep(0.01)
        self.dest.write_text("something else")                    # not the recorded generation's audio
        self.run_pass()
        self.assertEqual(len(self.published), 2)
        self.assertEqual(self.state()["audio"], wx_alert_state.audio_identity(self.dest))

    def test_a_second_coordinator_waits_for_the_lock_instead_of_being_dropped(self):
        holder = wx_alert.acquire_lock(self.tmp / ".lock")
        released = threading.Timer(0.6, holder.close)
        released.start()
        started = time.monotonic()
        second = wx_alert.acquire_lock(self.tmp / ".lock", wait_seconds=5)
        self.assertGreaterEqual(time.monotonic() - started, 0.4)
        second.close()

    def test_lock_wait_is_bounded(self):
        holder = wx_alert.acquire_lock(self.tmp / ".lock")
        self.addCleanup(holder.close)
        with self.assertRaises(wx_alert.CoordinatorLockTimeout):
            wx_alert.acquire_lock(self.tmp / ".lock", wait_seconds=0.6)


class FirstRunTests(CoordinatorHarness):
    def test_first_run_records_current_alerts_as_an_unannounced_baseline_then_announces_changes(self):
        self.sources([nws("TOP.TO.W.1", "Already active at install.")], [])
        self.assertTrue(self.run_pass())
        state = self.state()
        self.assertEqual((state["baseline"], state["active"], state["generation"]), (True, False, 0))
        self.run_pass()
        self.assertEqual((self.published, self.nudges), ([], 0))
        self.sources([nws("TOP.TO.W.1", "Already active at install."), nws("TOP.SV.W.2", "New storm.")], None)
        self.run_pass()
        self.assertEqual(self.published, [["New storm."]])         # iWeather: what aired before is not read again
        self.assertEqual((self.state()["active"], self.state()["generation"]), (True, 1))

    def test_a_pre_upgrade_nws_snapshot_is_baselined_when_the_nws_poll_rewrites_it(self):
        legacy = [{"event": "Tornado Warning", "text": "Active at install.", "text_core": "Active at install."}]
        self.sources(legacy, [amber("CAP-1", "Amber at install.")])
        self.assertTrue(self.run_pass())                     # the AMBER poll ran first after installation
        self.assertEqual(self.state()["awaiting_baseline"], ["nws"])
        self.sources([nws("TOP.TO.W.1", "Active at install.")], None)
        self.run_pass()
        self.assertTrue(self.state()["baseline"])
        self.run_pass()
        self.assertEqual((self.published, self.nudges), ([], 0))   # alerts present at install stay silent

    def test_a_malformed_state_record_is_rebuilt_and_announces_current_content(self):
        (self.tmp / "wx_alert_state.json").write_text("{broken")
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        self.run_pass()
        self.assertEqual(self.published, [["Tornado text."]])



class SourceChangeDuringPublicationTests(CoordinatorHarness):
    """Finding 2: a poller commits newer source content while deliver() publishes (or right after), so the
    generation being recorded is already obsolete. It must never receive playback authorization."""

    def setUp(self):
        super().setUp()
        self.baseline()

    def publish_while(self, change, *, nws_entries, amber_entries):
        self.sources(nws_entries, amber_entries)
        self.during_deliver = change
        self.assertTrue(self.run_pass())
        self.during_deliver = None
        return self.state()

    def test_an_nws_cancellation_during_publication(self):
        state = self.publish_while(lambda: self.sources([], None),
                                   nws_entries=[nws("TOP.TO.W.1", "Tornado text.")], amber_entries=[])
        self.assertTrue(state["active"])                          # the file + record describe what was published
        decision = self.engine_may_play()
        self.assertFalse(decision.allowed)
        self.assertIn("sources changed", decision.reason)
        self.assertEqual(self.nudges, 0)
        self.run_pass()                                           # the pass the cancelling poller started
        self.assertFalse(self.state()["active"])
        self.assertFalse(self.engine_may_play().allowed)

    def test_an_amber_cancellation_during_publication(self):
        self.publish_while(lambda: self.sources(None, []),
                           nws_entries=[nws("TOP.TO.W.1", "Tornado text.")],
                           amber_entries=[amber("CAP-1", "Amber text.")])
        self.assertFalse(self.engine_may_play().allowed)
        self.run_pass()
        self.assertEqual(self.published[-1], ["Tornado text."])
        self.assertTrue(self.engine_may_play().allowed)

    def test_a_meaningful_text_update_during_publication(self):
        self.publish_while(lambda: self.sources([nws("TOP.TO.W.1", "Tornado, now a large tornado.")], None),
                           nws_entries=[nws("TOP.TO.W.1", "Tornado text.")], amber_entries=[])
        self.assertFalse(self.engine_may_play().allowed)
        self.run_pass()
        self.assertEqual(self.published[-1], ["Tornado, now a large tornado."])
        self.assertTrue(self.engine_may_play().allowed)
        self.assertEqual(self.nudges, 1)                          # only the current generation was nudged

    def test_an_update_after_publication_commits_but_before_its_replacement(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        self.run_pass()
        self.assertTrue(self.engine_may_play().allowed)
        self.sources([nws("TOP.TO.W.1", "Tornado text."), nws("TOP.SV.W.2", "Severe storm.")], None)
        decision = self.engine_may_play()                         # coordinator has not run yet
        self.assertFalse(decision.allowed)
        self.assertIn("replacement pending", decision.reason)

    def test_expiry_between_coordinator_passes_is_refused_without_waiting_for_the_record(self):
        soon = NOW + timedelta(minutes=5)
        self.sources([nws("TOP.TO.W.1", "Short.", expires=soon), nws("TOP.BZ.W.2", "Blizzard.")], [])
        self.run_pass(now=NOW)
        self.assertTrue(self.engine_may_play(now=NOW).allowed)
        self.assertFalse(self.engine_may_play(now=soon + timedelta(seconds=1)).allowed)

    def test_expiration_during_render_discards_the_candidate(self):
        soon = NOW + timedelta(minutes=5)
        self.sources([nws("TOP.TO.W.1", "Short.", expires=soon)], [])
        with patch.object(wx_alert_state, "now_utc", side_effect=(NOW, soon)):
            self.assertTrue(self.run_pass())
        self.assertEqual(self.rendered, [["Short."]])
        self.assertEqual(self.published, [])

    def test_expiration_during_publication_refuses_the_committed_generation(self):
        soon = NOW + timedelta(minutes=5)
        self.sources([nws("TOP.TO.W.1", "Short.", expires=soon)], [])
        with patch.object(wx_alert_state, "now_utc", return_value=NOW) as clock:
            self.during_deliver = lambda: setattr(clock, "return_value", soon)
            self.assertTrue(self.run_pass())
        self.assertEqual(self.published, [["Short."]])
        self.assertEqual(self.nudges, 0)
        self.assertIn("expired", self.engine_may_play(now=soon).reason)

    def test_destination_swapped_after_success_does_not_bind_the_replacement_to_the_generation(self):
        self.sources([nws("TOP.TO.W.1", "New announcement.")], [])
        self.after_deliver = lambda: self.dest.write_bytes(b"something else")
        self.assertFalse(self.run_pass())
        self.assertEqual(self.state()["generation"], 0)
        self.assertEqual(self.nudges, 0)
        self.assertIn("identity no longer matches", self.state()["last_error"])

    def test_multiple_pollers_updating_near_simultaneously(self):
        changes = iter([lambda: self.sources(None, [amber("CAP-1", "Amber.")]),
                        lambda: self.sources([nws("TOP.TO.W.1", "Tornado v2.")], None)])
        self.sources([nws("TOP.TO.W.1", "Tornado v1.")], [])
        self.during_deliver = lambda: next(changes, lambda: None)()
        self.run_pass()                          # publishes v1 while AMBER commits
        self.run_pass()                          # publishes v1+AMBER while NWS commits v2
        self.during_deliver = None
        self.assertFalse(self.engine_may_play().allowed)
        self.run_pass()
        self.assertEqual(self.published[-1], ["Tornado v2.", "Amber."])
        self.assertTrue(self.engine_may_play().allowed)

    def test_an_unchanged_or_retried_pass_during_the_transition_never_nudges_obsolete_audio(self):
        self.publish_while(lambda: self.sources([], None),
                           nws_entries=[nws("TOP.TO.W.1", "Tornado text.")], amber_entries=[])
        nudges = self.nudges
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.nudges, nudges)
        self.assertFalse(self.engine_may_play().allowed)


class SourceStateInitializationTests(CoordinatorHarness):
    """Finding 5: a missing snapshot is unknown, never an authoritative empty set."""

    def remove(self, source):
        (self.tmp / wx_alert_state.SOURCE_FILES[source]).unlink(missing_ok=True)

    def test_both_sources_present_initialize_the_baseline(self):
        self.sources([nws("TOP.TO.W.1", "At install.")], [amber("CAP-1", "Amber at install.")])
        self.run_pass()
        self.assertTrue(self.state()["baseline"])
        self.assertEqual(self.state()["sources"], {"nws": "ok", "amber": "ok"})

    def test_the_readable_source_is_baselined_without_waiting_for_the_other(self):
        for missing, entries in (("amber", ([nws("TOP.TO.W.1", "At install.")], None)),
                                 ("nws", (None, [amber("CAP-1", "Amber at install.")]))):
            with self.subTest(missing=missing):
                (self.tmp / "wx_alert_state.json").unlink(missing_ok=True)
                self.sources(*entries)
                self.remove(missing)
                self.assertTrue(self.run_pass())
                state = self.state()
                self.assertEqual((state["baseline"], state["awaiting_baseline"]), (True, [missing]))
                self.assertEqual(self.published, [])

    def test_explicitly_disabled_amber_is_an_authoritative_empty_source(self):
        self.amber_cfg = {"enabled": False}
        self.sources([nws("TOP.TO.W.1", "At install.")], None)
        self.remove("amber")
        self.run_pass()
        self.assertEqual(self.state()["sources"], {"nws": "ok", "amber": "disabled"})
        self.sources([nws("TOP.TO.W.1", "At install."), nws("TOP.SV.W.2", "New storm.")], None)
        self.run_pass()
        self.assertEqual(self.published, [["New storm."]])
        self.assertTrue(self.engine_may_play().allowed)            # the engine honours the recorded "disabled"

    def test_a_late_second_source_never_replays_preexisting_alerts(self):
        self.sources([nws("TOP.TO.W.1", "At install.")], None)
        self.remove("amber")
        self.run_pass()                                            # AMBER unknown
        self.sources(None, [amber("CAP-1", "Amber at install.")])
        self.run_pass()                                            # AMBER's own baseline, silent
        self.run_pass()
        self.assertEqual((self.published, self.nudges), ([], 0))
        self.assertEqual(self.state()["awaiting_baseline"], [])
        self.sources(None, [amber("CAP-1", "Amber at install."), amber("CAP-2", "Second child.")])
        self.run_pass()
        self.assertEqual(self.published, [["Second child."]])

    def test_a_malformed_snapshot_is_reported_and_the_other_source_is_announced(self):
        self.sources([], [])
        self.run_pass()
        (self.tmp / "active_amber_alerts.json").write_text("[{broken")
        self.sources([nws("TOP.TO.W.1", "New warning.")], None)
        self.assertFalse(self.run_pass())
        self.assertEqual(self.published, [["New warning."]])
        self.assertTrue(self.engine_may_play().allowed)

    def test_first_genuine_change_after_a_complete_baseline_is_announced_once(self):
        self.sources([nws("TOP.TO.W.1", "At install.")], [amber("CAP-1", "Amber at install.")])
        self.run_pass()
        self.sources(None, [amber("CAP-1", "Amber at install."), amber("CAP-2", "Second child.")])
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.published, [["Second child."]])
        self.assertEqual(self.nudges, 2)                           # publication + one idempotent re-nudge


class SwitchedOffSourceTests(CoordinatorHarness):
    def test_nws_off_is_honoured_over_the_snapshot_left_on_disk(self):
        for switch in ({"nws_alerts_enabled": False}, {"alerts_enabled": False}):
            with self.subTest(switch=switch):
                (self.tmp / "wx_alert_state.json").unlink(missing_ok=True)
                self.published.clear()
                self.weather_cfg = {}
                self.baseline()
                self.sources([nws("TOP.TO.W.1", "Tornado.")], [amber("CAP-1", "Child.")])
                self.run_pass()
                self.weather_cfg = switch
                self.run_pass()
                self.assertEqual([p for p in self.published[-1] if "Tornado" in p], [])
                self.assertEqual(self.state()["sources"]["nws"], "disabled")


class SourceIndependenceTests(CoordinatorHarness):
    """iWeather Release C: trouble with either source never suppresses the other."""

    def lose(self, source, how="missing"):
        path = self.tmp / wx_alert_state.SOURCE_FILES[source]
        if how == "missing":
            path.unlink()
        else:
            path.write_text(how)

    def both(self):
        self.baseline()
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [amber("CAP-1", "Amber text.")])
        self.run_pass()
        self.assertEqual(self.published, [["Tornado text.", "Amber text."]])

    def test_either_source_failing_lets_the_other_announce_something_new(self):
        for failed, healthy in (("nws", "amber"), ("amber", "nws")):
            for how in ("missing", "[{broken", '["text"]', '[{"key": "x", "identifier": "x", "text": 7}]'):
                with self.subTest(failed=failed, how=how):
                    (self.tmp / "wx_alert_state.json").unlink(missing_ok=True)
                    self.published.clear()
                    self.baseline()
                    self.lose(failed, how)
                    entry = nws("TOP.SV.W.2", "Healthy news.") if healthy == "nws" else amber("CAP-9", "Healthy news.")
                    self.sources(**{f"{healthy}_entries": [entry]})
                    self.run_pass()
                    self.assertEqual(self.published, [["Healthy news."]])
                    self.assertTrue(self.engine_may_play().allowed)

    def test_a_new_alert_is_announced_together_with_what_the_unreadable_source_still_had_pending(self):
        self.both()
        self.lose("nws")
        self.sources(None, [amber("CAP-1", "Amber text."), amber("CAP-2", "Second child.")])
        self.run_pass()
        self.assertEqual(self.published[-1], ["Tornado text.", "Amber text.", "Second child."])
        self.assertTrue(self.engine_may_play().allowed)

    def test_a_cancellation_from_the_healthy_source_applies_while_the_other_is_unreadable(self):
        self.both()
        self.lose("amber", "[{broken")
        self.sources([], None)
        self.run_pass()
        self.assertEqual(self.published[-1], ["Amber text."])
        self.assertTrue(self.engine_may_play().allowed)

    def test_retained_items_end_at_their_own_deadline(self):
        self.baseline()
        soon = NOW + timedelta(minutes=10)
        self.sources([nws("TOP.TO.W.1", "Tornado text.", expires=soon)], [])
        self.run_pass()
        self.lose("nws")
        self.run_pass()
        self.assertTrue(self.engine_may_play().allowed)
        self.run_pass(now=soon + timedelta(seconds=1))
        self.assertFalse(self.state()["active"])

    def test_with_both_unreadable_the_publication_stays_until_it_expires(self):
        self.both()
        before = self.state()
        self.lose("nws")
        self.lose("amber")
        self.run_pass()
        self.assertEqual(self.state()["generation"], before["generation"])
        self.assertTrue(self.engine_may_play().allowed)
        self.assertFalse(self.engine_may_play(now=LATER + timedelta(seconds=1)).allowed)

    def test_an_amber_alert_expiring_during_an_outage_is_not_announced_again(self):
        self.baseline()
        soon = NOW + timedelta(minutes=10)
        self.sources([], [amber("CAP-1", "Amber text.", expires=soon)])
        self.run_pass()
        after = soon + timedelta(minutes=1)                        # the snapshot was never refreshed
        self.run_pass(now=after)
        self.run_pass(now=after + timedelta(hours=1))
        self.assertEqual((len(self.published), self.state()["active"]), (1, False))
        self.assertFalse(self.engine_may_play(now=after).allowed)

    def test_recovery_reconciles_and_does_not_repeat_what_aired(self):
        self.both()
        self.aired[self.state()["published_at"]] = datetime.now(timezone.utc)
        self.run_pass()
        self.lose("nws")
        self.sources(None, [])
        self.run_pass()
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], None)  # back, unchanged
        self.run_pass()
        self.assertEqual(len(self.published), 1)

    def test_a_source_switched_off_is_empty_at_once_whatever_its_snapshot_says(self):
        for off, kept in (("nws", "Amber text."), ("amber", "Tornado text.")):
            with self.subTest(off=off):
                (self.tmp / "wx_alert_state.json").unlink(missing_ok=True)
                self.published.clear()
                self.weather_cfg, self.amber_cfg = {}, {"enabled": True}
                self.both()
                self.weather_cfg = {"nws_alerts_enabled": False} if off == "nws" else {}
                self.amber_cfg = {"enabled": off != "amber"}
                self.run_pass()
                self.assertEqual(self.state()["sources"][off], "disabled")
                self.assertEqual(self.published[-1], [kept])
                self.assertTrue(self.engine_may_play().allowed)


if __name__ == "__main__":
    unittest.main()


def record(key, description, *, event="Tornado Warning", ugc=("KSC169",), ends=None, detail=None, valid=None):
    """An iWeather NWS snapshot entry: full text, reminder lines, material and validity as the poller writes them."""
    ends = ends or LATER
    detail, valid = detail or ends, valid or ends
    article = "An" if event[0] in "AEIOU" else "A"
    opening = f"{article} {event} is in effect for Saline County."
    return {"event": event, "key": key, "text": f"{opening} {description}", "description": description,
            "expires": iso(detail), "ends": iso(ends), "detail_until": iso(detail), "valid_until": iso(valid),
            "reminder": opening,
            "reminder_stale": f"According to the last update from the National Weather Service, {opening}",
            "material": {"event": event, "description": description, "ends": iso(ends), "ugc": list(ugc)}}


class DeliveryTests(CoordinatorHarness):
    """iWeather: what has actually aired is never read in full again unless it changes materially."""

    def setUp(self):
        super().setUp()
        self.baseline()

    def air(self, at=None):
        """The engine aired the pending generation (its first real buffer) at ``at``."""
        state = self.state()
        self.assertTrue(state["active"])
        self.aired[state["published_at"]] = at or datetime.now(timezone.utc)

    def test_an_aired_announcement_is_retired_and_not_read_again(self):
        self.sources([record("TOP.TO.W.1", "Take cover.")], None)
        self.run_pass()
        self.air()
        self.assertTrue(self.run_pass())
        state = self.state()
        self.assertFalse(state["active"])
        self.assertIsNotNone(state["delivered_at"])
        self.assertIn("nws|TOP.TO.W.1", state["announced"])
        self.run_pass()
        self.assertEqual(len(self.published), 1)
        self.assertFalse(self.engine_may_play().allowed)

    def test_not_yet_aired_stays_pending_and_is_only_re_nudged(self):
        self.sources([record("TOP.TO.W.1", "Take cover.")], None)
        self.run_pass()
        self.run_pass()
        self.assertEqual((len(self.published), self.nudges), (1, 2))
        self.assertTrue(self.engine_may_play().allowed)

    def test_a_routine_update_after_it_aired_is_not_announced_but_a_material_one_is(self):
        self.sources([record("TOP.TO.W.1", "Take cover.")], None)
        self.run_pass()
        self.air()
        self.run_pass()
        routine = record("TOP.TO.W.1", "Take cover.")
        routine["text"] = routine["text"].replace("Saline County.", "Saline County until 6:45 PM.")
        smaller = dict(record("TOP.TO.W.1", "Take cover.", ugc=()), text=routine["text"])
        for entry in (routine, smaller):
            self.sources([entry], None)
            self.run_pass()
        self.assertEqual(len(self.published), 1)
        for name, entry in {"advice": record("TOP.TO.W.1", "Get to a basement now."),
                            "end": record("TOP.TO.W.1", "Take cover.", ends=LATER + timedelta(hours=1)),
                            "areas": record("TOP.TO.W.1", "Take cover.", ugc=("KSC169", "KSC143"))}.items():
            with self.subTest(name):
                count = len(self.published)
                self.sources([entry], None)
                self.run_pass()
                self.assertEqual(len(self.published), count + 1)
                self.air()
                self.run_pass()

    def test_a_new_alert_is_read_with_the_reminders_of_those_that_aired(self):
        self.sources([record("TOP.TO.W.1", "Take cover.")], None)
        self.run_pass()
        self.air()
        self.run_pass()
        self.sources([record("TOP.TO.W.1", "Take cover."),
                      record("TOP.SV.W.2", "Hail.", event="Severe Thunderstorm Warning")], None)
        self.run_pass()
        self.assertEqual(self.published[-1], ["A Severe Thunderstorm Warning is in effect for Saline County. Hail.",
                                              "A Tornado Warning is in effect for Saline County."])
        self.assertEqual([i["kind"] for i in self.state()["items"]], ["full", "reminder"])
        self.assertTrue(self.engine_may_play().allowed)

    def test_an_unaired_announcement_survives_another_alert_ending_before_it_airs(self):
        first, second = record("TOP.TO.W.1", "Take cover."), record("TOP.TO.W.2", "Also here.", ugc=("KSC143",))
        self.sources([first, second], None)
        self.run_pass()
        self.sources([first], None)
        self.assertFalse(self.engine_may_play().allowed)
        self.run_pass()
        self.assertEqual(self.published[-1], [first["text"]])
        self.assertEqual(self.state()["items"][0]["kind"], "full")
        self.assertTrue(self.engine_may_play().allowed)

    def test_a_new_alert_withholds_the_pending_generation_until_it_is_in_it(self):
        self.sources([record("TOP.TO.W.1", "Take cover.")], None)
        self.run_pass()
        self.air()
        self.run_pass()
        self.sources([record("TOP.TO.W.1", "Take cover.")], None)
        self.weather_cfg = {"timed_reminders_enabled": True, "timed_reminder_interval_minutes": 30}
        self.run_pass(now=datetime.now(timezone.utc) + timedelta(minutes=31))
        self.sources([record("TOP.TO.W.1", "Take cover."), record("TOP.SV.W.2", "Hail.", event="Severe Thunderstorm Warning")],
                     None)
        decision = self.engine_may_play()
        self.assertFalse(decision.allowed)
        self.assertIn("Severe Thunderstorm Warning is not in it yet", decision.reason)

    def test_delivery_that_cannot_be_asked_changes_nothing_and_is_retried(self):
        self.sources([record("TOP.TO.W.1", "Take cover.")], None)
        self.run_pass()
        with patch.object(wx_alert.delivery, "alert_aired_at", side_effect=RuntimeError("database down")):
            self.assertFalse(self.run_pass())
        state = self.state()
        self.assertTrue(state["active"])
        self.assertIn("delivery unknown", state["last_error"])
        self.assertEqual(state.get("announced"), {})
        self.air()
        self.assertTrue(self.run_pass())
        self.assertIsNone(self.state()["last_error"])

    def test_a_restart_never_replays_what_aired(self):
        self.sources([record("TOP.TO.W.1", "Take cover.")], None)
        self.run_pass()
        self.air()
        self.run_pass()
        self.aired.clear()                       # a new process: only the state record and the snapshots remain
        self.run_pass()
        self.assertEqual(len(self.published), 1)

    def test_after_its_message_expires_the_description_is_not_read(self):
        soon = datetime.now(timezone.utc) + timedelta(minutes=5)
        entry = record("TOP.WS.W.1", "Heavy snow.", event="Winter Storm Warning", detail=soon)
        self.sources([entry], None)
        later = soon + timedelta(minutes=1)
        self.assertTrue(self.run_pass(now=later))
        self.assertEqual(self.published, [])
        alerts, _sources, _excluded = wx_alert_state.effective_alerts(self.tmp, later)
        self.assertEqual((alerts[0]["text"], alerts[0]["reminder"]), ("", entry["reminder_stale"]))


class TimedReminders(CoordinatorHarness):
    def setUp(self):
        super().setUp()
        self.baseline()
        self.weather_cfg = {"timed_reminders_enabled": True, "timed_reminder_interval_minutes": 30}
        self.start = datetime.now(timezone.utc)
        self.sources([record("TOP.TO.W.1", "Take cover.", ends=self.start + timedelta(hours=4))], None)
        self.run_pass(now=self.start)
        self.air_at(self.start)
        self.run_pass(now=self.start)

    def air_at(self, at):
        self.aired[self.state()["published_at"]] = at

    def test_a_reminder_airs_once_the_interval_since_the_last_aired_alert_has_passed(self):
        self.run_pass(now=self.start + timedelta(minutes=29))
        self.assertEqual(len(self.published), 1)
        self.run_pass(now=self.start + timedelta(minutes=31))
        self.assertEqual(self.published[-1], ["A Tornado Warning is in effect for Saline County."])
        self.assertEqual(self.state()["items"][0]["kind"], "reminder")
        self.run_pass(now=self.start + timedelta(minutes=45))       # not aired yet: it stays, unchanged
        self.assertEqual(len(self.published), 2)
        self.air_at(self.start + timedelta(minutes=50))
        self.run_pass(now=self.start + timedelta(minutes=51))
        self.run_pass(now=self.start + timedelta(minutes=79))
        self.assertEqual(len(self.published), 2)
        self.run_pass(now=self.start + timedelta(minutes=81))
        self.assertEqual(len(self.published), 3)

    def test_an_initial_announcement_bypasses_the_interval_and_a_reminder_never_replaces_it(self):
        both = [record("TOP.TO.W.1", "Take cover.", ends=self.start + timedelta(hours=4)),
                record("TOP.SV.W.2", "Hail.", event="Severe Thunderstorm Warning", ugc=("KSC143",))]
        self.sources(both, None)
        self.run_pass(now=self.start + timedelta(minutes=5))
        self.assertEqual([i["kind"] for i in self.state()["items"]], ["full", "reminder"])
        self.run_pass(now=self.start + timedelta(minutes=40))       # reminders due, initial not aired
        self.assertEqual([i["kind"] for i in self.state()["items"]], ["full", "reminder"])
        self.assertEqual(len(self.published), 2)

    def test_off_means_no_timed_reminder(self):
        self.weather_cfg = {"timed_reminders_enabled": False, "timed_reminder_interval_minutes": 30}
        self.run_pass(now=self.start + timedelta(hours=2))
        self.assertEqual(len(self.published), 1)

    def test_amber_is_never_reminded(self):
        self.sources([], [amber("CAP-1", "Child taken.")])
        self.run_pass(now=self.start + timedelta(minutes=1))
        self.air_at(self.start + timedelta(minutes=1))
        self.run_pass(now=self.start + timedelta(minutes=2))
        self.run_pass(now=self.start + timedelta(minutes=90))
        self.assertEqual(self.published[-1], ["Child taken."])


class RequiredSinceTests(CoordinatorHarness):
    """Weather Health's bounded allowance is measured from ``required_since``: the first pass that found something
    required and not published.  It is not renewed by polls, retries or changed content, and ends with publication or
    with nothing required."""

    def setUp(self):
        super().setUp()
        self.baseline()

    def test_it_is_recorded_by_the_first_pass_and_cleared_by_publication(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        self.run_pass(now=NOW + timedelta(minutes=1))
        self.assertIsNone(self.state()["required_since"])               # published in that pass
        self.assertEqual(len(self.published), 1)

    def test_it_survives_failed_passes_and_changed_content_without_being_renewed(self):
        self.sources([nws("TOP.TO.W.1", "First.")], [])
        self.publish_error = RuntimeError("publish_weather_asset exited 1")
        first = NOW + timedelta(minutes=1)
        self.assertFalse(self.run_pass(now=first))
        recorded = self.state()["required_since"]
        self.assertEqual(wx_alert_state.parse_ts(recorded), wx_alert_state.parse_ts(first.isoformat()))
        self.assertIn("publication not confirmed", self.state()["last_error"])       # an explicit failure, at once
        self.sources([nws("TOP.TO.W.1", "First, changed.")], [amber("CAP-1", "Amber text.")])
        for minutes in (6, 11, 16):                                      # polled again and again, still failing
            self.assertFalse(self.run_pass(now=NOW + timedelta(minutes=minutes)))
            self.assertEqual(self.state()["required_since"], recorded)
        self.publish_error = None
        self.assertTrue(self.run_pass(now=NOW + timedelta(minutes=21)))
        self.assertIsNone(self.state()["required_since"])

    def test_it_is_cleared_when_nothing_is_required_any_more(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        self.publish_error = RuntimeError("down")
        self.assertFalse(self.run_pass(now=NOW + timedelta(minutes=1)))
        self.assertIsNotNone(self.state()["required_since"])
        self.sources([], [])                                              # cancelled before it could be published
        self.assertTrue(self.run_pass(now=NOW + timedelta(minutes=6)))
        self.assertIsNone(self.state()["required_since"])

    def test_a_republication_after_the_file_is_lost_starts_a_new_window(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        self.run_pass(now=NOW + timedelta(minutes=1))
        self.dest.unlink()
        self.publish_error = RuntimeError("down")
        self.assertFalse(self.run_pass(now=NOW + timedelta(minutes=30)))
        self.assertEqual(wx_alert_state.parse_ts(self.state()["required_since"]),
                         wx_alert_state.parse_ts((NOW + timedelta(minutes=30)).isoformat()))

    def test_an_unexpected_coordinator_failure_is_recorded_for_health(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        with patch.object(wx_alert, "coordinate", side_effect=RuntimeError("boom")):
            self.assertFalse(wx_alert.main())
        self.assertIn("RuntimeError", self.state()["last_error"])
        self.assertTrue(self.run_pass())                                  # and the next pass clears it
        self.assertIsNone(self.state()["last_error"])

    def test_an_older_record_without_it_still_works(self):
        self.sources([nws("TOP.TO.W.1", "Tornado text.")], [])
        self.run_pass()
        state = self.state()
        state.pop("required_since", None)
        state.pop("schema", None)
        wx_alert_state.write_state(self.tmp / "wx_alert_state.json", state)
        self.assertTrue(self.run_pass())
        self.assertEqual(len(self.published), 1)


class UpgradeTests(CoordinatorHarness):
    def test_an_r0165_record_is_replaced_silently(self):
        self.sources([record("TOP.TO.W.1", "Take cover.")], [])
        (self.tmp / "wx_alert_state.json").write_text(json.dumps(
            {"schema": 1, "generation": 7, "active": True, "fingerprint": "abc", "valid_until": iso(LATER)}))
        self.assertTrue(self.run_pass())
        self.run_pass()
        state = self.state()
        self.assertEqual((state["generation"], state["active"], self.published), (8, False, []))
        self.assertIn("nws|TOP.TO.W.1", state["announced"])
