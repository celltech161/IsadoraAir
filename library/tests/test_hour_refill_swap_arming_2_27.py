"""Roadmap 2.27 final: the operator Swap cause, the three-state installation
setting, and Hour Refill next to operational Cue Out.

Swaps go through the real replace_upcoming_item(). Installs go through the
real runner, installer and policy row; nothing patches install_permitted."""
import json
import tempfile
import time
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from library.models import HourRefillCause, HourRefillInstall, HourRefillPolicy, LogItem, PlaylistLog, Track
from library.services import hour_refill_arming as arming_mod
from library.services import hour_refill_causality as causality
from library.services import hour_refill_install as inst
from library.services import hour_refill_projection as proj
from library.services import hour_refill_proposal as svc
from library.services import hour_refill_runner as runner_mod
from library.services import hour_refill_status as status_mod
from library.services import cue_markers, playout_end, queue_replace
from library.tests.test_hour_refill_projection_2_27 import DAY as PDAY
from library.tests.test_hour_refill_projection_2_27 import at as pat
from library.tests.test_hour_refill_proposal_2_27 import at
from library.tests.test_hour_refill_runner_2_27 import RunnerFixtures
from library.tests.test_queue_swap import SwapFixtures
from monitoring.models import SystemEvent
from updatecenter.management.commands.updatecenter_probe import _serialize_exact_plan
from webrequests.models import SongRequest

SWAP, EJECT, REQUEST, START_NEXT = "operator_swap", "operator_eject", "request_substitution", "start_next"
ENV_ON = override_settings(HOUR_REFILL_INSTALL_ARMED=True)
ENV_OFF = override_settings(HOUR_REFILL_INSTALL_ARMED=False)
MIGRATION = "library.0114_hour_refill_swap_and_arming"


def policy(**fields):
    HourRefillPolicy.objects.all().delete()
    HourRefillPolicy(**{"enabled": True, "capture_operator_swap": True, **fields}).save()


def set_markers(track_ids, **values):
    with cue_markers._authorized():
        Track.objects.filter(pk__in=track_ids).update(**values)


# ---------------------------------------------------------------------------
# Evidence written by a Swap
# ---------------------------------------------------------------------------

@override_settings(SECURE_SSL_REDIRECT=False)
class SwapEvidenceTests(SwapFixtures, TestCase):
    """The target row starts with the 295 s "Long Song"."""

    def setUp(self):
        self.build()
        policy()
        self.t100 = self.track("Hundred", self.rock, duration=100.0, next_start=100.0)
        self.t150 = self.track("One Fifty", self.oldies, duration=150.0, next_start=150.0)
        self.t295 = self.track("Same Length", self.rock, duration=300.0, next_start=295.0)
        self.t400 = self.track("Longer", self.rock, duration=400.0, next_start=400.0)

    def swap(self, track, item=None):
        item = LogItem.objects.get(pk=(item or self.target).pk)
        outcome = self.replace(item=item, track=track)
        self.assertTrue(outcome.ok and outcome.changed, outcome.reason)
        return LogItem.objects.get(pk=item.pk)

    def shortenings(self):
        return list(HourRefillCause.objects.order_by("id").values_list("observed_shortening_seconds", flat=True))

    def test_a_shorter_swap_records_one_complete_cause(self):
        row = self.swap(self.t100)
        cause = HourRefillCause.objects.get()
        self.assertEqual((cause.cause_type, cause.log_item_id_snapshot, cause.playlist_log_id_snapshot,
                          cause.original_track_id_snapshot, cause.replacement_track_id_snapshot,
                          cause.original_effective_airtime_seconds, cause.replacement_effective_airtime_seconds,
                          cause.observed_shortening_seconds, cause.scheduled_category_code),
                         (SWAP, row.id, self.log.id, self.long.id, self.t100.id, 295.0, 100.0, 195.0, "SWAPROCK"))
        self.assertEqual(cause.source_key, f"operator_swap:li{row.id}:{cause.queue_swap_id}")
        self.assertEqual(len(cause.queue_swap_id), 32)
        self.assertIsNone(cause.song_request_id_snapshot)
        self.assertFalse(SongRequest.objects.exists())
        self.assertEqual((row.swap_original_track_id, row.swap_original_airtime_seconds), (self.long.id, 295.0))

    def test_successive_swaps_are_measured_against_the_original(self):
        self.swap(self.t100)
        row = self.swap(self.t150)     # longer than its predecessor, still short of the original
        self.assertEqual(self.shortenings(), [195.0, 145.0])
        self.assertEqual(row.swap_original_track_id, self.long.id)
        causes = HourRefillCause.objects.all()
        self.assertEqual({c.original_track_id_snapshot for c in causes}, {self.long.id})
        self.assertEqual({c.original_track_title for c in causes}, {"Long Song"})
        self.assertEqual(len({c.queue_swap_id for c in causes}), 2)

    def test_a_first_swap_to_a_longer_track_keeps_the_original_baseline(self):
        self.swap(self.t400)
        self.assertEqual(self.shortenings(), [])
        self.swap(self.t150)           # -250 s from its predecessor, -145 s from the original
        self.assertEqual(self.shortenings(), [145.0])

    def test_restoring_the_original_or_its_length_records_nothing(self):
        self.swap(self.t100)
        self.swap(self.long)
        self.assertEqual(self.shortenings(), [195.0])
        self.swap(self.t100)
        self.swap(self.t295)
        self.assertEqual(self.shortenings(), [195.0, 195.0])

    def test_the_original_track_restored_after_new_markers_is_still_the_original(self):
        self.swap(self.t100)
        set_markers([self.long.pk], next_start_seconds=200.0)
        self.swap(Track.objects.get(pk=self.long.pk))
        self.assertEqual(self.shortenings(), [195.0])

    def test_the_baseline_is_kept_while_the_cause_is_off(self):
        for off in (dict(capture_operator_swap=False), dict(enabled=False)):
            with self.subTest(off=off):
                policy(**off)
                LogItem.objects.filter(pk=self.target.pk).update(
                    track=self.long, swap_original_track_id=None, swap_original_airtime_seconds=None)
                HourRefillCause.objects.all().delete()
                row = self.swap(self.t100)
                self.assertEqual((self.shortenings(), row.swap_original_track_id), ([], self.long.id))
                policy()
                self.swap(self.t150)
                self.assertEqual(self.shortenings(), [145.0])

    def test_no_policy_row_is_off(self):
        HourRefillPolicy.objects.all().delete()
        self.swap(self.t100)
        self.assertFalse(HourRefillCause.objects.exists() or HourRefillPolicy.objects.exists())

    def test_the_original_may_be_deleted_meanwhile(self):
        self.swap(self.t100)
        original_id = self.long.pk
        Track.objects.filter(pk=original_id).delete()
        self.swap(self.t150)
        cause = HourRefillCause.objects.latest("id")
        self.assertEqual((cause.original_track_id_snapshot, cause.original_track_title,
                          cause.observed_shortening_seconds), (original_id, "", 145.0))

    def test_a_repeated_request_records_nothing_more(self):
        self.assertTrue(self.replace(track=self.t100).changed)
        again = self.replace(track=self.t100, expected=self.long.id)
        self.assertEqual((again.ok, again.changed), (True, False))
        self.assertEqual(self.shortenings(), [195.0])

    def test_a_refused_swap_records_nothing(self):
        silent = self.track("Not Ready", self.rock, duration=50.0, next_start=50.0, ready=False)
        self.assertEqual(self.replace(track=silent).reason, "track_ineligible")
        self.assertEqual(self.replace(track=self.t100, expected=self.other.id).reason, "item_changed")
        self.assertEqual(self.replace(track=self.t100, instance="another").reason, "engine_changed")
        LogItem.objects.filter(pk=self.target.pk).update(playback_claimed_at=timezone.now())
        self.assertEqual(self.replace(track=self.t100).reason, "claimed")
        row = LogItem.objects.get(pk=self.target.pk)
        self.assertEqual((self.shortenings(), row.swap_original_track_id), ([], None))

    def test_a_swap_that_rolls_back_leaves_neither_cause_nor_baseline(self):
        with patch.object(LogItem, "save", side_effect=RuntimeError("write failed")):
            with self.assertRaises(RuntimeError):
                self.replace(track=self.t100)
        row = LogItem.objects.get(pk=self.target.pk)
        self.assertEqual((row.track_id, row.swap_original_track_id, self.shortenings()), (self.long.id, None, []))

    def test_evidence_failures_never_fail_the_swap(self):
        def broken_sql(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT no_such_column FROM library_track")   # aborts its (sub)transaction

        points = {
            "policy read": patch.object(HourRefillPolicy, "captures_operator_swap", side_effect=broken_sql),
            "preparation": patch.object(causality, "effective_airtime_seconds", side_effect=ValueError("bad")),
            "insert": patch.object(HourRefillCause.objects, "create", side_effect=broken_sql),
        }
        for name, broken in points.items():
            with self.subTest(name):
                SystemEvent.objects.all().delete()
                LogItem.objects.filter(pk=self.target.pk).update(
                    track=self.long, swap_original_track_id=None, swap_original_airtime_seconds=None)
                with broken, self.captureOnCommitCallbacks(execute=True):
                    row = self.swap(self.t100)
                self.assertEqual((row.track_id, row.track_title), (self.t100.id, "Hundred"))
                self.assertEqual(self.shortenings(), [])
                event = SystemEvent.objects.get(title="Hour-refill cause capture failed")
                self.assertEqual(event.detail["log_item_id"], row.id)

    def test_editing_a_draft_makes_a_new_original(self):
        self.swap(self.t100)
        PlaylistLog.objects.filter(pk=self.log.pk).update(status="draft")
        self.client.force_login(User.objects.create_superuser("boss", "b@example.invalid", "pw"))
        response = self.client.patch(reverse("library:api-log-item-swap", args=[self.target.pk]),
                                     json.dumps({"track_id": self.t150.id}), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(LogItem.objects.get(pk=self.target.pk).swap_original_track_id)
        PlaylistLog.objects.filter(pk=self.log.pk).update(status="approved")
        self.swap(self.t100)
        self.assertEqual(self.shortenings(), [195.0, 50.0])

    def test_the_database_requires_the_identity(self):
        self.swap(self.t100)
        values = HourRefillCause.objects.values().get()
        values.pop("id")
        for change in (dict(queue_swap_id=None), dict(queue_swap_id=""), dict(replacement_track_id_snapshot=None),
                       dict(cause_type="something_else")):
            with self.subTest(change), self.assertRaises(IntegrityError), transaction.atomic():
                HourRefillCause.objects.create(**{**values, "source_key": "x", **change})


# ---------------------------------------------------------------------------
# Which causes count, and the threshold (pure)
# ---------------------------------------------------------------------------

def record(cause_id, row, kind=SWAP, *, original=1, replacement=2, shortening=195.0, minute=30):
    return causality.CauseRecord(
        id=cause_id, source_key=f"{kind}:{cause_id}", cause_type=kind, occurred_at=pat(14, minute), log_id=700,
        log_date=PDAY, log_hour=14, log_item_id=row, log_item_position=row, scheduled_category_id=5,
        scheduled_category_code="C", scheduled_category_kind_code="music", original_track_id=original,
        original_effective_airtime_seconds=295.0, replacement_track_id=replacement,
        replacement_effective_airtime_seconds=100.0, observed_shortening_seconds=shortening)


class ThresholdTests(SimpleTestCase):
    def test_a_swap_needs_more_than_sixty_seconds_alone_and_in_any_mix(self):
        def threshold(*kinds):
            return proj.threshold_for([proj.QualifiedCause(i, str(i), kind, pat(14, 30), i, 5, "C", 1.0, 1, 2)
                                       for i, kind in enumerate(kinds)])
        self.assertEqual(threshold(SWAP), (60.0, "operator_swap_present"))
        for others in ((EJECT,), (START_NEXT,), (EJECT, START_NEXT), ("automatic_skip",), ("media_failure",)):
            self.assertEqual(threshold(SWAP, *others), (60.0, "operator_swap_present"), others)
        self.assertEqual(threshold(SWAP, REQUEST), (60.0, "request_substitution_present"))
        self.assertEqual(threshold(EJECT), (30.0, "operator_eject_only_provisional"))      # unchanged
        self.assertEqual(threshold(START_NEXT)[0], 30.0)
        self.assertEqual(threshold(EJECT, START_NEXT)[0], 30.0)

    def test_remote_dj_exception_stays_start_next_only(self):
        qualified = [proj.QualifiedCause(1, "a", kind, pat(14, 30), 1, 5, "C", 1.0, 1, 2) for kind in (START_NEXT, SWAP)]
        self.assertFalse(proj.remote_dj_connection_permitted(qualified))


# ---------------------------------------------------------------------------
# From the Swap to the queue
# ---------------------------------------------------------------------------

class SwapRefillTests(RunnerFixtures, TestCase):
    """14:40, next hour approved at 15:00 (1200 s). The deck plays 240 s from
    10 s, then three 320 s songs: 1191 s of audio, 9 s short."""

    def setUp(self):
        self.build()
        policy(dry_run_only=False, install_arming="allow", capture_operator_eject=True)
        self.next_hour()
        self.row(self.track(240.0), 0, played=True)
        self.ejected = self.row(self.track(240.0), 1, played=True)
        self.row(self.track(240.0), 2, played=True)
        self.future = [self.row(self.track(320.0), 3 + i) for i in range(3)]
        Track.objects.update(ready2air=False)      # nothing but what a test adds may be chosen

    def swap(self, index, seconds):
        item = LogItem.objects.get(pk=self.future[index].pk)
        track = self.track(seconds, self.recur)
        return self.swap_to(item, track)

    def swap_to(self, item, track):
        Track.objects.filter(pk=track.pk).update(ready2air=True)
        item = LogItem.objects.get(pk=item.pk)
        state = {"timestamp": time.time(), "state_revision": {"instance": "eng-b", "seq": 1}, "decks": {},
                 "queue": [{"item_id": item.id}]}
        outcome = queue_replace.replace_upcoming_item(
            item_id=item.id, expected_track_id=item.track_id, track_id=track.id, engine_instance="eng-b", state=state)
        self.assertTrue(outcome.ok and outcome.changed, outcome.reason)
        Track.objects.filter(pk=track.pk).update(ready2air=False)
        return track

    def live(self):
        return self.engine(cursor=3, deck_index=2, deck_position=10.0)

    def project(self):
        snapshot = proj.capture_playback_window(self.live(), now=at(14, 40))
        return proj.project_refill(snapshot, causes=svc.load_relevant_causes(snapshot),
                                   boundary=svc.resolve_boundary(snapshot))

    def test_strictly_more_than_sixty_seconds_of_net_shortage(self):
        for seconds, net, outcome in ((270.0, 59.0, "below_threshold"), (269.0, 60.0, "below_threshold"),
                                      (268.9, 60.1, "eligible")):
            with self.subTest(net=net):
                self.swap(0, seconds)
                result = self.project()
                self.assertEqual((result.outcome, result.net_shortage_seconds, result.threshold_seconds),
                                 (outcome, net, 60.0))

    def test_the_shortage_never_accumulates_and_the_latest_swap_counts(self):
        self.swap(0, 100.0)
        self.assertEqual(self.project().net_shortage_seconds, 229.0)
        self.swap(0, 150.0)
        result = self.project()
        self.assertEqual((result.outcome, result.net_shortage_seconds, len(result.qualified_causes),
                          result.observed_shortening_seconds), ("eligible", 179.0, 1, 170.0))
        self.assertIn("superseded", [reason for _key, reason in result.excluded_causes])

    def test_swapping_back_to_an_earlier_replacement_counts_once_as_the_new_decision(self):
        short = self.swap(0, 100.0)
        self.swap(0, 150.0)
        self.swap_to(self.future[0], short)
        result = self.project()
        latest = HourRefillCause.objects.latest("id")
        self.assertEqual([c.cause_id for c in result.qualified_causes], [latest.id])
        self.assertEqual((result.net_shortage_seconds, result.observed_shortening_seconds), (229.0, 220.0))
        self.assertIn("duplicate_occurrence_cause", [reason for _key, reason in result.excluded_causes])

    def test_a_reversal_leaves_no_phantom_shortage(self):
        original = self.future[0].track
        self.swap(0, 100.0)
        self.swap_to(self.future[0], original)
        result = self.project()
        self.assertEqual((result.outcome, result.net_shortage_seconds, result.qualified_causes),
                         ("no_qualifying_cause", 9.0, ()))

    def test_several_swapped_rows_and_a_compensating_one(self):
        self.swap(0, 280.0)
        self.assertEqual(self.project().outcome, "below_threshold")
        self.swap(1, 280.0)
        result = self.project()
        self.assertEqual((result.outcome, result.net_shortage_seconds, len(result.qualified_causes)),
                         ("eligible", 89.0, 2))
        self.swap(2, 420.0)            # another row makes up for it: the real runway decides
        self.assertEqual(self.project().outcome, "already_satisfied")

    def test_mixed_with_an_eject_the_strict_threshold_applies(self):
        self.eject_cause(self.ejected)
        self.swap(0, 280.0)            # 49 s: enough for an Eject alone
        result = self.project()
        self.assertEqual((result.outcome, result.net_shortage_seconds, result.threshold_seconds,
                          sorted(c.cause_type for c in result.qualified_causes)),
                         ("below_threshold", 49.0, 60.0, [EJECT, SWAP]))

    def test_a_refill_is_installed_once_and_a_further_swap_may_need_another(self):
        self.swap(0, 120.0)            # 209 s short
        engine = self.live()
        fill = self.track(200.0)       # the slot's own category, not the replacement's
        runner = self.make_runner(engine)
        with ENV_OFF:                  # the Admin setting alone arms it
            runner.run_once()
            self.assertEqual(runner.last_outcome["status"], "installed", runner.last_outcome)
            self.reload(engine)
            self.advance(60)
            runner.run_once()
        install = HourRefillInstall.objects.get()
        self.assertEqual((install.track_ids, install.net_before_seconds), ([fill.id], 209.0))
        first_causes = install.cause_ids
        Track.objects.filter(pk=fill.pk).update(ready2air=False)
        self.swap(1, 150.0)            # a new decision, about 170 s more
        self.reload(engine)
        second = self.track(160.0)
        self.advance(60)
        runner.run_once()
        self.assertEqual(runner.last_outcome["status"], "installed", runner.last_outcome)
        latest = HourRefillInstall.objects.latest("id")
        self.assertEqual(latest.track_ids, [second.id])
        self.assertEqual(set(latest.cause_ids) - set(first_causes), {HourRefillCause.objects.latest("id").id})

    def test_the_cause_switch_refuses_recorded_swaps(self):
        self.swap(0, 120.0)
        self.eject_cause(self.ejected)
        self.track(200.0)
        HourRefillPolicy.objects.update(capture_operator_swap=False)
        runner = self.make_runner(self.live())
        runner.run_once()
        self.assertEqual((runner.last_outcome["status"], runner.last_outcome["reasons"]),
                         ("cause_type_disabled", ["switched_off:operator_swap"]))
        self.assertFalse(HourRefillInstall.objects.exists())

    def test_disallowing_inside_the_install_transaction_writes_nothing(self):
        self.swap(0, 120.0)
        self.track(200.0)
        before = self.rows()

        def disallow():
            HourRefillPolicy.objects.update(install_arming="disallow")

        with ENV_ON:
            runner = self.make_runner(self.live(), installer_hooks={"locked": disallow})
            runner.run_once()
        self.assertEqual((runner.last_outcome["status"], runner.last_outcome["reasons"]),
                         ("policy_refused", ["policy_changed_before_commit"]))
        self.assertEqual((self.rows(), HourRefillInstall.objects.count()), (before, 0))

    def test_disallowing_stops_a_running_engine_at_its_next_check(self):
        self.swap(0, 120.0)
        with ENV_ON:
            runner = self.make_runner(self.live())
            runner.run_once()
            self.assertEqual(runner.policy.mode, "install")
            HourRefillPolicy.objects.update(install_arming="disallow")
            self.track(200.0)
            self.advance(60)
            runner.run_once()
        self.assertEqual((runner.policy.mode, runner.policy.reason), ("observation", "install_not_armed"))
        self.assertEqual(runner.last_outcome["kind"], "advisory")
        self.assertFalse(HourRefillInstall.objects.exists())


# ---------------------------------------------------------------------------
# Next to operational Cue Out
# ---------------------------------------------------------------------------

class CueOutCompatibilityTests(RunnerFixtures, TestCase):
    """The projection reads Cue In, Next Start and duration. With a Next Start
    the next song starts there, before any usable Cue Out."""

    def setUp(self):
        self.build()
        self.next_hour()
        for i in range(3):
            self.row(self.track(240.0), i, played=True)
        self.future = [self.row(self.track(400.0, next_start=290.0), 3 + i) for i in range(2)]

    def project(self):
        snapshot = proj.capture_playback_window(self.engine(cursor=3, deck_index=2, deck_position=10.0),
                                                now=at(14, 40))
        self.assertEqual(snapshot.capture_errors, ())
        return proj.project_refill(snapshot, causes=(), boundary=svc.resolve_boundary(snapshot))

    def test_a_cue_out_behind_next_start_changes_nothing(self):
        before = self.project().runway
        set_markers([r.track_id for r in self.future], cue_out_seconds=295.0)
        for on in (False, True):
            with self.subTest(on=on), override_settings(PLAYOUT_CUE_OUT_ENABLED=on):
                self.assertEqual(self.project().runway, before)

    def test_a_cue_out_before_the_queued_next_start_is_never_used_by_playout(self):
        track = self.future[0].track
        with override_settings(PLAYOUT_CUE_OUT_ENABLED=True), \
                patch.object(playout_end, "verdict", return_value=(280.0, "")):
            self.assertEqual(playout_end.resolve(track), (None, "the queued Next Start lies behind its Cue Out"))

    def test_without_next_start_the_tail_is_counted_as_audio(self):
        """The known limit: the hour looks LONGER than it will play, so a
        refill can be missed or come out short; it is never made too long."""
        set_markers([self.future[0].track_id], next_start_seconds=None, cue_out_seconds=290.0)
        runway = self.project().runway
        self.assertEqual(runway.elements[1][2], 400.25)       # 110 s more than the 290 s that will play

    def test_adoption_with_cue_out_playout_on(self):
        policy(dry_run_only=False, install_arming="allow", capture_operator_eject=True)
        self.eject_cause(LogItem.objects.get(playlist_log=self.log, position=1))
        fill = self.track(400.0, next_start=370.0)
        set_markers([fill.pk], cue_out_seconds=380.0)
        engine = self.engine(cursor=3, deck_index=2, deck_position=10.0)
        with override_settings(PLAYOUT_CUE_OUT_ENABLED=True):
            runner = self.make_runner(engine)
            runner.run_once()
            self.assertEqual(runner.last_outcome["status"], "installed", runner.last_outcome)
            self.reload(engine)
            self.advance(30)
            runner.run_once()
        self.assertEqual(HourRefillInstall.objects.get().track_ids, [fill.id])
        self.assertEqual(engine.log_items[-1].track_id, fill.id)
        self.assertEqual(runner.last_install["adoption"], "observed")


# ---------------------------------------------------------------------------
# Installation setting
# ---------------------------------------------------------------------------

class ArmingTests(TestCase):
    def test_every_setting_with_and_without_the_legacy_flag(self):
        cases = {("legacy", True): (True, "legacy_env"), ("legacy", False): (False, "legacy_env"),
                 ("allow", True): (True, "admin"), ("allow", False): (True, "admin"),
                 ("disallow", True): (False, "admin"), ("disallow", False): (False, "admin"),
                 ("surprise", True): (False, "unknown_setting"), (None, True): (False, "unknown_setting")}
        for (setting, env), expected in cases.items():
            with self.subTest(setting=setting, env=env), override_settings(HOUR_REFILL_INSTALL_ARMED=env):
                self.assertEqual(arming_mod.resolve_arming(setting), expected)

    def test_runner_installer_and_status_page_agree_in_every_combination(self):
        labels = {"off": "off", "observation": "observation", "install": "install", "install_not_armed": "observation"}
        for enabled in (False, True):
            for dry_run in (True, False):
                for setting in ("legacy", "allow", "disallow"):
                    for env in (False, True):
                        with self.subTest(enabled=enabled, dry_run=dry_run, setting=setting, env=env), \
                                override_settings(HOUR_REFILL_INSTALL_ARMED=env):
                            policy(enabled=enabled, dry_run_only=dry_run, install_arming=setting)
                            armed = setting == "allow" or (setting == "legacy" and env)
                            expected = "off" if not enabled else "observation" if dry_run or not armed else "install"
                            state = runner_mod.read_policy_state()
                            self.assertEqual((state.mode, state.install_armed, state.host_armed), (expected, armed, env))
                            self.assertEqual(inst.install_permitted(), expected == "install")
                            shown = status_mod.mode_code(HourRefillPolicy.objects.get())
                            self.assertEqual(labels[shown], expected)

    def test_a_new_policy_is_off_whatever_the_legacy_flag_says(self):
        with ENV_ON:
            self.assertEqual(runner_mod.read_policy_state().mode, "off")          # no row
            HourRefillPolicy().save()
            row = HourRefillPolicy.objects.get()
            self.assertEqual((row.enabled, row.dry_run_only, row.install_arming, row.capture_operator_swap),
                             (False, True, "legacy", False))
            self.assertEqual(runner_mod.read_policy_state().mode, "off")
            self.assertFalse(inst.install_permitted())

    def test_the_swap_switch_is_its_own(self):
        policy(dry_run_only=False, install_arming="allow", capture_operator_swap=False, capture_operator_eject=True)
        self.assertFalse(inst.install_permitted(cause_types=(SWAP,)))
        self.assertFalse(inst.install_permitted(cause_types=(SWAP, EJECT)))
        self.assertTrue(inst.install_permitted(cause_types=(EJECT,)))
        self.assertFalse(runner_mod.read_policy_state().allows([SWAP]))
        HourRefillPolicy.objects.update(capture_operator_swap=True)
        self.assertTrue(inst.install_permitted(cause_types=(SWAP, EJECT)))
        self.assertTrue(runner_mod.read_policy_state().allows([SWAP]))


@override_settings(SECURE_SSL_REDIRECT=False)
class ArmingAdminTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("radmin", "r@example.invalid", "pw"))
        self.url = reverse("admin:library_hourrefillpolicy_change", args=[1])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.status_file = Path(tmp.name) / "state.json"
        patcher = patch.object(status_mod, "STATUS_PATH", self.status_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def page(self):
        return self.client.get(self.url).content.decode()

    def test_the_page_names_the_state_and_what_decided_it(self):
        env, admin = "the station&#x27;s .env file (HOUR_REFILL_INSTALL_ARMED)", "the Installation setting on this page"
        cases = [
            (dict(enabled=False), True, "Disabled: nothing", "yes", env),
            (dict(), True, "Observation Only: advisory", "yes", env),
            (dict(dry_run_only=False), False, "installation is not allowed", "no", env),
            (dict(dry_run_only=False), True, "Live Installation: refill", "yes", env),
            (dict(dry_run_only=False, install_arming="allow"), False, "Live Installation: refill", "yes", admin),
            (dict(dry_run_only=False, install_arming="disallow"), True, "installation is not allowed", "no", admin),
        ]
        for fields, flag, mode, allowed, source in cases:
            with self.subTest(fields=fields, flag=flag), override_settings(HOUR_REFILL_INSTALL_ARMED=flag):
                policy(**fields)
                page = self.page()
                self.assertIn(mode, page)
                self.assertIn(f"<th>Installation allowed (saved settings)</th><td>{allowed}</td>", page)
                self.assertIn(f"<th>Decided by</th><td>{source}</td>", page)

    def test_the_engines_own_report_is_shown_new_and_old(self):
        policy()
        for reported, expected in (
                ({"mode": "install", "install_armed": True, "host_armed": False, "arming_source": "admin"},
                 "yes, decided by the Installation setting on this page"),
                ({"mode": "observation", "host_armed": False}, "no")):
            self.status_file.write_text(json.dumps({"written_at": timezone.now().isoformat(), "policy": reported}))
            self.assertIn(f"<th>Installation allowed (as the engine reports)</th><td>{expected}</td>", self.page())

    def test_saving_is_audited_and_takes_effect_without_any_flag(self):
        policy(capture_operator_swap=False)
        data = {"enabled": "on", "capture_operator_swap": "on", "install_arming": "allow"}
        with ENV_OFF, patch("library.admin.emit_config_change_event") as audit, \
                self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(self.url, data).status_code, 302)
            self.assertEqual(runner_mod.read_policy_state().mode, "install")
            self.assertEqual(self.client.post(self.url, {**data, "install_arming": "disallow"}).status_code, 302)
            self.assertFalse(inst.install_permitted())
        self.assertEqual(audit.call_args_list[0].kwargs["changed_fields"],
                         ["capture_operator_swap", "dry_run_only", "install_arming"])
        self.assertEqual(audit.call_args_list[1].kwargs["changed_fields"], ["install_arming"])


# ---------------------------------------------------------------------------
# Migration 0114
# ---------------------------------------------------------------------------

class MigrationClassificationTests(TestCase):
    def test_only_the_three_constraint_operations_need_an_authorization(self):
        plan = _serialize_exact_plan(MigrationLoader(connection), [MIGRATION])
        self.assertEqual([(op["operation"], op["classification"]) for op in plan[0]["operations"]],
                         [("AddField", "additive")] * 4 + [("AlterField", "additive"), ("AddField", "additive"),
                          ("AlterField", "additive"), ("RemoveConstraint", "manual"), ("AddConstraint", "manual"),
                          ("AddConstraint", "manual")])

    def test_it_has_no_data_operation(self):
        operations = import_module(MIGRATION.replace("library.", "library.migrations.", 1)).Migration.operations
        self.assertEqual({type(op).__name__ for op in operations},
                         {"AddField", "AlterField", "RemoveConstraint", "AddConstraint"})


class MigrationStateTests(TransactionTestCase):
    def tearDown(self):
        call_command("migrate", verbosity=0)

    def before(self, dry_run):
        call_command("migrate", "library", "0113", verbosity=0)
        HourRefillPolicy.objects.all().delete()
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO library_hourrefillpolicy (id, enabled, capture_request_substitution, capture_operator_eject,"
                " capture_start_next, capture_automatic_skip, capture_media_failure, dry_run_only, updated_at)"
                " VALUES (1, true, true, true, true, true, true, %s, now())", [dry_run])

    def test_every_station_keeps_its_effective_mode(self):
        for dry_run, env, mode in ((False, True, "install"), (False, False, "observation"), (True, True, "observation"),
                                   (True, False, "observation")):
            with self.subTest(dry_run=dry_run, env=env), override_settings(HOUR_REFILL_INSTALL_ARMED=env):
                self.before(dry_run)
                self.assertFalse(inst.install_permitted())        # new code, old schema: refuses
                self.assertEqual(runner_mod.read_policy_state().reason, "policy_unreadable")
                call_command("migrate", "library", "0114", verbosity=0)
                row = HourRefillPolicy.objects.get()
                self.assertEqual((row.install_arming, row.capture_operator_swap, row.dry_run_only),
                                 ("legacy", False, dry_run))
                self.assertEqual(runner_mod.read_policy_state().mode, mode)
                self.assertEqual(inst.install_permitted(cause_types=(EJECT,)), mode == "install")
                self.assertFalse(inst.install_permitted(cause_types=(SWAP,)))

    def test_the_older_engine_can_still_write_and_reversal_keeps_evidence(self):
        columns = ("source_key, cause_type, state, occurred_at, recorded_at, playlist_log_id_snapshot, log_date, log_hour,"
                   " log_item_id_snapshot, log_item_position, scheduled_category_code, scheduled_category_kind_code,"
                   " original_track_id_snapshot, original_track_title, original_track_artist,"
                   " original_effective_airtime_seconds, observed_shortening_seconds, engine_instance, deck_slot,"
                   " deck_generation, eject_position_seconds, start_next_request_id, failure_phase, failure_reason")
        with connection.cursor() as cursor:       # exactly the r0178 columns
            cursor.execute(f"INSERT INTO library_hourrefillcause ({columns}) VALUES ('old', 'operator_eject', 'recorded',"
                           " now(), now(), 1, now(), 14, 1, 1, '', 'music', 1, '', '', 240, 100, 'e', 'A', 1, 5, '', '', '')")
        HourRefillCause.objects.create(
            source_key="new", cause_type=SWAP, occurred_at=timezone.now(), playlist_log_id_snapshot=1,
            log_date=timezone.localdate(), log_hour=1, log_item_id_snapshot=1, log_item_position=1,
            original_track_id_snapshot=1, original_effective_airtime_seconds=300.0, replacement_track_id_snapshot=2,
            replacement_effective_airtime_seconds=100.0, observed_shortening_seconds=200.0, queue_swap_id="a" * 32)
        with self.assertRaises(IntegrityError):
            call_command("migrate", "library", "0113", verbosity=0)
        self.assertEqual(HourRefillCause.objects.count(), 2)
