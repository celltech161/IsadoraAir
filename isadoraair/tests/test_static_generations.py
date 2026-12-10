"""r0157 (roadmap 1.29): content generation retention and housekeeping.

The fixed policy (isadoraair/static_generations.py): keep the current
generation, the ten most recently superseded, anything superseded less than
180 days ago, and anything a live process has leased; prune only when every
criterion allows it; when unsure, keep and say why.
"""
import errno
import json
import os
import stat
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.staticfiles.storage import staticfiles_storage
from django.core.management import call_command
from django.test import SimpleTestCase

from isadoraair import static_generations as sg
from isadoraair import static_storage
from isadoraair.tests.test_static_permissions import (
    ASSET, CONFINEMENT, FIXTURE_PREFIX, GenerationFixtureMixin, collect, mode, nginx_unservable, snapshot, tree_bytes,
)

DAY = 86400.0
T0 = 1_800_000_000.0


class RetentionFixture(GenerationFixtureMixin):
    def publish(self, version, at):
        """Publish the fixture with app.js = ``version`` and activate it at ``at``."""
        self.write_source("app.js", f"window.fixture = {version};\n")
        identity, _created = static_storage.publish_generation(str(self.static_root), static_storage.static_sources())
        sg.housekeeping(str(self.static_root), activate=identity, prune=False, now=at)
        return identity

    def history(self):
        return json.loads((self.versions() / sg.HISTORY_NAME).read_text())

    def run_housekeeping(self, at, **kwargs):
        return sg.housekeeping(str(self.static_root), now=at, **kwargs)


class RetentionPolicyTests(RetentionFixture, SimpleTestCase):
    def test_an_unchanged_inventory_reuses_the_current_generation(self):
        collect()
        first = self.identity()
        before = self.history()
        collect()
        self.assertEqual(self.published(), [first])
        self.assertEqual(self.history()["current"], first)
        self.assertEqual(self.history()["generations"][first]["last_activated"],
                         before["generations"][first]["last_activated"])

    def test_both_count_and_age_must_allow_pruning(self):
        ids = [self.publish(i, T0 + i * DAY) for i in range(16)]       # 1 current + 15 superseded
        # 100 days after the last supersession: everything is younger than 180 days.
        report = self.run_housekeeping(T0 + 115 * DAY)
        self.assertEqual(report.pruned, [])
        self.assertEqual(len(self.published()), 16)
        # 200 days later: the 10 most recently superseded are kept by count,
        # the 5 older ones are past 180 days and not among them.
        report = self.run_housekeeping(T0 + 215 * DAY)
        self.assertEqual(sorted(report.pruned), sorted(ids[:5]))
        self.assertEqual(sorted(self.published()), sorted(ids[5:]))
        kept = dict(report.kept)
        self.assertIn("current generation", kept[ids[15]])
        for identity in ids[5:15]:
            self.assertTrue(any("most recently superseded" in r for r in kept[identity]), identity)

    def test_count_alone_never_prunes_a_young_generation(self):
        ids = [self.publish(i, T0 + i * DAY) for i in range(14)]
        report = self.run_housekeeping(T0 + 150 * DAY)        # oldest superseded 149 days ago
        self.assertEqual(report.pruned, [])
        self.assertTrue(any("kept" in r and "more days" in r for r in dict(report.kept)[ids[0]]))

    def test_age_alone_never_prunes_one_of_the_ten_most_recent(self):
        ids = [self.publish(i, T0 + i * DAY) for i in range(11)]  # 10 superseded
        report = self.run_housekeeping(T0 + 1000 * DAY)
        self.assertEqual(report.pruned, [])
        self.assertEqual(sorted(self.published()), sorted(ids))

    def test_reactivation_resets_the_supersession_clock(self):
        old = self.publish(0, T0)
        ids = [self.publish(i, T0 + i * DAY) for i in range(1, 13)]
        again = self.publish(0, T0 + 300 * DAY)                    # sources match `old` again
        self.assertEqual(again, old)
        self.assertEqual(self.history()["current"], old)
        self.assertIsNone(self.history()["generations"][old]["superseded_at"])
        self.publish(99, T0 + 301 * DAY)                           # superseded again
        self.assertEqual(self.history()["generations"][old]["superseded_at"], T0 + 301 * DAY)
        report = self.run_housekeeping(T0 + 400 * DAY)
        # `old` is the most recently superseded now and only 99 days old: kept.
        self.assertIn(old, self.published())
        self.assertNotIn(old, report.pruned)
        # The generations it displaced from the ten are old enough to go.
        self.assertIn(ids[0], report.pruned)

    def test_a_pruned_generation_is_rebuilt_by_a_later_collection(self):
        old = self.publish(0, T0)
        old_tree = tree_bytes(self.versions() / old)
        for i in range(1, 13):
            self.publish(i, T0 + i * DAY)
        self.run_housekeeping(T0 + 400 * DAY)
        self.assertNotIn(old, self.published())
        self.write_source("app.js", "window.fixture = 0;\n")       # a restore of the old sources
        collect()
        self.assertIn(old, self.published())
        self.assertEqual(tree_bytes(self.versions() / old), old_tree)


    def test_activation_order_ignores_equal_and_backward_wall_timestamps(self):
        ids = [self.publish(i, T0 + (0 if i < 6 else -i) * DAY) for i in range(14)]
        self.assertEqual(self.history()["previous"], ids[:-1])
        report = self.run_housekeeping(T0 + 200 * DAY)
        self.assertEqual(set(report.pruned), set(ids[:3]))
        self.assertEqual(set(self.published()), set(ids[3:]))

    def test_invalid_history_cannot_authorize_pruning(self):
        ids = [self.publish(i, T0 + i * DAY) for i in range(12)]
        valid = self.history()
        for field, bad_value in (("superseded_at", float("nan")), ("first_published", -1),
                                 ("last_activated", True)):
            history = json.loads(json.dumps(valid))
            history["generations"][ids[0]][field] = bad_value
            (self.versions() / sg.HISTORY_NAME).write_text(json.dumps(history))
            self.assertEqual(self.run_housekeeping(T0 + 400 * DAY).pruned, [])
            self.assertEqual(set(self.published()), set(ids))


class LeaseProtectionTests(RetentionFixture, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.ids = [self.publish(i, T0 + i * DAY) for i in range(12)]
        self.oldest = self.ids[0]                                   # prunable at T0 + 400 days

    def lease(self, identity, **overrides):
        name = sg.write_lease(str(self.static_root), identity)
        path = self.versions() / sg.LEASES_DIRECTORY / name
        if overrides:
            payload = json.loads(path.read_text())
            payload.update(overrides)
            path.write_text(json.dumps(payload))
        return path

    def test_a_live_process_lease_protects_its_generation(self):
        self.lease(self.oldest)
        report = self.run_housekeeping(T0 + 400 * DAY)
        self.assertNotIn(self.oldest, report.pruned)
        self.assertTrue(any("live process" in r for r in dict(report.kept)[self.oldest]))

    def test_a_dead_lease_is_removed_and_protects_nothing(self):
        path = self.lease(self.oldest, start_time=1)               # this PID, another process's start
        report = self.run_housekeeping(T0 + 400 * DAY)
        self.assertIn(self.oldest, report.pruned)
        self.assertFalse(path.exists())
        self.assertEqual(report.dead_leases_removed, 1)

    def test_a_lease_from_before_the_last_boot_is_dead(self):
        self.lease(self.oldest, boot_id="00000000-0000-0000-0000-000000000000")
        self.assertIn(self.oldest, self.run_housekeeping(T0 + 400 * DAY).pruned)

    def test_an_uncertain_lease_keeps_its_generation(self):
        path = self.lease(self.oldest, pid_namespace="pid:[1]")
        report = self.run_housekeeping(T0 + 400 * DAY)
        self.assertNotIn(self.oldest, report.pruned)
        self.assertTrue(path.exists())                              # never removed while uncertain
        self.assertTrue(any("cannot be judged" in r for r in dict(report.kept)[self.oldest]))

    def test_an_unreadable_lease_keeps_everything_prunable(self):
        (self.versions() / sg.LEASES_DIRECTORY).mkdir(exist_ok=True)
        (self.versions() / sg.LEASES_DIRECTORY / f"garbage{sg.LEASE_SUFFIX}").write_text("{not json")
        report = self.run_housekeeping(T0 + 400 * DAY)
        self.assertEqual(report.pruned, [])

    def test_lease_cannot_be_admitted_between_eligibility_and_pruning(self):
        self.write_source("app.js", "window.fixture = 0;\n")
        worker = static_storage._ProcessGeneration()
        self.assertEqual(worker.prime(str(self.static_root)), self.oldest)
        path = self.versions() / self.oldest / FIXTURE_PREFIX / "app.js"
        evaluate = sg.evaluate

        def attempt_late_lease(*args, **kwargs):
            statuses = evaluate(*args, **kwargs)
            self.assertTrue(next(status for status in statuses if status.name == self.oldest).prunable)
            self.assertEqual(path.read_bytes(), b"window.fixture = 0;\n")
            with self.assertLogs("isadoraair.static_storage", "WARNING") as logs:
                self.assertIsNone(worker.lookup(str(self.static_root)))
            self.assertEqual([record.levelname for record in logs.records], ["WARNING"])
            self.assertEqual(path.read_bytes(), b"window.fixture = 0;\n")
            print("PRUNE_LOCK: serving path intact during eligibility; late binding failed closed")
            return statuses

        with mock.patch.object(sg, "evaluate", side_effect=attempt_late_lease):
            report = self.run_housekeeping(T0 + 400 * DAY)
        self.assertEqual(report.pruned, [self.oldest])
        self.assertFalse(path.exists())

    def test_existing_lease_keeps_serving_path_during_housekeeping(self):
        self.write_source("app.js", "window.fixture = 0;\n")
        worker = static_storage._ProcessGeneration()
        self.assertEqual(worker.lookup(str(self.static_root))[0], self.oldest)
        path = self.versions() / self.oldest / FIXTURE_PREFIX / "app.js"
        evaluate = sg.evaluate

        def check_serving_path(*args, **kwargs):
            statuses = evaluate(*args, **kwargs)
            self.assertFalse(next(status for status in statuses if status.name == self.oldest).prunable)
            self.assertEqual(path.read_bytes(), b"window.fixture = 0;\n")
            return statuses

        with mock.patch.object(sg, "evaluate", side_effect=check_serving_path):
            self.assertEqual(self.run_housekeeping(T0 + 400 * DAY).pruned, [])
        self.assertEqual(path.read_bytes(), b"window.fixture = 0;\n")

    def test_web_process_lease_is_written_before_the_generation_is_named(self):
        collect()
        static_storage.PROCESS_GENERATION.reset()
        url = staticfiles_storage.url(ASSET)
        current = self.identity()
        self.assertIn(f"/versions/{current}/", url)
        leases = sg._read_leases(*self._versions_fd())
        self.assertTrue(any(lease and lease["generation"] == current and lease["pid"] == os.getpid()
                            for lease in leases.values()))
        directory = self.versions() / sg.LEASES_DIRECTORY
        self.assertEqual(mode(directory), 0o700)
        self.assertTrue(all(mode(p) == 0o600 for p in directory.iterdir()))
        collect()                                                   # reconcile never widens them
        self.assertEqual(mode(directory), 0o700)
        self.assertEqual(nginx_unservable(self.static_root), [])

    def test_a_lease_failure_never_admits_an_immutable_url(self):
        collect()
        static_storage.PROCESS_GENERATION.reset()
        with mock.patch.object(sg, "write_lease", side_effect=OSError(28, "No space left on device")), \
                self.assertLogs("isadoraair.static_storage", "ERROR"):
            self.assertFalse(static_storage.process_generation_ready())
            self.assertNotIn("/versions/", staticfiles_storage.url(ASSET))

    def _versions_fd(self):
        root_fd = static_storage.open_static_root(str(self.static_root))
        self.addCleanup(os.close, root_fd)
        fd = static_storage._open_child_directory(root_fd, "versions", "versions")
        self.addCleanup(os.close, fd)
        return fd, "versions"


class HousekeepingSafetyTests(RetentionFixture, SimpleTestCase):
    def test_an_untrusted_history_is_set_aside_and_nothing_is_pruned(self):
        ids = [self.publish(i, T0 + i * DAY) for i in range(13)]
        (self.versions() / sg.HISTORY_NAME).write_text("{broken")
        report = self.run_housekeeping(T0 + 1000 * DAY)
        self.assertEqual(report.pruned, [])
        self.assertTrue(report.problems)
        self.assertTrue(any(p.name.startswith(f"{static_storage.TEMP_PREFIX}untrusted-history-")
                            for p in self.staging().iterdir()))
        # The new history starts every clock at the time it was rebuilt.
        report = self.run_housekeeping(T0 + 1100 * DAY)
        self.assertEqual(report.pruned, [])
        self.assertEqual(sorted(self.published()), sorted(ids))

    def test_an_unknown_generation_starts_its_clock_when_first_seen(self):
        collect()
        stray = self.versions() / "0123456789abcdef0123"
        stray.mkdir()
        report = self.run_housekeeping(T0 + 1000 * DAY)
        self.assertNotIn(stray.name, report.pruned)
        self.assertEqual(self.history()["generations"][stray.name]["superseded_at"], T0 + 1000 * DAY)

    def test_a_housekeeping_failure_never_undoes_publication(self):
        with mock.patch.object(sg, "housekeeping", side_effect=OSError(5, "I/O error")), \
                self.assertLogs("isadoraair.static_storage", "WARNING"):
            collect()
        self.assertEqual(self.published(), [self.identity()])
        static_storage.PROCESS_GENERATION.reset()
        self.assertIn(f"/versions/{self.identity()}/", staticfiles_storage.url(ASSET))

    def test_concurrent_collection_and_manual_prune_use_the_same_lock(self):
        collect()
        self.write_source("app.js", "window.fixture = 42;\n")
        old_generations = self.published()
        with sg.GenerationLock(self.static_root):
            with mock.patch.object(sg, "LOCK_TIMEOUT_SECONDS", 0):
                with self.assertRaises(static_storage.StaticGenerationError) as prune_error:
                    self.run_housekeeping(T0)
                self.assertEqual(prune_error.exception.errno, errno.EAGAIN)
                with self.assertRaises(static_storage.StaticGenerationError) as collection_error:
                    collect()
                self.assertEqual(collection_error.exception.errno, errno.EAGAIN)
                self.assertEqual(self.published(), old_generations)
        collect()
        self.assertIn(self.identity(), self.published())
        self.assertEqual(self.run_housekeeping(T0).pruned, [])

    def test_interrupted_removal_only_leaves_private_eligible_remnants(self):
        ids = [self.publish(i, T0 + i * DAY) for i in range(13)]
        kept = ids[0]
        sg.write_lease(self.static_root, kept)
        kept_bytes = tree_bytes(self.versions() / kept)
        with mock.patch.object(static_storage, "_remove_tree", side_effect=OSError(16, "busy")):
            report = self.run_housekeeping(T0 + 400 * DAY)
        self.assertEqual(report.pruned, [ids[1]])
        self.assertTrue(report.problems)
        self.assertFalse((self.versions() / ids[1]).exists())
        aside, = [p for p in self.staging().iterdir() if p.name.startswith(sg.PRUNE_PREFIX)]
        self.assertEqual(mode(self.staging()), 0o700)
        self.run_housekeeping(T0 + 401 * DAY)
        self.assertFalse(aside.exists())
        self.assertEqual(tree_bytes(self.versions() / kept), kept_bytes)

    def test_private_artifacts_remain_private_across_permission_repair(self):
        collect()
        identity = self.identity()
        static_storage.PROCESS_GENERATION.reset()
        self.assertTrue(static_storage.process_generation_ready())
        pending = self.staging() / f"{static_storage.TEMP_PREFIX}unfinished"
        pending.mkdir(mode=0o700)
        (pending / "unfinished.js").write_text("pending")
        collect()
        self.assertEqual(mode(self.staging()), 0o700)
        self.assertEqual(mode(pending), 0o700)
        self.assertEqual(mode(pending / "unfinished.js"), 0o600)
        self.assertEqual(mode(self.versions() / sg.HISTORY_NAME), 0o600)
        self.assertEqual(mode(self.versions() / identity / static_storage.GENERATION_RECORD), 0o600)
        self.assertEqual(mode(self.versions() / identity / ASSET), 0o644)
        self.assertEqual(nginx_unservable(self.static_root), [])


class PruneConfinementTests(RetentionFixture, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.external = self.base / "private"
        (self.external / "deep").mkdir(parents=True)
        (self.external / "deep" / "secret").write_text("secret")
        os.chmod(self.external, 0o700)
        self.before = snapshot(self.external)
        self.ids = [self.publish(i, T0 + i * DAY) for i in range(12)]

    def test_symlinks_inside_a_pruned_generation_are_removed_as_entries(self):
        victim = self.versions() / self.ids[0]
        os.symlink(self.external, victim / "escape-dir")
        os.symlink(self.external / "deep" / "secret", victim / "escape-file")
        report = self.run_housekeeping(T0 + 400 * DAY)
        self.assertIn(self.ids[0], report.pruned)
        self.assertEqual(snapshot(self.external), self.before)

    def test_a_symlink_in_place_of_a_generation_is_never_a_generation(self):
        victim = self.versions() / self.ids[0]
        for path in sorted(victim.rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        victim.rmdir()
        os.symlink(self.external, victim)
        report = self.run_housekeeping(T0 + 400 * DAY)
        self.assertNotIn(self.ids[0], report.pruned)
        self.assertTrue(os.path.islink(victim))
        self.assertEqual(snapshot(self.external), self.before)

    def test_a_symlinked_leases_directory_is_refused(self):
        os.symlink(self.external, self.versions() / sg.LEASES_DIRECTORY)
        with self.assertRaises(CONFINEMENT):
            self.run_housekeeping(T0 + 400 * DAY)
        self.assertEqual(snapshot(self.external), self.before)
        self.assertEqual(len(self.published()), 12)


class StaticGenerationsCommandTests(RetentionFixture, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.ids = [self.publish(i, T0 + i * DAY) for i in range(12)]

    def command(self, *args, at=T0 + 400 * DAY):
        out = StringIO()
        with mock.patch.object(sg.time, "time", return_value=at):
            call_command("static_generations", *args, stdout=out)
        return out.getvalue()

    def test_the_inventory_is_read_only(self):
        before = snapshot(self.versions())
        text = self.command()
        self.assertEqual(snapshot(self.versions()), before)
        self.assertIn("current", text)
        self.assertIn(self.ids[0], text)
        self.assertIn("prunable", text)

    def test_prune_without_execute_is_a_dry_run(self):
        before = snapshot(self.versions())
        text = self.command("--prune")
        self.assertIn("WOULD PRUNE", text)
        self.assertIn("dry run", text)
        self.assertEqual(snapshot(self.versions()), before)

    def test_prune_execute_removes_only_what_the_policy_allows(self):
        text = self.command("--prune", "--execute")
        self.assertIn(self.ids[0], text)
        self.assertEqual(sorted(self.published()), sorted(self.ids[1:]))
