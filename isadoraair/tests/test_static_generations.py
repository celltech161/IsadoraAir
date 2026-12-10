"""r0157 (roadmap 1.29): content generation retention and housekeeping.

The fixed policy (isadoraair/static_generations.py): keep the current
generation, the ten most recently superseded, anything superseded less than
180 days ago, and anything a live process has leased; prune only when every
criterion allows it; when unsure, keep and say why.
"""
import fcntl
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
    ASSET, CONFINEMENT, GenerationFixtureMixin, collect, mode, nginx_unservable, snapshot, tree_bytes,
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

    def test_a_lease_taken_while_pruning_puts_the_generation_back(self):
        real = sg._read_leases
        calls = []

        def leases(versions_fd, label):
            calls.append(1)
            found = real(versions_fd, label)
            if len(calls) == 3:                                     # the re-read after renaming aside
                found["late.lease"] = dict(sg.process_identity(), generation=self.oldest)
            return found
        with mock.patch.object(sg, "_read_leases", leases):
            report = self.run_housekeeping(T0 + 400 * DAY)
        self.assertIn(self.oldest, self.published())
        self.assertTrue(tree_bytes(self.versions() / self.oldest))
        self.assertIn((self.oldest, ["leased while it was being pruned"]), report.kept)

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

    def test_a_lease_failure_never_breaks_page_rendering(self):
        collect()
        static_storage.PROCESS_GENERATION.reset()
        with mock.patch.object(sg, "write_lease", side_effect=OSError(28, "No space left on device")), \
                self.assertLogs("isadoraair.static_storage", "WARNING"):
            self.assertIn("/versions/", staticfiles_storage.url(ASSET))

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
        self.assertTrue(any(p.name.startswith(sg.HISTORY_NAME + ".untrusted-") for p in self.versions().iterdir()))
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

    def test_concurrent_housekeeping_waits_for_the_lock_then_gives_up(self):
        collect()
        fd = os.open(self.versions(), os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(sg, "LOCK_TIMEOUT_SECONDS", 0.3):
            with self.assertRaises(static_storage.StaticGenerationError):
                self.run_housekeeping(T0)
            # Inside collectstatic the same contention is contained.
            self.write_source("app.js", "window.fixture = 42;\n")
            with self.assertLogs("isadoraair.static_storage", "WARNING"):
                collect()
        self.assertIn(self.identity(), self.published())
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(self.run_housekeeping(T0).pruned, [])

    def test_a_removal_failure_is_reported_and_the_generation_kept(self):
        ids = [self.publish(i, T0 + i * DAY) for i in range(12)]
        with mock.patch.object(static_storage, "_remove_tree", side_effect=OSError(16, "busy")):
            report = self.run_housekeeping(T0 + 400 * DAY)
        self.assertEqual(report.pruned, [])
        self.assertTrue(report.problems)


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
