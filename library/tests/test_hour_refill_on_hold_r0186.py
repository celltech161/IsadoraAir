"""The On Hold cause of Hour Refill: an automatic skip because an operator holds the Track, with a switch of its own. That a hold
alone, a hold during playback, a released hold and a swapped row never skip anything is in ``test_media_holds_engine``."""
import contextlib
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase, TransactionTestCase

from library.models import HourRefillCause, HourRefillInstall, HourRefillPolicy
from library.services import hour_refill_install as inst, hour_refill_projection as proj, hour_refill_runner as runner_mod
from library.services.hour_refill_causality import (AutomaticSkipCauseEvidence, CAUSE_AUTOMATIC_SKIP, CAUSE_TYPES, CauseRecord, MEDIA_HOLD,
                                                    policy_cause)
from library.services.hour_refill_evidence import HourRefillEvidenceRecorder
from library.tests.test_hour_refill_automatic_failure_2_27 import (ARMED, AFRecorder, AutomaticInstallTests as _Install, HookFixtures, _wait,
                                                                   occurrence)
from library.tests.test_hour_refill_install_2_27 import InstallFixtures
from library.tests.test_hour_refill_proposal_2_27 import at as refill_at
from library.tests.test_media_holds import hold, release
from updatecenter.management.commands.updatecenter_probe import _classify_migration_operation

#: capture_media_hold, capture_automatic_skip -> (On Hold, Automatic skip)
CHOICES = (("follow", True, (True, True)), (None, True, (True, True)), (None, False, (False, False)), ("follow", False, (False, False)), ("on", False, (True, False)), ("off", True, (False, True)))


def evidence(reason, item=41):
    return AutomaticSkipCauseEvidence(occurrence(log_item_id=item), reason, 248.0, refill_at(14, 30))


class SwitchTests(TransactionTestCase):
    def test_the_reason_decides_which_switch_applies_and_nothing_else_does(self):
        self.assertEqual((policy_cause(CAUSE_AUTOMATIC_SKIP, "media_hold"), policy_cause(CAUSE_AUTOMATIC_SKIP, "file_missing"),
                          policy_cause("operator_eject", "media_hold")), (MEDIA_HOLD, CAUSE_AUTOMATIC_SKIP, "operator_eject"))
        self.assertNotIn(MEDIA_HOLD, CAUSE_TYPES)

    def test_recorder_runner_and_installer_agree(self):
        self.assertEqual(HourRefillPolicy().capture_media_hold, "follow")        # an upgrade changes nothing
        self.assertFalse(HourRefillPolicy.captures_media_hold())                # no policy row
        for choice, skip, (held, other) in CHOICES:
            with self.subTest(choice, skip=skip):
                HourRefillCause.objects.all().delete()
                HourRefillPolicy(enabled=True, dry_run_only=False, capture_automatic_skip=skip, capture_media_hold=choice).save()
                recorder = HourRefillEvidenceRecorder(policy_refresh_seconds=60)
                recorder.start()
                self.addCleanup(recorder.stop)
                self.assertTrue(recorder.wait_until_ready(5))
                self.assertEqual((recorder.capture_media_hold, recorder.capture_automatic_skip), (held, other))
                for reason, item in (("media_hold", 41), ("media_hold", 41), ("file_missing", 42)):          # a repeat counts once
                    recorder.offer(evidence(reason, item))
                self.assertTrue(_wait(lambda: sum(recorder.counters.values()) >= 3), recorder.counters)
                recorder.stop()
                self.assertFalse(recorder.capture_media_hold)
                self.assertEqual(set(HourRefillCause.objects.values_list("cause_type", "failure_reason")),
                                 {(CAUSE_AUTOMATIC_SKIP, r) for r, on in (("media_hold", held), ("file_missing", other)) if on})
                state = runner_mod.read_policy_state()
                self.assertEqual((state.allows((MEDIA_HOLD,)), state.allows((CAUSE_AUTOMATIC_SKIP,)),
                                  state.allows((MEDIA_HOLD, CAUSE_AUTOMATIC_SKIP))), (held, other, held and other))
                with ARMED:
                    for lock in (False, True):
                        from django.db import transaction
                        with transaction.atomic():
                            self.assertEqual((inst.install_permitted(cause_types=(MEDIA_HOLD,), lock=lock),
                                              inst.install_permitted(cause_types=(CAUSE_AUTOMATIC_SKIP,), lock=lock)), (held, other))
        HourRefillPolicy.objects.update(enabled=False, capture_media_hold="on")
        self.assertFalse(HourRefillPolicy.captures_media_hold())


class EngineTests(HookFixtures, TransactionTestCase):
    def setUp(self):
        import tempfile
        self.build(self.enterContext(tempfile.TemporaryDirectory()))

    def recorder(self, held, other):
        recorder = AFRecorder(skip=other)
        recorder.capture_media_hold = held
        return recorder

    def dequeue(self, engine):
        with contextlib.ExitStack() as stack:
            for quiet in self.quiet():
                stack.enter_context(quiet)
            return engine._next_queue_item()

    def test_each_switch_admits_only_its_own_skips(self):
        for held, other in ((True, False), (False, True), (True, True), (False, False)):
            with self.subTest(held=held, other=other):
                self.log.items.all().delete()
                missing, on_hold, _playable = self.row(), self.row(filepath="present"), self.row(filepath="present")
                hold(on_hold.track)
                engine = self.engine(self.recorder(held, other), self.loaded())
                engine._mark_holds(engine.log_items)
                self.dequeue(engine)
                found = [(e.cause_fields()["log_item_id_snapshot"], e.cause_fields()["failure_reason"]) for e in engine._hour_refill_evidence.offers]
                self.assertEqual(found, [r for r, on in (((missing.id, "file_missing"), other), ((on_hold.id, "media_hold"), held)) if on])

    def test_a_hold_that_skips_nothing_is_no_cause(self):
        row = self.row(filepath="present")
        engine = self.engine(self.recorder(True, True), self.loaded())
        hold(row.track)
        engine._mark_holds(engine.log_items)
        self.assertEqual(engine._hour_refill_evidence.offers, [])          # held, planned, not reached
        release(row.track)
        engine._mark_holds(engine.log_items)
        item, _forced = self.dequeue(engine)
        self.assertEqual((item.id, engine._hour_refill_evidence.offers), (row.id, []))


class InstallTests(InstallFixtures, TestCase):
    setUp, hour = _Install.setUp, _Install.hour

    def cause(self, row, kind):
        made = _Install.cause(self, row, kind)
        HourRefillCause.objects.filter(pk=made.pk).update(failure_reason=self.reason)
        return made

    def attempt(self, engine, **policy):
        HourRefillPolicy(**{"enabled": True, "dry_run_only": False, **policy}).save()
        with ARMED:
            return self.installer(engine).attempt()

    def test_a_held_song_is_refilled_under_its_own_switch(self):
        self.reason = MEDIA_HOLD
        engine = self.hour(CAUSE_AUTOMATIC_SKIP, lost_played=False)
        self.track(200.0), self.track(180.0)
        before = self.rows()
        refused = self.attempt(engine, capture_automatic_skip=True, capture_media_hold="off")
        self.assertEqual((refused.status, refused.reasons), (inst.STATUS_POLICY_REFUSED, ("not_permitted_for_cause_types",)))
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.attempt(engine, capture_media_hold="on", dry_run_only=True).status, inst.STATUS_DRY_RUN_ONLY)
        installed = self.attempt(engine, capture_media_hold="on")
        self.assertEqual(installed.status, inst.STATUS_INSTALLED, installed.reasons)
        self.assertEqual(HourRefillInstall.objects.count(), 1)

    def test_evidence_of_r0185_goes_on_following_automatic_skip(self):
        self.reason = MEDIA_HOLD
        engine = self.hour(CAUSE_AUTOMATIC_SKIP, lost_played=False)
        self.track(200.0), self.track(180.0)
        self.assertEqual(self.attempt(engine, capture_automatic_skip=True).status, inst.STATUS_INSTALLED)

    def test_another_skip_is_not_admitted_by_the_on_hold_switch(self):
        self.reason = "file_missing"
        engine = self.hour(CAUSE_AUTOMATIC_SKIP, lost_played=False)
        self.track(200.0), self.track(180.0)
        self.assertEqual(self.attempt(engine, capture_media_hold="on").status, inst.STATUS_POLICY_REFUSED)

    def test_mixed_causes_need_every_switch_and_one_occurrence_counts_once(self):
        self.reason = MEDIA_HOLD
        engine = self.hour(CAUSE_AUTOMATIC_SKIP, lost_played=False)
        self.track(200.0), self.track(180.0)
        self.reason = "file_missing"
        self.next_missing = self.row(self.track(240.0), 9)
        self.cause(self.next_missing, CAUSE_AUTOMATIC_SKIP)
        records = [CauseRecord.from_model(r) for r in HourRefillCause.objects.order_by("id")]
        self.assertEqual({r.failure_reason for r in records}, {"media_hold", "file_missing"})
        self.assertEqual(proj.occurrence_family(records[0].cause_type), proj.occurrence_family(records[1].cause_type))
        projection = proj.project_refill
        seen = []

        def keep(*args, **kwargs):
            seen.append(projection(*args, **kwargs))
            return seen[-1]
        with patch.object(inst, "project_refill", side_effect=keep):
            result = self.attempt(engine, capture_media_hold="on")
        if len(seen[-1].qualified_causes) == 2:
            self.assertEqual(result.status, inst.STATUS_POLICY_REFUSED)
        self.assertEqual(len({c.log_item_id for c in seen[-1].qualified_causes}), len(seen[-1].qualified_causes))


class MigrationTests(TestCase):
    def test_the_protected_updater_needs_no_authorization(self):
        """Every operation is one the signed probe accepts by itself."""
        loader = MigrationLoader(connection)
        migration = loader.get_migration("library", "0117_media_remediation")
        found = [_classify_migration_operation(migration, operation) for operation in migration.operations]
        self.assertEqual([(f["operation"], f["classification"]) for f in found],
                         [("CreateModel", "additive"), ("AddField", "additive"), ("CreateModel", "additive")])


class AdminTests(TestCase):
    def test_the_choice_is_offered_explained_and_audited(self):
        self.client.force_login(User.objects.create_superuser("admin", "a@example.invalid", "pw"))
        with self.settings(SECURE_SSL_REDIRECT=False):
            HourRefillPolicy(enabled=True, capture_automatic_skip=True).save()
            url = "/admin/library/hourrefillpolicy/1/change/"
            page = self.client.get(url)
            self.assertContains(page, "On Hold cause")
            self.assertContains(page, "on, follows Automatic skip")
            form = page.context["adminform"].form
            data = {k: v for k, v in ((n, form[n].value()) for n in form.fields) if v not in (None, False)}
            with self.captureOnCommitCallbacks(execute=True):
                answer = self.client.post(url, {**data, "capture_media_hold": "off"})
            self.assertEqual(answer.status_code, 302, answer.context and answer.context["errors"])
            self.assertEqual(HourRefillPolicy.objects.get().capture_media_hold, "off")
            from monitoring.models import SystemEvent
            self.assertIn("capture_media_hold", str(SystemEvent.objects.order_by("-pk").first().detail))
