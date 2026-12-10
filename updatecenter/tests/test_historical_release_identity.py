"""Exercise a historical contract's skip path against real Git history."""

import subprocess
from unittest import SkipTest, mock

from django.test import SimpleTestCase

from . import test_r0126_release as contract
from .gitfixtures import FakeRepo


class HistoricalReleaseIdentityTests(SimpleTestCase):
    def setUp(self):
        self.repo = FakeRepo()
        self.addCleanup(self.repo.close)
        self.enterContext(mock.patch.object(contract, "PROJECT_ROOT", self.repo.work))
        self.enterContext(mock.patch.object(contract, "_git", side_effect=self.git))

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo.work), *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def test_a_genuinely_absent_release_can_skip(self):
        with self.assertRaises(SkipTest):
            contract._require_release(self)

    def test_an_uncommitted_manifest_cannot_skip(self):
        self.repo.write(contract.MANIFEST_PATH, "{}\n")
        self.assert_invalid_identity_fails()

    def test_a_manifest_introduced_by_a_merge_cannot_skip(self):
        self.git("switch", "-c", "side")
        self.repo.write("side.txt", "side\n")
        self.repo.commit("side change", push=False)
        self.git("switch", "main")
        self.git("merge", "--no-ff", "--no-commit", "side")
        self.repo.write(contract.MANIFEST_PATH, "{}\n")
        self.repo.commit("merge introduces manifest", push=False)
        self.assertEqual(len(self.git("rev-list", "--parents", "-n", "1", "HEAD").split()), 3)
        self.assertEqual(self.git("ls-tree", "--name-only", "HEAD", "--", contract.MANIFEST_PATH),
                         contract.MANIFEST_PATH)
        self.assertEqual(contract._introducing(), [])
        self.assert_invalid_identity_fails()

    def assert_invalid_identity_fails(self):
        with mock.patch.object(self, "skipTest", side_effect=AssertionError("unexpected historical skip")):
            with self.assertRaisesMessage(AssertionError, "no commit introduces it"):
                contract._require_release(self)

    def test_a_uniquely_introduced_manifest_resolves(self):
        self.repo.write(contract.MANIFEST_PATH, "{}\n")
        introduced = self.repo.commit("add manifest", push=False)
        self.repo.commit("later commit", push=False)
        self.assertEqual(contract._require_release(self), introduced)

    def test_multiple_adds_are_ambiguous(self):
        self.repo.write(contract.MANIFEST_PATH, "{}\n")
        self.repo.commit("add manifest", push=False)
        (self.repo.work / contract.MANIFEST_PATH).unlink()
        self.repo.commit("remove manifest", push=False)
        self.repo.write(contract.MANIFEST_PATH, "{}\n")
        self.repo.commit("re-add manifest", push=False)
        with self.assertRaisesMessage(AssertionError, "introduced more than once"):
            contract._require_release(self)

    def test_git_error_is_never_a_skip(self):
        self.git("switch", "--orphan", "unborn")
        with self.assertRaises(subprocess.CalledProcessError):
            contract._require_release(self)
