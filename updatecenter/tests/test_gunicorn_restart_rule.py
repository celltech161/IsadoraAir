"""Every release restarts Gunicorn.

A worker serves pages only for the commit it was started with (isadoraair/web_release.py, since r0157), so a release
without that restart takes the web console down, as r0171 did.  See docs/UPDATE_CENTER.md.
"""
import json
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from isadoraair.web_release import SourceRevision

RELEASES = Path(__file__).resolve().parents[2] / "deploy/releases"
FENCED_SINCE = "r0157"
#: Published before the rule was written down; its manifest cannot be changed.  Never add to this.
EXEMPT = {"r0171"}


class GunicornRestartRuleTests(SimpleTestCase):
    def test_every_release_since_the_page_fence_restarts_gunicorn(self):
        # The files on disk, so that a manifest fails here before it is committed.
        manifests = [json.loads(path.read_text()) for path in sorted(RELEASES.glob("r*.json"))]
        without = {manifest["release_id"] for manifest in manifests if manifest["release_id"] >= FENCED_SINCE
                   and "isadoraair-gunicorn" not in manifest["services_requiring_restart"]}
        self.assertEqual(without, EXEMPT, "every release must list isadoraair-gunicorn in services_requiring_restart")

    def test_a_commit_that_only_adds_a_file_stops_a_running_worker(self):
        with tempfile.TemporaryDirectory() as root:
            def commit(name):
                (Path(root) / name).write_text(name)
                for args in (("add", name), ("commit", "-q", "-m", name)):
                    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                                   cwd=root, check=True)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            commit("installed")
            running = SourceRevision(root)
            self.assertIsNotNone(running.checkpoint())
            commit("new-file-nothing-uses")
            self.assertIsNone(running.checkpoint())
            self.assertIsNotNone(SourceRevision(root).checkpoint())      # what a restart does
