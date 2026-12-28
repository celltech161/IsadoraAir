"""The single-pass reader decides exactly as the established one, on plain, unusual and damaged histories; and it alone
refuses a manifest whose stored bytes are not the object that the trusted commit names."""
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from unittest import mock
import zlib

from django.test import SimpleTestCase

from .phase_b_helpers import manifest
from isadoraair_updater import chain, release
from isadoraair_updater.chain import SinglePassRepository, object_id, parse_tree
from isadoraair_updater.process import CommandRunner, ProcessResult

ENV = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
       **{f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER") for key, value in (("NAME", "t"), ("EMAIL", "t@invalid"))}}


class _History(SimpleTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name) / "r"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "core.symlinks", "true")
        (self.repo / "app").write_text("0")
        self.releases = self.repo / "deploy" / "releases"
        self.releases.mkdir(parents=True)
        self.save("boot", "app")
        self.boot = self.git("rev-parse", "HEAD")

    def git(self, *args, stdin=None):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=ENV, check=True, capture_output=True, input=stdin).stdout.decode().strip()

    def save(self, message, *paths):
        self.git("add", "-A", "--", *(paths or (".",)))
        self.git("commit", "-qm", message)

    def file(self, number):
        return self.releases / f"r{number:04d}.json"

    def text(self, number, **changes):
        return json.dumps(manifest(f"r{number:04d}", f"r{number - 1:04d}" if number > 1 else None,
                                   bootstrap=self.boot if number == 1 else None, **changes))

    def put(self, *numbers, **changes):
        for number in numbers:
            self.file(number).write_text(self.text(number, **changes))
            self.save(f"r{number}")

    def edit(self, number, summary):
        self.file(number).write_text(self.text(number, summary=summary))

    def side(self, work, *merge):
        """``work`` on a side branch, then a merge that keeps both histories."""
        self.git("switch", "-qc", "side")
        work()
        self.git("switch", "-q", "main")
        (self.repo / "app").write_text("m")
        self.save("m", "app")
        self.git("merge", "-q", "--no-ff", *(merge or ("-m", "merge")), "side")

    def decide(self, kind):
        repository = kind(self.repo / ".git", "unused", "main", CommandRunner())
        self.last = repository
        try:
            return [dataclasses.astuple(entry) for entry in release.load_chain(repository, self.tip)]
        except release.ReleaseError as exc:
            return f"refused: {exc}"

    def same(self, accepted, asked_again=None):
        self.tip = self.git("rev-parse", "main")
        old, new = self.decide(release.TrustedRepository), self.decide(SinglePassRepository)
        self.assertEqual(old, new)
        self.assertIs(isinstance(new, list), accepted, str(new)[:200])
        if asked_again is not None:
            self.assertEqual(self.last.asked_again, asked_again)

    def object_file(self, oid):
        path = self.repo / ".git" / "objects" / oid[:2] / oid[2:]
        path.chmod(0o644)
        return path

    def forge(self, kind, oid, content):
        self.object_file(oid).write_bytes(zlib.compress(b"%s %d\x00" % (kind.encode(), len(content)) + content))


class SameDecisionTests(_History):
    def test_plain(self):
        self.put(1, 2, 3, 4)
        self.same(True, asked_again=0)
        self.assertEqual([entry[2] for entry in self.decide(SinglePassRepository)][0], self.boot)

    def test_changed_once(self):
        self.put(1, 2)
        self.edit(2, "other")
        self.save("edit")
        self.put(3)
        self.same(False, asked_again=1)

    def test_changed_and_changed_back(self):
        self.put(1, 2)
        before = self.file(2).read_text()
        self.edit(2, "other")
        self.save("edit")
        self.file(2).write_text(before)
        self.save("back")
        self.put(3)
        self.same(False)

    def test_deleted_and_restored(self):
        self.put(1, 2)
        before = self.file(2).read_text()
        self.file(2).unlink()
        self.save("gone")
        self.file(2).write_text(before)
        self.save("again")
        self.same(False)

    def test_deleted(self):
        self.put(1, 2, 3)
        self.file(2).unlink()
        self.save("gone")
        self.same(False)

    def test_renamed_and_back(self):
        self.put(1, 2)
        self.file(2).rename(self.releases / "x.txt")
        self.save("away")
        (self.releases / "x.txt").rename(self.file(2))
        self.save("back")
        self.same(False)

    def test_renamed_into_place(self):
        self.put(1)
        (self.repo / "draft.json").write_text(self.text(2))
        self.save("draft")
        (self.repo / "draft.json").rename(self.file(2))
        self.save("r2")
        self.same(True)

    def test_mode_change(self):
        self.put(1, 2)
        self.file(2).chmod(0o755)
        self.save("mode")
        self.same(False)

    def test_two_in_one_commit(self):
        self.put(1)
        self.file(2).write_text(self.text(2))
        self.put(3)
        self.same(False)

    def test_harmless_merge(self):
        self.put(1, 2)
        self.side(lambda: ((self.repo / "side").write_text("s"), self.save("side", "side")))
        self.put(3)
        self.same(True)

    def test_release_on_a_merged_branch(self):
        self.put(1)
        self.side(lambda: self.put(2))
        self.put(3)
        self.same(True)

    def test_side_edit_dropped_by_the_merge(self):
        self.put(1, 2)
        self.side(lambda: (self.edit(2, "side"), self.save("side")), "-s", "ours", "-m", "merge")
        self.put(3)
        self.same(True)                                   # as established: the merge kept the original
        self.assertEqual(self.last.asked_again, 1)

    def test_edit_hidden_in_a_merge(self):
        self.put(1, 2)
        self.side(lambda: ((self.repo / "side").write_text("s"), self.save("side", "side")), "--no-commit")
        self.edit(2, "evil")
        self.save("merge")
        self.same(False)

    def test_added_twice(self):
        self.put(1)
        self.git("switch", "-qc", "side")
        self.put(2)
        self.git("switch", "-q", "main")
        self.put(2)
        (self.repo / "app").write_text("m")
        self.save("m", "app")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "side")
        self.tip = self.git("rev-parse", "main")
        self.assertEqual(self.decide(release.TrustedRepository), self.decide(SinglePassRepository))

    def test_gap_fork_and_foreign_names(self):
        self.put(1, 2, 3)
        self.releases.joinpath("r0099.json").write_text(json.dumps(manifest("r0099", "r0002")))
        self.save("fork")
        self.same(False)

    def test_a_name_with_a_line_break(self):
        self.put(1, 2)
        self.releases.joinpath("r0003\n.json").write_text(self.text(3))
        self.save("odd")
        self.same(False)

    def test_a_release_only_on_another_ref(self):
        self.put(1, 2)
        self.git("switch", "-qc", "review")
        self.put(3)
        self.git("switch", "-q", "main")
        self.same(True)
        self.assertEqual(len(self.decide(SinglePassRepository)), 2)

    def test_other_files_in_the_directory(self):
        self.put(1, 2)
        (self.releases / "README.md").write_text("x")
        self.save("readme")
        self.same(True, asked_again=0)


class RefusedTests(_History):
    def refuses(self, text="", also_before=None):
        self.tip = self.git("rev-parse", "main")
        new = self.decide(SinglePassRepository)
        self.assertIsInstance(new, str)
        self.assertIn(text, new)
        if also_before is not None:
            self.assertIs(isinstance(self.decide(release.TrustedRepository), str), also_before)

    def test_a_manifest_replaced_inside_the_object_store(self):
        self.put(1, 2, 3)
        oid = self.git("rev-parse", "HEAD:deploy/releases/r0002.json")
        self.forge("blob", oid, self.text(2, summary="forged").encode())
        self.refuses("does not match its identity", also_before=False)

    def test_the_same_when_every_release_is_asked_for_singly(self):
        """The established way in cannot be used to go around the check of the bytes."""
        self.put(1, 2, 3)
        self.forge("blob", self.git("rev-parse", "HEAD:deploy/releases/r0002.json"), self.text(2, summary="forged").encode())
        with mock.patch.object(SinglePassRepository, "_read_history"):
            self.refuses("does not match its identity")

    def test_a_forged_tree_or_commit(self):
        self.put(1, 2, 3)
        good = self.git("rev-parse", "HEAD:deploy/releases/r0002.json")
        forged = self.text(2, summary="forged").encode()
        other = self.git("hash-object", "-w", "--stdin", stdin=forged)
        tree = self.git("rev-parse", "HEAD:deploy/releases")
        raw = subprocess.run(["git", "-C", str(self.repo), "cat-file", "tree", tree], check=True, capture_output=True).stdout
        self.forge("tree", tree, raw.replace(bytes.fromhex(good), bytes.fromhex(other)))
        self.refuses(f"trusted tree {tree[:12]}")

    def test_a_truncated_object(self):
        self.put(1, 2)
        path = self.object_file(self.git("rev-parse", "HEAD:deploy/releases/r0002.json"))
        path.write_bytes(path.read_bytes()[:20])
        self.refuses(also_before=True)

    def test_replacement_refs_and_grafts_change_nothing(self):
        self.put(1, 2)
        self.edit(2, "changed")
        self.save("edit")
        edited = self.git("rev-parse", "HEAD")
        self.put(3)
        self.tip = self.git("rev-parse", "main")
        before = self.decide(SinglePassRepository)
        self.assertIn("r0002 has no unique immutable commit", before)
        # A replacement that shows r0003's parent without the edit: a history in which r0002 was never touched.
        tree = self.git("rev-parse", "HEAD^{tree}")
        clean = self.git("commit-tree", tree, "-p", f"{edited}~2", "-m", "r2 as if never edited")
        self.git("replace", edited, clean)
        self.assertEqual(self.decide(SinglePassRepository), before)
        self.git("replace", "-d", edited)
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        (self.repo / ".git" / "info" / "grafts").write_text(f"{self.tip} {edited}~2\n".replace(f"{edited}~2", self.git("rev-parse", f"{edited}~1")))
        self.assertEqual(self.decide(SinglePassRepository), before)

    def test_a_replaced_manifest_blob_is_read_as_the_original(self):
        self.put(1, 2)
        oid = self.git("rev-parse", "HEAD:deploy/releases/r0002.json")
        self.git("replace", oid, self.git("hash-object", "-w", "--stdin", stdin=self.text(2, services_requiring_restart=["isadoraair-engine"]).encode()))
        self.tip = self.git("rev-parse", "main")
        new = self.decide(SinglePassRepository)
        self.assertNotIn("isadoraair-engine", str(new))
        self.assertIn("isadoraair-engine", str(self.decide(release.TrustedRepository)))   # what was possible before

    def test_a_symbolic_link_as_manifest(self):
        self.put(1, 2)
        (self.releases / "r0003.json").symlink_to("r0002.json")
        self.save("link")
        self.refuses("must be a plain file", also_before=True)

    def test_a_shallow_history(self):
        self.put(1, 2, 3)
        shallow = self.repo.parent / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{self.repo}", str(shallow)], env=ENV, check=True, capture_output=True)
        self.repo = shallow
        self.refuses("complete history")

    def test_a_manifest_that_is_too_large(self):
        self.put(1, 2)
        self.file(3).write_text(self.text(3, summary="x" * 70000))
        self.save("r3")
        self.refuses(also_before=True)


class OutputNotUnderstoodTests(_History):
    """Whatever Git answers, a release is accepted only on the plain answer or by the established questions."""

    def runner(self, change):
        class Runner(CommandRunner):
            def run(self, argv, **kwargs):
                result = super().run(argv, **kwargs)
                return change(result) if "--name-status" in argv and "--full-history" in argv else result
        return Runner()

    def test_damaged_history_output(self):
        self.put(1, 2)
        self.edit(2, "changed")
        self.save("edit")                                                     # must be refused, whatever the output
        self.put(3)
        self.tip = self.git("rev-parse", "main")
        changes = {
            "failed": lambda r: dataclasses.replace(r, returncode=1), "timed out": lambda r: dataclasses.replace(r, timed_out=True),
            "too long": lambda r: dataclasses.replace(r, output_truncated=True), "empty": lambda r: dataclasses.replace(r, stdout=b""),
            "cut": lambda r: dataclasses.replace(r, stdout=r.stdout[:-30]), "head lost": lambda r: dataclasses.replace(r, stdout=r.stdout[7:]),
            "not text": lambda r: dataclasses.replace(r, stdout=r.stdout.replace(b"releases", b"rel\xffases")),
            "a commit twice": lambda r: dataclasses.replace(r, stdout=r.stdout + r.stdout),
            "odd status": lambda r: dataclasses.replace(r, stdout=r.stdout.replace(b"M\x00", b"R100\x00")),
        }
        for name, change in changes.items():
            with self.subTest(name):
                repository = SinglePassRepository(self.repo / ".git", "unused", "main", self.runner(change))
                with self.assertRaisesRegex(release.ReleaseError, "r0002 has no unique immutable commit"):
                    release.load_chain(repository, self.tip)
                self.assertGreater(repository.asked_again, 0)

    def test_bounds(self):
        seen = []

        class Runner(CommandRunner):
            def run(self, argv, **kwargs):
                seen.append((kwargs["timeout"], kwargs["output_limit"], kwargs["env"]["GIT_NO_REPLACE_OBJECTS"]))
                return super().run(argv, **kwargs)
        self.put(1, 2)
        release.load_chain(SinglePassRepository(self.repo / ".git", "unused", "main", Runner()), self.git("rev-parse", "main"))
        self.assertTrue(all(timeout <= 60 and limit <= chain.HISTORY_LIMIT and plain == "1" for timeout, limit, plain in seen))

    def test_object_helpers(self):
        self.assertEqual(object_id("blob", b"x"), hashlib.sha1(b"blob 1\x00x").hexdigest())
        for raw in (b"100644 a", b"100644 a\x00short", b"100644\x00" + b"1" * 20, (b"100644 a\x00" + b"1" * 20) * 2):
            with self.subTest(raw), self.assertRaises(release.ReleaseError):
                parse_tree(raw)

    def test_a_fetched_store_is_on_the_disk(self):
        """Found by the rehearsal: after a power cut the references named empty objects, and no update could be fetched again."""
        calls = []

        class Runner(CommandRunner):
            def run(self, argv, **kwargs):
                calls.append(argv)
                return super().run(argv, **kwargs)
        self.put(1)
        store = Path(self.repo).parent / "trusted.git"
        repository = SinglePassRepository(store, str(self.repo), "main", Runner())
        synced = []
        with mock.patch.object(release, "assert_root_protected_parents"), mock.patch.object(release, "assert_root_protected"), \
                mock.patch("isadoraair_updater.chain.os.fsync", lambda fd: synced.append(os.readlink(f"/proc/self/fd/{fd}"))):
            tip = repository.fetch()
        self.assertEqual(tip, self.git("rev-parse", "main"))
        objects = store / "objects"
        self.assertTrue([path for path in objects.glob("??/*")])                             # a small fetch: single objects
        self.assertEqual(set(synced), {str(objects), *(str(path) for path in objects.rglob("*"))})
        for argv in [argv for argv in calls if "init" not in argv]:
            self.assertIn("core.fsync=all", argv)

    def test_the_updater_uses_it(self):
        from isadoraair_updater import executor
        self.assertIs(executor.SinglePassRepository, SinglePassRepository)
        self.assertIsInstance(ProcessResult((), 0, b"", b""), ProcessResult)
