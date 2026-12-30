"""Immutable r0193 release contract: audio continuity at short items, from r0192."""

import json
import re
import subprocess

from django.test import SimpleTestCase

from . import test_r0192_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.chain import SinglePassRepository
from isadoraair_updater.migration_authorization import load_plan_authorizations
from isadoraair_updater.process import CommandRunner

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
raw, changes = previous.raw, previous.changes
# The r0192 release commit (published main).
R0192 = "25a527843f087d5ae4c0ec6413182fe2ca5be4af"
R0192_TREE = "dc7f49afc597a92e637a3a6257180031a670d1ac"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("247dd1efa03dd33bd5dbe539bcdf6bc1c75579d6",
            "98d1bd15696a1ccf6d025e34d99b877c9b84c3ee",
            "14bde29a946aaea1f0b8ecdbe1d3f00a5646967d",
            "3c80e07f9c83bbabca5028813d08e1043e4c7cbc")
ACCEPTED_TREE = "7375374605ce55208561295d9c34801b9db921fb"
MANIFEST = "deploy/releases/r0193.json"
NOTES = "docs/releases/r0193.md"
GUIDES = {station: f"docs/releases/r0193_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), "updatecenter/tests/test_r0193_release.py"}
#: Every file outside documentation and tests that differs from r0192.
PRODUCT = {"M library/services/engine.py"}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0193ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = raw(cls.release, MANIFEST).decode()
        cls.manifest = json.loads(cls.raw)
        cls.repo = SinglePassRepository(repository().path, "unused", "main", CommandRunner())      # the reader of generation 17, which installs this
        cls.units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def blob(self, path):
        return raw(self.release, path).decode()

    def test_history_is_linear_from_r0192_through_the_reviewed_commits(self):
        self.assertEqual(git("rev-parse", f"{R0192}^{{tree}}"), R0192_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0192]
        self.assertEqual(git("rev-list", "--parents", f"{R0192}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_reviewed_product_and_five_files(self):
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0192, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**", f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0193_only_at_introduction(self):
        for chain in (self.chain, trusted_release.load_chain(repository(), self.release)):
            self.assertEqual([entry.manifest.release_id for entry in chain], [f"r{number:04d}" for number in range(1, 194)])
            self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in chain[-2:]],
                             [("r0192", R0192), ("r0193", self.release)])
        self.assertEqual((installed_release_id(self.release), installed_release_id(R0192)), ("r0193", "r0192"))
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        self.assertEqual(changes(R0192, self.release, "deploy/releases", "deploy/migration_authorizations", "deploy/updater_attestations"),
                         {f"A {MANIFEST}"})

    def test_manifest_declares_two_restarts_and_nothing_else(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0193", "r0192", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0192")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility), ((), None))
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        for field in base.EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in base.FALSE_FIELDS:
            self.assertIs(self.manifest[field], False, field)       # includes collectstatic_required
        self.assertIsNone(manifest.protected_runtime)
        self.assertIsNone(manifest.requirements_sha256)
        self.assertLessEqual(len(self.manifest["summary"]), 500)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0192,
        )), [])

    def test_trusted_plan_restarts_gunicorn_and_the_engine_and_needs_no_manual_step(self):
        plans = [trusted_release.derive_plan(repo, self.release, R0192, "r0193", known_units=self.units) for repo in (self.repo, repository())]
        plan = plans[0]
        self.assertEqual(plan, plans[1])
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0192", R0192, self.release, ("r0193",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual((tuple(plan.migrations_required), plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_an_older_station_is_told_to_install_r0192_first(self):
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.derive_plan(self.repo, self.release, previous.R0191, "r0193", known_units=self.units)

    def test_protected_updater_units_static_and_dependencies_are_unchanged(self):
        """Generation 17 stays, so the recovery payload stays current."""
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0192}:{path}"), path)
        self.assertEqual(changes(R0192, self.release, "static", "deploy/*.service", "deploy/*.timer", "deploy/*.path", "deploy/*.conf",
                                 ":(glob)**/static/**", ":(glob)**/requirements*.txt", ":(glob)**/migrations/**"), set())

    def test_the_engine_is_the_only_service_that_changed(self):
        self.assertEqual(changes(R0192, self.release, "active_messages", "aircheck", "monitoring", "rbds", "encoders", "isadoraair", "weather", "hardware",
                                 "spoken", "production", "library", "deploy", ":!docs", ":(exclude,glob)**/tests/**"),
                         {f"A {MANIFEST}", *PRODUCT})

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        for text in (R0192, "The program stops for some seconds", "Migrations: none", "The recovery payload stays current", "Nobody stops or starts them",
                     "The encoders are not restarted", "Both decks in use", "The last half second", "Pause in about the last 0.1 s",
                     "This does not prove continuity through the loopbacks", "at 10:42 and 10:51, remain unexplained", "does not claim to correct them",
                     "a lasting log of silence at the mixer output", "keeping snapshots of the diagnostics", "the load of the host",
                     "watching the streams from outside", "refinements of transport and microphone control", "Recovery is forward only"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                text_of = self.blob(path)
                guide = " ".join(text_of.replace("**", "").replace("> ", "").split())
                for text in (R0192, f"This guide is for {station} only", "needs its own authorization", "Without all four, stop", "The audio engine restarts",
                             "Do not stop the analyzer or the backup timer", "No upload is in progress", "Without a successful backup, stop",
                             "the recovery payload is not refreshed", "do not override it", "Only Gunicorn and the engine have a new `MainPID`",
                             "back by themselves", "Enable audio-gap diagnostics", "Change nothing else on that page", "This interrupts every internet stream",
                             "Record at least one hour", "Nothing needs to be scheduled or changed", "the change of the hour", "Restart nothing.",
                             "does not claim to correct them", "Never delete `analyzer.hold`", "Updates go forward only"):
                    self.assertIn(text, guide, text)
                self.assertIn({"KOGR": "Recommended here; it is your decision", "WRJE": "The audio-gap diagnostics are optional here"}[station], guide)
                self.assertNotRegex(text_of, r"systemctl (stop|start|restart|mask|disable) isadoraair-(analyze|backup)")
                order = [text_of.index(text) for text in (
                    "## 1. Before", "tee ~/r0193-services-before.txt", "tee ~/r0193-units-before.txt", "Enable audio-gap diagnostics", "## 2. Install",
                    "## 3. Verify the update", "sha256sum /opt/isadoraair/deploy/releases/r0193.json", "tee ~/r0193-services-after.txt",
                    "tee ~/r0193-units-after.txt", "## 4. The audio-gap diagnostics", "systemctl restart isadoraair-encoders", "## 5. Station acceptance",
                    "## 6. If an interruption is heard", "cp -p /run/isadoraair/audio_gap_diagnostics.jsonl*", "## 7. If something does not work")]
                self.assertEqual(order, sorted(order))
                for block in re.findall(r"```bash\n(.*?)```", text_of, re.S):
                    subprocess.run(["bash", "-n"], input=block, text=True, check=True)

    def test_what_the_guides_look_for_is_what_the_programs_use(self):
        engine, analyzer = self.blob("library/services/engine.py"), self.blob("library/management/commands/analyze_audio_gap.py")
        for text in ("/run/isadoraair/audio_gap_diagnostics.jsonl", "/run/isadoraair/post_stereotool_audio.json", "Trigger: pos=", "Prepared claimed"):
            self.assertIn(text, engine)
        for text in ('"--window"', '"--path"', '"--no-journal"', "No diagnostic samples in window"):
            self.assertIn(text, analyzer)
        self.assertIn("Enable audio-gap diagnostics", self.blob("hardware/models.py"))
        # Saving the tick alone does not restart the engine.
        self.assertIn('_RESTART_PIPELINE_FIELDS = frozenset({"sample_rate", "program_gain_db"})', self.blob("hardware/admin.py"))
