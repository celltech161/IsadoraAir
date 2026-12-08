"""Focused Release D counterexamples using disposable PostgreSQL and synthetic audio."""
import multiprocessing
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import connections
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from aircheck import admin
from aircheck.manual import protocol
from aircheck.manual.authority import write_authority
from aircheck.manual.configuration import apply_admin_action
from aircheck.models import (ManualAircheckConfig, ManualRecording, ManualRecordingLeg, RecordingCoverage,
                             RecordingOccurrence)
from aircheck.scheduling import files, publication
from aircheck.tests.test_release_d_corrections_files import WorkerFixture, fail_update_when
from aircheck.tests.test_release_d_corrections_membership import MembershipFixture, utc
from aircheck.tests.test_release_d_corrections_ownership import FakeRecorder, WebFixture
from aircheck.tests.test_release_d_corrections_timing import TimedAudio
from aircheck.tests.test_release_d_files import PREFIXES, FileFixture, flac
from aircheck.tests.test_scheduled_recording_views import member
from authz.evaluator import authorize
from authz.models import Capability, GroupRole
from library.middleware import get_group_access_map
from library.models import Category, CategoryKind, GroupAccess, LogItem, Track
from library.services import library_duplicate_resolution as resolution


def independently(action, *args):
    try:
        return action(*args)
    finally:
        connections.close_all()


def rewrite_preserving_mtime(path, contents=None):
    before = path.stat()
    if contents is None:
        contents = bytearray(path.read_bytes())
        contents[-16] ^= 1
    path.write_bytes(contents)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


class ExistingPlayoutClaimTests(WorkerFixture):
    def fixture(self, **fields):
        _, _, leg = self.single()
        track = self.register(leg)
        item = self.log_item(track, when=timezone.localtime() - timedelta(hours=8), **fields)
        return leg, track, item

    def claim(self, item):
        from library.services.engine import PlaybackEngine

        return PlaybackEngine.__new__(PlaybackEngine)._claim_playback_occurrence(item)

    def test_existing_claim_commits_between_preliminary_check_and_deletion(self):
        leg, track, item = self.fixture()
        original = resolution.deletion_blockers

        def claim_after_check(locked_track):
            blockers = original(locked_track)
            self.assertEqual(blockers, [])
            with ThreadPoolExecutor(max_workers=1) as workers:
                self.assertIs(workers.submit(independently, self.claim, item).result(4), True)
            return blockers

        with patch.object(resolution, "deletion_blockers", claim_after_check):
            self.assert_kept(self.delete(leg), track, leg)
        item.refresh_from_db()
        self.assertEqual(item.track_id, track.pk)
        self.assertIsNotNone(item.playback_claimed_at)

    def test_deletion_yields_to_an_in_flight_existing_claim(self):
        leg, track, item = self.fixture()
        entered, release = threading.Event(), threading.Event()
        original = LogItem.save

        def hold(row, *args, **kwargs):
            original(row, *args, **kwargs)
            if row.pk == item.pk and kwargs.get("update_fields") == ["playback_claimed_at"]:
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("deletion did not yield to the playout row lock")

        with patch.object(LogItem, "save", hold), ThreadPoolExecutor(max_workers=1) as workers:
            result = workers.submit(independently, self.claim, item)
            try:
                self.assertTrue(entered.wait(4))
                response = self.delete(leg)
                self.assert_kept(response, track, leg)
                self.assertIn("Playout", response.json()["error"])
            finally:
                release.set()
            self.assertIs(result.result(4), True)

    def test_reopening_an_already_played_occurrence_protects_its_media(self):
        old = timezone.now() - timedelta(hours=8)
        leg, track, item = self.fixture(played_at=old, playback_claimed_at=old)
        with ThreadPoolExecutor(max_workers=1) as workers:
            self.assertIs(workers.submit(independently, self.claim, item).result(4), True)
        self.assert_kept(self.delete(leg), track, leg)
        item.refresh_from_db()
        self.assertEqual((item.played_at, item.playback_claimed_at), (old, old))

    def test_delete_first_fences_live_deck_and_stale_reopen(self):
        from library.services import engine, track_deletion

        old = timezone.now() - timedelta(hours=8)
        leg, track, item = self.fixture(played_at=old, playback_claimed_at=old)
        # Keep the actual path present. The stale candidate must fail because the durable row has
        # changed, even before phase 2 unlinks source bytes.
        original = track_deletion.delete_track
        probe = engine.PlaybackEngine.__new__(engine.PlaybackEngine)
        probe.decks = {}

        def try_deck(locked_track, **kwargs):
            self.assertEqual(locked_track.pk, track.pk)
            with ThreadPoolExecutor(max_workers=1) as workers:
                self.assertIsNone(workers.submit(independently, probe._create_deck, "A", item).result(4))
            self.assertEqual(probe._claim_contended_item_id, item.pk)
            return original(locked_track, **kwargs)

        with (patch.object(track_deletion, "delete_track", try_deck),
              patch.object(engine.PlaybackEngine, "_write_now_playing",
                           side_effect=AssertionError("the deleted Track reached presentation"))):
            op = files.begin(leg.pk, {"name": leg.publication["name"], "library_track": track.pk}, self.operator)
            self.assertTrue(self.path(leg).exists())
            self.assertEqual(item.track_id, track.pk)
            self.assertIs(self.claim(item), False)
            self.assertIsNone(probe._create_deck("A", item, reopen=True))
        self.assertIsNone(LogItem.objects.get(pk=item.pk).track_id)
        self.assertEqual(files.finish(leg.pk, op)["file"], "removed")


class PublicationRaceTests(WorkerFixture):
    def pending_job(self, leg, worker, *, cleanup_complete):
        plan = dict(leg.publication, cleanup_complete=cleanup_complete)
        if not cleanup_complete:
            candidate = self.folder / "candidate.flac"
            os.link(self.path(leg), candidate)
            plan["candidate"] = candidate.name
            worker.staging = SimpleNamespace(existing=lambda manifest: candidate.with_name("nothing").open("rb"))
            worker.finalizer.remove_temporary = lambda name: (self.folder / name).unlink()
        return self.claimed(leg, publication=plan, library_state="pending")

    def test_same_size_rewrite_with_original_mtime_cannot_register_in_either_path(self):
        for cleanup_complete in (True, False):
            with self.subTest(cleanup_complete=cleanup_complete):
                _, _, leg = self.single() if cleanup_complete else (None, None, self.leg(
                    self.recording(self.occurrence()), "first-cleanup.flac"))
                worker = self.worker()
                job = self.pending_job(leg, worker, cleanup_complete=cleanup_complete)
                path = self.path(leg)
                before = path.stat()
                metadata = publication.library_metadata

                def rewrite(job):
                    if not cleanup_complete:
                        self.assertFalse((self.folder / "candidate.flac").exists())
                    rewrite_preserving_mtime(path)
                    return metadata(job)

                with patch.object(publication, "library_metadata", rewrite):
                    worker.after_publication(job)
                self.assertEqual((path.stat().st_ino, path.stat().st_size, path.stat().st_mtime_ns),
                                 (before.st_ino, before.st_size, before.st_mtime_ns))
                self.assertNotEqual(path.stat().st_ctime_ns, before.st_ctime_ns)
                self.assertIsNone(ManualRecordingLeg.objects.get(pk=leg.pk).library_track_id)
                self.assertFalse(Track.objects.filter(filepath=str(path)).exists())
                self.assertIn("publication changed", job.problem)

    def test_authorized_link_cleanup_rehashes_before_registering(self):
        _, _, leg = self.single()
        worker = self.worker()
        job = self.pending_job(leg, worker, cleanup_complete=False)
        checked = worker.finalizer.verified
        calls = []

        def observe(plan, key, fd):
            calls.append(key)
            return checked(plan, key, fd)

        worker.finalizer.verified = observe
        worker.after_publication(job)
        self.assertEqual(job.library_state, "registered", job.problem)
        self.assertEqual(calls, ["name", "candidate", "name"])

    def test_uncertain_original_unlink_tombstone_survives_restoration_and_all_requeues(self):
        _, _, leg = self.single()
        path = self.path(leg)
        retained_original = self.elsewhere / "restorable.flac"

        def simulated_unlink(source, *args, **kwargs):
            # Model an unlink at the published pathname, retaining the same inode at a recovery location.
            if source == path:
                source.rename(retained_original)
            else:
                original_unlink(source, *args, **kwargs)

        original_unlink = type(path).unlink
        with (patch.object(type(path), "unlink", simulated_unlink),
              fail_update_when(lambda d: d.get("file") == "removed")):
            self.assertEqual(self.delete(leg).status_code, 503)
        self.assertFalse(path.exists())
        leg.refresh_from_db()
        self.assertEqual(leg.publication["deletion"]["file"], "unlinking")
        flac(path, 1, 880)
        replacement = path.read_bytes()
        finish = self.delete(leg)
        self.assertEqual(finish.status_code, 409)
        self.assertEqual(path.read_bytes(), replacement)
        leg.refresh_from_db()
        marker = leg.publication.get("deletion") or {}
        self.assertTrue(marker.get("original_unlink_uncertain"), finish.content)
        self.assertEqual((marker["file"], marker["cleanup"]), ("retained", "retained_replaced"))
        self.assertIn("could not be confirmed", finish.json()["message"])
        retained_original.replace(path)
        self.assertEqual(path.stat().st_ino, leg.publication["inode"])
        self.assertEqual(self.add(leg).status_code, 409)
        self.assertEqual(apply_admin_action([leg.pk], "retry_library"), 0)
        updated = self.run_worker(leg, library_state="pending")
        self.assertIsNone(updated.library_track_id)
        self.assertEqual(updated.publication["deletion"], marker)


class HistoryVerificationTests(WorkerFixture):
    def test_real_overview_revokes_preview_and_privileged_actions_until_bounded_verification(self):
        _, _, leg = self.single()
        self.register(leg)
        path = self.path(leg)
        original = path.read_bytes()
        old = self.files()[str(leg.pk)][0][1]
        self.assertIsNotNone(old["url"])
        self.assertIsNotNone(old["track_url"])
        self.assertTrue(old["actions"]["delete"])
        rewrite_preserving_mtime(path)
        with patch.object(files, "_digest", side_effect=AssertionError("a History poll read media bytes")):
            invalid = self.files()[str(leg.pk)][0][1]
        self.assertEqual(invalid["availability"], "unverified")
        self.assertNotEqual(invalid["publication"], old["publication"])
        self.assertIsNone(invalid["url"])
        self.assertIsNone(invalid["track_url"])
        self.assertFalse(invalid["actions"]["delete"])
        self.assertEqual(self.client.get(old["url"]).status_code, 404)
        self.assertEqual(self.client.get(invalid["verify_url"], {"verify": 1}).status_code, 409)
        self.assertEqual(self.delete(leg).status_code, 409)
        rewrite_preserving_mtime(path, original)
        still_unverified = self.files()[str(leg.pk)][0][1]
        self.assertEqual(still_unverified["availability"], "unverified")
        self.assertEqual(self.client.get(invalid["verify_url"], {"verify": 1}).status_code, 200)
        refreshed = self.files()[str(leg.pk)][0][1]
        self.assertEqual(refreshed["availability"], "available")
        self.assertNotEqual(refreshed["publication"], old["publication"])
        self.assertEqual(refreshed["url"], old["url"])

    def test_legacy_publication_can_be_verified_without_hashing_the_listing(self):
        _, _, leg = self.single()
        plan = dict(leg.publication)
        plan.pop("file_witness", None)
        ManualRecordingLeg.objects.filter(pk=leg.pk).update(publication=plan)
        with patch.object(files, "_digest", side_effect=AssertionError("History read the recording")):
            legacy = self.files()[str(leg.pk)][0][1]
        self.assertEqual(legacy["availability"], "unverified")
        self.assertFalse(legacy["actions"]["add_to_library"])
        self.assertEqual(self.client.get(legacy["verify_url"], {"verify": 1}).status_code, 200)
        self.assertTrue(self.files()[str(leg.pk)][0][1]["actions"]["add_to_library"])


def web_worker(channel, user_id, leg_id):
    connections.close_all()
    user = get_user_model().objects.get(pk=user_id)
    client = Client()
    client.force_login(user)
    with patch.object(protocol, "request", FakeRecorder()):
        status = reverse("aircheck:manual-status")
        overview = reverse("aircheck:recording-overview")
        add = reverse("aircheck:recording-file-library", args=[leg_id])
        get_group_access_map()                    # explicitly warm this worker's process-local route cache
        authorize(user, "aircheck.control")       # warm the ordinary authorization path as well
        while (mode := channel.recv()) != "end":
            result = [client.get(status).status_code, client.get(overview).status_code]
            if mode == "deny":
                result.append(client.post(add, {"name": "Morning-Show-20270111-0600-a.flac"},
                                          content_type="application/json").status_code)
            channel.send(result)
    connections.close_all()


class FreshWebAuthorityTests(FileFixture):
    def test_route_and_capability_revoke_and_restore_in_two_independent_warm_workers(self):
        _, _, leg = self.single()
        workers = []
        connections.close_all()
        ctx = multiprocessing.get_context("fork")
        try:
            for _ in range(2):
                channel, remote = ctx.Pipe()
                worker = ctx.Process(target=web_worker, args=(remote, self.operator.pk, leg.pk), daemon=True)
                worker.start()
                remote.close()
                workers.append((channel, worker))

            def check(mode, expected):
                for channel, _worker in workers:
                    channel.send(mode)
                for channel, _worker in workers:
                    self.assertTrue(channel.poll(5), "warm web worker did not respond")
                    self.assertEqual(channel.recv(), expected)

            check("ready", [200, 200])
            access = GroupAccess.objects.get(group__name="rf_operator group")
            access.allowed_prefixes = "/recording/"
            access.save(update_fields=["allowed_prefixes"])
            check("deny", [403, 403, 403])
            access.allowed_prefixes = PREFIXES
            access.save(update_fields=["allowed_prefixes"])
            check("ready", [200, 200])
            binding = GroupRole.objects.get(group=access.group)
            role = binding.role
            binding.delete()
            check("deny", [403, 403, 403])
            GroupRole.objects.create(group=access.group, role=role)
            check("ready", [200, 200])
            self.assertIsNone(ManualRecordingLeg.objects.get(pk=leg.pk).due)
        finally:
            for channel, worker in workers:
                if worker.is_alive():
                    channel.send("end")
                worker.join(2)
                if worker.is_alive():
                    worker.terminate()
                    worker.join(2)
                channel.close()


class AdminDisableCommitTests(WebFixture, TransactionTestCase):
    def setUp(self):
        for slug in ("aircheck.control", "aircheck.stop_any", "schedule.edit"):
            Capability.objects.get_or_create(slug=slug, defaults={"label": slug})
        super().setUp()

    def config_editor(self, user):
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        user.user_permissions.add(Permission.objects.get(
            content_type__app_label="aircheck", codename="change_manualaircheckconfig"))
        return user

    def save_disabled(self, user, earlier):
        config = ManualAircheckConfig.objects.get()
        model_admin = admin.ManualAircheckConfigAdmin(ManualAircheckConfig, admin.admin.site)
        request = SimpleNamespace(user=user)
        self.assertTrue(model_admin.has_change_permission(request, config))
        config.enabled = False
        model_admin.save_model(request, config, SimpleNamespace(override_root=earlier), True)

    def before_save(self, action):
        with ThreadPoolExecutor(max_workers=1) as workers:
            return workers.submit(independently, action).result(4)

    def assert_preserved(self, user, root, earlier=None):
        with self.assertRaises(PermissionDenied):
            self.save_disabled(user, earlier)
        root.refresh_from_db()
        self.assertTrue(root.open)
        self.assertEqual(root.cancelled, {})
        self.assertTrue(ManualAircheckConfig.objects.get().enabled)
        self.assertEqual(self.audits(), [])

    def test_idle_validation_cannot_disable_a_new_root(self):
        user = self.config_editor(self.viewer)
        self.assertEqual(admin.disable_control(user), (None, None))
        root, _ = self.before_save(lambda: self.recording(protocol.actor_for(self.other)))
        self.assert_preserved(user, root)

    def test_owned_root_that_gains_scheduled_coverage_requires_override(self):
        user = self.config_editor(self.viewer)
        root, _ = self.recording(protocol.actor_for(user))
        occurrence = self.occurrence()
        self.assertEqual(admin.disable_control(user), (None, None))

        def attach():
            with write_authority():
                self.cover(occurrence, root, role="manual")

        self.before_save(attach)
        self.assert_preserved(user, root)

    def test_stale_override_is_rechecked_and_successful_audit_names_current_root(self):
        user = self.config_editor(self.station_admin)
        root, _ = self.recording(protocol.actor_for(self.other))
        problem, earlier = admin.disable_control(user)
        self.assertIsNone(problem)
        binding = GroupRole.objects.get(group__name="rec_station_admin group")
        self.before_save(lambda: GroupRole.objects.filter(pk=binding.pk).delete())
        self.assert_preserved(user, root, earlier)
        GroupRole.objects.create(group=binding.group, role=binding.role)

        def rollover():
            with write_authority():
                ManualRecording.objects.filter(pk=root.pk).update(open=False)
                return self.recording(protocol.actor_for(self.viewer))[0]

        actual = self.before_save(rollover)
        self.save_disabled(user, earlier)
        actual.refresh_from_db()
        self.assertFalse(actual.open)
        self.assertEqual(actual.cancelled["reason"], "disabled")
        self.assertEqual([event["root"] for event in self.audits()], [str(actual.pk)])


class OccurrenceCancellationRaceTests(TimedAudio):
    def test_successor_can_join_after_cancel_commits_before_the_recorder_closes(self):
        self.handles(5, 5)
        a, b, c = self.log(6, self.morning), self.log(7, self.talk), self.log(8, self.music)
        self.rule("rotation", rotation=self.morning)
        self.rule("rotation", rotation=self.talk)
        self.start_recorder()
        self.operator()
        self.airs(a[0], self.at(10), 50)
        self.airs(b[0], self.at(58), 40)
        self.airs(c[0], self.at(98), 30)
        self.until_time(57)
        first, successor = self.occurrence(self.morning), self.occurrence(self.talk)
        root = ManualRecording.objects.get(open=True)
        self.advance(1, tick=False)
        self.assertFalse(RecordingCoverage.objects.filter(recording=root, occurrence=successor).exists())
        self.assertEqual(self.web_cancel(first)["stopped"], [])
        self.assertTrue(ManualRecording.objects.get(pk=root.pk).open)
        self.coordinator.tick()
        self.assertTrue(RecordingCoverage.objects.filter(recording=root, occurrence=successor,
                                                         ended_at__isnull=True).exists())
        self.assertTrue(ManualRecording.objects.get(pk=root.pk).open)
        self.until(self.concluded(self.talk))
        self.settle()
        self.publish_all()
        self.assertEqual(ManualRecording.objects.count(), 1)
        first, successor = self.occurrence(self.morning), self.occurrence(self.talk)
        self.assertEqual((first.state, successor.state), ("cancelled", "completed"))
        [(start, end)] = self.files()
        self.assert_near(start, self.at(5), 0.15)
        self.assert_near(end, self.at(103), 0.15)

    def test_cancel_commits_before_in_flight_start_is_admitted(self):
        self.handles(5, 5)
        a = self.log(6, self.morning)
        self.rule("rotation", rotation=self.morning)
        self.start_recorder()
        self.operator()
        self.airs(a[0], self.at(10), 40)
        command = self.transport.command
        replies = []

        def cancel_before_admission(action, key, target, actor, placement):
            if action == "start":
                self.web_cancel(self.occurrence(self.morning))
            reply = command(action, key, target, actor, placement)
            if action == "start":
                replies.append(reply)
            return reply

        with patch.object(self.transport, "command", cancel_before_admission):
            self.until(lambda: bool(replies))
        self.assertEqual((replies[0]["accepted"], replies[0]["reason"]),
                         (False, "scheduled_occurrence_cancelled"))
        self.assertFalse(ManualRecording.objects.exists())
        self.assertFalse(ManualRecordingLeg.objects.exists())
        self.assertEqual(self.occurrence(self.morning).state, "cancelled")

    def test_start_can_win_before_the_coordinator_links_coverage(self):
        self.handles(0, 0)
        self.start_recorder()
        self.operator()
        occurrence = RecordingOccurrence.objects.create(
            id=uuid4(), key="unlinked-scheduler-start", mode="program", content_kind="rotation",
            content_id=self.morning.pk, label="Morning Show", state="scheduled",
            nominal_start=self.at(10), nominal_end=self.at(70))
        self.advance(5, tick=False)
        # The authority can commit a Start before apply_start has stored the coverage link.
        reply = self.r.command(str(uuid4()), "start", actor=protocol.scheduler_actor(occurrence.pk), placement={})
        self.assertTrue(reply["accepted"], reply)
        self.assertFalse(RecordingCoverage.objects.filter(occurrence=occurrence).exists())
        Capability.objects.get_or_create(slug="schedule.edit", defaults={"label": "Schedule edit"})
        self.client.force_login(member("cancel-editor", "aircheck.control", "schedule.edit"))
        response = self.client.post(reverse("aircheck:recording-cancel"), {"key": occurrence.key},
                                    content_type="application/json")
        self.assertEqual(response.status_code, 403, response.content)
        self.assertTrue(ManualRecording.objects.get(pk=reply["recording_id"]).open)


class MembershipCutTests(MembershipFixture):
    def test_short_associated_parts_on_both_sides_of_duration_cuts(self):
        start = utc(8, 12, 12)
        previous = self.program("Previous", utc(8, 12), start, post=15)
        current = self.program("Current", start, start + timedelta(seconds=18), pre=0, post=0)
        following = self.program("Following", current.actual_end, utc(8, 13), pre=15)
        first_root, second_root = self.root(previous, current), self.root(following, current)
        for root in (first_root, second_root):
            root.cancelled = {"reason": "duration_limit"}
            root.save(update_fields=["cancelled"])
        a = self.file(first_root, "first-cut.flac", utc(8, 11, 59, 55), start + timedelta(seconds=7))
        b = self.file(second_root, "second-cut.flac", current.actual_end - timedelta(seconds=7), utc(8, 12, 40))
        for leg in (a, b):
            self.assertEqual(self.statuses(leg)["Current"], ("member", "partial"))
            self.assertIn("Current", publication.library_metadata(leg)[1])
            self.assertIn("Current", self.listed()[str(leg.pk)])

    def test_inferred_grace_and_unexplained_edge_do_not_claim_a_program(self):
        start = utc(8, 12)
        row = self.program("Uncertain", start, start + timedelta(minutes=30))
        row.evidence.update(end_reason="end_not_observed",
                            confirmed_air_end=(start + timedelta(minutes=3)).isoformat())
        row.save(update_fields=["evidence"])
        root = self.root(row)
        early = self.file(root, "early.flac", start, start + timedelta(minutes=4))
        late = self.file(root, "grace.flac", start + timedelta(minutes=29), start + timedelta(minutes=32), ordinal=1)
        self.assertEqual(self.statuses(early)["Uncertain"], ("member", "unknown"))
        self.assertEqual(self.statuses(late)["Uncertain"], ("unknown", None))
        self.assertNotIn("Uncertain", publication.library_metadata(late)[1])

        previous = self.program("Earlier", utc(8, 10), utc(8, 11), post=0)
        later = self.program("Later", utc(8, 11), start, pre=0)
        root = self.root(previous, later)
        RecordingCoverage.objects.filter(recording=root, occurrence=later).update(begun_at=utc(8, 11, 0, 5))
        edge = self.file(root, "inconclusive-edge.flac", utc(8, 10, 59), utc(8, 11, 0, 2))
        self.assertEqual(self.statuses(edge)["Later"], ("unknown", None))


class FollowClockRegistrationTests(TimedAudio):
    def test_follow_clock_publishes_the_configured_name_and_history_placement(self):
        from aircheck.tests.scheduled_recording_support import ZONE

        self.handles(2, 3)
        self.rule("clock", mode="clock", clock_start=self.at(60).astimezone(ZONE).time(),
                  clock_end=self.at(120).astimezone(ZONE).time(), date=self.at(60).astimezone(ZONE).date(),
                  library="on", label="Local News Window")
        kind = CategoryKind.objects.create(code="ARCHIVE", name="Archive")
        Category.objects.create(code=self.destination_path.name, name="Aircheck", kind=kind)
        self.start_recorder(register=True)
        operator = self.operator()
        self.until(self.concluded(mode="clock"))
        self.settle()
        with override_settings(LIBRARY_ROOT=self.destination_path.parent):
            self.publish_all()
            occurrence = self.occurrence(mode="clock")
            self.assertEqual((occurrence.actual_start, occurrence.actual_end), (None, None))
            leg = ManualRecordingLeg.objects.get()
            self.assertEqual(leg.library_state, "registered", leg.problem)
            track = Track.objects.get(pk=leg.library_track_id)
            self.assertEqual((track.artist.name, track.title), ("Aircheck", "Local News Window"))
            self.client.force_login(operator)
            response = self.client.get(reverse("aircheck:recording-overview"))
            self.assertEqual(response.status_code, 200, response.content)
            [row] = [item for item in response.json()["history"] if item["id"] == str(occurrence.pk)]
            [entry] = row["files"]
            self.assertEqual(entry["membership"], {"status": "member", "extent": "full"})
            first, end = self.decoded_span(leg)
            self.assert_near(first, self.at(58), 0.15)
            self.assert_near(end, self.at(123), 0.15)
